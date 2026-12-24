from contextlib import nullcontext
import json
from pathlib import Path
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import public_verification as verification

PHOTO = "https://www.tiktok.com/@test.user/photo/1234567890123456789"


class PublicVerificationTests(unittest.TestCase):
    def test_photo_url_rejects_other_author_and_video(self):
        self.assertEqual(verification.post_url(PHOTO + "?lang=en#share", "@test.user"), PHOTO)
        for url in (PHOTO.replace("@test.user", "@other"), PHOTO.replace("/photo/", "/video/"),
                    PHOTO.replace("tiktok.com", "tiktok.com.example.org")):
            self.assertIsNone(verification.post_url(url, "@test.user"))

    def test_baseline_reads_public_profile(self):
        page = Mock()
        with patch.object(verification, "browser_page", return_value=nullcontext(page)), patch.object(
                verification, "profile_posts", return_value={PHOTO}) as posts:
            self.assertEqual(verification.profile_baseline("@test.user"), {PHOTO})
        posts.assert_called_once_with(page, "@test.user")

    def test_unique_new_photo_is_validated_and_saved(self):
        page = Mock()
        old = PHOTO[:-1] + "8"
        with tempfile.TemporaryDirectory() as temp, patch.object(verification, "browser_page", return_value=nullcontext(page)), patch.object(
                verification, "profile_posts", return_value={old, PHOTO}), patch.object(
                verification, "inspect_post", return_value=PHOTO) as inspect, patch.object(verification.time, "sleep"):
            self.assertEqual(verification.verify_public_post("@test.user", {old}, "caption", 1000, temp), PHOTO)
            inspect.assert_called_once_with(page, PHOTO, "@test.user", "caption", 1000)
            report = json.loads((Path(temp) / "public_verification.json").read_text(encoding="utf-8"))
            self.assertEqual(report["post_id"], PHOTO.rsplit("/", 1)[1])

    def test_missing_ambiguous_or_invalid_content_remains_pending(self):
        for candidates, error in ((set(), None), ({PHOTO, PHOTO + "1"}, None),
                                  ({PHOTO}, ValueError("公开作品作者未确认")),
                                  ({PHOTO}, ValueError("公开作品文案不一致")),
                                  ({PHOTO}, ValueError("公开作品发布时间不符"))):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as temp, patch.object(
                    verification, "browser_page", return_value=nullcontext(Mock())), patch.object(
                    verification, "profile_posts", return_value=candidates), patch.object(
                    verification, "inspect_post", side_effect=error) as inspect, patch.object(
                    verification.time, "sleep"), patch.object(verification.time, "monotonic", side_effect=[0, 0, 0, 121]):
                with self.assertRaises(verification.PublicTimeout):
                    verification.verify_public_post("@test.user", set(), "caption", 1000, temp)
                if len(candidates) != 1:
                    inspect.assert_not_called()
                report = json.loads((Path(temp) / "public_verification.json").read_text(encoding="utf-8"))
                self.assertEqual(report["status"], "pending")

    def test_cancel_does_not_open_browser(self):
        cancel = Event()
        cancel.set()
        with tempfile.TemporaryDirectory() as temp, patch.object(verification, "browser_page") as browser:
            with self.assertRaises(verification.PublicTimeout):
                verification.verify_public_post("@test.user", set(), None, 1000, temp, cancel=cancel)
            browser.assert_not_called()
