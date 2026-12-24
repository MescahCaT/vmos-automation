from pathlib import Path
from contextlib import closing, contextmanager
import json
import sys
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import Mock, patch
from PIL import Image, ImageDraw, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import device_pipeline as pipeline
import publish_batch
import publish_media


class PublishRecoveryUI:
    def __init__(self, crash_action, destination, timing):
        self.crash_action, self.destination, self.timing = crash_action, destination, timing
        self.screen, self.interrupted, self.pending = "home", False, False
        self.reopens, self.actions = 0, []
        self.pages = self.make_pages()

    @staticmethod
    def make_pages():
        def button(rid, text="", child=""):
            return (f'<node package="tiktok" resource-id="tiktok:id/{rid}" text="{text}" '
                    'clickable="true" enabled="true" bounds="[0,0][100,100]">' + child + '</node>')
        def node(rid="", text="", attrs=""):
            return f'<node package="tiktok" resource-id="tiktok:id/{rid}" text="{text}" {attrs}/>'
        next_button = button("o2w", child=node(text="Next"))
        music = node("z77", "Track") + node("dca") + node("dc4")
        sound_tabs = "".join(node(text=label) for label in ("Sound", "Volume", "For you", "Favorites"))
        raw = {
            "launcher": '<node package="com.android.launcher" />',
            "home": node(text="Home") + button("create", "Create") + node(text="Profile"),
            "camera": button("zgf"),
            "gallery": button("photos", child=node(text="Photos")),
            "photos": '<node package="tiktok" selected="true">' + node(text="Photos") + '</node>',
            "editor": button("dcf", child=node("z77", "Add sound")) + next_button,
            "editor_selected": music + next_button,
            "sound_picker": button("track", child=node("title", "Track") + button("use", "Use")),
            "sound_selected": music + sound_tabs,
            "post": node("g9y") + node("g9u", attrs='class="android.widget.EditText" '
                          'hint="Add description" enabled="true"') + button("post", "Post"),
        }
        tile = button("tile", child=node("n8g"))
        raw["gallery"] += tile
        raw["photos"] += tile
        raw["post_keyboard"] = raw["post"] + '<node package="com.android.inputmethod.latin" />'
        return {name: ET.fromstring('<hierarchy>' + content + '</hierarchy>') for name, content in raw.items()}

    def interrupt(self, action):
        if self.interrupted or action != self.crash_action:
            return
        self.interrupted = True
        if self.timing == "wait":
            self.pending = True
        else:
            self.screen = "launcher"
            raise ValueError("模拟动作期间闪退")

    def dump(self):
        if self.pending:
            self.screen, self.pending = "launcher", False
        return self.pages[self.screen]

    def click(self, node):
        rid = node.get("resource-id", "").removeprefix("tiktok:id/")
        action, target = {
            "create": ("create", "camera"), "zgf": ("album", "gallery"),
            "photos": ("photos", "photos"), "tile": ("tile", "editor"),
            "dcf": ("add_sound", "sound_picker"), "use": ("use_sound", "sound_selected"),
            "o2w": ("next", "post"), "post": ("post", "post"),
        }[rid]
        self.actions.append(action)
        self.screen = target
        self.interrupt(action)

    def call(self, method, data):
        if method == "activity/start":
            self.reopens += 1
            self.screen = self.destination
            return
        if method != "input/keyevent" or data != {"key_code": 4}:
            raise AssertionError((method, data))
        if self.screen == "sound_selected":
            action, self.screen = "music_back", "editor_selected"
        elif self.screen == "post_keyboard":
            action, self.screen = "caption_back", "post"
        elif self.screen == "post":
            action, self.screen = "post_back", "editor_selected"
        else:
            raise AssertionError(self.screen)
        self.actions.append(action)
        self.interrupt(action)

    def fill(self, node, text):
        node.set("text", text)
        self.pages["post"].find(".//*[@class='android.widget.EditText']").set("text", text)
        self.screen = "post_keyboard"
        self.pages["post_keyboard"] = ET.fromstring(ET.tostring(self.pages["post"]))
        ET.SubElement(self.pages["post_keyboard"], "node", package="com.android.inputmethod.latin")
        self.actions.append("caption")
        self.interrupt("caption")


def local_post_tree(*, parent_action=False, age="1s ago", caption="truncated text…"):
    tree = ET.Element("hierarchy")
    card = ET.SubElement(tree, "node", package="tiktok", bounds="[0,100][720,1100]")
    action = ET.SubElement(card, "node", package="tiktok", text="" if parent_action else "Get more views",
                           clickable="true", enabled="true", bounds="[20,200][220,250]")
    if parent_action:
        ET.SubElement(action, "node", package="tiktok", text="Get more views", clickable="false")
    for text in ("Photo", age, caption):
        ET.SubElement(card, "node", package="tiktok", text=text)
    ET.SubElement(tree, "node", package="tiktok", text="Friends", selected="true")
    return tree, card, action


@contextmanager
def short_polling():
    def poll(check, label, timeout=25):
        return publish_media.poll_readback(check, lambda _: None, label, timeout=timeout, interval=0, attempts=3)
    with patch.object(publish_batch, "wait_for", side_effect=poll), patch.object(publish_batch.time, "sleep"):
        yield


class VerificationUI(PublishRecoveryUI):
    def __init__(self, *, notice="Get more views", age="1s ago", caption="caption", wrong_image=False):
        super().__init__(None, "home", "action")
        self.session = Mock()
        self.photo = Image.new("RGB", (100, 100), "navy")
        self.photo.paste("gold", (10, 10, 50, 90))
        self.profile_photo = self.photo.transpose(Image.Transpose.FLIP_LEFT_RIGHT) if wrong_image else self.photo
        self.pages["published"] = ET.fromstring(
            f'<hierarchy><node package="tiktok" text="{notice}" clickable="true" enabled="true" bounds="[20,200][220,250]"/>'
            '<node package="tiktok" resource-id="tiktok:id/profile" content-desc="Profile" '
            'enabled="true" clickable="true" bounds="[576,1150][720,1280]"/></hierarchy>')
        self.pages["profile"] = ET.fromstring(
            '<hierarchy><node package="tiktok" text="Edit profile"/><node package="tiktok" text="@test.user"/>'
            '<node package="tiktok" text="Drafts" clickable="true" enabled="true" bounds="[0,540][240,780]"/>'
            '<node package="tiktok" text="Pinned, Photo, 30 views" clickable="true" enabled="true" '
            'bounds="[240,540][480,780]"/>'
            '<node package="tiktok" resource-id="tiktok:id/latest" content-desc="Photo, 0 views" '
            'clickable="true" enabled="true" bounds="[480,540][720,780]"/></hierarchy>')
        self.pages["detail"] = local_post_tree(age=age, caption=caption)[0]

    def click(self, node):
        rid = node.get("resource-id", "").removeprefix("tiktok:id/")
        screens = {"post": "published", "profile": "profile", "latest": "detail"}
        if rid not in screens:
            return super().click(node)
        self.actions.append(rid)
        self.screen = screens[rid]

    def call(self, method, data):
        if method != "system/shell":
            return super().call(method, data)
        if self.screen != "profile" or not data["command"].startswith("input swipe "):
            raise AssertionError((self.screen, data))
        self.actions.append("refresh")
        return {"exit_code": 0, "output": ""}

    def screenshot(self, path):
        image = Image.new("RGB", (720, 1280))
        if self.screen == "profile":
            image.paste(self.profile_photo.resize((240, 240)), (480, 540))
        else:
            image.paste(self.photo, (0, 0))
        image.save(path, "PNG")


class PipelinePublishTests(unittest.TestCase):
    def test_local_post_evidence_accepts_creator_action_without_full_caption(self):
        for parent_action in (False, True):
            for caption in ("", "unrelated text", "truncated text…"):
                with self.subTest(parent_action=parent_action, caption=caption):
                    tree, _, _ = local_post_tree(parent_action=parent_action, caption=caption)
                    before = ET.tostring(tree)
                    self.assertIsNotNone(publish_batch.local_post_evidence(tree, "tiktok"))
                    self.assertEqual(ET.tostring(tree), before)

    def test_local_post_evidence_requires_real_local_button(self):
        for problem in ("plain_text", "disabled", "foreign_action"):
            with self.subTest(problem=problem):
                tree, card, action = local_post_tree()
                if problem == "plain_text":
                    action.set("clickable", "false")
                elif problem == "disabled":
                    action.set("enabled", "false")
                elif problem == "foreign_action":
                    action.set("package", "other")
                self.assertIsNone(publish_batch.local_post_evidence(tree, "tiktok"))

    def test_local_post_evidence_rejects_ambiguous_buttons(self):
        tree, _, _ = local_post_tree()
        _, second, second_action = local_post_tree()
        second_action.set("bounds", "[20,500][220,550]")
        tree.append(second)
        self.assertIsNone(publish_batch.local_post_evidence(tree, "tiktok"))

    def test_visible_get_more_views_succeeds_without_other_checks(self):
        tree, card, _ = local_post_tree(age="1d ago")
        card[1].set("text", "")
        ui = SimpleNamespace(dump=Mock(return_value=tree))
        with short_polling(), patch.object(publish_batch, "shell") as swipe:
            publish_batch.wait_publish_result(ui, "tiktok", time.time())
        swipe.assert_not_called()
        self.assertEqual(ui.dump.call_count, 1)

    def test_hidden_get_more_views_is_read_again_after_downward_pull(self):
        tree, card, action = local_post_tree()
        card[-1].set("resource-id", "tiktok:id/desc")
        card.remove(action)
        ui = SimpleNamespace(dump=Mock(return_value=tree))
        def reveal(*_args):
            card.append(action)
        with short_polling(), patch.object(publish_batch, "shell", side_effect=reveal) as swipe:
            publish_batch.wait_publish_result(ui, "tiktok", time.time())
        swipe.assert_called_once_with(ui, "input swipe 360 433 360 850 450")
        self.assertEqual(ui.dump.call_count, 2)

    def test_missing_button_stops_pulling_after_two_attempts(self):
        tree, card, action = local_post_tree()
        card[-1].set("resource-id", "tiktok:id/desc")
        card.remove(action)
        ui = SimpleNamespace(dump=Mock(return_value=tree))
        with short_polling(), patch.object(publish_batch, "shell") as swipe:
            with self.assertRaisesRegex(ValueError, "Get more views"):
                publish_batch.wait_publish_result(ui, "tiktok", time.time())
        self.assertEqual(swipe.call_count, 2)
        self.assertEqual(ui.dump.call_count, 3)

    def test_non_detail_pages_never_pull(self):
        pages = VerificationUI().pages
        for page in (pages["home"], pages["profile"], pages["post"], pages["gallery"],
                     ET.fromstring('<hierarchy><node package="tiktok" text="Posted successfully"/></hierarchy>')):
            with self.subTest(page=ET.tostring(page)), short_polling(), patch.object(publish_batch, "shell") as swipe:
                ui = SimpleNamespace(dump=Mock(return_value=page))
                with self.assertRaises(ValueError):
                    publish_batch.wait_publish_result(ui, "tiktok", time.time())
                swipe.assert_not_called()

    def test_waits_for_completion_then_stops_at_creator_button(self):
        ui = VerificationUI()
        post = ui.pages["post"][-1]
        uploading = local_post_tree(caption="caption")[0]
        ET.SubElement(uploading, "node", package="tiktok", text="Uploading 50%")
        uploading.append(ui.pages["published"][-1])
        original_dump = ui.dump
        def read():
            if ui.actions == ["post"]:
                ui.actions.append("uploading")
                return uploading
            if ui.actions[-1] == "uploading":
                ui.actions.append("completed")
            return original_dump()
        with patch.object(ui, "dump", side_effect=read), short_polling():
            publish_batch.submit_post(ui, post, "tiktok", ui.photo, "caption")
        self.assertEqual(ui.actions, ["post", "uploading", "completed"])

    def test_unconfirmed_or_failed_submission_never_navigates_or_reposts(self):
        for notice in ("Uploading 50%", "Post failed", "Posted successfully"):
            with self.subTest(notice=notice), short_polling():
                ui = VerificationUI(notice=notice)
                with self.assertRaises(ValueError):
                    publish_batch.submit_post(ui, ui.pages["post"][-1], "tiktok", ui.photo, "Posted successfully")
                self.assertEqual(ui.actions, ["post"])

    def test_creator_button_does_not_require_profile_or_caption_match(self):
        with short_polling():
            ui = VerificationUI(notice="", caption="wrong")
            ui.pages["published"].append(local_post_tree(caption="caption")[1])
            card = ui.pages["detail"][0]
            card[-1].set("resource-id", "tiktok:id/desc")
            ET.SubElement(card, "node", package="tiktok", text="caption")
            publish_batch.submit_post(ui, ui.pages["post"][-1], "tiktok", ui.photo, "caption")
            self.assertEqual(ui.actions, ["post"])

    def test_expands_only_the_truncated_caption_once_and_checks_full_text(self):
        caption = "caption that is long enough to need expansion"
        for outcome in ("matched", "wrong", "still_short", "unrelated"):
            with self.subTest(outcome=outcome), short_polling():
                ui = VerificationUI()
                card = ui.pages["detail"][0]
                card.remove(card[-1])
                block = ET.fromstring(
                    '<node package="tiktok" resource-id="tiktok:id/f2t">'
                    '<node package="tiktok" resource-id="tiktok:id/f58" clickable="true">'
                    '<node package="tiktok" resource-id="tiktok:id/f45"><node package="tiktok" '
                    'resource-id="tiktok:id/desc" text="caption that is long…" bounds="[32,1589][870,1639]" '
                    'enabled="true" clickable="true"/></node></node>'
                    '<node package="tiktok" resource-id="tiktok:id/bxy"><node package="tiktok" '
                    'resource-id="tiktok:id/yu0" text="more" class="android.widget.Button" '
                    'bounds="[763,1589][859,1639]" enabled="true" clickable="true"/></node></node>')
                card.append(block)
                desc, more = block[0][0][0], block[1][0]
                if outcome == "unrelated":
                    more.set("bounds", "[763,1700][859,1750]")
                original_click = ui.click
                def click(node):
                    if node is not more:
                        return original_click(node)
                    ui.actions.append("more")
                    if outcome != "still_short":
                        desc.set("text", caption if outcome == "matched" else caption + " extra")
                ui.click = click
                ui.screen = "published"
                args = (ui, "tiktok", time.time(), ui.photo, caption)
                if outcome == "matched":
                    publish_batch.verify_profile(*args)
                else:
                    with self.assertRaises(ValueError):
                        publish_batch.verify_profile(*args)
                self.assertEqual(ui.actions.count("more"), 0 if outcome == "unrelated" else 1)
                self.assertEqual(ui.actions.count("post"), 0)

    def test_numeric_view_counts_require_a_grid_of_posts(self):
        tree = ET.fromstring(
            '<hierarchy><node package="tiktok" text="110" clickable="true" enabled="true" bounds="[0,0][90,90]"/>'
            '<node package="tiktok" class="androidx.recyclerview.widget.RecyclerView">'
            '<node package="tiktok" text="0" clickable="true" enabled="true" bounds="[0,300][240,620]"/>'
            '<node package="tiktok" text="1.1K" clickable="true" enabled="true" bounds="[240,300][480,620]"/>'
            '</node></hierarchy>')
        self.assertIs(publish_batch.latest_post_tile(tree, "tiktok"), tree[1][0])
        tree[1].remove(tree[1][1])
        with self.assertRaises(ValueError):
            publish_batch.latest_post_tile(tree, "tiktok")

    def test_same_photo_matches_across_album_and_profile_aspect_ratios(self):
        image = Image.new("RGB", (720, 720), "navy")
        draw = ImageDraw.Draw(image)
        draw.ellipse((220, 216, 446, 367), fill="gold")
        draw.rectangle((245, 425, 497, 518), fill="white")
        square = ImageOps.fit(image, (220, 220))
        portrait = ImageOps.fit(image, (240, 320))
        self.assertTrue(publish_batch.matching_photo(square, portrait))
        self.assertFalse(publish_batch.matching_photo(square, ImageOps.mirror(portrait)))

    def test_profile_rejects_wrong_image_caption_or_old_photo(self):
        for change in ({"wrong_image": True}, {"caption": "different caption"}, {"age": "1d ago"}):
            with self.subTest(change=change), short_polling():
                ui = VerificationUI(**change)
                ui.screen = "published"
                with self.assertRaises(ValueError):
                    publish_batch.verify_profile(ui, "tiktok", time.time(), ui.photo, "caption")
                self.assertEqual(ui.actions.count("post"), 0)
                self.assertIn("refresh", ui.actions)

    def test_post_command_errors_propagate_without_retry_or_page_reads(self):
        for error in (ValueError("点击未确认"), OSError("控制连接中断"),
                      publish_batch.requests.ConnectionError("网络中断"),
                      publish_batch.requests.Timeout("请求超时")):
            with self.subTest(error=type(error).__name__):
                post = ET.Element("node", text="Post")
                ui = SimpleNamespace(click=Mock(side_effect=error), dump=Mock(), call=Mock())
                with self.assertRaises(type(error)) as caught:
                    publish_batch.submit_post(ui, post, "tiktok", VerificationUI().photo)
                self.assertIs(caught.exception, error)
                ui.click.assert_called_once_with(post)
                ui.dump.assert_not_called()
                ui.call.assert_not_called()

    def test_process_keeps_claim_until_creator_button_appears(self):
        target = {"db_id": "EDGE1", "state": "running"}
        setup = SimpleNamespace(session=Mock(), wait_android_ready=Mock(),
                                device=SimpleNamespace(list_instances=Mock(return_value={})))
        scenarios = ((None, False, {}), ("submit_post", False, {}),
                     ("wait_publish_result", False, {"notice": "Uploading 50%"}),
                     (None, False, {"age": "1d ago"}),
                     (None, True, {"wrong_image": True}), (None, True, {}))
        url = "https://www.tiktok.com/@test.user/photo/1234567890123456789"
        for stage, public, options in scenarios:
            with self.subTest(stage=stage, public=public), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "publish.db"
                directory = Path(temp) / "failure"
                args = SimpleNamespace(db=path, caption="caption", publish=True, verify_public=public)
                db = sqlite3.connect(path)
                ui = VerificationUI(**options)
                post = ui.pages["post"][-1]
                asset = {"sha256": "a" * 64}
                if not public:
                    asset["preview"] = ui.photo
                pending = []
                def on_pending(value):
                    pending.append((value, ui.actions.copy()))
                def verify_public(reader, package, username, caption, submitted_at, directory):
                    self.assertEqual(pending, [(True, [])])
                    self.assertEqual(reader.screen, "detail")
                    self.assertGreater(submitted_at, 0)
                    self.assertEqual((package, username, caption), ("tiktok", "@test.user", "caption"))
                    self.assertEqual(directory, Path(temp) / "failure")
                    ui.actions.append("public")
                    if stage == "verify_public_post":
                        raise ValueError("公开作品暂不可见")
                    return url
                if stage == "submit_post":
                    ui.click = Mock(side_effect=publish_batch.requests.Timeout("请求超时"))
                with (patch.object(publish_batch, "open_queue", return_value=db),
                      patch.object(publish_batch, "record") as record,
                      patch.object(publish_batch, "ProxySetup", return_value=setup),
                      patch.object(publish_batch, "ControlAPI", return_value=ui),
                      patch.object(publish_batch, "resolve_instances", return_value={"device": target}),
                      patch.object(publish_batch, "select_asset", return_value=([asset], asset)),
                      patch.object(publish_batch, "open_post_page", return_value=(post, "Track")) as prepare,
                      patch.object(publish_batch, "verify_public_post", side_effect=verify_public) as verify,
                      short_polling(),
                      patch.object(publish_batch, "wait_post_button", return_value=post)):
                    result = publish_batch.process_device(args, "host", "tiktok", "device", target,
                                                          on_submission_pending=on_pending,
                                                          output_dir=directory)
                self.assertEqual(result[1], stage is None, result[2])
                verify.assert_not_called()
                if stage == "submit_post":
                    ui.click.assert_called_once_with(post)
                else:
                    self.assertEqual(ui.actions.count("post"), 1)
                prepare.assert_called_once()
                with closing(sqlite3.connect(path)) as saved:
                    self.assertEqual(saved.execute("SELECT count(*) FROM publish_claims").fetchone()[0], 1)
                    with self.assertRaisesRegex(ValueError, "已有提交记录"):
                        publish_batch.claim_post(saved, "host", "EDGE2", asset)
                if stage is None:
                    actions = ["post"]
                    self.assertEqual(pending, [(True, []), (False, actions)])
                    self.assertNotIn(url, result[2])
                    self.assertFalse((directory / "failure.json").exists())
                    self.assertIn("post_completed", repr(record.call_args_list))
                else:
                    self.assertEqual(pending, [(True, [])])
                    self.assertNotIn("post_completed", repr(record.call_args_list))
                    self.assertIn("待确认", result[2])
                    report = json.loads((directory / "failure.json").read_text(encoding="utf-8"))
                    self.assertTrue(report["submission_uncertain"])
                    self.assertEqual(report["stage"], stage)
                    self.assertEqual(report["publish_failure_category"], "发布结果待确认")

    def test_creator_button_does_not_open_profile_or_public_browser(self):
        for caption, detail in ((None, {}), ("caption", {"caption": "different"}), ("caption", {"age": "1d ago"})):
            with (self.subTest(caption=caption, detail=detail), tempfile.TemporaryDirectory() as temp,
                  short_polling(), patch.object(publish_batch, "verify_public_post") as verify):
                ui = VerificationUI(wrong_image=True, **detail)
                publish_batch.submit_post(ui, ui.pages["post"][-1], "tiktok", ui.photo, caption,
                                          public_dir=Path(temp))
                self.assertEqual(ui.actions.count("post"), 1)
                self.assertNotIn("latest", ui.actions)
                verify.assert_not_called()

    def test_standalone_public_verification_requires_explicit_publish(self):
        base = ["--devices", "devices.txt"]
        for extra, expected in (([], False), (["--publish"], False), (["--publish", "--verify-public"], True)):
            with self.subTest(extra=extra), patch.object(publish_batch, "run", return_value=0) as run:
                self.assertEqual(publish_batch.main(base + extra), 0)
                self.assertEqual(run.call_args.args[0].verify_public, expected)
        with patch.object(publish_batch, "run") as run, patch("sys.stderr"):
            with self.assertRaises(SystemExit) as error:
                publish_batch.main(base + ["--verify-public"])
            self.assertEqual(error.exception.code, 2)
            run.assert_not_called()

    def test_public_check_stops_before_any_device_work_if_browser_is_unavailable(self):
        args = SimpleNamespace(workers=1, count=1, verify_public=True, publish=True, steps=["发布"])
        for module, operation in ((pipeline, "prepare_batch"), (publish_batch, "live_batch")):
            with (self.subTest(module=module.__name__),
                  patch.object(module, "check_browser", side_effect=ValueError("浏览器不可用")),
                  patch.object(module, operation) as prepare):
                with self.assertRaisesRegex(ValueError, "浏览器不可用"):
                    module.run(args)
                prepare.assert_not_called()

    def test_create_button_uses_navigation_instead_of_promotional_duplicate(self):
        tree = ET.fromstring('<hierarchy><node package="tiktok" text="Create" clickable="true" '
                             'enabled="true" bounds="[20,300][100,350]" /><node package="tiktok">'
                             '<node package="tiktok" content-desc="Home" />'
                             '<node package="tiktok" content-desc="Friends" />'
                             '<node package="tiktok" content-desc="Create" clickable="true" '
                             'enabled="true" bounds="[432,1791][648,1920]" />'
                             '<node package="tiktok" content-desc="Inbox"><node package="tiktok" text="99+" /></node>'
                             '<node package="tiktok" content-desc="Profile" /></node></hierarchy>')
        self.assertIs(publish_batch.create_button(tree, "tiktok"), tree[1][2])
        tree[1][2].set("enabled", "false")
        with self.assertRaises(ValueError):
            publish_batch.create_button(tree, "tiktok")

    def test_create_button_rejects_ambiguous_non_navigation_layout(self):
        tree = ET.fromstring('<hierarchy><node package="tiktok" text="Create" clickable="true" '
                             'enabled="true" bounds="[20,300][100,350]" /><node package="tiktok" '
                             'text="Create" clickable="true" enabled="true" bounds="[20,500][100,550]" /></hierarchy>')
        with self.assertRaises(ValueError):
            publish_batch.create_button(tree, "tiktok")

    def test_photos_checked_evidence_and_missing_state_require_more_than_grid(self):
        tree = ET.fromstring('<hierarchy><node package="tiktok" text="All" />'
                             '<node package="tiktok" text="Videos" />'
                             '<node package="tiktok" checked="true"><node package="tiktok" text="Photos" /></node>'
                             '<node package="tiktok" clickable="true" enabled="true">'
                             '<node package="tiktok" resource-id="tiktok:id/n8g" /></node></hierarchy>')
        self.assertTrue(publish_batch.photos_selected(tree, "tiktok"))
        tree[2].attrib.pop("checked")
        self.assertFalse(publish_batch.photos_selected(tree, "tiktok"))
        tree[0].set("selected", "true")
        self.assertFalse(publish_batch.photos_selected(tree, "tiktok"))

    def test_photos_without_state_needs_requested_tab_and_complete_evidence(self):
        tree = ET.fromstring('<hierarchy><node package="tiktok" text="All" />'
                             '<node package="tiktok" text="Videos" />'
                             '<node package="tiktok" text="Photos" />'
                             '<node package="tiktok" text="You can select up to 35 photos" />'
                             '<node package="tiktok" clickable="true" enabled="true">'
                             '<node package="tiktok" resource-id="tiktok:id/n8g" /></node></hierarchy>')
        asset = {"position": 0}
        self.assertFalse(publish_batch.photos_selected(tree, "tiktok"))
        with self.assertRaisesRegex(ValueError, "分类未确认"):
            publish_batch.photo_tile(tree, "tiktok", [asset], asset)
        self.assertTrue(publish_batch.photos_selected(tree, "tiktok", photos_requested=True))
        self.assertIs(publish_batch.photo_tile(tree, "tiktok", [asset], asset, photos_requested=True), tree[-1])
        for index in (0, 1):
            for state in ("selected", "checked"):
                with self.subTest(tab=index, state=state):
                    tree[index].set(state, "true")
                    self.assertFalse(publish_batch.photos_selected(tree, "tiktok", photos_requested=True))
                    tree[index].attrib.pop(state)
        tree[3].set("text", "You can select up to 35 items")
        self.assertTrue(publish_batch.photos_selected(tree, "tiktok", photos_requested=True))
        tree.remove(tree[3])
        self.assertTrue(publish_batch.photos_selected(tree, "tiktok", photos_requested=True))

    def test_photos_new_thumbnail_ids_require_gallery_geometry(self):
        tree = ET.fromstring('<hierarchy><node package="tiktok" selected="true">'
                             '<node package="tiktok" text="All" bounds="[0,100][100,150]" />'
                             '<node package="tiktok" text="Videos" bounds="[100,100][200,150]" />'
                             '<node package="tiktok" text="Photos" checked="true" bounds="[200,100][300,150]" />'
                             '</node><node package="tiktok" clickable="true" enabled="true" bounds="[0,200][200,400]">'
                             '<node package="tiktok" bounds="[0,200][200,400]">'
                             '<node package="tiktok" class="android.widget.ImageView" resource-id="tiktok:id/new" '
                             'bounds="[0,200][200,400]" /></node></node></hierarchy>')
        asset = {"position": 0}
        self.assertTrue(publish_batch.photos_selected(tree, "tiktok"))
        self.assertIs(publish_batch.photo_tile(tree, "tiktok", [asset], asset), tree[1])
        tree[0][2].attrib.pop("checked")
        self.assertFalse(publish_batch.photos_selected(tree, "tiktok"))
        self.assertTrue(publish_batch.photos_selected(tree, "tiktok", photos_requested=True))
        image = tree[1][0][0]
        duplicate = ET.fromstring(ET.tostring(image))
        tree[1][0].append(duplicate)
        self.assertEqual(publish_batch.photo_tiles(tree, "tiktok"), [tree[1]])
        tree[1][0].remove(duplicate)
        duplicate_tile = ET.fromstring(ET.tostring(tree[1]))
        tree.append(duplicate_tile)
        with self.assertRaisesRegex(ValueError, "控件不唯一"):
            publish_batch.photo_tiles(tree, "tiktok")
        tree.remove(duplicate_tile)
        with self.assertRaisesRegex(ValueError, "数量"):
            publish_batch.photo_tile(tree, "tiktok", [asset, asset], asset, photos_requested=True)
        for attribute, value in (("package", "other"), ("class", "android.widget.ImageButton"),
                                 ("bounds", "[0,0][200,100]"), ("bounds", "[0,200][20,220]")):
            with self.subTest(attribute=attribute, value=value):
                original = image.get(attribute)
                image.set(attribute, value)
                self.assertFalse(publish_batch.photos_selected(tree, "tiktok", photos_requested=True))
                image.set(attribute, original)
        tree[0][0].set("selected", "true")
        self.assertFalse(publish_batch.photos_selected(tree, "tiktok", photos_requested=True))
        tree[0][0].attrib.pop("selected")
        tree[1].set("enabled", "false")
        self.assertFalse(publish_batch.photos_selected(tree, "tiktok", photos_requested=True))
        tree[1].set("enabled", "true")
        tree[0].remove(tree[0][1])
        self.assertFalse(publish_batch.photos_selected(tree, "tiktok", photos_requested=True))

    def test_gallery_without_selection_flag_clicks_photos_before_selecting_verified_asset(self):
        asset = {"sha256": "a" * 64, "position": 0}
        ui = PublishRecoveryUI(None, "home", "action")
        for page_name in ("gallery", "photos"):
            tree = ui.pages[page_name]
            for node in tree.iter("node"):
                node.attrib.pop("selected", None)
            for text in ("All", "Videos", "You can select up to 35 photos"):
                ET.SubElement(tree, "node", package="tiktok", text=text)
        with (patch.object(publish_batch.time, "sleep"),
              patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()),
              patch.object(publish_batch, "family_pairing_dialog", return_value=None),
              patch.object(publish_batch, "existing_photos", return_value=[asset]),
              patch.object(publish_batch, "photo_hash", return_value=asset["sha256"]) as digest):
            post, bgm = publish_batch.open_post_page(ui, "tiktok", [asset], asset, "caption")
        self.assertEqual((post.get("text"), bgm), ("Post", "Track"))
        self.assertEqual(ui.actions[:4], ["create", "album", "photos", "tile"])
        self.assertGreaterEqual(digest.call_count, 3)

    def test_every_publish_action_recovers_from_crash_using_real_page_nodes(self):
        asset = {"sha256": "a" * 64, "position": 0}
        assets = [asset]
        destinations = {
            "create": ("home", "camera"),
            "album": ("home", "camera", "gallery"),
            "photos": ("home", "gallery"),
            "tile": ("home", "gallery", "editor", "sound_picker"),
            "add_sound": ("home", "editor", "sound_picker"),
            "use_sound": ("home", "editor_selected", "sound_selected"),
            "music_back": ("home", "editor_selected", "sound_selected"),
            "next": ("home", "editor_selected", "post", "post_keyboard"),
            "caption": ("home", "editor_selected", "post", "post_keyboard"),
            "caption_back": ("home", "post", "post_keyboard"),
            "post_ready": ("home", "post", "post_keyboard"),
        }
        for action, pages in destinations.items():
            for destination in pages:
                for timing in ("action", "wait"):
                    with self.subTest(action=action, destination=destination, timing=timing):
                        ui = PublishRecoveryUI(action, destination, timing)
                        def poll(check, label, *_args, **_kwargs):
                            if label == "TikTok 发布页":
                                ui.interrupt("post_ready")
                            return check()
                        with (patch.object(publish_batch, "wait_for", side_effect=poll),
                              patch.object(publish_batch.time, "sleep"),
                              patch.object(publish_batch, "existing_photos", return_value=assets) as inventory,
                              patch.object(publish_batch, "photo_hash", return_value=asset["sha256"]) as digest):
                            post, bgm = publish_batch.open_post_page(ui, "tiktok", assets, asset, "caption")
                        self.assertEqual((post.get("text"), bgm), ("Post", "Track"))
                        self.assertTrue(ui.interrupted)
                        self.assertEqual(ui.reopens, 1)
                        self.assertEqual(ui.pages["post"].find(".//*[@class='android.widget.EditText']").get("text"),
                                         "caption")
                        self.assertNotIn("post", ui.actions)
                        self.assertTrue(inventory.called)
                        self.assertTrue(all(call.args[1] is asset for call in digest.call_args_list))

    def test_real_polling_exits_immediately_on_crash_in_nested_steps(self):
        asset = {"sha256": "a" * 64, "position": 0}
        for action in ("create", "photos", "add_sound", "use_sound", "music_back", "caption", "caption_back"):
            with self.subTest(action=action):
                ui = PublishRecoveryUI(action, "home", "wait")
                original_dump = ui.dump
                launcher_reads = []
                def dump():
                    tree = original_dump()
                    if ui.screen == "launcher":
                        launcher_reads.append(True)
                        self.assertLessEqual(len(launcher_reads), 4, "闪退被内层轮询当作控件缺失重试")
                    return tree
                ui.dump = dump
                with (patch.object(publish_batch.time, "sleep"),
                      patch.object(publish_batch, "existing_photos", return_value=[asset]),
                      patch.object(publish_batch, "photo_hash", return_value=asset["sha256"])):
                    post, bgm = publish_batch.open_post_page(ui, "tiktok", [asset], asset, "caption")
                self.assertEqual((post.get("text"), bgm), ("Post", "Track"))
                self.assertEqual(ui.reopens, 1)

    def test_initial_launch_response_is_verified_and_recovered(self):
        asset = {"sha256": "a" * 64, "position": 0}
        for failed_screen in ("home", "launcher"):
            with self.subTest(failed_screen=failed_screen):
                ui = PublishRecoveryUI(None, "home", "action")
                original_call = ui.call
                calls = []
                def call(method, data):
                    calls.append(method)
                    if len(calls) == 1:
                        ui.screen = failed_screen
                        raise publish_batch.requests.ConnectionError("启动响应未知")
                    return original_call(method, data)
                ui.call = call
                with (patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()),
                      patch.object(publish_batch.time, "sleep"),
                      patch.object(publish_batch, "existing_photos", return_value=[asset]),
                      patch.object(publish_batch, "photo_hash", return_value=asset["sha256"])):
                    post, bgm = publish_batch.open_post_page(ui, "tiktok", [asset], asset, "caption", launch=True)
                self.assertEqual((post.get("text"), bgm), ("Post", "Track"))
                self.assertEqual(calls.count("activity/start"), 1 + (failed_screen == "launcher"))

    def test_initial_page_inspection_interruption_enters_same_recovery(self):
        asset = {"sha256": "a" * 64, "position": 0}
        for read_error in (False, True):
            with self.subTest(read_error=read_error):
                ui = PublishRecoveryUI(None, "home", "action")
                original_dump = ui.dump
                inspected = []
                def dump():
                    if not inspected:
                        inspected.append(True)
                        ui.screen = "launcher"
                        if read_error:
                            raise OSError("模拟初次页面读取失败")
                    return original_dump()
                ui.dump = dump
                with (patch.object(publish_batch.time, "sleep"),
                      patch.object(publish_batch, "existing_photos", return_value=[asset]),
                      patch.object(publish_batch, "photo_hash", return_value=asset["sha256"])):
                    post, bgm = publish_batch.open_post_page(ui, "tiktok", [asset], asset, "caption")
                self.assertEqual((post.get("text"), bgm), ("Post", "Track"))
                self.assertEqual(ui.reopens, 1)

    def test_recovery_revalidates_gallery_inventory_and_asset_hash(self):
        asset = {"sha256": "a" * 64, "position": 0}
        for changed in ("inventory", "hash"):
            with self.subTest(changed=changed):
                ui = PublishRecoveryUI("tile", "gallery", "action")
                def inventory(*_args, **_kwargs):
                    return [{**asset, "position": 1}] if changed == "inventory" and ui.reopens else [asset]
                def digest(*_args):
                    return "b" * 64 if changed == "hash" and ui.reopens else asset["sha256"]
                with (patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()),
                      patch.object(publish_batch.time, "sleep"),
                      patch.object(publish_batch, "existing_photos", side_effect=inventory),
                      patch.object(publish_batch, "photo_hash", side_effect=digest)):
                    with self.assertRaisesRegex(ValueError, "变化"):
                        publish_batch.open_post_page(ui, "tiktok", [asset], asset, "caption")
                self.assertEqual(ui.reopens, 1)
                self.assertNotIn("next", ui.actions)

    def test_partial_caption_is_replaced_after_recovery_without_hint(self):
        tree = ET.fromstring('<hierarchy><node package="tiktok" resource-id="tiktok:id/g9u" '
                             'class="android.widget.EditText" enabled="true" hint="Add description" /></hierarchy>')
        def partial(node, _text):
            node.set("text", "cap")
            node.attrib.pop("hint")
            raise ValueError("模拟输入中断")
        raw_ui = SimpleNamespace(dump=lambda: tree, fill=Mock(side_effect=partial))
        ui = publish_batch.PublishUI(raw_ui, "tiktok")
        with patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()):
            with self.assertRaisesRegex(ValueError, "模拟输入中断"):
                publish_batch.fill_caption(ui, "tiktok", "caption")
            raw_ui.fill.reset_mock(side_effect=True)
            raw_ui.fill.side_effect = lambda node, text: node.set("text", text)
            publish_batch.prepare_caption(ui, "tiktok", "caption")
        raw_ui.fill.assert_called_once_with(tree[0], "caption")
        self.assertEqual(tree[0].get("text"), "caption")

    def test_real_control_api_caption_checks_propagate_crash_without_retries(self):
        launcher = ET.fromstring('<hierarchy><node package="com.android.launcher" /></hierarchy>')
        field = ET.fromstring('<node package="tiktok" resource-id="tiktok:id/g9u" '
                              'class="android.widget.EditText" enabled="true" />')
        for unsupported in (False, True):
            with self.subTest(unsupported=unsupported):
                raw_ui = publish_batch.ControlAPI.__new__(publish_batch.ControlAPI)
                raw_ui.dump = Mock(return_value=launcher)
                error = publish_batch.requests.HTTPError(response=SimpleNamespace(status_code=404))
                raw_ui.call = Mock(side_effect=error if unsupported else None)
                ui = publish_batch.PublishUI(raw_ui, "tiktok")
                with self.assertRaises(publish_batch.PublishInterrupted):
                    ui.fill(field, "caption")
                raw_ui.call.assert_called_once()
                raw_ui.dump.assert_called_once()

    def test_recovered_post_rechecks_current_music(self):
        asset = {"sha256": "a" * 64, "position": 0}
        ui = PublishRecoveryUI("next", "post", "action")
        original_call = ui.call
        def reopen(method, data):
            original_call(method, data)
            if method == "activity/start":
                ui.pages["editor_selected"].find(".//*[@resource-id='tiktok:id/z77']").set("text", "New Track")
        ui.call = reopen
        with (patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()),
              patch.object(publish_batch.time, "sleep"),
              patch.object(publish_batch, "existing_photos", return_value=[asset]),
              patch.object(publish_batch, "photo_hash", return_value=asset["sha256"])):
            post, bgm = publish_batch.open_post_page(ui, "tiktok", [asset], asset, "caption")
        self.assertEqual((post.get("text"), bgm), ("Post", "New Track"))
        self.assertIn("post_back", ui.actions)

    def test_whole_preparation_stops_after_shared_recovery_limit(self):
        asset = {"sha256": "a" * 64, "position": 0}
        ui = PublishRecoveryUI("create", "home", "action")
        original_call = ui.call
        def reopen(method, data):
            original_call(method, data)
            ui.interrupted = False
        ui.call = reopen
        recovery = {"attempts": 0}
        with (patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()),
              patch.object(publish_batch.time, "sleep"),
              patch.object(publish_batch, "existing_photos", return_value=[asset]),
              patch.object(publish_batch, "photo_hash", return_value=asset["sha256"])):
            with self.assertRaisesRegex(ValueError, "已达3次"):
                publish_batch.open_post_page(ui, "tiktok", [asset], asset, "caption", recovery=recovery)
        self.assertEqual(ui.reopens, 3)
        self.assertEqual(recovery["attempts"], 3)
        self.assertEqual(ui.actions, ["create"] * 4)

    def test_process_rechecks_after_crash_before_claim_without_duplicate_submission(self):
        asset = {"sha256": "a" * 64, "position": 0}
        target = {"db_id": "EDGE1", "state": "running"}
        ui = VerificationUI()
        original_dump = ui.dump
        launcher_reads = []
        def dump():
            if ui.screen == "launcher":
                launcher_reads.append(True)
                self.assertLessEqual(len(launcher_reads), 4, "提交前闪退不应继续轮询发布按钮")
            return original_dump()
        ui.dump = dump
        original_post_button = publish_batch.wait_post_button
        checks = []
        def post_button(*args):
            checks.append(True)
            if len(checks) == 2:
                ui.screen = "launcher"
            return original_post_button(*args)
        setup = SimpleNamespace(session=Mock(), wait_android_ready=Mock(),
                                device=SimpleNamespace(list_instances=Mock(return_value={})))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "publish.db"
            db = sqlite3.connect(path)
            args = SimpleNamespace(db=path, caption="caption", publish=True)
            with (patch.object(publish_batch, "open_queue", return_value=db),
                  patch.object(publish_batch, "record"),
                  patch.object(publish_batch, "ProxySetup", return_value=setup),
                  patch.object(publish_batch, "ControlAPI", return_value=ui),
                  patch.object(publish_batch, "resolve_instances", return_value={"device": target}),
                  patch.object(publish_batch, "select_asset", return_value=([asset], asset)),
                  patch.object(publish_batch, "existing_photos", return_value=[asset]),
                  patch.object(publish_batch, "photo_hash", return_value=asset["sha256"]),
                  patch.object(publish_batch, "wait_post_button", side_effect=post_button),
                  short_polling()):
                result = publish_batch.process_device(args, "host", "tiktok", "device", target,
                                                      output_dir=Path(temp) / "failure")
            self.assertTrue(result[1], result[2])
            self.assertEqual(ui.actions.count("post"), 1)
            self.assertEqual(ui.actions.count("create"), 2)
            with closing(sqlite3.connect(path)) as stored:
                self.assertEqual(stored.execute("SELECT count(*) FROM publish_claims").fetchone()[0], 1)

    def test_caption_diagnostics_include_ids_without_caption_or_title_text(self):
        package = "com.example.tiktok"
        tree = ET.fromstring(
            f'<hierarchy><node package="{package}" class="android.widget.EditText" '
            'resource-id="com.example.tiktok:id/title" enabled="true" text="Private title" />'
            f'<node package="{package}" class="android.widget.EditText" '
            f'resource-id="{package}:id/body" enabled="true" text="Private caption" />'
            '</hierarchy>'
        )
        candidates = publish_batch.caption_field_candidates(tree, package)
        serialized = repr(candidates)
        self.assertIn("title", serialized)
        self.assertIn("body", serialized)
        self.assertNotIn("Private title", serialized)
        self.assertNotIn("Private caption", serialized)

        ui = SimpleNamespace(dump=Mock(return_value=tree), fill=Mock())
        with patch.object(publish_batch, "wait_for", side_effect=lambda check, *_args, **_kwargs: check()):
            with self.assertRaisesRegex(ValueError, "候选=title, body") as error:
                publish_batch.fill_caption(ui, package, "Secret caption")
        self.assertNotIn("Secret caption", str(error.exception))
        ui.fill.assert_not_called()

    def test_publish_only_needs_no_pool_and_has_no_upload_or_clear(self):
        name = "device-001"
        target = {"db_id": "EDGE1", "state": "running"}
        args = SimpleNamespace(names=[name], count=1, pool=None)
        for step in ("发布", "发布作品"):
            with patch.object(pipeline, "plan_pool_uploads") as uploads:
                curl, media = pipeline.plan_media(args, (step,))
            self.assertIsNone(curl)
            self.assertEqual(media, {name: {}})
            uploads.assert_not_called()
            batch = SimpleNamespace(host="http://192.0.2.10:18182", package="tiktok", proxies={},
                                    bindings={}, publish_args=SimpleNamespace(publish=True))
            setup = SimpleNamespace(output_dir=Path("job") / "01-publish")
            with (patch.object(pipeline, "process_device", return_value=(name, True, "posted")) as publish,
                  patch.object(pipeline, "clear_album") as clear,
                  patch.object(pipeline, "upload_device") as upload):
                pending = Mock()
                pipeline.execute_step(batch, setup, name, target, 1, step, pending)
            publish.assert_called_once_with(batch.publish_args, batch.host, batch.package, name, target,
                                            output_dir=setup.output_dir, on_submission_pending=pending)
            clear.assert_not_called()
            upload.assert_not_called()

    def test_claim_blocks_duplicate_content_across_devices_and_device_cooldown(self):
        with closing(sqlite3.connect(":memory:")) as db:
            publish_batch.prepare_claims(db)
            publish_batch.claim_post(db, "host", "EDGE1", {"sha256": "a" * 64})
            with self.assertRaisesRegex(ValueError, "已有提交记录"):
                publish_batch.claim_post(db, "other-host", "EDGE2", {"sha256": "a" * 64})
            with self.assertRaisesRegex(ValueError, "4小时"):
                publish_batch.claim_post(db, "host", "EDGE1", {"sha256": "b" * 64})
            self.assertEqual(db.execute("SELECT count(*) FROM publish_claims").fetchone()[0], 1)

    def test_device_cooldown_expires_after_four_hours(self):
        submitted_at = 100000
        with closing(sqlite3.connect(":memory:")) as db:
            publish_batch.prepare_claims(db)
            with patch.object(publish_batch.time, "time", return_value=submitted_at):
                publish_batch.claim_post(db, "host", "EDGE1", {"sha256": "a" * 64})
            with patch.object(publish_batch.time, "time", return_value=submitted_at + 4 * 60 * 60 - 1):
                with self.assertRaisesRegex(ValueError, "4小时"):
                    publish_batch.claim_post(db, "host", "EDGE1", {"sha256": "b" * 64})
            with patch.object(publish_batch.time, "time", return_value=submitted_at + 4 * 60 * 60):
                publish_batch.claim_post(db, "host", "EDGE1", {"sha256": "b" * 64})
            self.assertEqual(db.execute("SELECT count(*) FROM publish_claims").fetchone()[0], 2)

    def test_caption_file_preserves_spaces_and_rejects_empty(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "caption.txt"
            caption = "single divorce women  #freewoman#livingalone #over40"
            path.write_text(caption + "\r\n", encoding="utf-8-sig")
            self.assertEqual(publish_batch.read_caption(caption_file=path), caption)
            path.write_text(" \n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "为空"):
                publish_batch.read_caption(caption_file=path)

    def test_bgm_requires_named_track_and_remove_control(self):
        package = "tiktok"
        tree = ET.fromstring('<hierarchy><node package="tiktok" resource-id="tiktok:id/z77" text="Bright Aura" />'
                             '<node package="tiktok" resource-id="tiktok:id/dca" />'
                             '<node package="tiktok" resource-id="tiktok:id/dc4" /></hierarchy>')
        ui = SimpleNamespace(dump=Mock(return_value=tree))
        self.assertEqual(publish_batch.selected_bgm(ui, package), "Bright Aura")
        tree[0].set("text", "Add sound")
        with self.assertRaisesRegex(ValueError, "背景音乐"):
            publish_batch.selected_bgm(ui, package)

    def test_add_sound_selects_visible_track_and_confirms_composer(self):
        package = "tiktok"
        composer = ET.fromstring(
            '<hierarchy><node package="tiktok" resource-id="tiktok:id/dcf" clickable="true" enabled="true">'
            '<node package="tiktok" resource-id="tiktok:id/z77" text="Add sound" /></node></hierarchy>')
        picker = ET.fromstring(
            '<hierarchy><node package="tiktok" resource-id="tiktok:id/row" clickable="true" enabled="true">'
            '<node package="tiktok" resource-id="tiktok:id/title" text="Bright Aura" />'
            '<node package="tiktok" resource-id="tiktok:id/use" text="Use" clickable="true" enabled="true" />'
            '</node></hierarchy>')
        selected = ET.fromstring(
            '<hierarchy><node package="tiktok" resource-id="tiktok:id/z77" text="Bright Aura" />'
            '<node package="tiktok" resource-id="tiktok:id/dca" />'
            '<node package="tiktok" resource-id="tiktok:id/dc4" />'
            '<node package="tiktok" resource-id="tiktok:id/o2w" clickable="true" enabled="true">'
            '<node package="tiktok" text="Next" /></node></hierarchy>')
        state = {"tree": composer, "clicks": []}
        def click(node):
            state["clicks"].append(node.get("text"))
            state["tree"] = picker if node.get("resource-id") == "tiktok:id/dcf" else selected
        ui = SimpleNamespace(dump=lambda: state["tree"], click=Mock(side_effect=click))
        with (patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()),
              patch.object(publish_batch.random, "choice", side_effect=lambda items: items[0])):
            self.assertEqual(publish_batch.ensure_bgm(ui, package), "Bright Aura")
        self.assertEqual(ui.click.call_count, 2)
        self.assertEqual(state["clicks"][-1], "Use")

    def test_bgm_waits_for_loading_to_finish_before_checking_add_sound(self):
        package = "tiktok"
        loading = ET.fromstring('<hierarchy><node package="tiktok" text="Loading…" /></hierarchy>')
        composer = ET.fromstring(
            '<hierarchy><node package="tiktok" resource-id="tiktok:id/dcf" clickable="true" enabled="true">'
            '<node package="tiktok" resource-id="tiktok:id/z77" text="Add sound" /></node></hierarchy>')
        picker = ET.fromstring(
            '<hierarchy><node package="tiktok" resource-id="tiktok:id/row" clickable="true" enabled="true">'
            '<node package="tiktok" resource-id="tiktok:id/title" text="Bright Aura" />'
            '<node package="tiktok" resource-id="tiktok:id/use" text="Use" clickable="true" enabled="true" />'
            '</node></hierarchy>')
        selected = ET.fromstring(
            '<hierarchy><node package="tiktok" resource-id="tiktok:id/z77" text="Bright Aura" />'
            '<node package="tiktok" resource-id="tiktok:id/dca" />'
            '<node package="tiktok" resource-id="tiktok:id/dc4" />'
            '<node package="tiktok" resource-id="tiktok:id/o2w" clickable="true" enabled="true">'
            '<node package="tiktok" text="Next" /></node></hierarchy>')
        state = {"tree": loading, "clicks": []}
        def click(node):
            state["clicks"].append(node.get("text"))
            state["tree"] = picker if node.get("resource-id") == "tiktok:id/dcf" else selected
        ui = SimpleNamespace(dump=Mock(side_effect=lambda: state["tree"]), click=Mock(side_effect=click))
        def poll(check, *_args, **_kwargs):
            for _ in range(3):
                try:
                    return check()
                except ValueError:
                    pass
            raise AssertionError("loading did not settle")
        with (patch.object(publish_batch, "wait_for", side_effect=poll),
              patch.object(publish_batch.random, "choice", side_effect=lambda items: items[0])):
            state["tree"] = loading
            def read_tree():
                if state["tree"] is loading:
                    state["tree"] = composer
                    return loading
                return state["tree"]
            ui.dump.side_effect = read_tree
            self.assertEqual(publish_batch.ensure_bgm(ui, package), "Bright Aura")
        self.assertEqual(state["clicks"], [None, "Use"])
        self.assertGreaterEqual(ui.dump.call_count, 4)

    def test_add_sound_stops_when_picker_has_no_safe_choice(self):
        package = "tiktok"
        composer = ET.fromstring(
            '<hierarchy><node package="tiktok" resource-id="tiktok:id/dcf" clickable="true" enabled="true">'
            '<node package="tiktok" resource-id="tiktok:id/z77" text="Add sound" /></node></hierarchy>')
        picker = ET.fromstring('<hierarchy><node package="tiktok" text="Search" /></hierarchy>')
        state = {"tree": composer}
        def click(_node):
            state["tree"] = picker
        ui = SimpleNamespace(dump=lambda: state["tree"], click=Mock(side_effect=click))
        with patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()):
            with self.assertRaisesRegex(ValueError, "没有可确认的选择按钮"):
                publish_batch.ensure_bgm(ui, package)
        ui.click.assert_called_once()

    def test_generic_select_control_is_not_treated_as_sound_choice(self):
        tree = ET.fromstring(
            '<hierarchy><node package="tiktok" resource-id="tiktok:id/row" clickable="true">'
            '<node package="tiktok" resource-id="tiktok:id/title" text="Bright Aura" />'
            '<node package="tiktok" resource-id="tiktok:id/select" text="Select" clickable="true" enabled="true" />'
            '</node></hierarchy>')
        with self.assertRaisesRegex(ValueError, "没有可确认的选择按钮"):
            publish_batch.sound_choices(tree, "tiktok")

    def test_album_button_deduplicates_overlapping_version_controls(self):
        tree = ET.fromstring('<hierarchy><node package="tiktok" resource-id="tiktok:id/zgf" '
                             'clickable="true" enabled="true" bounds="[0,0][100,100]" />'
                             '<node package="tiktok" resource-id="tiktok:id/z41" '
                             'clickable="true" enabled="true" bounds="[0,0][100,100]" /></hierarchy>')
        self.assertEqual(publish_batch.album_button_node(tree, "tiktok").get("resource-id"), "tiktok:id/zgf")
        tree[1].set("bounds", "[100,0][200,100]")
        with self.assertRaisesRegex(ValueError, "未唯一确认"):
            publish_batch.album_button_node(tree, "tiktok")

    def test_label_button_deduplicates_bounds_but_rejects_distinct_controls(self):
        tree = ET.fromstring('<hierarchy><node package="tiktok" text="Photos" clickable="true" '
                             'enabled="true" bounds="[0,0][100,100]" />'
                             '<node package="tiktok" content-desc="Photos" clickable="true" '
                             'enabled="true" bounds="[0,0][100,100]" /></hierarchy>')
        self.assertEqual(publish_batch.label_button(tree, "tiktok", "Photos").get("bounds"), "[0,0][100,100]")
        tree[1].set("bounds", "[100,0][200,100]")
        with self.assertRaisesRegex(ValueError, "Photos"):
            publish_batch.label_button(tree, "tiktok", "Photos")

    def test_label_button_uses_nearest_clickable_parent_and_rejects_ambiguity(self):
        tree = ET.fromstring(
            '<hierarchy><node package="tiktok" clickable="true" enabled="true" bounds="[0,0][300,100]">'
            '<node package="tiktok" clickable="true" enabled="true" bounds="[0,0][100,100]">'
            '<node package="tiktok" text="Photos" clickable="false" />'
            '</node><node package="tiktok" text="All" selected="true" /></node>'
            '<node package="other" text="Photos" clickable="true" enabled="true" '
            'bounds="[100,0][200,100]" /></hierarchy>')
        self.assertIs(publish_batch.label_button(tree, "tiktok", "Photos"), tree[0][0])
        create = ET.fromstring(
            '<hierarchy><node package="tiktok" clickable="true" enabled="true" bounds="[0,0][100,100]">'
            '<node package="tiktok" text="Create" clickable="false" /></node></hierarchy>')
        self.assertIs(publish_batch.label_button(create, "tiktok", "Create"), create[0])
        tree.append(ET.fromstring(
            '<node package="tiktok" clickable="true" enabled="true" bounds="[200,0][300,100]">'
            '<node package="tiktok" content-desc="Photos" clickable="false" /></node>'))
        with self.assertRaisesRegex(ValueError, "Photos"):
            publish_batch.label_button(tree, "tiktok", "Photos")

    def test_label_button_rejects_ancestors_containing_other_labels(self):
        for label, sibling in (("Photos", "All"), ("Photos", "Videos"), ("Create", "Home")):
            for nested in (False, True):
                with self.subTest(label=label, sibling=sibling, nested=nested):
                    content = (
                        '<node package="tiktok" clickable="true" enabled="true" bounds="[0,0][300,100]">'
                        f'<node package="tiktok" text="{sibling}" selected="true" />'
                        f'<node package="tiktok" text="{label}" clickable="false" /></node>')
                    if nested:
                        content = ('<node package="tiktok" clickable="true" enabled="true" '
                                   'bounds="[0,0][720,1280]">' + content + '</node>')
                    tree = ET.fromstring('<hierarchy>' + content + '</hierarchy>')
                    with self.assertRaisesRegex(ValueError, label):
                        publish_batch.label_button(tree, "tiktok", label)

    def test_photos_selection_ignores_all_and_other_packages(self):
        for tabs in (
            '<node package="tiktok" selected="true" text="All" />'
            '<node package="tiktok" text="Photos" selected="false" />',
            '<node package="other" selected="true"><node package="other" text="Photos" /></node>',
            '<node package="other" selected="true"><node package="tiktok" text="Photos" /></node>',
            '<node package="tiktok" selected="true"><node package="other" text="Photos" /></node>',
        ):
            with self.subTest(tabs=tabs):
                tree = ET.fromstring('<hierarchy>' + tabs + '</hierarchy>')
                self.assertFalse(publish_batch.photos_selected(tree, "tiktok"))
                with self.assertRaisesRegex(ValueError, "分类未确认"):
                    publish_batch.photo_tile(tree, "tiktok", [], {"position": 0})

    def test_gallery_recovery_skips_selected_photos_and_handles_parent_tab(self):
        asset = {"sha256": "a" * 64, "position": 0}
        assets = [asset]
        def gallery(selected):
            return ET.fromstring(
                '<hierarchy><node package="tiktok" resource-id="tiktok:id/photos" '
                f'selected="{str(selected).lower()}" clickable="{str(not selected).lower()}" '
                'enabled="true" bounds="[200,100][300,150]">'
                '<node package="tiktok" text="Photos" clickable="false" /></node>'
                '<node package="tiktok" resource-id="tiktok:id/tile" clickable="true" enabled="true" '
                'bounds="[0,200][100,300]"><node package="tiktok" resource-id="tiktok:id/n8g" />'
                '</node></hierarchy>')
        pages = {
            "home": ET.fromstring(
                '<hierarchy><node package="tiktok" text="Home" />'
                '<node package="tiktok" text="Create" resource-id="tiktok:id/create" clickable="true" '
                'enabled="true" bounds="[100,500][200,600]" /><node package="tiktok" text="Profile" /></hierarchy>'),
            "camera": ET.fromstring(
                '<hierarchy><node package="tiktok" resource-id="tiktok:id/zgf" clickable="true" '
                'enabled="true" bounds="[0,500][100,600]" /></hierarchy>'),
            "launcher": ET.fromstring('<hierarchy><node package="com.android.launcher" /></hierarchy>'),
            "editor": ET.fromstring(
                '<hierarchy><node package="tiktok" resource-id="tiktok:id/o2w" clickable="true" enabled="true">'
                '<node package="tiktok" text="Next" /></node></hierarchy>'),
            "post": ET.fromstring(
                '<hierarchy><node package="tiktok" resource-id="tiktok:id/g9y" />'
                '<node package="tiktok" resource-id="tiktok:id/g9u" />'
                '<node package="tiktok" text="Post" clickable="true" enabled="true" /></hierarchy>'),
        }
        for initially_selected in (False, True):
            with self.subTest(initially_selected=initially_selected):
                state = {"tree": pages["home"], "tiles": 0, "clicks": []}
                def click(node):
                    rid = node.get("resource-id", "").removeprefix("tiktok:id/")
                    state["clicks"].append(rid)
                    if rid == "tile":
                        state["tiles"] += 1
                        state["tree"] = pages["launcher" if state["tiles"] == 1 else "editor"]
                    elif rid in {"photos", "zgf"}:
                        state["tree"] = gallery(rid == "photos" or initially_selected)
                    else:
                        state["tree"] = pages[{"create": "camera", "o2w": "post"}[rid]]
                def reopen(method, data):
                    self.assertEqual((method, data), ("activity/start", {"package_name": "tiktok"}))
                    state["tree"] = gallery(True)
                ui = SimpleNamespace(dump=lambda: state["tree"], click=Mock(side_effect=click),
                                     call=Mock(side_effect=reopen))
                with (patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()),
                      patch.object(publish_batch.time, "sleep"),
                      patch.object(publish_batch, "existing_photos", return_value=assets),
                      patch.object(publish_batch, "photo_hash", return_value=asset["sha256"]),
                      patch.object(publish_batch, "ensure_bgm", return_value="Track") as music):
                    post, bgm = publish_batch.open_post_page(ui, "tiktok", assets, asset)
                self.assertEqual((post.get("text"), bgm), ("Post", "Track"))
                expected = ["create", "zgf"] + ([] if initially_selected else ["photos"])
                self.assertEqual(state["clicks"], expected + ["tile", "tile", "o2w"])
                ui.call.assert_called_once()
                music.assert_called_once()
                self.assertIs(music.call_args.args[0].ui, ui)
                self.assertEqual(music.call_args.args[1], "tiktok")

    def test_launcher_recovery_reopens_without_force_stop_and_stops_after_three(self):
        ui = SimpleNamespace(dump=Mock(return_value="launcher"), call=Mock())
        progress = Mock()
        with (patch.object(publish_batch, "publish_screen", return_value="launcher"),
              patch.object(publish_batch, "wait_publish_screen", return_value="editor"),
              patch.object(publish_batch, "shell") as shell):
            attempts = 0
            for _ in range(3):
                screen, attempts = publish_batch.recover_publish(ui, "tiktok", attempts, "editor", progress)
                self.assertEqual(screen, "editor")
            with self.assertRaisesRegex(ValueError, "已达3次.*editor.*跳过"):
                publish_batch.recover_publish(ui, "tiktok", attempts, "editor", progress)
        self.assertEqual(attempts, 3)
        self.assertEqual(ui.call.call_count, 3)
        ui.call.assert_called_with("activity/start", {"package_name": "tiktok"})
        shell.assert_not_called()
        self.assertIn("3/3", repr(progress.call_args_list))

    def test_recovery_resumes_editor_or_restarts_with_same_asset_and_rechecks_bgm(self):
        asset = {"sha256": "a" * 64, "position": 0}
        assets = [asset]
        for destination in ("editor", "home", "sound_picker"):
            with self.subTest(destination=destination):
                state = {"screen": "home", "next_clicks": 0, "clicks": []}
                def click(node):
                    state["clicks"].append(node)
                    if node == "Next":
                        state["next_clicks"] += 1
                        state["screen"] = "launcher" if state["next_clicks"] == 1 else "post"
                    elif node in {"Create", "Album", "Tile"}:
                        state["screen"] = {"Create": "camera", "Album": "gallery", "Tile": "editor"}[node]
                def call(method, data):
                    self.assertEqual((method, data), ("activity/start", {"package_name": "tiktok"}))
                    state["screen"] = destination
                ui = SimpleNamespace(dump=lambda: state["screen"], click=Mock(side_effect=click),
                                     call=Mock(side_effect=call))
                with (patch.object(publish_batch, "click_reject_permission", return_value=False),
                      patch.object(publish_batch, "link_email_prompt", return_value=False),
                      patch.object(publish_batch, "contacts_sync_prompt", return_value=False),
                      patch.object(publish_batch, "facebook_sync_prompt", return_value=False),
                      patch.object(publish_batch, "family_pairing_dialog", return_value=None),
                      patch.object(publish_batch, "publish_screen", side_effect=lambda tree, _pkg: tree),
                      patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()),
                      patch.object(publish_batch.time, "sleep"),
                      patch.object(publish_batch, "existing_photos", return_value=assets),
                      patch.object(publish_batch, "photo_hash", return_value=asset["sha256"]),
                      patch.object(publish_batch, "label_button", side_effect=lambda _t, _p, label: label),
                      patch.object(publish_batch, "create_button", return_value="Create"),
                      patch.object(publish_batch, "photos_selected", return_value=False),
                      patch.object(publish_batch, "album_button_node", return_value="Album"),
                      patch.object(publish_batch, "photo_tile", return_value="Tile") as tile,
                      patch.object(publish_batch, "ensure_bgm", side_effect=["Old Track", "New Track"]) as music,
                      patch.object(publish_batch, "editor_next", return_value="Next"),
                      patch.object(publish_batch, "prepare_caption") as caption,
                      patch.object(publish_batch, "wait_post_button", return_value="Post")):
                    self.assertEqual(publish_batch.open_post_page(ui, "tiktok", assets, asset, "caption"),
                                     ("Post", "New Track"))
                self.assertEqual(tile.call_count, 2 if destination == "home" else 1)
                for call_args in tile.call_args_list:
                    self.assertIs(call_args.args[2], assets)
                    self.assertIs(call_args.args[3], asset)
                self.assertEqual(music.call_count, 2)
                ui.call.assert_called_once()
                caption.assert_called_once()
                self.assertIs(caption.call_args.args[0].ui, ui)
                self.assertEqual(caption.call_args.args[1:], ("tiktok", "caption"))

    def test_recovery_skips_after_three_reopens_if_tiktok_keeps_crashing(self):
        ui = SimpleNamespace(dump=Mock(return_value="launcher"), call=Mock())
        with (patch.object(publish_batch, "publish_screen", return_value="launcher"),
              patch.object(publish_batch, "wait_publish_screen", side_effect=ValueError("仍在桌面"))):
            with self.assertRaisesRegex(ValueError, "阶段=gallery；恢复次数=3；重新打开TikTok未确认"):
                publish_batch.recover_publish(ui, "tiktok", 0, "gallery")
        self.assertEqual(ui.call.call_count, 3)

    def test_existing_post_page_cannot_bypass_asset_and_bgm_verification(self):
        ui = SimpleNamespace(dump=Mock(return_value="post"), click=Mock())
        with (patch.object(publish_batch, "click_reject_permission", return_value=False),
              patch.object(publish_batch, "link_email_prompt", return_value=False),
              patch.object(publish_batch, "contacts_sync_prompt", return_value=False),
              patch.object(publish_batch, "facebook_sync_prompt", return_value=False),
              patch.object(publish_batch, "family_pairing_dialog", return_value=None),
              patch.object(publish_batch, "publish_screen", side_effect=lambda tree, _pkg: tree),
              patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()),
              patch.object(publish_batch, "prepare_caption") as caption,
              patch.object(publish_batch, "wait_post_button") as post):
            with self.assertRaisesRegex(ValueError, "素材或背景音乐来源未确认"):
                publish_batch.open_post_page(ui, "tiktok", [], {"sha256": "a" * 64})
        ui.click.assert_not_called()
        caption.assert_not_called()
        post.assert_not_called()

    def test_pending_publish_stops_pipeline_before_album_clear_and_upload(self):
        target = {"db_id": "EDGE1", "state": "running"}
        with tempfile.TemporaryDirectory() as temp:
            batch = SimpleNamespace(host="host", mapping=Path(temp) / "mapping.json", job=Path(temp),
                                    media={"device": {}}, steps=("发布", "清空相册", "上传素材"),
                                    package="tiktok", proxies={}, bindings={},
                                    publish_args=SimpleNamespace(publish=True))
            setup = SimpleNamespace(session=Mock(), log=Mock(), control_bases={},
                                    device=SimpleNamespace(log=Mock(), wait_ready=Mock(return_value=["EDGE1"])),
                                    wait_android_ready=Mock(), output_dir=Path(temp))
            with (patch.object(pipeline, "ProxySetup", return_value=setup),
                  patch.object(pipeline, "current_target", return_value=target),
                  patch.object(pipeline, "restore_device", return_value="running"),
                  patch.object(pipeline, "save_failure", return_value={"report_path": "failure.json"}),
                  patch.object(pipeline, "ControlAPI", return_value=SimpleNamespace(session=Mock())),
                  patch.object(pipeline, "process_device", return_value=("device", False, "发布结果待确认")),
                  patch.object(pipeline, "clear_album") as clear,
                  patch.object(pipeline, "upload_device") as upload):
                report = pipeline.run_device(batch, "device", target)
            self.assertFalse(report["success"])
            self.assertEqual([step["step"] for step in report["steps"]], ["发布"])
            clear.assert_not_called()
            upload.assert_not_called()

    def test_asset_selection_does_not_modify_index_snapshot(self):
        assets = [{"remote_path": "/sdcard/DCIM/one.png", "position": 0}]
        with closing(sqlite3.connect(":memory:")) as db:
            publish_batch.prepare_claims(db)
            with (patch.object(publish_batch, "existing_photos", return_value=assets),
                  patch.object(publish_batch, "photo_hash", return_value="a" * 64)):
                snapshot, asset = publish_batch.select_asset(db, Mock())
        self.assertEqual(snapshot, [{"remote_path": "/sdcard/DCIM/one.png", "position": 0}])
        self.assertEqual(asset["sha256"], "a" * 64)
