from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import publish_batch


def editor(title="Strong Woman", next_visible=True):
    tree = ET.fromstring(
        f'<hierarchy><node package="tiktok" resource-id="tiktok:id/z77" text="{title}" />'
        '<node package="tiktok" resource-id="tiktok:id/dca" />'
        '<node package="tiktok" resource-id="tiktok:id/dc4" /></hierarchy>')
    if next_visible:
        button = ET.SubElement(tree, "node", {"package": "tiktok", "resource-id": "tiktok:id/o2w",
                                              "clickable": "true", "enabled": "true"})
        ET.SubElement(button, "node", {"package": "tiktok", "text": "Next"})
    return tree


def music_panel():
    return ET.fromstring(
        '<hierarchy><node package="tiktok" text="For You" />'
        '<node package="tiktok" text="Favorites" /><node package="tiktok" text="Recent" />'
        '<node package="tiktok" text="Sound" /><node package="tiktok" text="Volume" />'
        '<node package="tiktok" text="Strong Woman" selected="true" /></hierarchy>')


class MusicPanelTests(unittest.TestCase):
    def test_no_use_button_closes_selected_music_panel_once_and_confirms_next(self):
        for initially_open in (False, True):
            with self.subTest(initially_open=initially_open):
                composer = ET.fromstring(
                    '<hierarchy><node package="tiktok" clickable="true" enabled="true">'
                    '<node package="tiktok" text="Add sound" /></node></hierarchy>')
                state = {"tree": music_panel() if initially_open else composer}
                def back(method, body):
                    self.assertEqual((method, body), ("input/keyevent", {"key_code": 4}))
                    state["tree"] = editor()
                def open_panel(_node):
                    state["tree"] = music_panel()
                ui = SimpleNamespace(dump=lambda: state["tree"], call=Mock(side_effect=back),
                                     click=Mock(side_effect=open_panel))
                with patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()):
                    self.assertEqual(publish_batch.ensure_bgm(ui, "tiktok"), "Strong Woman")
                ui.call.assert_called_once()
                self.assertEqual(ui.click.call_count, 0 if initially_open else 1)
                self.assertEqual(publish_batch.publish_screen(state["tree"], "tiktok"), "editor")

    def test_editor_with_selected_music_does_not_go_back(self):
        ui = SimpleNamespace(dump=Mock(return_value=editor()), call=Mock(), click=Mock())
        with patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()):
            self.assertEqual(publish_batch.ensure_bgm(ui, "tiktok"), "Strong Woman")
        ui.call.assert_not_called()
        ui.click.assert_not_called()

    def test_failed_back_or_unconfirmed_editor_does_not_repeat_back_or_click_next(self):
        for after_back in (music_panel(), editor("Wrong Song"), editor(next_visible=False)):
            with self.subTest(after_back=ET.tostring(after_back)):
                state = {"tree": music_panel()}
                def back(*_args):
                    state["tree"] = after_back
                ui = SimpleNamespace(dump=lambda: state["tree"], call=Mock(side_effect=back), click=Mock())
                with patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()):
                    with self.assertRaises(ValueError):
                        publish_batch.confirm_bgm_editor(ui, "tiktok", "Strong Woman")
                ui.call.assert_called_once()
                ui.click.assert_not_called()

    def test_loading_waits_before_closing_panel_and_is_not_a_track_title(self):
        loading = editor("Loading…")
        state = {"tree": loading}
        def back(*_args):
            self.assertIsNot(state["tree"], loading)
            state["tree"] = editor()
        ui = SimpleNamespace(dump=lambda: state["tree"], call=Mock(side_effect=back), click=Mock())
        def poll(check, *_args, **_kwargs):
            try:
                return check()
            except ValueError as error:
                self.assertIn("加载", str(error))
                ui.call.assert_not_called()
                ui.click.assert_not_called()
                state["tree"] = music_panel()
                return check()
        with patch.object(publish_batch, "wait_for", side_effect=poll):
            self.assertEqual(publish_batch.ensure_bgm(ui, "tiktok"), "Strong Woman")
        ui.call.assert_called_once()
        ui.click.assert_not_called()
