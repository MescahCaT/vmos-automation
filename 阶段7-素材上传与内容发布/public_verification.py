"""用独立的未登录浏览器复核本次 TikTok 图片作品。"""
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import re
from threading import BoundedSemaphore
import time

from upload_materials import save_json


BROWSER_SLOTS = BoundedSemaphore(2)
PHOTO_LINK = re.compile(r"https://(?:www\.)?tiktok\.com/@([A-Za-z0-9_.]+)/photo/([0-9]{10,24})/?")
PUBLIC_TIMEOUT = 120
POLL_INTERVAL = 10


class PublicTimeout(ValueError):
    """提交后未在窗口内确认公开作品。"""


def clean_url(value):
    return value.strip().split("?", 1)[0].split("#", 1)[0]


def post_url(value, username):
    match = PHOTO_LINK.fullmatch(clean_url(value))
    if match and match[1].casefold() == username.removeprefix("@").casefold():
        return f"https://www.tiktok.com/@{match[1]}/photo/{match[2]}"
    return None


@contextmanager
def browser_page():
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as error:
        raise ValueError("公开核验需要安装 playwright 和 Microsoft Edge") from error
    try:
        with BROWSER_SLOTS, sync_playwright() as driver:
            browser = driver.chromium.launch(channel="msedge", headless=True, timeout=15000)
            try:
                page = browser.new_page(locale="en-US")
                page.set_default_timeout(5000)
                page.set_default_navigation_timeout(15000)
                yield page
            finally:
                browser.close()
    except Error as error:
        raise ValueError("Edge 启动或网页加载失败，请检查浏览器和网络") from error


def check_browser():
    """启动云机前先确认外部核验环境可用。"""
    with browser_page():
        pass


def profile_url(username):
    handle = username.removeprefix("@")
    if not re.fullmatch(r"[A-Za-z0-9_.]{1,24}", handle):
        raise ValueError("无法确认发布账号")
    return f"https://www.tiktok.com/@{handle}"


def open_public(page, url, ready):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    response = page.goto(url, wait_until="domcontentloaded")
    if not response or not response.ok:
        raise ValueError("公开页面请求未成功")
    blocked = '[role="dialog"]:visible, dialog[open]:visible, [id*="captcha" i]:visible, iframe[src*="captcha" i]:visible'
    try:
        page.locator(f"{ready}, {blocked}").first.wait_for(state="visible", timeout=5000)
    except BrowserTimeout as error:
        raise ValueError("公开页面未显示作品信息") from error
    if page.locator(blocked).count():
        raise ValueError("公开页面遇到弹窗或验证")
    if clean_url(page.url).rstrip("/").casefold() != url.casefold():
        raise ValueError("公开页面跳转到其他地址")


def profile_posts(page, username):
    url = profile_url(username)
    grid = '[data-e2e="user-post-item-list"]'
    open_public(page, url, f'{grid} a[href]:visible, :text-is("No posts yet"):visible')
    titles = page.locator('[data-e2e="user-title"]:visible').all_inner_texts()
    if [t.strip().removeprefix("@").casefold() for t in titles] != [username.removeprefix("@").casefold()]:
        raise ValueError("公开主页账号未确认")
    links = page.locator(f"{grid} a[href]:visible").evaluate_all("""items => items.map(a => {
        const tile = a.closest('[data-e2e="user-post-item"]') || a;
        return [a.href, !!tile.querySelector('[data-e2e*="pinned"]') || /\\bPinned\\b/i.test(tile.innerText)];
    })""")
    if not links and page.get_by_text("No posts yet", exact=True).first.is_visible():
        return set()
    posts = set()
    for href, pinned in links:
        photo = post_url(href, username)
        if photo:
            posts.add(photo)
        elif not re.fullmatch(re.escape(url) + r"/video/\d+/?", clean_url(href), re.I):
            continue
        if not pinned:
            return posts
    if not posts:
        raise ValueError("公开主页未加载可识别的作品列表")
    return posts


def profile_baseline(username):
    with browser_page() as page:
        return profile_posts(page, username)


def inspect_post(page, url, username, caption, submitted_at):
    if not post_url(url, username):
        raise ValueError("作品链接与账号不匹配")
    open_public(page, url, 'main img:visible, [data-e2e="browse-video-desc"]:visible')
    scope = page.locator("main:visible").first
    if not scope.count():
        scope = page.locator("body")
    author = profile_url(username).split(".com")[1]
    if not scope.locator(f'a[href="{author}" i]:visible, a[href="{profile_url(username)}" i]:visible').count():
        raise ValueError("公开作品作者未确认")
    if caption:
        descriptions = scope.locator('[data-e2e="browse-video-desc"]:visible, [data-e2e="video-desc"]:visible')
        if " ".join(caption.split()) not in [" ".join(t.split()) for t in descriptions.all_inner_texts()]:
            raise ValueError("公开作品文案不一致")
    dates = scope.locator('time[datetime]').evaluate_all("items => items.map(t => t.dateTime)")
    if dates:
        posted = datetime.fromisoformat(dates[0].replace("Z", "+00:00"))
        if not posted.tzinfo or not submitted_at - 5 <= posted.timestamp() <= time.time() + 5:
            raise ValueError("公开作品发布时间不符")
    loaded = scope.locator("img:visible").evaluate_all("""imgs => imgs.some(img => {
        const box = img.getBoundingClientRect();
        return img.complete && img.naturalWidth > 0 && box.width >= 180 && box.height >= 180 &&
            img.checkVisibility({opacityProperty:true, visibilityProperty:true}) &&
            !img.closest('a, aside, nav, [data-e2e*="recommend"], [data-e2e*="avatar"]');
    })""")
    if not loaded or post_url(page.url, username) != url:
        raise ValueError("公开作品原图未加载或链接变化")
    return url


def verify_public_post(username, baseline, caption, submitted_at, directory, *, cancel=None):
    deadline = time.monotonic() + PUBLIC_TIMEOUT
    report = {"username": username, "submitted_at": submitted_at, "status": "pending", "url": None}
    reason = "未发现唯一新增图文"
    while time.monotonic() < deadline:
        delay = min(POLL_INTERVAL, max(0, deadline - time.monotonic()))
        if cancel is not None:
            if cancel.wait(delay):
                reason = "本地已确认，公开 ID 待补查"
                break
        else:
            time.sleep(delay)
        if time.monotonic() >= deadline:
            break
        try:
            with browser_page() as page:
                candidates = profile_posts(page, username) - baseline
                if len(candidates) != 1:
                    raise ValueError("未发现唯一新增图文")
                url = inspect_post(page, candidates.pop(), username, caption, submitted_at)
            if time.monotonic() <= deadline:
                report.update(status="confirmed", url=url, post_id=url.rsplit("/", 1)[1])
                break
        except (ValueError, OSError) as error:
            reason = str(error)
    if not report["url"]:
        report["reason"] = reason
    report["checked_at"] = time.time()
    save_json(Path(directory) / "public_verification.json", report)
    if not report["url"]:
        raise PublicTimeout(f"公开核验超时（{PUBLIC_TIMEOUT}秒）：{reason}")
    return report["url"]
