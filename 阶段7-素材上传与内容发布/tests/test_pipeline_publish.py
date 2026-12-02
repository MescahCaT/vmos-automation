from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import DEFAULT, Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import device_pipeline as pipeline
import publish_batch
import publish_media


class PipelinePublishTests(unittest.TestCase):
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

    def test_publish_reuses_and_submits_uploaded_images_in_order(self):
        steps = ("清空相册", "上传素材", "发布作品")
        name = "device-001"
        target = {"db_id": "EDGE1", "state": "running"}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for file in ("0.mp4", "a.png", "b.jpg"):
                (root / file).write_bytes(file.encode())
            args = SimpleNamespace(names=[name], count=2, pool=root)
            with patch.object(pipeline.shutil, "which", return_value="curl"):
                curl, media = pipeline.plan_media(args, steps)
            self.assertEqual(set(media[name]), {2})
            assets = media[name][2]
            self.assertEqual([asset["path"].name for asset in assets], ["a.png", "b.jpg"])

            batch = SimpleNamespace(host="http://192.0.2.10:18182", package="tiktok", proxies={},
                                    bindings={}, media=media, publish_upload=2, curl=curl,
                                    publish_args=SimpleNamespace(db=root / "events.db", publish=True))
            setup = SimpleNamespace(output_dir=root)
            remote = [{"name": asset["path"].name, "absolute_path": publish_media.STAGING + asset["path"].name,
                       "is_file": True, "size": asset["size_bytes"]} for asset in assets]
            with (patch.multiple(pipeline, ControlAPI=DEFAULT, clear_album=DEFAULT, upload_device=DEFAULT) as steps_io,
                  patch.multiple(publish_media, shell=DEFAULT, remote_files=DEFAULT, require_album=DEFAULT) as media_io,
                  patch.multiple(publish_batch, ProxySetup=DEFAULT, ControlAPI=DEFAULT, resolve_instances=DEFAULT,
                                 clear_album=DEFAULT, stage_photos=DEFAULT, archive_file=DEFAULT, open_home=DEFAULT,
                                 expose_photo=DEFAULT, open_post_page=DEFAULT, submit_post=DEFAULT, remove_photo=DEFAULT)
                  as publish_io):
                media_io["remote_files"].side_effect = [[], remote]
                steps_io["upload_device"].return_value = {"success": True, "uploads": [
                    {"success": True, "file": asset["path"].name} for asset in assets]}
                publish_io["resolve_instances"].return_value = {name: target}
                publish_io["expose_photo"].side_effect = lambda _, asset: asset["path"].name
                publish_io["open_post_page"].side_effect = [Mock(name="first"), Mock(name="second")]

                for index, step in enumerate(steps, 1):
                    pipeline.execute_step(batch, setup, name, target, index, step, index == 2)

                steps_io["clear_album"].assert_called_once()
                steps_io["upload_device"].assert_called_once_with(
                    batch.host, curl, name, target, assets, publish_media.STAGING, pipeline.TRANSFER_TIMEOUT,
                    root / "upload_status.json", manage_state=False)
                for action in ("clear_album", "stage_photos", "archive_file"):
                    publish_io[action].assert_not_called()
                ui = publish_io["ControlAPI"].return_value
                self.assertEqual(publish_io["expose_photo"].call_args_list,
                                 [call(ui, asset) for asset in assets])
                self.assertEqual(publish_io["submit_post"].call_count, 2)
                self.assertEqual(sorted(path.name for path in (root / "已上传").iterdir()), ["a.png", "b.jpg"])
