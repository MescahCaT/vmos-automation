import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import device_pipeline as pipeline
from publish_diagnostics import save_failure


class FailureDiagnosticsTests(unittest.TestCase):
    def test_failure_preserves_reason_and_screenshot_or_capture_error(self):
        for capture_error in (None, ValueError("截图不可用")):
            with self.subTest(capture_error=capture_error), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp) / "step"
                def screenshot(path):
                    if capture_error:
                        raise capture_error
                    Path(path).write_bytes(b"png")
                ui = SimpleNamespace(screenshot=Mock(side_effect=screenshot))
                report = save_failure(ui, directory, host="http://192.0.2.10:18182", name="s1.1",
                                      db_id="EDGE1", stage="editor", error=ValueError("音乐加载超时"))
                saved = json.loads((directory / "failure.json").read_text(encoding="utf-8"))
                self.assertEqual(saved, report)
                self.assertEqual(saved["error"], "音乐加载超时")
                self.assertEqual(saved["error_type"], "ValueError")
                self.assertEqual((saved["name"], saved["db_id"], saved["stage"]), ("s1.1", "EDGE1", "editor"))
                self.assertIn("time", saved)
                self.assertFalse(saved["submission_uncertain"])
                ui.screenshot.assert_called_once_with(directory / "failure.png")
                if capture_error:
                    self.assertEqual(saved["screenshot_error"], "截图不可用")
                    self.assertNotIn("screenshot", saved)
                else:
                    self.assertEqual(Path(saved["screenshot"]).read_bytes(), b"png")

    def test_failure_without_ui_still_saves_original_reason(self):
        with tempfile.TemporaryDirectory() as temp:
            report = save_failure(None, temp, host="host", name="s1.1", db_id="EDGE1",
                                  stage="android_ready", error=ValueError("未开机"))
            self.assertEqual(report["error"], "未开机")
            self.assertIn("screenshot_error", report)
            self.assertTrue(Path(report["report_path"]).is_file())

    def test_pipeline_captures_failure_before_restoring_device(self):
        with tempfile.TemporaryDirectory() as temp:
            target = {"db_id": "EDGE1", "state": "running"}
            batch = SimpleNamespace(host="http://192.0.2.10:18182", job=Path(temp),
                                    mapping=Path(temp) / "mapping.json", media={"s1.1": {}}, steps=("发布",))
            setup = SimpleNamespace(session=Mock(), log=Mock(), control_bases={}, wait_android_ready=Mock(),
                                    device=SimpleNamespace(wait_ready=Mock(return_value=["EDGE1"])))
            events = []
            def screenshot(path):
                events.append("screenshot")
                Path(path).write_bytes(b"png")
            ui = SimpleNamespace(session=Mock(), screenshot=Mock(side_effect=screenshot))
            def restore(*_args):
                events.append("restore")
                return "running"
            with (patch.object(pipeline, "ProxySetup", return_value=setup),
                  patch.object(pipeline, "ControlAPI", return_value=ui),
                  patch.object(pipeline, "current_target", return_value=target),
                  patch.object(pipeline, "execute_step", side_effect=ValueError("页面查询超时")),
                  patch.object(pipeline, "restore_device", side_effect=restore)):
                report = pipeline.run_device(batch, "s1.1", target)
            self.assertEqual(events, ["screenshot", "restore"])
            self.assertFalse(report["success"])
            self.assertIn("页面查询超时", report["error"])
            failure = json.loads(Path(report["failure_report"]).read_text(encoding="utf-8"))
            self.assertEqual(failure["stage"], "发布")
            self.assertEqual(failure["error"], "页面查询超时")
            self.assertTrue(Path(failure["screenshot"]).is_file())

    def test_pipeline_keeps_original_publish_capture(self):
        with tempfile.TemporaryDirectory() as temp:
            target = {"db_id": "EDGE1", "state": "running"}
            batch = SimpleNamespace(host="http://192.0.2.10:18182", job=Path(temp),
                                    mapping=Path(temp) / "mapping.json", media={"s1.1": {}}, steps=("发布",))
            setup = SimpleNamespace(session=Mock(), log=Mock(), control_bases={}, wait_android_ready=Mock(),
                                    device=SimpleNamespace(wait_ready=Mock(return_value=["EDGE1"])))
            def fail_step(*_args):
                save_failure(None, setup.output_dir, host=batch.host, name="s1.1", db_id="EDGE1",
                             stage="submit_post", error=ValueError("提交结果不明"), submission_uncertain=True)
                raise ValueError("发布失败")
            with (patch.object(pipeline, "ProxySetup", return_value=setup),
                  patch.object(pipeline, "ControlAPI") as control,
                  patch.object(pipeline, "current_target", return_value=target),
                  patch.object(pipeline, "execute_step", side_effect=fail_step),
                  patch.object(pipeline, "restore_device", return_value="running")):
                report = pipeline.run_device(batch, "s1.1", target)
            control.assert_not_called()
            failure = json.loads(Path(report["failure_report"]).read_text(encoding="utf-8"))
            self.assertEqual(failure["error"], "提交结果不明")
            self.assertEqual(failure["stage"], "submit_post")
            self.assertTrue(failure["submission_uncertain"])

    def test_pipeline_preserves_both_publish_and_restore_failure_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            target = {"db_id": "EDGE1", "state": "running"}
            batch = SimpleNamespace(host="http://192.0.2.10:18182", job=Path(temp),
                                    mapping=Path(temp) / "mapping.json", media={"s1.1": {}}, steps=("发布",))
            setup = SimpleNamespace(session=Mock(), log=Mock(), control_bases={}, wait_android_ready=Mock(),
                                    device=SimpleNamespace(wait_ready=Mock(return_value=["EDGE1"])))
            ui = SimpleNamespace(session=Mock(), screenshot=Mock(
                side_effect=lambda path: Path(path).write_bytes(str(path.parent.name).encode())))
            def fail_step(*_args):
                save_failure(ui, setup.output_dir, host=batch.host, name="s1.1", db_id="EDGE1",
                             stage="submit_post", error=ValueError("提交结果不明"), submission_uncertain=True)
                raise ValueError("发布失败")
            with (patch.object(pipeline, "ProxySetup", return_value=setup),
                  patch.object(pipeline, "ControlAPI", return_value=ui),
                  patch.object(pipeline, "current_target", return_value=target),
                  patch.object(pipeline, "execute_step", side_effect=fail_step),
                  patch.object(pipeline, "restore_device", side_effect=ValueError("恢复停机未确认"))):
                report = pipeline.run_device(batch, "s1.1", target)
            self.assertFalse(report["success"])
            self.assertIn("发布失败", report["error"])
            self.assertEqual(report["restore_error"], "恢复停机未确认")
            publish = json.loads(Path(report["failure_report"]).read_text(encoding="utf-8"))
            restore = json.loads(Path(report["restore_failure_report"]).read_text(encoding="utf-8"))
            self.assertEqual(publish["error"], "提交结果不明")
            self.assertTrue(publish["submission_uncertain"])
            self.assertEqual(restore["error"], "恢复停机未确认")
            self.assertFalse(restore["submission_uncertain"])
            self.assertNotEqual(publish["screenshot"], restore["screenshot"])
            self.assertEqual(Path(publish["screenshot"]).read_bytes(), "01-发布".encode())
            self.assertEqual(Path(restore["screenshot"]).read_bytes(), b"restore-failure")
