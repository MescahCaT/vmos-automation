from itertools import count
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import publish_batch
from test_pipeline_publish import PublishRecoveryUI


class PublishLaunchTests(unittest.TestCase):
    def test_launch_timeout_and_followup_read_timeout_still_enter_bounded_recovery(self):
        asset = {"sha256": "a" * 64, "position": 0}
        ui = PublishRecoveryUI(None, "home", "action")
        original_dump = ui.dump
        original_wait = publish_batch.wait_publish_screen
        state = {"wait_failed": False, "raw_failed": False}
        def wait(*args, **kwargs):
            if not state["wait_failed"]:
                state["wait_failed"] = True
                raise publish_batch.requests.ReadTimeout("launch page timeout")
            return original_wait(*args, **kwargs)
        def dump():
            if state["wait_failed"] and not state["raw_failed"]:
                state["raw_failed"] = True
                raise publish_batch.requests.ReadTimeout("followup page timeout")
            return original_dump()
        ui.dump = dump
        recovery = {"attempts": 0}
        with (patch.object(publish_batch, "wait_publish_screen", side_effect=wait),
              patch.object(publish_batch.time, "sleep"),
              patch.object(publish_batch, "existing_photos", return_value=[asset]),
              patch.object(publish_batch, "photo_hash", return_value=asset["sha256"])):
            post, bgm = publish_batch.open_post_page(ui, "tiktok", [asset], asset, "caption",
                                                   launch=True, recovery=recovery)
        self.assertEqual((post.get("text"), bgm), ("Post", "Track"))
        self.assertTrue(state["raw_failed"])
        self.assertGreaterEqual(recovery["attempts"], 1)
        self.assertLessEqual(recovery["attempts"], 3)

    def test_recover_wait_timeout_and_final_read_timeout_do_not_discard_late_page(self):
        ui = PublishRecoveryUI(None, "home", "action")
        ui.screen = "launcher"
        original_dump = ui.dump
        original_wait = publish_batch.wait_publish_screen
        state = {"wait_failed": False, "raw_failed": False}
        def wait(*args, **kwargs):
            if not state["wait_failed"]:
                state["wait_failed"] = True
                raise publish_batch.requests.ReadTimeout("recovery page timeout")
            return original_wait(*args, **kwargs)
        def dump():
            if state["wait_failed"] and not state["raw_failed"]:
                state["raw_failed"] = True
                raise publish_batch.requests.ReadTimeout("late page timeout")
            return original_dump()
        ui.dump = dump
        with (patch.object(publish_batch, "wait_publish_screen", side_effect=wait),
              patch.object(publish_batch.time, "sleep")):
            screen, attempts = publish_batch.recover_publish(ui, "tiktok", 0, "launch")
        self.assertEqual(screen, "home")
        self.assertTrue(state["raw_failed"])
        self.assertLessEqual(attempts, 3)
        self.assertEqual(ui.reopens, 1)

    def test_launch_waits_through_transient_launcher_without_reopening(self):
        asset = {"sha256": "a" * 64, "position": 0}
        ui = PublishRecoveryUI(None, "home", "action")
        original_dump, original_call = ui.dump, ui.call
        state = {"loading": 0}
        def call(method, data):
            result = original_call(method, data)
            if method == "activity/start":
                state["loading"] = 2
            return result
        def dump():
            if state["loading"]:
                state["loading"] -= 1
                return ui.pages["launcher"]
            return original_dump()
        ui.call, ui.dump = call, dump
        with (patch.object(publish_batch.time, "sleep"),
              patch.object(publish_batch, "existing_photos", return_value=[asset]),
              patch.object(publish_batch, "photo_hash", return_value=asset["sha256"])):
            post, bgm = publish_batch.open_post_page(ui, "tiktok", [asset], asset, "caption", launch=True)
        self.assertEqual((post.get("text"), bgm), ("Post", "Track"))
        self.assertEqual(ui.reopens, 1)

    def test_confirmed_interruption_recovers_even_if_next_raw_read_times_out(self):
        asset = {"sha256": "a" * 64, "position": 0}
        ui = PublishRecoveryUI("tile", "home", "action")
        original_dump = ui.dump
        state = {"launcher_seen": False, "failed_read": False}
        def dump():
            if ui.screen == "launcher":
                if state["launcher_seen"] and not state["failed_read"]:
                    state["failed_read"] = True
                    raise publish_batch.requests.ReadTimeout("temporary UI read timeout")
                state["launcher_seen"] = True
            return original_dump()
        ui.dump = dump
        with (patch.object(publish_batch.time, "sleep"),
              patch.object(publish_batch, "existing_photos", return_value=[asset]),
              patch.object(publish_batch, "photo_hash", return_value=asset["sha256"])):
            post, bgm = publish_batch.open_post_page(ui, "tiktok", [asset], asset, "caption")
        self.assertEqual((post.get("text"), bgm), ("Post", "Track"))
        self.assertTrue(state["failed_read"])
        self.assertEqual(ui.reopens, 1)

    def test_recover_rechecks_transient_first_dump_without_extra_start(self):
        ui = PublishRecoveryUI(None, "home", "action")
        ui.screen = "launcher"
        original_dump = ui.dump
        state = {"failed": False}
        def dump():
            if not state["failed"]:
                state["failed"] = True
                raise publish_batch.requests.ReadTimeout("temporary UI read timeout")
            return original_dump()
        ui.dump = dump
        with patch.object(publish_batch.time, "sleep"):
            screen, attempts = publish_batch.recover_publish(ui, "tiktok", 0, "launch")
        self.assertEqual((screen, attempts), ("home", 1))
        self.assertEqual(ui.reopens, 1)

    def test_permanent_read_failure_stops_within_recovery_budget(self):
        ui = PublishRecoveryUI(None, "home", "action")
        reads = []
        def dump():
            reads.append(True)
            self.assertLessEqual(len(reads), 60, "UI read retries are unbounded")
            raise publish_batch.requests.ReadTimeout("persistent UI read timeout")
        ui.dump = dump
        recovery = {"attempts": 0}
        with (patch.object(publish_batch.time, "sleep"),
              patch.object(publish_batch.time, "monotonic", side_effect=count(step=10))):
            with self.assertRaises((ValueError, OSError)):
                publish_batch.recover_publish(ui, "tiktok", 0, "launch", recovery=recovery)
        self.assertLessEqual(ui.reopens, 3)
        self.assertLessEqual(recovery["attempts"], 3)


if __name__ == "__main__":
    unittest.main()
