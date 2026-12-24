from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import publish_batch
import publish_media


class AlbumIndexTests(unittest.TestCase):
    def test_empty_index_is_optional_only_during_preparation(self):
        with patch.object(publish_batch, "shell", return_value="No result found."):
            self.assertEqual(publish_batch.existing_photos(Mock(), allow_empty=True), [])
            with self.assertRaises(ValueError):
                publish_batch.existing_photos(Mock())
        with patch.object(publish_batch, "shell", return_value=""):
            with self.assertRaisesRegex(ValueError, "索引无法识别"):
                publish_batch.existing_photos(Mock(), allow_empty=True)

    def test_existing_index_does_not_scan(self):
        assets = [{"remote_path": "/sdcard/DCIM/Codex/one.png"}]
        with (patch.object(publish_batch, "existing_photos", return_value=assets),
              patch.object(publish_batch, "scan_uploaded_photos") as scan):
            self.assertEqual(publish_batch.prepare_existing_photos(Mock()), assets)
        scan.assert_not_called()

    def test_scan_waits_for_every_uploaded_image_to_enter_index(self):
        first = {"remote_path": "/sdcard/DCIM/Codex/one.png"}
        second = {"remote_path": "/sdcard/DCIM/Codex/two.jpg"}

        def poll(check, *_args, **_kwargs):
            with self.assertRaisesRegex(ValueError, "相册索引仍未生成"):
                check()
            return check()

        with (patch.object(publish_batch, "existing_photos", side_effect=[[], [first], [first, second]]),
              patch.object(publish_batch, "scan_uploaded_photos", return_value=[first["remote_path"], second["remote_path"]]) as scan,
              patch.object(publish_batch, "wait_for", side_effect=poll)):
            self.assertEqual(publish_batch.prepare_existing_photos(Mock()), [first, second])
        scan.assert_called_once()

    def test_unconfirmed_index_stops_selection(self):
        with closing(sqlite3.connect(":memory:")) as db:
            publish_batch.prepare_claims(db)
            with (patch.object(publish_batch, "existing_photos", return_value=[]),
                  patch.object(publish_batch, "scan_uploaded_photos", return_value=["/sdcard/DCIM/Codex/one.png"]),
                  patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_k: check()),
                  patch.object(publish_batch, "photo_hash") as digest):
                with self.assertRaisesRegex(ValueError, "相册索引仍未生成"):
                    publish_batch.select_asset(db, Mock())
        digest.assert_not_called()

    def test_select_asset_prepares_index_before_choosing(self):
        assets = [{"remote_path": "/sdcard/DCIM/Codex/one.png", "position": 0}]
        with closing(sqlite3.connect(":memory:")) as db:
            publish_batch.prepare_claims(db)
            with (patch.object(publish_batch, "prepare_existing_photos", return_value=assets) as prepare,
                  patch.object(publish_batch, "photo_hash", return_value="a" * 64)):
                snapshot, selected = publish_batch.select_asset(db, Mock())
        prepare.assert_called_once()
        self.assertEqual(snapshot, assets)
        self.assertEqual(selected["sha256"], "a" * 64)

    def test_scan_filters_hidden_queued_invalid_and_non_image_files(self):
        directory = publish_media.DESTINATION

        def record(name, **values):
            return {"name": name, "absolute_path": directory + name, "is_file": True, "size": 1, **values}

        files = [record("first.PNG"), record("second.jpeg"), record("third.jpg"),
                 record("clip.mp4"), record(".hidden.png"), record(".queue", is_file=False),
                 record("nested/secret.png"), record("../secret.png"), record("bad\\secret.png"),
                 record("zero.png", size=0), record("boolean.png", size=True),
                 record("negative.png", size=-1), record("folder.png", is_file=False),
                 record("outside.png", absolute_path="/sdcard/Download/outside.png")]
        ui = SimpleNamespace(session=Mock(), base="http://localhost/api", call=Mock())
        with patch.object(publish_media, "remote_files", return_value=files) as listing:
            paths = publish_media.scan_uploaded_photos(ui)
        self.assertEqual(paths, [directory + name for name in ("first.PNG", "second.jpeg", "third.jpg")])
        listing.assert_called_once_with(ui.session, ui.base, directory)
        ui.call.assert_called_once_with("file/media_scan", {
            "paths": paths, "mime_types": ["image/png", "image/jpeg", "image/jpeg"]})

    def test_missing_files_and_listing_failure_are_distinct(self):
        ui = SimpleNamespace(session=Mock(), base="http://localhost/api", call=Mock())
        with patch.object(publish_media, "remote_files", return_value=None):
            with self.assertRaisesRegex(ValueError, "读取|回查"):
                publish_media.scan_uploaded_photos(ui)
        with patch.object(publish_media, "remote_files", return_value=[]):
            with self.assertRaisesRegex(ValueError, "未找到|没有"):
                publish_media.scan_uploaded_photos(ui)
        ui.call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
