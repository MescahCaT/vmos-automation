import json
from pathlib import Path
import tempfile
import time
from threading import Event, current_thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from PIL import Image, ImageDraw

from test_pipeline_publish import publish_batch, short_polling, local_post_tree, VerificationUI


class PublishEvidenceTests(unittest.TestCase):
    def test_local_success_returns_while_public_read_is_blocked(self):
        entered, release, finished = Event(), Event(), Event()
        def blocked(*args, **kwargs):
            self.assertTrue(current_thread().daemon)
            entered.set()
            try:
                release.wait(2)
                raise ValueError("late")
            finally:
                finished.set()
        def local(*args, **kwargs):
            self.assertTrue(entered.wait(1))
            return "creator_button"
        with tempfile.TemporaryDirectory() as temp, patch.object(publish_batch, "verify_public_post", side_effect=blocked), patch.object(
                publish_batch, "wait_publish_result", side_effect=local):
            try:
                result = publish_batch.submit_post(SimpleNamespace(click=Mock()), None, "tiktok", None,
                    public_dir=Path(temp), username="@owner", baseline=set())
                self.assertIn("creator_button", result)
                self.assertFalse(finished.is_set())
            finally:
                release.set()
                self.assertTrue(finished.wait(1))

    def test_real_screenshot_partial_content(self):
        source = Path(__file__).resolve().parents[2] / "日志/192.168.110.140/pipeline-8p799cps/instances/EDGEF1J0NZA2L8DJ/attempt-01/01-发布/failure.png"
        if not source.exists():
            self.skipTest("本地现场截图不存在")
        with Image.open(source) as screen:
            photo = screen.crop((0, 410, 720, 1050)).convert("RGB")
        for box in ((0, 0, 720, 320), (0, 320, 720, 640), (0, 160, 720, 480)):
            self.assertTrue(publish_batch.matching_visible_photo(photo, photo.crop(box).resize((360, 160))))
        self.assertFalse(publish_batch.matching_visible_photo(photo, photo.transpose(Image.Transpose.FLIP_LEFT_RIGHT)))

    def test_family_dialog_is_dismissed_and_read_again(self):
        tree = ET.fromstring('<hierarchy><node package="tiktok" class="android.app.Dialog">'
                             '<node package="tiktok" text="Family Pairing"/>'
                             '<node package="tiktok" text="Explore our safety tools"/>'
                             '<node package="tiktok" text="Not interested" enabled="true" clickable="true" '
                             'bounds="[20,900][400,1000]"/></node></hierarchy>')
        normal = local_post_tree()[0]
        ui = SimpleNamespace(dump=Mock(side_effect=[tree, normal]), click=Mock())
        with short_polling():
            self.assertIs(publish_batch.PublishUI(ui, "tiktok", monitor=False).dump(), normal)
        ui.click.assert_called_once_with(tree[0][-1])
        tree[0].set("class", "android.widget.LinearLayout")
        self.assertIsNone(publish_batch.family_pairing_dialog(tree, "tiktok"))
        tree[0].set("class", "android.app.Dialog")
        tree[0][-1].set("package", "other")
        with self.assertRaises(ValueError):
            publish_batch.click_reject_permission(ui, tree, "tiktok")

    def test_partial_picture_matches_but_wrong_picture_does_not(self):
        expected = Image.new("RGB", (400, 600))
        draw = ImageDraw.Draw(expected)
        for y in range(0, 600, 20):
            draw.rectangle((0, y, 399, y + 19), fill=(y % 255, (y * 3) % 255, (y * 7) % 255))
        for box in ((0, 0, 400, 300), (0, 300, 400, 600), (0, 150, 400, 450)):
            self.assertTrue(publish_batch.matching_visible_photo(expected, expected.crop(box)))
        self.assertFalse(publish_batch.matching_visible_photo(expected, Image.new("RGB", (400, 300), "white")))

    def test_current_picture_requires_account_and_recent_photo(self):
        tree, card, action = local_post_tree()
        card.remove(action)
        card[-1].set("resource-id", "tiktok:id/desc")
        author = ET.SubElement(card, "node", package="tiktok", text="@owner")
        ET.SubElement(card, "node", package="tiktok", attrib={"class": "android.widget.ImageView", "bounds": "[0,300][400,700]"})
        photo = VerificationUI().photo
        with patch.object(publish_batch, "capture_tile", return_value=photo), patch.object(publish_batch, "matching_visible_photo", return_value=True):
            self.assertTrue(publish_batch.current_photo_evidence(None, tree, "tiktok", time.time(), photo, "@owner"))
            author.set("text", "@other")
            self.assertFalse(publish_batch.current_photo_evidence(None, tree, "tiktok", time.time(), photo, "@owner"))
            author.set("text", "@owner")
            card[1].set("text", "1d ago")
            self.assertFalse(publish_batch.current_photo_evidence(None, tree, "tiktok", time.time(), photo, "@owner"))

    def test_public_fallback_and_optional_id_failure(self):
        url = "https://www.tiktok.com/@owner/photo/1234567890123456789"
        for local, public, success in (("creator_button", ValueError("late"), True),
                                       (ValueError("no local evidence"), url, True),
                                       (ValueError("no local evidence"), ValueError("late"), False)):
            with self.subTest(local=local, public=public), tempfile.TemporaryDirectory() as temp:
                ui = SimpleNamespace(click=Mock())
                with patch.object(publish_batch, "wait_publish_result", side_effect=local if isinstance(local, Exception) else None,
                                  return_value=local), patch.object(publish_batch, "verify_public_post",
                                  side_effect=public if isinstance(public, Exception) else None, return_value=public):
                    if success:
                        publish_batch.submit_post(ui, None, "tiktok", None, public_dir=Path(temp), username="@owner", baseline=set())
                    else:
                        with self.assertRaises(ValueError):
                            publish_batch.submit_post(ui, None, "tiktok", None, public_dir=Path(temp), username="@owner", baseline=set())
                report = json.loads((Path(temp) / "publish_result.json").read_text(encoding="utf-8"))
                self.assertEqual(report["status"], "confirmed" if success else "pending")
                self.assertEqual(report["post_id"], url.rsplit("/", 1)[1] if isinstance(public, str) else None)
                ui.click.assert_called_once()
