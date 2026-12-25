import importlib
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


class PipelineRetryTests(unittest.TestCase):
    def run_device(self, directory, steps, execute, *, retry=True, count=2, ready=None, control_error=None):
        target = {"db_id": "EDGE1", "state": "stopped"}
        batch = SimpleNamespace(host="host", job=Path(directory), mapping=Path(directory) / "mapping.json",
                                media={"device": {}}, steps=steps, retry_failed=retry, max_retries=count)
        device = SimpleNamespace(wait_ready=Mock(side_effect=ready, return_value=["EDGE1"]),
                                 post_action=Mock(return_value={"code": 200}))
        setup = SimpleNamespace(session=Mock(), log=Mock(), control_bases={}, wait_android_ready=Mock(), device=device)
        captures = []
        def capture(path):
            captures.append(Path(path))
            Path(path).write_bytes(str(path).encode())
        ui = SimpleNamespace(session=Mock(), screenshot=Mock(side_effect=capture))
        current = Mock(side_effect=lambda *_args: target if device.post_action.call_count == 0
                       else {"db_id": "EDGE1", "state": "running"})
        with (patch.object(pipeline, "ProxySetup", return_value=setup),
              patch.object(pipeline, "ControlAPI", return_value=ui, side_effect=control_error),
              patch.object(pipeline, "current_target", current),
              patch.object(pipeline, "execute_step", side_effect=lambda *args: execute(setup, *args)),
              patch.object(pipeline, "restore_device", return_value="stopped") as restore):
            report = pipeline.run_device(batch, "device", target)
        restore.assert_called_once()
        self.assertEqual(device.post_action.call_count, 1)
        attempts = len(report["attempts"])
        self.assertEqual(device.wait_ready.call_count, attempts)
        return report, captures

    def test_retry_resumes_failed_step_and_keeps_separate_failure_capture(self):
        calls = []
        def execute(setup, _batch, _setup, _name, _target, _index, step, _clear):
            calls.append(step)
            if step == "设置地区" and calls.count(step) == 1:
                raise ValueError("临时连接超时")
            return "done"
        with tempfile.TemporaryDirectory() as temp:
            report, captures = self.run_device(temp, ("清空相册", "设置地区"), execute)
            self.assertTrue(report["success"], report)
            self.assertEqual(calls, ["清空相册", "设置地区", "设置地区"])
            self.assertEqual([item["step"] for item in report["steps"]], ["清空相册", "设置地区"])
            self.assertEqual([item["success"] for item in report["attempts"]], [False, True])
            self.assertEqual(len(captures), 1)
            self.assertEqual(captures[0].relative_to(Path(temp) / "instances" / "EDGE1").parts,
                             ("attempt-01", "02-设置地区", "failure.png"))
            self.assertFalse((Path(temp) / "失败合集").exists())

    def test_retry_limit_is_additional_attempts_and_switch_is_required(self):
        for enabled, retries, expected in ((True, 2, 3), (True, 0, 1), (False, 2, 1)):
            with self.subTest(enabled=enabled, retries=retries), tempfile.TemporaryDirectory() as temp:
                execute = Mock(side_effect=ValueError("临时连接超时"))
                report, captures = self.run_device(temp, ("设置地区",), execute, retry=enabled, count=retries)
                self.assertFalse(report["success"])
                self.assertEqual(execute.call_count, expected)
                self.assertEqual(len(report["attempts"]), expected)
                self.assertEqual(len(captures), expected)
                self.assertEqual(len(set(captures)), expected)
                self.assertEqual(len(report["steps"]), 1)

    def test_publish_retry_requires_trusted_explicitly_unsubmitted_failure(self):
        for kind, expected in (("safe", 2), ("uncertain", 1), ("missing", 1), ("missing_state", 1),
                               ("wrong_identity", 1), ("claim", 1)):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temp:
                calls = []
                def execute(setup, _batch, _setup, _name, _target, _index, _step, _clear):
                    calls.append(True)
                    if len(calls) == 2:
                        return "done"
                    if kind != "missing":
                        saved = save_failure(None, setup.output_dir, host="host", name="other" if kind == "wrong_identity" else "device",
                                             db_id="EDGE1", stage="home", submission_uncertain=kind == "uncertain",
                                             error=ValueError("这张图片已有提交记录" if kind == "claim" else "未找到唯一的 Create 控件"))
                        if kind == "missing_state":
                            saved.pop("submission_uncertain")
                            Path(saved["report_path"]).write_text(json.dumps(saved), encoding="utf-8")
                    raise ValueError("未找到唯一的 Create 控件")
                report, _captures = self.run_device(temp, ("发布",), execute)
                self.assertEqual(len(calls), expected)
                self.assertEqual(report["success"], kind == "safe")
                if kind in {"missing", "wrong_identity"}:
                    failure = json.loads(Path(report["failure_report"]).read_text(encoding="utf-8"))
                    self.assertTrue(failure["submission_uncertain"])

    def test_upload_failure_after_call_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as temp:
            execute = Mock(side_effect=ValueError("临时连接超时"))
            report, captures = self.run_device(temp, ("上传素材",), execute)
            execute.assert_called_once()
            self.assertFalse(report["success"])
            self.assertIn("停止自动重传", report["retry_stop_reason"])
            self.assertEqual(len(captures), 1)

    def test_publish_restores_original_power_including_pending_without_restarting(self):
        for original in ("stopped", "running"):
            for outcome in ("verified", "pending", "preview", "before_submit"):
                with self.subTest(original=original, outcome=outcome), tempfile.TemporaryDirectory() as temp:
                    target = {"db_id": "EDGE1", "state": original}
                    running = {**target, "state": "running"}
                    batch = SimpleNamespace(host="host", job=Path(temp), mapping=Path(temp) / "mapping.json",
                                            package="tiktok", proxies={}, bindings={}, media={"device": {}},
                                            steps=("发布作品",), retry_failed=True, max_retries=2,
                                            publish_args=SimpleNamespace(publish=outcome != "preview"))
                    device = Mock()
                    device.wait_ready.return_value = ["EDGE1"]
                    device.post_action.return_value = {"code": 200}
                    device.list_instances.return_value = {"EDGE1": {**running, "user_name": "device"}}
                    device.restore_stopped.return_value = {"success": True, "states": {"EDGE1": "stopped"}}
                    setup = SimpleNamespace(session=Mock(), log=Mock(), control_bases={}, device=device,
                                            wait_android_ready=Mock())
                    def publish(*args, on_submission_pending, **kwargs):
                        if outcome in ("verified", "pending"):
                            on_submission_pending(True)
                        if outcome == "verified":
                            on_submission_pending(False)
                        return "device", outcome in ("verified", "preview"), outcome
                    with (patch.object(pipeline, "ProxySetup", return_value=setup),
                          patch.object(pipeline, "current_target", side_effect=[target, running]),
                          patch.object(pipeline, "process_device", side_effect=publish) as submit,
                          patch.object(pipeline, "save_task_failure", return_value={"diagnostics_error": "写入失败"})):
                        report = pipeline.run_device(batch, "device", target)
                    submit.assert_called_once()
                    self.assertEqual(report["success"], outcome in ("verified", "preview"))
                    self.assertEqual(report["final_state"], original)
                    if outcome == "pending":
                        self.assertTrue(report["submission_uncertain"])
                        self.assertEqual(report["diagnostics_error"], "写入失败")
                    if original == "stopped":
                        device.post_action.assert_called_once_with("run", ["EDGE1"])
                        device.restore_stopped.assert_called_once_with(["EDGE1"])
                    else:
                        device.post_action.assert_not_called()
                        device.restore_stopped.assert_not_called()

    def test_missing_publish_diagnostics_only_imply_uncertainty_for_a_started_live_submission(self):
        for publish, started in ((False, True), (True, False), (True, True)):
            with self.subTest(publish=publish, started=started), tempfile.TemporaryDirectory() as temp:
                setup = SimpleNamespace(output_dir=Path(temp))
                batch = SimpleNamespace(host="host", publish_args=SimpleNamespace(publish=publish))
                with patch.object(pipeline, "ControlAPI"):
                    failure = pipeline.save_task_failure(setup, batch, "device", "EDGE1", "发布", ValueError("超时"),
                                                         step_started=started)
                self.assertEqual(failure["submission_uncertain"], publish and started)

    def test_readiness_retries_without_repeating_power_start(self):
        with tempfile.TemporaryDirectory() as temp:
            report, captures = self.run_device(temp, ("清空相册",), lambda *_args: "done",
                                               ready=[[], ["EDGE1"]])
            self.assertTrue(report["success"], report)
            self.assertEqual(len(captures), 1)
            self.assertIn("00-准备及开机", str(captures[0]))

    def test_retry_budget_is_shared_across_steps(self):
        calls = []
        def execute(_setup, _batch, _same_setup, _name, _target, _index, step, _clear):
            calls.append(step)
            if step == "设置地区" or calls.count("设置代理") == 1:
                raise ValueError("临时连接超时")
            return "done"
        with tempfile.TemporaryDirectory() as temp:
            report, captures = self.run_device(temp, ("设置代理", "设置地区"), execute, count=2)
            self.assertFalse(report["success"])
            self.assertEqual(calls, ["设置代理", "设置代理", "设置地区", "设置地区"])
            self.assertEqual(len(report["attempts"]), 3)
            self.assertEqual(len(captures), 3)
            self.assertEqual([step["success"] for step in report["steps"]], [True, False])

    def test_critical_input_failure_is_not_retried(self):
        for error in ("身份不一致", "素材已变化", "参数无效"):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as temp:
                execute = Mock(side_effect=ValueError(error))
                report, _captures = self.run_device(temp, ("设置地区",), execute)
                self.assertFalse(report["success"])
                execute.assert_called_once()

    def test_diagnostic_connection_failure_preserves_original_error_and_budget(self):
        with tempfile.TemporaryDirectory() as temp:
            execute = Mock(side_effect=ValueError("临时连接超时"))
            report, _captures = self.run_device(temp, ("设置地区",), execute, control_error=OSError("diagnostics unavailable"))
        self.assertFalse(report["success"])
        self.assertEqual(execute.call_count, 3)
        self.assertIn("临时连接超时", report["error"])
        self.assertIn("diagnostics unavailable", report["diagnostics_error"])

    def test_only_final_failed_batch_is_archived_with_every_attempt(self):
        for succeeds in (False, True):
            with self.subTest(succeeds=succeeds), tempfile.TemporaryDirectory() as temp:
                calls = []
                def execute(*_args):
                    calls.append(True)
                    if not succeeds or len(calls) == 1:
                        raise ValueError("临时连接超时")
                    return "done"
                report, captures = self.run_device(temp, ("设置地区",), execute, count=1)
                job = Path(temp)
                batch = SimpleNamespace(job=job)
                args = SimpleNamespace(steps=("设置地区",), names=["device"], workers=1)
                with (patch.object(pipeline, "prepare_batch", return_value=batch),
                      patch.object(pipeline, "batch_targets", return_value={"device": {"db_id": "EDGE1"}}),
                      patch.object(pipeline, "plan_media", return_value=(None, {})),
                      patch.object(pipeline, "run_device", return_value=report), patch("builtins.print")):
                    self.assertEqual(pipeline.run(args), 0 if succeeds else 1)
                if succeeds:
                    self.assertFalse((job / "失败合集").exists())
                    self.assertEqual(len(captures), 1)
                else:
                    source = job / "instances" / "EDGE1"
                    copied = job / "失败合集" / "设置地区失败" / "EDGE1"
                    self.assertEqual({path.relative_to(copied): path.read_bytes() for path in copied.rglob("*") if path.is_file()},
                                     {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()})
                    self.assertEqual(len(list(copied.glob("attempt-*/01-设置地区/failure.png"))), 2)
                    category = json.loads((copied.parent / "batch_status.json").read_text(encoding="utf-8"))
                    self.assertEqual(category["failed_names"], ["device"])
                    self.assertEqual(category["devices"], [report])

    def test_cli_retry_defaults_and_invalid_values(self):
        cli = importlib.import_module("批量任务")
        base = ["发布", "--host", "192.0.2.10", "--names", "device"]
        for extra, expected in (([], (False, 2)), (["--retry-failed"], (True, 2)),
                                (["--retry-failed", "--max-retries", "0"], (True, 0))):
            with patch.object(cli, "run", return_value=0) as run:
                self.assertEqual(cli.main(base + extra), 0)
                args = run.call_args.args[0]
                self.assertEqual((args.retry_failed, args.max_retries), expected)
        for value in ("-1", "abc"):
            with self.subTest(value=value), patch.object(cli, "run") as run, patch("sys.stderr"):
                with self.assertRaises(SystemExit) as error:
                    cli.main(base + ["--max-retries", value])
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()

    def test_public_verification_is_only_forwarded_to_actual_publish_steps(self):
        cli = importlib.import_module("批量任务")
        targets = ["--host", "192.0.2.10", "--names", "device"]
        config = {"vmos": {"host_ip": "192.0.2.10", "port": 18182}}
        for step in ("发布", "发布作品"):
            for extra in ([], ["--preview"], ["--verify-public"]):
                with (self.subTest(step=step, extra=extra), tempfile.TemporaryDirectory() as temp,
                      patch.object(cli, "run", return_value=0) as run,
                      patch.object(pipeline, "ROOT", Path(temp)),
                      patch.object(pipeline, "host_directory", return_value=Path(temp)),
                      patch.object(pipeline, "read_json", return_value=config)):
                    self.assertEqual(cli.main([step] + targets + extra), 0)
                    args = run.call_args.args[0]
                    publish = pipeline.prepare_batch(args, args.steps).publish_args
                    self.assertEqual(publish.publish, "--preview" not in extra)
                    self.assertEqual(publish.verify_public, "--verify-public" in extra)
        for steps in (["设置地区"], ["发布", "--preview"]):
            with self.subTest(steps=steps), patch.object(cli, "run") as run, patch("sys.stderr"):
                with self.assertRaises(SystemExit) as error:
                    cli.main(steps + targets + ["--verify-public"])
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
