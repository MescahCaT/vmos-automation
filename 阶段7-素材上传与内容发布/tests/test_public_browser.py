from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import quote

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1]), *sys.path]):
    from public_verification import inspect_post, profile_posts


PROFILE = "https://www.tiktok.com/@test.user"
PHOTO = PROFILE + "/photo/1234567890123456789"
PINNED = PROFILE + "/photo/1234567890123456788"
CAPTION = "Morning by the river"
SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="500"><rect width="400" height="500" fill="teal"/></svg>'
IMAGE = f'<img width="400" height="500" src="data:image/svg+xml,{quote(SVG)}">'


class PublicBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            raise unittest.SkipTest("未安装 Playwright") from None
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        try:
            cls.browser = playwright.chromium.launch(
                channel="msedge", headless=True, args=["--disable-background-networking", "--disable-sync"])
        except Error as error:
            if "not found" in str(error).lower() or "doesn't exist" in str(error).lower():
                raise unittest.SkipTest("未安装 Edge") from None
            raise
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.submitted = datetime.now(timezone.utc)
        self.context = self.browser.new_context(offline=True, service_workers="block")
        self.addCleanup(self.context.close)
        self.context.route("**/*", self.respond)
        self.page = self.context.new_page()

    def respond(self, route):
        if route.request.url in {PROFILE, PHOTO}:
            route.fulfill(content_type="text/html; charset=utf-8", body=self.html)
        else:
            route.abort()

    def inspect(self, *, image=IMAGE, posted=None, caption=CAPTION, extra=""):
        timestamp = f'<time datetime="{posted.isoformat()}"></time>' if posted else ""
        self.html = (f'<main><a href="/@test.user">@test.user</a>'
                     f'<h1 data-e2e="browse-video-desc">{caption}</h1>'
                     f'{timestamp}{image}</main>{extra}')
        return inspect_post(self.page, PHOTO, "@test.user", CAPTION, self.submitted.timestamp())

    def profile(self, posts, username="test.user"):
        self.html = (f'<main><h1 data-e2e="user-title">{username}</h1>'
                     f'<section data-e2e="user-post-item-list">{posts}</section></main>')
        return profile_posts(self.page, "@test.user")

    def test_direct_photo(self):
        self.assertEqual(self.inspect(posted=self.submitted), PHOTO)

    def test_wrong_author_after_navigation(self):
        redirect = PHOTO.replace("@test.user", "@other")
        with self.assertRaises(ValueError):
            self.inspect(extra=f'<script>history.replaceState(null, "", "{redirect}")</script>')
        self.assertEqual(self.page.url, redirect)

    def test_broken_photo(self):
        with self.assertRaises(ValueError):
            self.inspect(image='<img width="400" height="500" src="/unavailable.png">')

    def test_only_recommendations_have_images(self):
        with self.assertRaises(ValueError):
            self.inspect(image="", extra=f"<aside><h2>Recommended</h2>{IMAGE}</aside>")

    def test_login_wall(self):
        with self.assertRaises(ValueError):
            self.inspect(extra='<dialog role="dialog" open>Log in to TikTok to continue</dialog>')

    def test_profile_candidate(self):
        self.assertEqual(self.inspect(), PHOTO)
        with self.assertRaises(ValueError):
            self.inspect(posted=self.submitted - timedelta(days=1))
        with self.assertRaises(ValueError):
            self.inspect(caption="Another post")

    def test_profile_difference_excludes_pinned_and_foreign_posts(self):
        def tile(url, title):
            return f'<div data-e2e="user-post-item"><a href="{url}?lang=en#photo">{title}</a></div>'

        old = PROFILE + "/photo/1234567890123456787"
        pinned = tile(PINNED, "Pinned")
        earlier = tile(old, "Previous photo")
        before = self.profile(pinned + earlier)
        after = self.profile(pinned + tile("/@other/photo/1234567890123456780", "Other")
                             + tile(PHOTO, "New photo") + earlier)
        self.assertEqual(before, {PINNED, old})
        self.assertEqual(after, {PINNED, PHOTO})
        self.assertEqual(after - before, {PHOTO})

    def test_explicit_empty_profile(self):
        self.assertEqual(self.profile("<p>No posts yet</p>"), set())

    def test_wrong_profile_author(self):
        with self.assertRaises(ValueError):
            self.profile(f'<a href="{PHOTO}">Photo</a>', username="other")
