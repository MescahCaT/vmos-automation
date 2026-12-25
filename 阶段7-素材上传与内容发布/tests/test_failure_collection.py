import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import device_pipeline as pipeline
import publish_diagnostics


class FailureCollectionTests(unittest.TestCase):
    def test_timeouts_and_gallery_readback_are_not_missing_assets(self):
        cases = (
            ("核对已有图片未确认（已查询25轮，等待窗口25秒）：ReadTimeout", "接口超时"),
            (publish_diagnostics.requests.ReadTimeout(), "接口超时"),
            (publish_diagnostics.requests.ConnectTimeout(), "接口超时"),
            (TimeoutError(), "接口超时"),
            ("photo query timed out", "接口超时"),
            ("photo timeout", "接口超时"),
            ("图片查询超时", "接口超时"),
            ("核对已有图片未确认", "选图异常"),
            ("云机相册没有已上传图片", "素材缺失"),
        )
        for error, expected in cases:
            with self.subTest(error=error):
                self.assertEqual(publish_diagnostics.classify_publish_failure("gallery", error), expected)
                self.assertEqual(publish_diagnostics.classify_publish_failure("gallery", error, True),
                                 "发布结果待确认")

    def test_timeout_category_is_saved_and_collected(self):
        with tempfile.TemporaryDirectory() as temp:
            job = Path(temp)
            step = job / "instances" / "EDGE1" / "01-发布"
            failure = publish_diagnostics.save_failure(
                None, step, host="host", name="one", db_id="EDGE1", stage="gallery",
                error=publish_diagnostics.requests.ReadTimeout(), publish_failure_category="接口超时")
            self.assertEqual(failure["publish_failure_category"], "接口超时")
            saved = json.loads((step / "failure.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["publish_failure_category"], "接口超时")
            report = {"name": "one", "db_id": "EDGE1", "success": False,
                      "steps": [{"step": "发布", "success": False, "message": "ReadTimeout"}]}
            self.assertEqual(pipeline.failure_directory(job, report), Path("接口超时"))

    def test_publish_failure_classification_and_uncertain_submission_priority(self):
        cases = (
            ("android_ready", "云机标识或开机状态已变化", "云机或参数异常"),
            ("verify_existing_photos", "这张图片已有提交记录，请先到 TikTok 核实结果", "重复发布保护"),
            ("verify_existing_photos", "云机相册没有已上传图片", "素材缺失"),
            ("home", "未找到唯一的 Create 控件", "页面定位失败"),
            ("home", "Link email 提示尚未关闭，等待页面刷新", "弹窗阻挡"),
            ("gallery", "相册显示数量与云机图片索引不符", "选图异常"),
            ("editor", "未确认已选背景音乐，未发布", "音乐异常"),
            ("fill_caption", "未找到唯一的 TikTok 作品描述输入框", "文案异常"),
            ("recover_publish", "闪退恢复已达3次；阶段=gallery；跳过该云机", "闪退恢复失败"),
            ("submit_post", "未看到 TikTok 明确的发布成功提示", "发布结果待确认"),
            ("unknown", "未知失败", "其他发布失败"),
        )
        for stage, error, expected in cases:
            with self.subTest(stage=stage, error=error):
                self.assertEqual(publish_diagnostics.classify_publish_failure(stage, error), expected)
                self.assertEqual(publish_diagnostics.classify_publish_failure(stage, error, True), "发布结果待确认")

    def test_publish_subcategory_uses_current_failed_step_and_matching_diagnostics(self):
        with tempfile.TemporaryDirectory() as temp:
            job = Path(temp)
            step = job / "instances" / "EDGE1" / "02-发布"
            step.mkdir(parents=True)
            report = {"name": "one", "db_id": "EDGE1", "success": False,
                      "steps": [{"step": "上传素材", "success": True},
                                {"step": "发布", "success": False, "message": "音乐异常"}],
                      "restore_error": "恢复停机失败"}
            failure = {"name": "one", "db_id": "EDGE1", "stage": "fill_caption", "error": "未找到作品描述输入框",
                       "submission_uncertain": True, "publish_failure_category": "音乐异常"}
            (step / "failure.json").write_text(json.dumps(failure), encoding="utf-8")
            self.assertEqual(pipeline.failure_directory(job, report), Path("发布结果待确认"))
            failure["submission_uncertain"] = False
            (step / "failure.json").write_text(json.dumps(failure), encoding="utf-8")
            self.assertEqual(pipeline.failure_directory(job, report), Path("音乐异常"))
            failure["name"] = "another_device"
            (step / "failure.json").write_text(json.dumps(failure), encoding="utf-8")
            self.assertEqual(pipeline.failure_directory(job, report), Path("音乐异常"))
            report["steps"][1]["message"] = "未找到唯一的 Create 控件"
            self.assertEqual(pipeline.failure_directory(job, report), Path("页面定位失败"))
            for missing in ("name", "db_id"):
                with self.subTest(missing=missing):
                    incomplete = {"name": "one", "db_id": "EDGE1", "submission_uncertain": True,
                                  "publish_failure_category": "文案异常"}
                    incomplete.pop(missing)
                    (step / "failure.json").write_text(json.dumps(incomplete), encoding="utf-8")
                    self.assertEqual(pipeline.failure_directory(job, report),
                                     Path("页面定位失败"))
            report["steps"] = [{"step": "发布", "success": True},
                               {"step": "上传素材", "success": False, "message": "音乐异常"}]
            self.assertEqual(pipeline.failure_directory(job, report), Path("上传素材失败"))

    def test_missing_or_invalid_publish_diagnostics_falls_back_to_failed_step_message(self):
        with tempfile.TemporaryDirectory() as temp:
            job = Path(temp)
            step = job / "instances" / "EDGE1" / "01-发布作品"
            step.mkdir(parents=True)
            report = {"name": "one", "db_id": "EDGE1", "success": False,
                      "steps": [{"step": "发布作品", "success": False,
                                 "message": "阶段=gallery；恢复次数=1；未找到唯一的 Photos 控件"}]}
            expected = Path("页面定位失败")
            self.assertEqual(pipeline.failure_directory(job, report), expected)
            (step / "failure.json").write_text("{bad-json", encoding="utf-8")
            self.assertEqual(pipeline.failure_directory(job, report), expected)
            for invalid_category in ("unknown category", [], {}):
                with self.subTest(invalid_category=invalid_category):
                    (step / "failure.json").write_text(json.dumps({
                        "name": "one", "db_id": "EDGE1",
                        "stage": "home", "error": "未找到唯一的 Photos 控件",
                        "publish_failure_category": invalid_category}), encoding="utf-8")
                    self.assertEqual(pipeline.failure_directory(job, report), expected)

    def test_failure_categories_follow_actual_stage_and_preserve_primary_error(self):
        for report, category in (
            ({"stage": "名单预检", "error": "failed"}, "预检失败"),
            ({"stage": "素材预检", "error": "failed"}, "预检失败"),
            ({"stage": "创建", "error": "failed"}, "创建失败"),
            ({"steps": [{"step": "准备及开机", "success": False}], "error": "failed"}, "启动准备失败"),
            ({"steps": [{"step": "上传素材", "success": True}, {"step": "发布", "success": False}],
              "error": "failed", "restore_error": "also failed"}, "任务执行失败"),
            ({"steps": [{"step": "发布", "success": True}], "restore_error": "failed"}, "状态恢复失败"),
            ({"stage": "未知阶段", "error": "failed", "restore_error": "also failed"}, "其他失败"),
            ({"error": "failed"}, "其他失败"),
        ):
            with self.subTest(report=report):
                self.assertEqual(pipeline.failure_category({"success": False, **report}), category)
        for step in pipeline.STEPS:
            with self.subTest(step=step):
                report = {"success": False, "steps": [{"step": step, "success": False}],
                          "error": "主任务失败", "restore_error": "恢复也失败"}
                self.assertEqual(pipeline.failure_category(report),
                                 "创建失败" if step == "创建" else "任务执行失败")

    def run_batch(self, directory, reports, *, preflight_error=None, creating=False, failures=None):
        names = list(reports)
        steps = ("创建", "发布") if creating else ("发布",)
        args = SimpleNamespace(steps=steps, names=names, workers=1, host="192.0.2.10", config=Path("config.json"))
        batch = SimpleNamespace(job=Path(directory), host="host", steps=("发布",))
        targets = {name: {"db_id": report.get("db_id", "EDGE" + str(index)), "state": "running"}
                   for index, (name, report) in enumerate(reports.items())}
        def finish(_batch, name, _target):
            report = reports[name]
            instance = batch.job / "instances" / report["db_id"]
            (instance / "01-发布" / "nested").mkdir(parents=True, exist_ok=True)
            (instance / "01-发布" / "failure.png").write_bytes(b"original-png")
            (instance / "01-发布" / "nested" / "app_confirmation.xml").write_bytes(b"<original />")
            if failures and name in failures:
                (instance / "01-发布" / "failure.json").write_text(json.dumps(failures[name]), encoding="utf-8")
            (instance / "restore-failure").mkdir(exist_ok=True)
            (instance / "restore-failure" / "failure.json").write_text('{"restore": true}', encoding="utf-8")
            (instance / "status.json").write_text(json.dumps(report), encoding="utf-8")
            return report
        creation = {"devices": [], "creation_failures": [
            {key: value for key, value in report.items() if key != "success"} for report in reports.values()]}
        with (patch.object(pipeline, "prepare_batch", return_value=batch),
              patch.object(pipeline, "batch_targets", side_effect=preflight_error, return_value=targets),
              patch.object(pipeline, "plan_media", return_value=(None, {})),
              patch.object(pipeline, "create", return_value=creation),
              patch.object(pipeline, "run_device", side_effect=finish),
              patch("builtins.print")):
            result = pipeline.run(args)
        return result

    def test_mixed_batch_copies_final_failed_directory_with_all_attachments(self):
        reports = {
            "good": {"name": "good", "db_id": "EDGE1", "success": True, "final_state": "running"},
            "bad": {"name": "bad", "db_id": "EDGE2", "success": False,
                    "error": "发布失败", "restore_error": "恢复失败", "final_state": "unknown",
                    "steps": [{"step": "发布", "success": False, "message": "发布失败"}]},
        }
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(self.run_batch(temp, reports), 1)
            job = Path(temp)
            collection = job / "失败合集"
            leaf = collection / "其他发布失败"
            self.assertEqual(sorted(path.name for path in leaf.iterdir()),
                             ["EDGE2", "batch_status.json"])
            source, copied = job / "instances" / "EDGE2", leaf / "EDGE2"
            expected = {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}
            actual = {path.relative_to(copied): path.read_bytes() for path in copied.rglob("*") if path.is_file()}
            self.assertEqual(actual, expected)
            self.assertEqual(json.loads((copied / "status.json").read_text(encoding="utf-8")), reports["bad"])
            self.assertTrue((job / "instances" / "EDGE1" / "status.json").is_file())
            summary = json.loads((collection / "batch_status.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["devices"], [reports["bad"]])
            self.assertEqual(summary["failed_names"], ["bad"])
            self.assertEqual(summary["pending_names"], [])
            category = json.loads((leaf / "batch_status.json").read_text(encoding="utf-8"))
            self.assertEqual(category, summary)
            self.assertEqual(category["success_count"], 0)
            self.assertEqual(category["failed_count"], 1)
            self.assertEqual(category["pending_count"], 0)

    def test_success_only_batch_does_not_create_failure_collection(self):
        reports = {"good": {"name": "good", "db_id": "EDGE1", "success": True}}
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(self.run_batch(temp, reports), 0)
            self.assertFalse((Path(temp) / "失败合集").exists())

    def test_category_indexes_and_instance_copies_are_separate(self):
        reports = {
            "good": {"name": "good", "db_id": "EDGE0", "success": True},
            "startup": {"name": "startup", "db_id": "EDGE1", "success": False, "error": "准备失败",
                        "steps": [{"step": "准备及开机", "success": False}]},
            "task": {"name": "task", "db_id": "EDGE2", "success": False, "error": "任务失败",
                     "steps": [{"step": "上传素材", "success": False}], "restore_error": "停机失败"},
            "restore": {"name": "restore", "db_id": "EDGE3", "success": False, "restore_error": "停机失败",
                        "steps": [{"step": "发布", "success": True}]},
            "unknown": {"name": "unknown", "db_id": "EDGE4", "success": False, "error": "未知错误"},
        }
        groups = {"启动准备失败": "startup", "上传素材失败": "task", "状态恢复失败": "restore", "其他失败": "unknown"}
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(self.run_batch(temp, reports), 1)
            root = Path(temp) / "失败合集"
            all_failed = json.loads((root / "batch_status.json").read_text(encoding="utf-8"))
            self.assertEqual(all_failed["devices"], [reports[name] for name in groups.values()])
            self.assertEqual((all_failed["success_count"], all_failed["failed_count"],
                              all_failed["pending_count"]), (0, 4, 0))
            for category, name in groups.items():
                group = root / category
                category_summary = json.loads((group / "batch_status.json").read_text(encoding="utf-8"))
                self.assertEqual(category_summary["devices"], [reports[name]])
                self.assertEqual(category_summary["failed_names"], [name])
                self.assertEqual((category_summary["success_count"], category_summary["failed_count"],
                                  category_summary["pending_count"]), (0, 1, 0))
                self.assertEqual(sorted(path.name for path in group.iterdir()),
                                 [reports[name]["db_id"], "batch_status.json"])
                source = Path(temp) / "instances" / reports[name]["db_id"]
                copied = group / reports[name]["db_id"]
                self.assertEqual({path.relative_to(copied): path.read_bytes() for path in copied.rglob("*") if path.is_file()},
                                 {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()})
            self.assertFalse((root / "instances").exists())

    def test_flat_failure_causes_keep_root_index_and_original_records_and_bytes(self):
        reports = {
            "caption": {"name": "caption", "db_id": "EDGE1", "success": False, "error": "发布失败",
                        "steps": [{"step": "发布", "success": False, "message": "文案失败"}]},
            "uncertain": {"name": "uncertain", "db_id": "EDGE2", "success": False, "error": "发布失败",
                          "steps": [{"step": "发布", "success": False, "message": "页面失败"}],
                          "restore_error": "停机失败"},
            "upload": {"name": "upload", "db_id": "EDGE3", "success": False, "error": "上传失败",
                       "steps": [{"step": "上传素材", "success": False, "message": "文案失败"}]},
        }
        failures = {
            "caption": {"name": "caption", "db_id": "EDGE1", "stage": "fill_caption",
                        "error": "文案失败", "publish_failure_category": "文案异常", "submission_uncertain": False},
            "uncertain": {"name": "uncertain", "db_id": "EDGE2", "stage": "home",
                          "error": "页面失败", "publish_failure_category": "页面定位失败", "submission_uncertain": True},
        }
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(self.run_batch(temp, reports, failures=failures), 1)
            root = Path(temp) / "失败合集"
            summary = json.loads((root / "batch_status.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["devices"], list(reports.values()))
            self.assertEqual(summary["failed_names"], list(reports))
            for name, report in reports.items():
                group = root / {"caption": "文案异常", "uncertain": "发布结果待确认", "upload": "上传素材失败"}[name]
                copied = group / report["db_id"]
                source = Path(temp) / "instances" / report["db_id"]
                self.assertEqual({path.relative_to(copied): path.read_bytes() for path in copied.rglob("*") if path.is_file()},
                                 {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()})
                category_summary = json.loads((group / "batch_status.json").read_text(encoding="utf-8"))
                self.assertEqual(category_summary["devices"], [report])
                self.assertEqual(category_summary["failed_names"], [name])
                self.assertEqual(category_summary["failed_count"], 1)
            self.assertFalse((root / "任务执行失败").exists())

    def test_same_category_summary_isolated_and_overwritten_on_repeated_run(self):
        reports = {
            "first": {"name": "first", "db_id": "EDGE1", "success": False, "error": "准备失败",
                      "steps": [{"step": "准备及开机", "success": False}]},
            "second": {"name": "second", "db_id": "EDGE2", "success": False, "error": "准备失败",
                       "steps": [{"step": "准备及开机", "success": False}]},
        }
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(self.run_batch(temp, reports), 1)
            category_path = Path(temp) / "失败合集" / "启动准备失败" / "batch_status.json"
            first_summary = json.loads(category_path.read_text(encoding="utf-8"))
            self.assertEqual(first_summary["devices"], list(reports.values()))
            self.assertEqual(first_summary["failed_names"], list(reports))
            self.assertEqual((first_summary["success_count"], first_summary["failed_count"],
                              first_summary["pending_count"]), (0, 2, 0))

            reports["first"]["error"] = "再次准备失败"
            self.assertEqual(self.run_batch(temp, reports), 1)
            repeated = json.loads(category_path.read_text(encoding="utf-8"))
            self.assertEqual(repeated["devices"], list(reports.values()))
            self.assertEqual(repeated["devices"][0]["error"], "再次准备失败")
            self.assertEqual(len(list((category_path.parent / "EDGE1").glob("status.json"))), 1)

    def test_preflight_failure_writes_only_failed_summary_without_fake_instance(self):
        reports = {"bad": {"name": "bad", "db_id": "EDGE1", "success": False}}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, "预检失败"):
                self.run_batch(temp, reports, preflight_error=ValueError("预检失败"))
            job = Path(temp)
            original = json.loads((job / "batch_status.json").read_text(encoding="utf-8"))
            copied = json.loads((job / "失败合集" / "batch_status.json").read_text(encoding="utf-8"))
            self.assertEqual(copied["devices"], original["devices"])
            self.assertEqual(copied["failed_names"], ["bad"])
            self.assertFalse((job / "失败合集" / "instances").exists())
            category = json.loads((job / "失败合集" / "预检失败" / "batch_status.json").read_text(encoding="utf-8"))
            self.assertEqual(category, copied)

    def test_creation_failure_without_instance_is_in_collection_summary(self):
        reports = {"bad": {"name": "bad", "success": False, "error": "创建失败"}}
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(self.run_batch(temp, reports, creating=True), 1)
            summary = json.loads((Path(temp) / "失败合集" / "batch_status.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["devices"], [{"name": "bad", "error": "创建失败", "success": False, "stage": "创建"}])
            self.assertFalse((Path(temp) / "失败合集" / "instances").exists())
            category = json.loads((Path(temp) / "失败合集" / "创建失败" / "batch_status.json").read_text(encoding="utf-8"))
            self.assertEqual(category, summary)

    def test_copy_error_is_reported_without_changing_original_failure(self):
        reports = {"bad": {"name": "bad", "db_id": "EDGE1", "success": False, "error": "原始发布失败"}}
        with tempfile.TemporaryDirectory() as temp, patch.object(pipeline, "copy_failed_instance", side_effect=OSError("复制被拒绝")):
            self.assertEqual(self.run_batch(temp, reports), 1)
            job = Path(temp)
            summary = json.loads((job / "batch_status.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["devices"], [reports["bad"]])
            self.assertIn("复制被拒绝", summary["failure_collection_errors"]["bad"])
            self.assertFalse(summary["success"])
            collection = json.loads((job / "失败合集" / "batch_status.json").read_text(encoding="utf-8"))
            self.assertEqual(collection["devices"], [reports["bad"]])
            self.assertEqual(json.loads((job / "instances" / "EDGE1" / "status.json").read_text(encoding="utf-8")), reports["bad"])

    def test_collection_summary_write_error_does_not_mask_original_failure(self):
        reports = {"bad": {"name": "bad", "db_id": "EDGE1", "success": False, "error": "原始失败"}}
        save = pipeline.save_json
        def write(path, data):
            if Path(path).parent.name == "失败合集":
                raise OSError("合集汇总不可写")
            return save(path, data)
        with tempfile.TemporaryDirectory() as temp, patch.object(pipeline, "save_json", side_effect=write):
            self.assertEqual(self.run_batch(temp, reports), 1)
            summary = json.loads((Path(temp) / "batch_status.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["devices"], [reports["bad"]])
            self.assertEqual(summary["failure_collection_errors"]["batch_status"], "合集汇总不可写")

    def test_unfinished_and_successful_records_are_not_copied(self):
        with tempfile.TemporaryDirectory() as temp:
            job = Path(temp)
            source = job / "instances" / "EDGE1"
            source.mkdir(parents=True)
            (source / "status.json").write_text('{"success": false}', encoding="utf-8")
            for result in ({"db_id": "EDGE1"}, {"db_id": "EDGE1", "success": None},
                           {"db_id": "EDGE1", "success": True},
                           {"db_id": "EDGE1", "cancelled": True}):
                with self.subTest(result=result):
                    pipeline.copy_failed_instance(job, result)
                    self.assertFalse((job / "失败合集").exists())


if __name__ == "__main__":
    unittest.main()
