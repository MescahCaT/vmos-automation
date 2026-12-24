"""仅发布云机相册已有图片，保留素材并核验背景音乐。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
import re
import random
import shlex
import sqlite3
import sys
import time
from threading import Event, Thread
from uuid import uuid4
from urllib.parse import urlsplit

import requests

from publish_preflight import (
    ControlAPI, DEFAULT_DB, ProxySetup, live_batch, notification_permission,
    open_queue, record, resolve_instances,
)
from publish_media import PHOTO_EXTENSIONS, scan_uploaded_photos, shell, wait_for
from publish_diagnostics import classify_publish_failure, error_message, save_failure
from public_verification import check_browser, profile_baseline, verify_public_post
from publish_verification import (
    bounds, caption_more, capture_tile, latest_post_tile, matching_caption, matching_photo,
    own_profile, post_state, recent_photo, visible_bounds, matching_visible_photo,
)
from upload_materials import ROOT, file_sha256, save_json

PUBLISH_COOLDOWN = 4 * 60 * 60
MAX_PUBLISH_RECOVERIES = 3
POST_TIMEOUT = 90
PROFILE_TIMEOUT = 30
CONTACTS_SYNC_MESSAGE = ("tiktok is more fun with friends. by syncing your phone contacts, "
                         "you can find and get discovered by people you know.")
FACEBOOK_SYNC_MESSAGE = ("give tiktok access to your facebook friends list and email? "
                         "this will be used to improve your experience, including connecting you with friends "
                         "and personalizing your ads. learn more in the help center")
CONTACTS_REJECT_LABELS = ("Don't allow", "Don’t allow")
MAX_CONTACTS_DENIALS = 3
DESCRIPTION_HINTS = {"add description", "add a description", "añade una descripción", "agrega una descripción",
                     "añadir descripción", "agregar descripción", "添加描述", "添加作品描述",
                     "writing a long description can help get 3x more views on average"}


class PublishInterrupted(Exception):
    def __init__(self, screen):
        self.screen = screen
        super().__init__(f"发布过程中返回 {screen}")


class PublishUI:
    def __init__(self, ui, package, *, monitor=True):
        self.ui = ui
        self.package = package
        self.monitor = monitor
        self.allow_home = True
        self.prompt_attempts = {}

    def __getattr__(self, name):
        return getattr(self.ui, name)

    def _prompt_name(self, tree):
        return ("Link email" if link_email_prompt(tree, self.package) else
                "通讯录同步" if contacts_sync_prompt(tree, self.package) else
                "Facebook授权" if facebook_sync_prompt(tree, self.package) else
                "Family Pairing" if family_pairing_dialog(tree, self.package) is not None else None)

    def dump(self):
        tree = self.ui.dump()
        prompt = self._prompt_name(tree)
        if prompt:
            first_poll = True

            def dismissed():
                nonlocal tree, prompt, first_poll
                # 通讯录按钮暂不可用或点击结果不明时，下一轮必须重新定位。
                if not first_poll and prompt == "通讯录同步":
                    tree = self.ui.dump()
                    prompt = self._prompt_name(tree)
                    if not prompt:
                        return tree
                first_poll = False
                limit = MAX_CONTACTS_DENIALS if prompt == "通讯录同步" else 1
                attempts = self.prompt_attempts.get(prompt, 0)
                if attempts < limit:
                    click_reject_permission(self.ui, tree, self.package)
                    self.prompt_attempts[prompt] = attempts + 1
                tree = self.ui.dump()
                prompt = self._prompt_name(tree)
                if prompt:
                    raise ValueError(f"{prompt} 弹窗尚未关闭，等待页面刷新")
                return tree

            tree = wait_for(dismissed, f"关闭{prompt}提示", timeout=5)
        self.prompt_attempts.clear()
        screen = publish_screen(tree, self.package)
        if self.monitor and (screen == "launcher" or (screen == "home" and not self.allow_home)):
            raise PublishInterrupted(screen)
        return tree

    def fill(self, node, text):
        method = self.ui.fill
        if getattr(method, "__func__", None) is ControlAPI.fill:
            return ControlAPI.fill(self, node, text)
        return method(node, text)

    def native_fill(self, node, text):
        return ControlAPI.native_fill(self, node, text)


def nodes(tree, package, resource_id):
    return [node for node in tree.iter("node") if node.get("package") == package
            and node.get("resource-id") == f"{package}:id/{resource_id}"]


def click_once(ui, node):
    try:
        ui.click(node)
    except (ValueError, requests.RequestException):
        pass  # 点击响应不明时由下一步只读回查。


def link_email_prompt(tree, package):
    texts = {" ".join(node.get("text", "").split()).casefold() for node in tree.iter("node")
             if node.get("package") == package}
    return "link email" in texts and any(
        "get discovered by people you may know" in text
        and "by linking your android email addresses" in text for text in texts)


def contacts_sync_prompt(tree, package):
    return any(node.get("package") == package
               and " ".join(node.get("text", "").split()).casefold() == CONTACTS_SYNC_MESSAGE
               for node in tree.iter("node"))


def facebook_sync_prompt(tree, package):
    return any(node.get("package") == package
               and " ".join(node.get("text", "").split()).casefold() == FACEBOOK_SYNC_MESSAGE
               for node in tree.iter("node"))


def contacts_sync_dialog(tree, package, message_text=CONTACTS_SYNC_MESSAGE, prompt_name="通讯录同步"):
    parents = {child: parent for parent in tree.iter() for child in parent}
    dialogs = set()
    for message in tree.iter("node"):
        if (message.get("package") != package
                or " ".join(message.get("text", "").split()).casefold() != message_text):
            continue
        current = parents.get(message)
        while current is not None and current.get("package") == package:
            labels = {node.get(key, "").strip() for node in current.iter("node")
                      if node.get("package") == package for key in ("text", "content-desc")}
            if "OK" in labels and any(label in labels for label in CONTACTS_REJECT_LABELS):
                dialogs.add(current)
                break
            current = parents.get(current)
    if len(dialogs) != 1:
        raise ValueError(f"{prompt_name}弹窗容器未唯一确认")
    dialog = next(iter(dialogs))
    parent = parents.get(dialog)
    if parent is None or (parent is tree and len(list(parent)) == 1):
        raise ValueError(f"{prompt_name}仅识别到整页，未定位独立弹窗")
    allowed = {message_text, "ok", *(label.casefold() for label in CONTACTS_REJECT_LABELS)}
    for node in dialog.iter("node"):
        if node.get("package") != package:
            continue
        if any(" ".join(node.get(key, "").split()).casefold() not in allowed | {""}
               for key in ("text", "content-desc")):
            raise ValueError(f"{prompt_name}容器含无关页面内容")
    return dialog


def link_email_dialog(tree, package):
    parents = {child: parent for parent in tree.iter() for child in parent}
    dialogs = set()
    for title in tree.iter("node"):
        if title.get("package") != package or title.get("text", "").strip().casefold() != "link email":
            continue
        current = parents.get(title)
        while current is not None and current.get("package") == package:
            if link_email_prompt(current, package) and any(
                    node.get("package") == package and "Not now" in (node.get("text"), node.get("content-desc"))
                    for node in current.iter("node")):
                dialogs.add(current)
                break
            current = parents.get(current)
    if len(dialogs) != 1:
        raise ValueError("Link email 弹窗容器未唯一确认")
    dialog = next(iter(dialogs))
    parent = parents.get(dialog)
    if parent is None or (parent is tree and len(list(parent)) == 1):
        raise ValueError("Link email 仅识别到整页，未定位独立弹窗")
    for node in dialog.iter("node"):
        if node.get("package") != package:
            continue
        for key in ("text", "content-desc"):
            text = " ".join(node.get(key, "").split()).casefold()
            if text and text not in {"link email", "learn more", "not now", "ok"}:
                if "get discovered by people you may know" not in text or "by linking your android email addresses" not in text:
                    raise ValueError("Link email 容器含无关页面内容")
    return dialog


def family_pairing_dialog(tree, package):
    candidates = []
    for node in tree.iter("node"):
        if node.get("package") != package or not node.get("class", "").endswith("Dialog"):
            continue
        labels = {" ".join(child.get(key, "").split()).casefold()
                  for child in node.iter("node") if child.get("package") == package
                  for key in ("text", "content-desc")}
        if any("family pairing" in text for text in labels) and any("safety tool" in text for text in labels):
            candidates.append(node)
    return candidates[0] if len(candidates) == 1 else None


def click_reject_permission(ui, tree, package):
    family = family_pairing_dialog(tree, package)
    if family is not None:
        click_once(ui, label_button(family, package, "Not interested"))
        return True
    if link_email_prompt(tree, package):
        click_once(ui, label_button(link_email_dialog(tree, package), package, "Not now"))
        return True
    contacts = contacts_sync_prompt(tree, package)
    facebook = facebook_sync_prompt(tree, package)
    if contacts or facebook:
        dialog = contacts_sync_dialog(tree, package, FACEBOOK_SYNC_MESSAGE if facebook else CONTACTS_SYNC_MESSAGE,
                                      "Facebook授权" if facebook else "通讯录同步")
        labels = {node.get(key, "").strip() for node in dialog.iter("node")
                  if node.get("package") == package for key in ("text", "content-desc")}
        reject_labels = [label for label in CONTACTS_REJECT_LABELS if label in labels]
        if len(reject_labels) != 1:
            raise ValueError("授权拒绝按钮未唯一确认")
        click_once(ui, label_button(dialog, package, reject_labels[0]))
        return True
    if not notification_permission(tree):
        return False
    reject = [node for node in tree.iter("node")
              if node.get("text", "").casefold() in ("don't allow", "don’t allow")
              and node.get("clickable") == "true" and node.get("enabled") == "true"]
    if len(reject) != 1:
        return False
    click_once(ui, reject[0])
    return True


def open_home(ui, package):
    if not re.fullmatch(r"[A-Za-z0-9_.]+", package):
        raise ValueError("TikTok 包名无效")
    ui = PublishUI(ui.ui if isinstance(ui, PublishUI) else ui, package, monitor=False)
    ui.call("activity/start", {"package_name": package})
    screen = wait_publish_screen(ui, package, "launcher")
    if screen in {"camera", "gallery", "editor", "sound_picker", "post"}:
        # 清理来源不明的编辑会话；已有素材上下文的恢复不强杀应用。
        shell(ui, "am force-stop " + package)
        ui.call("activity/start", {"package_name": package})
        wait_publish_screen(ui, package, "launcher")


def wait_post_button(ui, package):
    def check():
        tree = ui.dump()
        if not any(len(nodes(tree, package, title)) == len(nodes(tree, package, description)) == 1
                   for title, description in (("g6x", "g6t"), ("g9y", "g9u"))):
            raise ValueError("TikTok 发布页未确认")
        matches = [node for node in tree.iter("node") if node.get("package") == package
                   and node.get("text") == "Post" and node.get("clickable") == "true"
                   and node.get("enabled") == "true"]
        if len(matches) != 1:
            raise ValueError("TikTok 发布按钮不唯一")
        return matches[0]

    return wait_for(check, "TikTok 发布页")


def caption_field_candidates(tree, package):
    fields = [node for node in tree.iter("node") if node.get("package") == package
              and node.get("class") == "android.widget.EditText"
              and node.get("password", "false") == "false"]
    return [{"resource_id": node.get("resource-id", "").removeprefix(package + ":id/"),
             "enabled": node.get("enabled") == "true",
             "focused": node.get("focused") == "true",
             "hint_present": bool(node.get("hint")),
             "content_desc_present": bool(node.get("content-desc")),
             "text_present": bool(node.get("text"))}
            for node in fields]


def fill_caption(ui, package, caption):
    last_candidates = []

    def description_field():
        nonlocal last_candidates
        tree = ui.dump()
        last_candidates = caption_field_candidates(tree, package)
        edits = [node for node in tree.iter("node") if node.get("class") == "android.widget.EditText"]
        known_id = getattr(ui, "caption_resource_id", None)
        fields = [node for node in edits if node.get("package") == package and node.get("enabled") == "true"
                  and node.get("password", "false") == "false"
                  and ((isinstance(known_id, str) and node.get("resource-id") == known_id)
                       or any(node.get(key, "").strip().rstrip(".…").casefold() in DESCRIPTION_HINTS
                              for key in ("hint", "content-desc", "text")))]
        if len(fields) != 1:
            candidates = ", ".join(item["resource_id"] or "无资源ID" for item in last_candidates) or "无可访问文本框"
            raise ValueError(f"未找到唯一的 TikTok 作品描述输入框；候选={candidates}")
        resource_id = fields[0].get("resource-id")
        if resource_id:
            unique = sum(node.get("resource-id") == resource_id for node in tree.iter("node")) == 1
        else:
            unique = len(edits) == 1
        if not unique:
            raise ValueError("TikTok 作品描述输入框的定位不唯一")
        if isinstance(ui, PublishUI):
            ui.caption_resource_id = resource_id
        return fields[0]

    ui.fill(wait_for(description_field, "查找 TikTok 作品描述输入框"), caption)


def existing_photos(ui, *, allow_empty=False):
    output = shell(ui, 'content query --uri content://media/external/images/media '
                   '--projection _id:_data:date_added:date_modified --sort "date_added DESC, _id DESC"')
    if output == "No result found.":
        if allow_empty:
            return []
        raise ValueError("云机相册没有已上传图片")
    if not output:
        raise ValueError("云机图片索引无法识别")
    assets = []
    for line in output.splitlines():
        row = re.fullmatch(r"Row: \d+ _id=(\d+), _data=(.*), date_added=(\d+), date_modified=(\d+)", line)
        if not row:
            raise ValueError("云机图片索引无法识别")
        media_id, path, added, modified = row.groups()
        path = path.replace("/storage/emulated/0/", "/sdcard/", 1)
        if not path.startswith("/sdcard/") or "\n" in path or "\r" in path:
            raise ValueError("云机素材路径无效")
        assets.append({"media_id": media_id, "remote_path": path, "date_added": added,
                       "date_modified": modified, "position": len(assets)})
    return assets


def prepare_existing_photos(ui):
    assets = existing_photos(ui, allow_empty=True)
    if assets:
        return assets
    paths = set(scan_uploaded_photos(ui))

    def indexed():
        assets = existing_photos(ui, allow_empty=True)
        if not paths.issubset(asset["remote_path"] for asset in assets):
            raise ValueError("图片文件存在，但相册索引仍未生成")
        return assets

    return wait_for(indexed, "补建相册索引")


def photo_hash(ui, asset):
    output = shell(ui, "sha256sum -- " + shlex.quote(asset["remote_path"]))
    match = re.fullmatch(r"([0-9a-fA-F]{64})\s+(.+)", output)
    if not match or match[2] != asset["remote_path"]:
        raise ValueError("云机素材哈希未确认")
    return match[1].lower()


def prepare_claims(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS publish_claims (
            host TEXT, device TEXT, sha256 TEXT, PRIMARY KEY (host, device, sha256));
        CREATE TABLE IF NOT EXISTS publish_devices (
            host TEXT, device TEXT, submitted_at REAL NOT NULL, PRIMARY KEY (host, device));
    """)


def require_publish_slot(db, host, db_id):
    row = db.execute("SELECT submitted_at FROM publish_devices WHERE host=? AND device=?", (host, db_id)).fetchone()
    if row and time.time() - row[0] < PUBLISH_COOLDOWN:
        raise ValueError(f"该云机{PUBLISH_COOLDOWN // 3600}小时内已有提交或待确认记录，本次不再发布")


def select_asset(db, ui):
    assets = prepare_existing_photos(ui)
    # ponytail: 仅处理首屏图片；超出首屏时停止，后续再增加按文件名筛选。
    for asset in assets[:9]:
        if Path(asset["remote_path"]).suffix.lower() not in PHOTO_EXTENSIONS:
            continue
        digest = photo_hash(ui, asset)
        if not db.execute("SELECT 1 FROM publish_claims WHERE sha256=? LIMIT 1", (digest,)).fetchone():
            return assets, {**asset, "sha256": digest}
    raise ValueError("首屏素材均有提交记录或不是支持的图片，未重复发布")


def label_button(tree, package, label):
    parents = {child: parent for parent in tree.iter() for child in parent}
    matches = [node for node in tree.iter("node") if node.get("package") == package
               and label in (node.get("text"), node.get("content-desc"))]
    by_bounds = {}
    for match in matches:
        node = match
        while node is not None and node.get("package") == package:
            if node is not match and any(
                    child.get("package") == package and child.get(key, "").strip() not in ("", label)
                    for child in node.iter("node") for key in ("text", "content-desc")):
                break
            if (node.get("clickable") == "true" and node.get("enabled") == "true"
                    and re.fullmatch(r"\[\d+,\d+\]\[\d+,\d+\]", node.get("bounds", ""))):
                by_bounds.setdefault(node.get("bounds"), node)
                break
            node = parents.get(node)
    if len(by_bounds) != 1:
        raise ValueError(f"未找到唯一的 {label} 控件")
    return next(iter(by_bounds.values()))


def navigation_button(tree, package, label):
    parents = {child: parent for parent in tree.iter() for child in parent}
    navigation = set()
    allowed = {"Home", "Friends", "Create", "Inbox", "Profile"}
    for node in tree.iter("node"):
        if node.get("package") != package or label not in (node.get("text"), node.get("content-desc")):
            continue
        current = parents.get(node)
        while current is not None and current.get("package") == package:
            labels = {current_node.get(key, "").strip() for current_node in current.iter("node")
                      if current_node.get("package") == package for key in ("text", "content-desc")}
            if {"Home", "Create", "Inbox", "Profile"} <= labels:
                if all(not label or label in allowed or re.fullmatch(r"\d+\+?", label) for label in labels):
                    navigation.add(current)
                break
            current = parents.get(current)
    if len(navigation) > 1:
        raise ValueError(f"TikTok {label} 导航未唯一确认")
    return label_button(next(iter(navigation)) if navigation else tree, package, label)


def create_button(tree, package):
    return navigation_button(tree, package, "Create")


def album_button_node(tree, package):
    matches = [node for resource_id in ("zgf", "z41") for node in nodes(tree, package, resource_id)
               if node.get("clickable") == "true" and node.get("enabled") == "true"
               and re.fullmatch(r"\[\d+,\d+\]\[\d+,\d+\]", node.get("bounds", ""))]
    by_bounds = {}
    for node in matches:
        by_bounds.setdefault(node.get("bounds"), node)
    if len(by_bounds) != 1:
        raise ValueError("TikTok 相册入口未唯一确认")
    return next(iter(by_bounds.values()))


def selected_bgm_tree(tree, package):
    require_music_loaded(tree, package)
    for title_id, icon_id, remove_id in (("z77", "dca", "dc4"), ("yu6", "dao", "dah")):
        titles = [node.get("text", "").strip() for node in nodes(tree, package, title_id)]
        titles = [title for title in titles if title and title.casefold() not in {"add sound", "add music", "添加音乐"}]
        if len(titles) == 1 and len(nodes(tree, package, icon_id)) == len(nodes(tree, package, remove_id)) == 1:
            return titles[0]
    raise ValueError("未确认已选背景音乐，未发布")


def selected_bgm(ui, package):
    return selected_bgm_tree(ui.dump(), package)


def add_sound_button(tree, package):
    parents = {child: parent for parent in tree.iter() for child in parent}
    labels = [node for node in tree.iter("node") if node.get("package") == package
              and node.get("text", "").strip().casefold() == "add sound"]
    buttons = set()
    for label in labels:
        current = label
        while current is not None:
            if (current.get("package") == package and current.get("clickable") == "true"
                    and current.get("enabled") == "true"):
                buttons.add(current)
                break
            current = parents.get(current)
    if len(buttons) != 1:
        raise ValueError("Add sound 控件未唯一确认")
    return next(iter(buttons))


SOUND_ACTIONS = {"use", "use sound", "use this sound", "使用"}
SOUND_TABS = {"for you", "trending", "favorites", "recent", "local", "search", "推荐", "热门", "收藏", "最近", "本地", "搜索"}


def require_music_loaded(tree, package):
    labels = {(node.get(key) or "").strip().casefold() for node in tree.iter("node")
              if node.get("package") == package for key in ("text", "content-desc")}
    if any(re.fullmatch(r"loading[.…]*|加载中[.…]*|正在加载[.…]*|cargando[.…]*|chargement[.…]*", label) for label in labels):
        raise ValueError("背景音乐仍在加载")


def sound_picker_open(tree, package):
    labels = {(node.get(key) or "").strip().casefold() for node in tree.iter("node")
              if node.get("package") == package for key in ("text", "content-desc")}
    if {"sound", "volume"} <= labels and len(SOUND_TABS.intersection(labels)) >= 2:
        return True
    try:
        sound_choices(tree, package)
        return True
    except ValueError:
        return False


def confirm_bgm_editor(ui, package, expected_title=None):
    def loaded_page():
        tree = ui.dump()
        require_music_loaded(tree, package)
        if not sound_picker_open(tree, package):
            selected_bgm_tree(tree, package)
            editor_next(tree, package)
        return tree

    tree = wait_for(loaded_page, "等待已选音乐加载", timeout=90)
    if sound_picker_open(tree, package):
        try:
            ui.call("input/keyevent", {"key_code": 4})
        except (ValueError, requests.RequestException):
            pass  # 返回响应不明时只回查，不再次返回。

    def confirmed():
        tree = ui.dump()
        if sound_picker_open(tree, package):
            raise ValueError("音乐列表尚未收起")
        title = selected_bgm_tree(tree, package)
        editor_next(tree, package)
        if expected_title is not None and title != expected_title:
            raise ValueError("实际选中曲名与选择列表不一致，未发布")
        return title

    return wait_for(confirmed, "确认背景音乐及 Next 编辑页", timeout=90)


def sound_choices(tree, package):
    parents = {child: parent for parent in tree.iter() for child in parent}
    actions = [node for node in tree.iter("node") if node.get("package") == package
               and node.get("clickable") == "true" and node.get("enabled") == "true"
               and any((node.get(key) or "").strip().casefold() in SOUND_ACTIONS
                       for key in ("text", "content-desc"))]
    choices = []
    for action in actions:
        current = action
        titles = set()
        while current is not None:
            if current.get("package") == package and current.get("clickable") == "true":
                labels = {(node.get("text") or node.get("content-desc") or "").strip()
                          for node in current.iter("node") if node.get("package") == package}
                titles = {label for label in labels if label and label.casefold() not in SOUND_ACTIONS | SOUND_TABS
                          and not re.fullmatch(r"(?:\d+:)?\d{1,2}:\d{2}|\d+(?:\.\d+)?[KMB]?", label, re.I)}
                if len(titles) == 1:
                    break
            current = parents.get(current)
        if len(titles) != 1:
            raise ValueError("音乐列表的曲名与选择按钮无法唯一对应")
        choices.append((action, next(iter(titles))))
    if not choices:
        raise ValueError("音乐列表没有可确认的选择按钮，未发布")
    return choices


def ensure_bgm(ui, package):
    def composer_state():
        tree = ui.dump()
        require_music_loaded(tree, package)
        if sound_picker_open(tree, package):
            return "sound_picker"
        try:
            return selected_bgm_tree(tree, package)
        except ValueError:
            return add_sound_button(tree, package)

    state = wait_for(composer_state, "等待 TikTok 背景音乐加载", timeout=90)
    if isinstance(state, str) and state != "sound_picker":
        return confirm_bgm_editor(ui, package)
    if not isinstance(state, str):
        click_once(ui, state)

    def picker_choices():
        tree = ui.dump()
        require_music_loaded(tree, package)
        try:
            return sound_choices(tree, package)
        except ValueError:
            if sound_picker_open(tree, package):
                return []  # 此版本选曲后保留面板，收起后核对实际曲名。
            raise

    choices = wait_for(picker_choices, "TikTok 音乐列表", timeout=90)
    if not choices:
        return confirm_bgm_editor(ui, package)
    action, expected_title = random.choice(choices)
    click_once(ui, action)
    return confirm_bgm_editor(ui, package, expected_title)


def publish_screen(tree, package):
    packages = {node.get("package", "") for node in tree.iter("node")}
    if package not in packages:
        return "launcher" if any("launcher" in name.casefold() for name in packages) else None
    if any(nodes(tree, package, title) and nodes(tree, package, description)
           for title, description in (("g6x", "g6t"), ("g9y", "g9u"))):
        return "post"
    if sound_picker_open(tree, package):
        return "sound_picker"
    if any(nodes(tree, package, rid) for rid in ("o9z", "o2w")):
        return "editor"
    if any(nodes(tree, package, rid) for rid in ("n8g", "n2f")):
        return "gallery"
    labels = {(node.get(key) or "").strip().casefold() for node in tree.iter("node")
              if node.get("package") == package for key in ("text", "content-desc")}
    if {"home", "create", "profile"} <= labels:
        return "home"
    if "photos" in labels:
        return "gallery"
    if any(nodes(tree, package, rid) for rid in ("zgf", "z41")):
        return "camera"
    if ("add sound" in labels or any(nodes(tree, package, rid) for rid in ("z77", "yu6"))):
        return "editor"
    return None


def wait_publish_screen(ui, package, previous=None):
    if not isinstance(ui, PublishUI):
        ui = PublishUI(ui, package, monitor=False)
    def inspect():
        tree = ui.dump()
        if click_reject_permission(ui, tree, package):
            raise ValueError("已拒绝 TikTok 授权，等待页面刷新")
        screen = publish_screen(tree, package)
        if screen is None or screen == previous:
            raise ValueError("发布页面尚未切换到可识别状态")
        return screen
    return wait_for(inspect, "识别发布页面")


def recover_publish(ui, package, attempts, stage, progress=None, *, recovery=None):
    while True:
        if attempts >= MAX_PUBLISH_RECOVERIES:
            raise ValueError(f"闪退恢复已达{attempts}次；阶段={stage}；跳过该云机")
        attempts += 1
        if recovery is not None:
            recovery["attempts"] = attempts
        if progress:
            progress("recover_publish", f"恢复第{attempts}/{MAX_PUBLISH_RECOVERIES}次；中断阶段={stage}；原因=回到桌面或首页")
        try:
            if publish_screen(wait_for(ui.dump, "读取恢复页面"), package) == "launcher":
                try:
                    ui.call("activity/start", {"package_name": package})
                except (ValueError, requests.RequestException):
                    pass  # 启动响应不明时只回查页面。
            screen = wait_publish_screen(ui, package, "launcher")
        except (ValueError, OSError) as error:
            try:
                screen = wait_publish_screen(ui, package, "launcher")
            except (ValueError, OSError):
                if attempts < MAX_PUBLISH_RECOVERIES:
                    continue
                raise ValueError(f"阶段={stage}；恢复次数={attempts}；重新打开TikTok未确认") from error
        if progress:
            progress("recover_publish", f"恢复第{attempts}次；识别页面={screen}；"
                     + ("冷启动，重走同一素材流程" if screen == "home" else "继续未完成步骤"))
        return screen, attempts


def photo_tiles(tree, package):
    parents = {child: parent for parent in tree.iter() for child in parent}
    images = nodes(tree, package, "n8g") or nodes(tree, package, "n2f")
    if images:
        tiles = []
        for image in images:
            parent = parents.get(image)
            if (parent is None or parent.get("package") != package
                    or parent.get("clickable") != "true" or parent.get("enabled") != "true"):
                raise ValueError("相册图片控件不唯一")
            tiles.append(parent)
        return list(dict.fromkeys(tiles))
    tabs = [node for node in tree.iter("node") if node.get("package") == package
            and any(node.get(key) in {"All", "Videos", "Photos"} for key in ("text", "content-desc"))]
    if not {"All", "Videos", "Photos"} <= {node.get(key) for node in tabs for key in ("text", "content-desc")}:
        return []
    tab_bounds = [visible_bounds(node) for node in tabs]
    if not tab_bounds or any(box is None for box in tab_bounds):
        return []
    top = max(box[3] for box in tab_bounds)
    tiles = {}
    for image in tree.iter("node"):
        if image.get("package") != package or image.get("class") != "android.widget.ImageView":
            continue
        box = visible_bounds(image)
        if box is None or box[1] < top or min(box[2] - box[0], box[3] - box[1]) < 80:
            continue
        target = image
        while target is not None and target.get("package") == package:
            target_box = visible_bounds(target)
            if target_box is None or target_box != box:
                break
            if target.get("clickable") == "true" and target.get("enabled") == "true":
                if box in tiles and tiles[box] is not target:
                    raise ValueError("相册图片控件不唯一")
                tiles.setdefault(box, target)
                break
            target = parents.get(target)
    return [tiles[box] for box in sorted(tiles, key=lambda box: (box[1], box[0]))]


def photos_selected(tree, package, *, photos_requested=False):
    selected_labels = set()
    for node in tree.iter("node"):
        if node.get("package") != package or not (node.get("selected") == "true" or node.get("checked") == "true"):
            continue
        labels = {child.get(key, "").strip() for child in node.iter("node")
                  if child.get("package") == package for key in ("text", "content-desc")} - {""}
        if len(labels) == 1:
            selected_labels.update(labels)
    if selected_labels.intersection({"All", "Videos"}):
        return False
    if "Photos" in selected_labels:
        return True
    labels = {node.get(key, "").strip() for node in tree.iter("node") if node.get("package") == package
              for key in ("text", "content-desc")}
    return photos_requested and {"All", "Videos", "Photos"} <= labels and bool(photo_tiles(tree, package))


def photo_tile(tree, package, assets, asset, *, photos_requested=False):
    if not photos_selected(tree, package, photos_requested=photos_requested):
        raise ValueError("相册图片分类未确认")
    images = photo_tiles(tree, package)
    if len(images) != len(assets):
        raise ValueError("相册显示数量与云机图片索引不符")
    return images[asset["position"]]


def editor_next(tree, package):
    matches = [node for rid in ("o9z", "o2w") for node in nodes(tree, package, rid)
               if node.get("clickable") == "true" and node.get("enabled") == "true"
               and any(child.get("text") == "Next" for child in node.iter("node"))]
    if len(matches) != 1:
        raise ValueError("TikTok 编辑页未确认")
    return matches[0]


def prepare_caption(ui, package, caption):
    if not caption:
        return
    def matching_fields():
        return [node for node in ui.dump().iter("node") if node.get("package") == package
                and node.get("class") == "android.widget.EditText" and node.get("text") == caption]
    if len(matching_fields()) != 1:
        fill_caption(ui, package, caption)
    if any("inputmethod" in node.get("package", "") for node in ui.dump().iter("node")):
        ui.call("input/keyevent", {"key_code": 4})
    if len(matching_fields()) != 1:
        raise ValueError("提交前文案回查不一致")


def return_to_editor(ui, package):
    def keyboard_hidden():
        if any("inputmethod" in node.get("package", "") for node in ui.dump().iter("node")):
            raise ValueError("等待键盘收起")
    if any("inputmethod" in node.get("package", "") for node in ui.dump().iter("node")):
        ui.call("input/keyevent", {"key_code": 4})
        wait_for(keyboard_hidden, "收起键盘")
    ui.call("input/keyevent", {"key_code": 4})


def open_post_page(ui, package, assets, asset, caption=None, progress=None, *, launch=False, recovery=None,
                   capture_photo=False):
    recovery = {"attempts": 0} if recovery is None else recovery
    attempts = recovery["attempts"]
    raw_ui = ui
    ui = PublishUI(ui, package)
    selected = started = False
    bgm = None
    screen = None
    stage = "launch" if launch else "select_photo"
    while True:
        try:
            if screen is None:
                if progress:
                    progress("launch" if launch else stage, f"恢复次数={attempts}")
                if launch:
                    launch = False
                    open_home(ui, package)
                screen = wait_publish_screen(ui, package)
            stage = screen
            if progress:
                progress(stage, f"恢复次数={attempts}")
            ui.allow_home = screen == "home" and not started
            if screen == "home":
                if existing_photos(ui) != assets or photo_hash(ui, asset) != asset["sha256"]:
                    raise ValueError("云机相册在选图前发生变化")
                create = create_button(ui.dump(), package)
                started = True
                ui.allow_home = False
                click_once(ui, create)
            elif screen == "camera" and started:
                click_once(ui, album_button_node(ui.dump(), package))
            elif screen == "gallery" and started:
                if existing_photos(ui) != assets or photo_hash(ui, asset) != asset["sha256"]:
                    raise ValueError("云机相册在选图前发生变化")
                tree = ui.dump()
                photos_requested = not photos_selected(tree, package)
                if photos_requested:
                    click_once(ui, label_button(tree, package, "Photos"))
                    time.sleep(3)
                tile = wait_for(lambda: photo_tile(ui.dump(), package, assets, asset,
                                                  photos_requested=photos_requested), "核对已有图片")
                if capture_photo:
                    asset["preview"] = wait_for(lambda: capture_tile(ui, tile), "读取相册缩略图")
                selected = True
                bgm = None
                click_once(ui, tile)
            elif screen in {"editor", "sound_picker"} and selected:
                bgm = ensure_bgm(ui, package)
                screen = "editor"
                click_once(ui, editor_next(ui.dump(), package))
            elif screen == "post" and selected and not bgm:
                return_to_editor(ui, package)
            elif screen == "post" and selected and bgm:
                if progress:
                    progress("fill_caption", f"恢复次数={attempts}；BGM：{bgm}")
                prepare_caption(ui, package, caption)
                if photo_hash(ui, asset) != asset["sha256"]:
                    raise ValueError("素材在提交前发生变化")
                return wait_post_button(ui, package), bgm
            else:
                raise ValueError("当前页面的素材或背景音乐来源未确认，未发布")
            time.sleep(3)
            screen = wait_publish_screen(ui, package, screen)
        except (ValueError, OSError, PublishInterrupted) as error:
            interrupted = isinstance(error, PublishInterrupted)
            retry_read = stage == "launch" or isinstance(error, requests.RequestException)
            try:
                actual = error.screen if interrupted else publish_screen(raw_ui.dump(), package)
            except (ValueError, OSError):
                if not retry_read:
                    raise ValueError(f"阶段={stage}；恢复次数={attempts}；{error}") from error
                actual = None
            changed = actual is not None and actual != screen
            if not interrupted and not retry_read and actual != "launcher" and not changed:
                raise ValueError(f"阶段={stage}；恢复次数={attempts}；{error}") from error
            screen, attempts = recover_publish(raw_ui, package, attempts, stage, progress, recovery=recovery)
            if screen == "home":
                selected = started = False
            if screen in {"home", "camera", "gallery", "editor", "sound_picker", "post"}:
                bgm = None
            if screen in {"camera", "gallery"}:
                selected = False
            if screen != "home" and (not started or (screen in {"editor", "sound_picker", "post"} and not selected)):
                screen = None
                launch = True
                ui.allow_home = True
                selected = started = False


def claim_post(db, host, db_id, asset):
    with db:
        db.execute("BEGIN IMMEDIATE")
        require_publish_slot(db, host, db_id)
        if db.execute("SELECT 1 FROM publish_claims WHERE sha256=? LIMIT 1", (asset["sha256"],)).fetchone():
            raise ValueError("这张图片已有提交记录，请先到 TikTok 核实结果")
        db.execute("INSERT INTO publish_claims VALUES (?, ?, ?)", (host, db_id, asset["sha256"]))
        db.execute("INSERT OR REPLACE INTO publish_devices VALUES (?, ?, ?)", (host, db_id, time.time()))


def local_post_evidence(tree, package):
    try:
        return label_button(tree, package, "Get more views")
    except ValueError:
        return None


def post_detail_bounds(tree, package, submitted_at):
    if own_profile(tree, package) or publish_screen(tree, package) is not None:
        return None
    descriptions = nodes(tree, package, "desc")
    if len(descriptions) != 1 or not recent_photo(tree, package, submitted_at, time.time()):
        return None
    parents = {child: parent for parent in tree.iter() for child in parent}
    current = parents.get(descriptions[0])
    while current is not None and current.get("package") == package:
        box = visible_bounds(current)
        if box and box[3] - box[1] >= 200:
            return box
        current = parents.get(current)
    return None


def current_photo_evidence(ui, tree, package, submitted_at, photo, username):
    if photo is None or not username:
        return False
    descriptions = nodes(tree, package, "desc")
    if len(descriptions) != 1:
        return False
    parents = {child: parent for parent in tree.iter() for child in parent}
    card = parents.get(descriptions[0])
    while card is not None and card.get("package") == package:
        labels = {node.get(key, "").strip() for node in card.iter("node")
                  if node.get("package") == package for key in ("text", "content-desc")}
        if username in labels and recent_photo(card, package, submitted_at, time.time()):
            images = [node for node in card.iter("node") if node.get("package") == package
                      and node.get("class") == "android.widget.ImageView"
                      and (box := visible_bounds(node)) and min(box[2] - box[0], box[3] - box[1]) >= 180]
            if len(images) != 1:
                return False
            return matching_visible_photo(photo, capture_tile(ui, images[0]))
        card = parents.get(card)
    return False


def wait_publish_result(ui, package, submitted_at, caption=None, *, photo=None, username=None):
    pulls = 0
    def check():
        nonlocal pulls
        tree = ui.dump()
        state = post_state(tree, package, caption)
        if state == "failed":
            return False
        if state == "busy":
            raise ValueError("作品仍在上传或处理中")
        if publish_screen(tree, package) == "post":
            raise ValueError("仍停留在提交页面")
        if local_post_evidence(tree, package) is not None:
            return "creator_button"
        if current_photo_evidence(ui, tree, package, submitted_at, photo, username):
            return "current_photo"
        box = post_detail_bounds(tree, package, submitted_at)
        if box is not None and pulls < 2:
            pulls += 1
            left, top, right, bottom = box
            x = (left + right) // 2
            height = bottom - top
            shell(ui, f"input swipe {x} {top + height // 3} {x} {top + height * 3 // 4} 450")
        raise ValueError("尚未看到 Get more views 按钮")

    evidence = wait_for(check, "等待 TikTok 发布完成", timeout=POST_TIMEOUT)
    if not evidence:
        raise ValueError("TikTok 提示发布失败或上传失败")
    return evidence


def verify_profile(ui, package, submitted_at, photo, caption, *, require_image=True):
    def profile_button():
        tree = ui.dump()
        if post_state(tree, package) in {"busy", "failed"}:
            raise ValueError("发布状态未稳定")
        return navigation_button(tree, package, "Profile")

    button = wait_for(profile_button, "定位 Profile 入口")
    ui.click(button)

    def profile_page():
        tree = ui.dump()
        evidence = own_profile(tree, package)
        if not evidence or post_state(tree, package) in {"busy", "failed"}:
            raise ValueError("尚未确认本人主页和作品状态")
        return tree, evidence["username"]

    _, username = wait_for(profile_page, "进入个人主页")
    _, _, width, height = bounds(button)
    shell(ui, f"input swipe {width // 2} {height // 3} {width // 2} {height * 3 // 4} 450")

    def current_tile():
        tree, current = profile_page()
        if current != username:
            raise ValueError("刷新后个人主页账号发生变化")
        tile = latest_post_tile(tree, package)
        if require_image and not matching_photo(photo, capture_tile(ui, tile)):
            raise ValueError("个人主页最新作品与本次相册图片不一致")
        return tile

    tile = wait_for(current_tile, "核对个人主页最新作品图片", timeout=PROFILE_TIMEOUT)
    ui.click(tile)

    def check_detail(*, allow_expand):
        tree = ui.dump()
        if own_profile(tree, package) or post_state(tree, package) in {"busy", "failed"}:
            raise ValueError("尚未进入新作品详情")
        if not recent_photo(tree, package, submitted_at, time.time()):
            raise ValueError("作品类型或发布时间与本次提交不符")
        if not matching_caption(tree, package, caption):
            if allow_expand:
                more = caption_more(tree, package, caption)
                if more is not None:
                    return more
            raise ValueError("最新作品文案未完整匹配")

    more = wait_for(lambda: check_detail(allow_expand=True), "核对新作品详情", timeout=PROFILE_TIMEOUT)
    if more is not None:
        ui.click(more)
        wait_for(lambda: check_detail(allow_expand=False), "核对展开后的完整文案", timeout=PROFILE_TIMEOUT)
    return username


def submit_post(ui, post, package, photo, caption=None, progress=None, *, public_dir=None,
                username=None, baseline=None):
    submitted_at = time.time()
    ui.click(post)
    ui = PublishUI(ui, package, monitor=False)
    if progress:
        progress("wait_publish_result")
    report = {"submitted_at": submitted_at, "username": username, "status": "pending",
              "evidence_type": None, "url": None, "post_id": None}
    cancel = Event()
    completed = Event()
    public_result = {}
    def supplement():
        try:
            public_result["url"] = verify_public_post(username, baseline, caption, submitted_at, public_dir, cancel=cancel)
        except (ValueError, OSError) as error:
            public_result["error"] = str(error)
        finally:
            completed.set()
    public = public_dir is not None and username and baseline is not None
    if public:
        Thread(target=supplement, name="publish-public-check", daemon=True).start()
    try:
        report["evidence_type"] = wait_publish_result(
            ui, package, submitted_at, caption, photo=photo, username=username)
    except (ValueError, OSError) as error:
        report["local_error"] = str(error)
    if report["evidence_type"]:
        cancel.set()
    elif public and not completed.wait(max(0, submitted_at + 120 - time.time())):
        cancel.set()
    if completed.is_set():
        if public_result.get("url"):
            report["url"] = public_result["url"]
            report["post_id"] = report["url"].rsplit("/", 1)[1]
            report["evidence_type"] = report["evidence_type"] or "public_post"
        elif public_result.get("error"):
            report["public_error"] = public_result["error"]
    report["status"] = "confirmed" if report["evidence_type"] else "pending"
    if public_dir is not None:
        save_json(Path(public_dir) / "publish_result.json", report)
    if not report["evidence_type"]:
        raise ValueError(report.get("local_error", "发布结果待确认"))
    return f"已确认发布；证据：{report['evidence_type']}" + (f"；{report['url']}" if report["url"] else "")


def prepare_publish_evidence(ui, package, directory):
    reader = PublishUI(ui, package, monitor=False)
    try:
        open_home(reader, package)
        reader.click(navigation_button(reader.dump(), package, "Profile"))
        def identity():
            evidence = own_profile(reader.dump(), package)
            if not evidence:
                raise ValueError("发布前本人账号未确认")
            return evidence["username"]
        username = wait_for(identity, "记录发布账号")
        reader.click(navigation_button(reader.dump(), package, "Home"))
    except (ValueError, OSError) as error:
        save_json(Path(directory) / "publish_baseline.json", {"error": str(error)})
        return None, None
    try:
        baseline = profile_baseline(username)
    except (ValueError, OSError) as error:
        save_json(Path(directory) / "publish_baseline.json", {"username": username, "error": str(error)})
        return username, None
    save_json(Path(directory) / "publish_baseline.json", {"username": username, "urls": sorted(baseline)})
    return username, baseline


def verify_sources(assets):
    for asset in assets:
        stat = asset["path"].stat()
        if (stat.st_size != asset["size_bytes"] or stat.st_mtime_ns != asset["mtime_ns"]
                or file_sha256(asset["path"]) != asset["sha256"]):
            raise ValueError("素材在生成计划后发生变化")


def process_device(args, host, package, name, target, *, output_dir=None, on_submission_pending=None):
    run_id = uuid4().hex
    task_id = f"publish:{name[:55]}:{run_id}"
    stage = "android_ready"
    db_id = target["db_id"]
    caption = getattr(args, "caption", None)
    directory = Path(output_dir) if output_dir is not None else (
        ROOT / "日志" / (urlsplit(host).hostname or "unknown-host") / f"publish-{run_id}" / "instances" / db_id)
    ui = None
    submission_uncertain = False
    with closing(open_queue(args.db)) as db, ExitStack() as sessions:
        def progress(next_stage, summary=None):
            nonlocal stage
            stage = next_stage
            record(db, "progress", task_id, stage=stage, summary=summary)

        record(db, "start", task_id, stage=stage, summary=f"{host} / {name}")
        try:
            prepare_claims(db)
            require_publish_slot(db, host, db_id)
            setup = ProxySetup(host)
            sessions.enter_context(closing(setup.session))
            ui = ControlAPI(host, db_id, proxy=setup)
            sessions.enter_context(closing(ui.session))
            setup.wait_android_ready(db_id, wait_time=30)
            current = resolve_instances(host, [name], instances=setup.device.list_instances())[name]
            if current != target or current["state"] != "running":
                raise ValueError("云机标识或开机状态已变化")
            progress("verify_existing_photos")
            assets, asset = select_asset(db, ui)
            username, baseline = prepare_publish_evidence(ui, package, directory) if args.publish else (None, None)
            recovery = {"attempts": 0}
            while True:
                post, bgm = open_post_page(ui, package, assets, asset, caption, progress,
                                           launch=True, recovery=recovery, capture_photo=args.publish)
                if not args.publish:
                    break
                try:
                    progress("pre_submit", f"恢复次数={recovery['attempts']}")
                    checked_ui = PublishUI(ui, package)
                    checked_ui.allow_home = False
                    post = wait_post_button(checked_ui, package)
                    break
                except (ValueError, OSError, PublishInterrupted) as error:
                    if (not isinstance(error, PublishInterrupted)
                            and publish_screen(ui.dump(), package) not in {"launcher", "home"}):
                        raise
                    recover_publish(ui, package, recovery["attempts"], "pre_submit", progress, recovery=recovery)
            if args.publish:
                if asset.get("preview") is not None:
                    directory.mkdir(parents=True, exist_ok=True)
                    asset["preview"].save(directory / "selected_photo.png")
                progress("submit_post", f"BGM：{bgm}；素材：{asset['sha256']}")
                claim_post(db, host, db_id, asset)
                submission_uncertain = True
                if on_submission_pending:
                    on_submission_pending(True)
                submission_status = submit_post(ui, post, package, asset.get("preview"), caption, progress,
                                                public_dir=directory, username=username, baseline=baseline)
                if on_submission_pending:
                    on_submission_pending(False)
                submission_uncertain = False
                progress("post_completed", submission_status)
                result = f"发布流程完成；{submission_status}；提交前BGM：{bgm}"
            else:
                result = f"已到发布页，未提交；BGM：{bgm}"
        except (ValueError, OSError, sqlite3.Error) as error:
            failure = save_failure(ui, directory, host=host, name=name, db_id=db_id, stage=stage, error=error,
                                   submission_uncertain=submission_uncertain,
                                   publish_failure_category=classify_publish_failure(
                                       stage, error_message(error), submission_uncertain))
            summary = f"{stage}：{error_message(error)}"
            if submission_uncertain:
                summary = "发布待确认：" + summary
            if "diagnostics_error" in failure:
                summary += f"；失败现场保存失败：{failure['diagnostics_error']}"
            else:
                summary += f"；失败现场：{failure['report_path']}"
            record(db, "fail", task_id, reason=stage + "_unconfirmed", summary=summary[:400])
            return name, False, summary
        record(db, "finish", task_id, summary=result)
        return name, True, result


def run(args):
    if args.workers < 1 or args.count != 1:
        raise ValueError("--workers 必须为正整数；发布每台只允许 --count 1")
    if getattr(args, "verify_public", False):
        check_browser()
    host, package, names, targets = live_batch(args)
    if any(target["state"] != "running" for target in targets.values()):
        raise ValueError("请先开启清单上的所有目标云机")
    with ThreadPoolExecutor(max_workers=min(args.workers, len(names))) as executor:
        results = list(executor.map(
            lambda name: process_device(args, host, package, name, targets[name]), names))
    for name, _, message in results:
        print(f"{name}：{message}")
    return 0 if all(ok for _, ok, _ in results) else 1


def read_caption(caption=None, caption_file=None):
    if caption_file is not None:
        caption = Path(caption_file).read_text(encoding="utf-8-sig").rstrip("\r\n")
        if not caption.strip():
            raise ValueError("文案文件为空")
    return caption


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", help="VMOS 主机 IPv4")
    parser.add_argument("--devices", type=Path, required=True, help="每行一个实时云机名")
    parser.add_argument("--count", type=int, default=1, choices=[1], help="每台只发布1张已有图片")
    parser.add_argument("--workers", type=int, default=1, help="同时处理的云机数，默认 1")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="与 Agent 监控共用的数据库")
    captions = parser.add_mutually_exclusive_group()
    captions.add_argument("--caption", help="每条作品使用的文案")
    captions.add_argument("--caption-file", type=Path, help="UTF-8 文案文本文件路径")
    parser.add_argument("--publish", action="store_true", help="提交作品，省略时停在首张图片的发布页")
    parser.add_argument("--verify-public", action="store_true", help="通过独立浏览器确认作品公开可见")
    args = parser.parse_args(argv)
    if args.verify_public and not args.publish:
        parser.error("--verify-public 需要 --publish")
    try:
        args.caption = read_caption(args.caption, args.caption_file)
        return run(args)
    except (ValueError, OSError, sqlite3.Error) as error:
        message = type(error).__name__ if isinstance(error, requests.RequestException) else str(error)
        parser.exit(1, f"发布任务未完成：{message}\n")


if __name__ == "__main__":
    sys.exit(main())
