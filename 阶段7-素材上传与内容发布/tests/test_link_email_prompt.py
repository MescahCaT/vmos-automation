from pathlib import Path
from itertools import count
import sys
from types import SimpleNamespace
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import publish_batch


EMAIL_MESSAGE = ("Get discovered by people you may know and help make ads more relevant "
                 "by linking your Android email addresses.")


def home():
    return ET.fromstring('<hierarchy><node package="tiktok" text="Home" />'
                         '<node package="tiktok" text="Create" />'
                         '<node package="tiktok" text="Profile" /></hierarchy>')


def email_prompt(package="tiktok", title="Link email", message=EMAIL_MESSAGE, parent_button=False):
    tree = home()
    modal = ET.SubElement(tree, "node", package=package)
    ET.SubElement(modal, "node", package=package, text=title)
    ET.SubElement(modal, "node", package=package, text=message)
    button = ET.SubElement(modal, "node", package=package, text="" if parent_button else "Not now",
                           clickable="true", enabled="true", bounds="[80,792][359,888]")
    if parent_button:
        ET.SubElement(button, "node", package=package, text="Not now", clickable="false")
    ET.SubElement(modal, "node", package=package, text="OK", clickable="true", enabled="true",
                  bounds="[360,792][640,888]")
    return tree, button


class LinkEmailPromptTests(unittest.TestCase):
    def test_background_not_now_cannot_replace_disabled_modal_button(self):
        for enabled in (False, True):
            with self.subTest(modal_enabled=enabled):
                prompt, button = email_prompt()
                button.set("enabled", str(enabled).lower())
                ET.SubElement(prompt, "node", package="tiktok", text="Not now", clickable="true",
                              enabled="true", bounds="[0,0][60,60]")
                raw = SimpleNamespace(dump=Mock(side_effect=[prompt, home()]), click=Mock())
                if enabled:
                    self.assertEqual(publish_batch.publish_screen(
                        publish_batch.PublishUI(raw, "tiktok").dump(), "tiktok"), "home")
                    raw.click.assert_called_once_with(button)
                else:
                    with self.assertRaises(ValueError):
                        publish_batch.PublishUI(raw, "tiktok").dump()
                    raw.click.assert_not_called()

    def test_dialog_content_and_buttons_can_use_sibling_layouts(self):
        prompt, button = email_prompt()
        dialog = prompt[-1]
        original = list(dialog)
        for node in original:
            dialog.remove(node)
        content = ET.SubElement(dialog, "node", package="tiktok")
        content.extend(original[:2])
        buttons = ET.SubElement(dialog, "node", package="tiktok")
        buttons.extend(original[2:])
        raw = SimpleNamespace(dump=Mock(side_effect=[prompt, home()]), click=Mock())
        self.assertEqual(publish_batch.publish_screen(
            publish_batch.PublishUI(raw, "tiktok").dump(), "tiktok"), "home")
        raw.click.assert_called_once_with(button)

    def test_whole_page_with_background_content_is_not_a_dialog(self):
        prompt, _ = email_prompt()
        page = ET.Element("node", package="tiktok")
        page.extend(list(prompt)[:-1])
        page.extend(list(prompt[-1]))
        prompt = ET.Element("hierarchy")
        prompt.append(page)
        raw = SimpleNamespace(dump=Mock(return_value=prompt), click=Mock())
        with self.assertRaises(ValueError):
            publish_batch.PublishUI(raw, "tiktok").dump()
        raw.click.assert_not_called()

    def test_shared_reader_clicks_only_not_now_and_returns_refreshed_page(self):
        for parent_button in (False, True):
            with self.subTest(parent_button=parent_button):
                prompt, button = email_prompt(parent_button=parent_button)
                refreshed = ET.fromstring('<hierarchy><node package="tiktok" resource-id="tiktok:id/o2w" /></hierarchy>')
                state = {"tree": prompt}
                raw = SimpleNamespace(dump=Mock(side_effect=lambda: state["tree"]),
                                      click=Mock(side_effect=lambda _node: state.update(tree=refreshed)))
                self.assertIs(publish_batch.PublishUI(raw, "tiktok").dump(), refreshed)
                raw.click.assert_called_once_with(button)

    def test_modal_title_body_package_and_unique_enabled_button_are_required(self):
        for case in ("foreign", "missing_title", "other_body", "disabled", "duplicate", "foreign_button"):
            with self.subTest(case=case):
                prompt, button = email_prompt(package="other" if case == "foreign" else "tiktok",
                                               title="Reminder" if case == "missing_title" else "Link email",
                                               message="Something else" if case == "other_body" else EMAIL_MESSAGE)
                if case == "disabled":
                    button.set("enabled", "false")
                elif case == "duplicate":
                    ET.SubElement(prompt[-1], "node", {**button.attrib, "bounds": "[0,0][50,50]"})
                elif case == "foreign_button":
                    button.set("package", "other")
                raw = SimpleNamespace(dump=Mock(return_value=prompt), click=Mock())
                reader = publish_batch.PublishUI(raw, "tiktok")
                try:
                    reader.dump()
                except ValueError:
                    pass
                raw.click.assert_not_called()

    def test_unchanged_modal_is_not_clicked_repeatedly_or_read_forever(self):
        prompt, button = email_prompt()
        raw = SimpleNamespace(dump=Mock(return_value=prompt), click=Mock())
        reader = publish_batch.PublishUI(raw, "tiktok")
        with patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()) as wait:
            for _ in range(3):
                with self.assertRaises(ValueError):
                    reader.dump()
        raw.click.assert_called_once_with(button)
        self.assertLessEqual(raw.dump.call_count, 6)
        self.assertTrue(all(call.kwargs.get("timeout") == 5 for call in wait.call_args_list))

    def test_disappeared_modal_resets_single_click_guard(self):
        prompt, button = email_prompt()
        state = {"tree": prompt, "dismiss": False}
        def click(_node):
            if state["dismiss"]:
                state["tree"] = home()
        raw = SimpleNamespace(dump=lambda: state["tree"], click=Mock(side_effect=click))
        reader = publish_batch.PublishUI(raw, "tiktok")
        with patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()):
            with self.assertRaises(ValueError):
                reader.dump()
        state["tree"] = home()
        reader.dump()
        state.update(tree=prompt, dismiss=True)
        self.assertEqual(publish_batch.publish_screen(reader.dump(), "tiktok"), "home")
        self.assertEqual(raw.click.call_args_list, [call(button), call(button)])

    def test_real_polling_stops_when_email_dialog_never_disappears(self):
        prompt, button = email_prompt()
        raw = SimpleNamespace(dump=Mock(return_value=prompt), click=Mock())
        with (patch.object(publish_batch.time, "monotonic", side_effect=count()),
              patch.object(publish_batch.time, "sleep")):
            with self.assertRaises(ValueError):
                publish_batch.PublishUI(raw, "tiktok").dump()
        raw.click.assert_called_once_with(button)
        self.assertLessEqual(raw.dump.call_count, 6)

    def test_startup_and_recovery_use_same_modal_handling_before_page_detection(self):
        for recovering in (False, True):
            with self.subTest(recovering=recovering):
                prompt, button = email_prompt()
                state = {"tree": ET.fromstring('<hierarchy><node package="android.launcher" /></hierarchy>')
                         if recovering else prompt}
                raw = SimpleNamespace(dump=lambda: state["tree"],
                                      click=Mock(side_effect=lambda _node: state.update(tree=home())),
                                      call=Mock(side_effect=lambda *_args: state.update(tree=prompt)))
                with (patch.object(publish_batch.time, "sleep"),
                      patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check())):
                    if recovering:
                        self.assertEqual(publish_batch.recover_publish(raw, "tiktok", 0, "editor"), ("home", 1))
                    else:
                        publish_batch.open_home(raw, "tiktok")
                raw.click.assert_called_once_with(button)
                raw.call.assert_called_once_with("activity/start", {"package_name": "tiktok"})

    def test_shared_reader_dismisses_modal_before_returning_profile(self):
        prompt, button = email_prompt()
        profile = ET.fromstring('<hierarchy><node package="tiktok" text="Edit profile" />'
                                '<node package="tiktok" text="@current_user" /></hierarchy>')
        state = {"tree": prompt}
        raw = SimpleNamespace(dump=lambda: state["tree"],
                              click=Mock(side_effect=lambda _node: state.update(tree=profile)))
        self.assertIs(publish_batch.PublishUI(raw, "tiktok").dump(), profile)
        raw.click.assert_called_once_with(button)

if __name__ == "__main__":
    unittest.main()
