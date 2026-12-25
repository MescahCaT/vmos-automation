"""在一次开机中按顺序执行单台云机的步骤。"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import tempfile
from types import SimpleNamespace

import requests

from 创建云机 import (
    MAPPING_LOCK, ROOT, TikTokInstaller, check_apk, configure_region, create,
    host_directory, initialize_existing, load_resources, prepare_device_mapping,
    poll_readback, runtime_bindings, save_live_inventory, select_live_devices,
)
from publish_batch import DEFAULT_DB, process_device, read_caption, verify_sources
from public_verification import check_browser
from publish_diagnostics import PUBLISH_FAILURE_CATEGORIES, classify_publish_failure, error_message, save_failure
from publish_media import PHOTO_EXTENSIONS, clear_album, shell
from publish_preflight import ControlAPI
from upload_materials import (
    DEFAULT_DESTINATION, ProxySetup, archive_file, plan_pool_uploads, read_json,
    resolve_instances, save_json, upload_device, validate_remote_names,
)


STEPS = ("创建", "初始化", "设置代理", "设置地区", "安装TK", "清空相册", "上传素材", "发布作品", "发布")
PROXY_OPERATIONS = {"初始化": "initialize_existing", "设置代理": "proxy", "设置地区": "region"}
TRANSFER_TIMEOUT = 600
TASK_ERRORS = (ValueError, OSError, sqlite3.Error)
RETRYABLE_PUBLISH_FAILURES = {"页面定位失败", "闪退恢复失败", "弹窗阻挡", "音乐异常", "文案异常"}


def plan_media(args, steps):
    grouped = {name: {} for name in args.names}
    excluded = set()
    curl = None
    staged_for_publish = "发布作品" in steps
    for index, step in enumerate(steps, 1):
        if step != "上传素材":
            continue
        curl = curl or shutil.which("curl.exe") or shutil.which("curl")
        if not curl:
            raise ValueError("找不到 curl")
        options = {"extensions": PHOTO_EXTENSIONS} if staged_for_publish else {}
        assets, _ = plan_pool_uploads(args.pool, args.names, args.count, excluded=excluded, **options)
        validate_remote_names(assets)
        for asset in assets:
            grouped[asset["device"]].setdefault(index, []).append(asset)
            excluded.add(asset["path"])
    return curl, grouped


def current_target(setup, name, expected_id):
    instances = setup.device.list_instances()
    target = resolve_instances(setup.host, [name], instances=instances)[name]
    if target["db_id"] != expected_id:
        raise ValueError("云机名称对应的实例已变化")
    return target


def transfer_media(batch, name, target, assets, report_path, destination):
    report = upload_device(batch.host, batch.curl, name, target, assets, destination,
                           TRANSFER_TIMEOUT, report_path, manage_state=False)
    errors = []
    for asset, entry in zip(assets, report["uploads"]):
        if not entry["success"]:
            errors.append(f"{entry['file']}：{entry.get('error') or '上传未确认'}")
            continue
        try:
            verify_sources([asset])
            entry["archive"] = archive_file(asset["path"])
            if entry["archive"].get("success") is not True:
                raise ValueError("素材归档未确认")
        except TASK_ERRORS as error:
            entry["archive"] = {"success": False, "error": error_message(error)}
            errors.append(f"{entry['file']} 归档失败：{error_message(error)}")
    report["success"] = report["success"] and not errors
    save_json(report_path, report)
    if not report["success"]:
        raise ValueError("；".join(errors) or report.get("error") or "上传结果未确认")
    return f"已上传并归档 {len(assets)} 个素材"


def execute_step(batch, setup, name, target, index, step, on_submission_pending):
    db_id = target["db_id"]
    proxy = batch.proxies.get(batch.bindings.get(name))
    if step == "清空相册":
        ui = ControlAPI(batch.host, db_id, proxy=setup)
        with closing(ui.session):
            clear_album(ui)
        return "相册已清空并核验"
    if step == "上传素材":
        destination = DEFAULT_DESTINATION
        ui = ControlAPI(batch.host, db_id, proxy=setup)
        with closing(ui.session):
            shell(ui, f"mkdir -p {destination}")
        return transfer_media(batch, name, target, batch.media[name][index],
                              setup.output_dir / "upload_status.json", destination)
    if step in ("发布", "发布作品"):
        _, success, message = process_device(batch.publish_args, batch.host, batch.package, name,
                                             target, output_dir=setup.output_dir,
                                             on_submission_pending=on_submission_pending)
        if not success:
            raise ValueError(message)
        return message
    if step == "设置代理":
        result = setup.run(db_id, proxy, batch.main["proxy"], start_stopped=False,
                           restore_state=False, sync_system=False, check_network=False)
    elif step == "设置地区":
        result = {}
        configure_region(setup, db_id, proxy, "running", result)
    else:
        installer = TikTokInstaller(batch.host, output_dir=setup.output_dir, package_name=batch.package)
        with closing(installer.session):
            if step == "初始化":
                result = initialize_existing(setup, installer, db_id, proxy, batch.main, batch.apk, "running")
                save_json(setup.output_dir / "initialization_status.json", result)
            else:
                result = installer.install_from_local(batch.apk["path"], [db_id], verify=True,
                                                      start_stopped=False, restore_state=False)
                installed = result.get("devices", {}).get(db_id, {})
                if installed.get("package_verified") is not True:
                    raise ValueError(installed.get("error") or "TikTok 安装包名未确认")
    if result.get("success") is not True:
        raise ValueError(result.get("error") or ("地区请求未全部受理" if step == "设置地区" else "操作未确认"))
    return "请求已受理（地区未回查）" if step == "设置地区" else "完成"


def restore_device(setup, batch, name, target, started):
    db_id = target["db_id"]
    # 启动结果不明时可处于过渡状态，只核对身份，交由恢复逻辑等待。
    instance = select_live_devices(setup.device.list_instances().values(), [name])[0][1]
    if instance["db_id"] != db_id:
        raise ValueError("恢复前云机身份已变化")
    if started:
        report = setup.device.restore_stopped([db_id])
        state = report.get("states", {}).get(db_id)
        if report.get("success") is not True or state != "stopped":
            raise ValueError(report.get("error") or "恢复停机未确认")
    else:
        state = instance.get("state") or instance.get("status")
        if state != target["state"]:
            raise ValueError(f"云机最终状态变为 {state}")
    if batch.bindings:
        with MAPPING_LOCK:
            mapping = read_json(batch.mapping)
            entry = mapping.get("devices", {}).get(db_id)
            if mapping.get("host") != batch.host or not entry or entry.get("name") != name:
                raise ValueError("设备映射主机或目标已变化")
            entry["state"] = state
            save_json(batch.mapping, mapping)
    return state


def read_failure(path, name, db_id):
    try:
        report = read_json(path)
    except (OSError, ValueError):
        return {}
    if not isinstance(report, dict) or report.get("name") != name or report.get("db_id") != db_id:
        return {}
    report["report_path"] = str(path)
    return report


def retry_block_reason(stage, error, failure, *, step_started):
    if stage in ("发布", "发布作品"):
        category = classify_publish_failure(failure.get("stage"), failure.get("error") or error_message(error),
                                            failure.get("submission_uncertain"))
        if not failure or failure.get("submission_uncertain") is not False or category not in RETRYABLE_PUBLISH_FAILURES:
            return "发布未确认可安全重试，保留提交保护记录"
    if stage == "上传素材" and step_started:
        return "上传或归档结果可能已生效，停止自动重传"
    if any(text in error_message(error) for text in ("身份", "实例已变化", "名称对应", "云机开机状态已变化",
                                                    "素材", "参数", "无效", "不存在")):
        return "身份、素材或参数错误需要处理后再执行"
    return None


def run_device(batch, name, target):
    db_id = target["db_id"]
    directory = batch.job / "instances" / db_id
    report_path = directory / "status.json"
    max_retries = getattr(batch, "max_retries", 2) if getattr(batch, "retry_failed", False) else 0
    report = {"name": name, "db_id": db_id, "original_state": target["state"],
              "steps": [], "attempts": [], "max_retries": max_retries, "success": False}

    def set_submission_pending(pending):
        # 点击前即保护云机，异常退出时也不依赖失败现场写入成功。
        report["submission_uncertain"] = pending

    setup = ProxySetup(batch.host, output_dir=directory, mapping_path=batch.mapping)
    log = setup.log
    setup.log = setup.device.log = lambda message: log(f"{name}：{message}")
    started = False
    failure = None
    stage = "准备及开机"
    save_json(report_path, report)
    with closing(setup.session):
        try:
            setup.output_dir = directory / "attempt-01" / "00-准备及开机"
            for assets in batch.media[name].values():
                verify_sources(assets)
            prepared, next_step = False, 0
            for attempt in range(1, max_retries + 2):
                setup.output_dir = directory / f"attempt-{attempt:02d}" / "00-准备及开机"
                step_started = False
                try:
                    if not prepared:
                        stage = "准备及开机"
                        if current_target(setup, name, db_id) != target and attempt == 1 and not started:
                            raise ValueError("云机开机状态已变化")
                        if target["state"] == "stopped" and not started:
                            started = True
                            try:
                                response = setup.device.post_action("run", [db_id])
                                if str(response.get("code")) != "200":
                                    raise ValueError("启动响应未确认")
                            except (ValueError, requests.RequestException):
                                setup.log("启动响应未确认，回查就绪状态")
                        if setup.device.wait_ready([db_id]) != [db_id]:
                            raise ValueError("ROM 未就绪")
                        setup.wait_android_ready(db_id)
                        prepared = True
                    while next_step < len(batch.steps):
                        index, stage = next_step + 1, batch.steps[next_step]
                        setup.output_dir = directory / f"attempt-{attempt:02d}" / f"{index:02d}-{stage}"
                        step_started = False
                        current = current_target(setup, name, db_id)
                        if current["state"] != "running":
                            raise ValueError("云机未运行")
                        setup.control_bases.clear()
                        setup.log(f"第{attempt}次执行 {stage}")
                        step_started = True
                        message = execute_step(batch, setup, name, current, index, stage, set_submission_pending)
                        report["steps"].append({"step": stage, "success": True, "message": message,
                                                "attempt": attempt})
                        next_step += 1
                        save_json(report_path, report)
                        setup.log(f"{stage}：{message}")
                    report["attempts"].append({"attempt": attempt, "success": True})
                    break
                except TASK_ERRORS as error:
                    failure = save_task_failure(setup, batch, name, db_id, stage, error, step_started=step_started)
                    if report.get("submission_uncertain"):
                        failure["submission_uncertain"] = True
                    elif failure.get("submission_uncertain") is True:
                        set_submission_pending(True)
                    entry = {"attempt": attempt, "step": stage, "success": False,
                             "message": error_message(error), "failure_report": failure.get("report_path")}
                    if "diagnostics_error" in failure:
                        entry["diagnostics_error"] = failure["diagnostics_error"]
                    report["attempts"].append(entry)
                    blocked = retry_block_reason(stage, error, failure, step_started=step_started)
                    if attempt > max_retries or blocked:
                        report["retry_stop_reason"] = blocked or "已达到最大重新执行次数"
                        raise
                    prepared = False
                    setup.control_bases.clear()
                    save_json(report_path, report)
                    setup.log(f"{stage}失败，准备第{attempt + 1}次执行")
        except TASK_ERRORS as error:
            report["steps"].append({"step": stage, "success": False, "message": error_message(error)})
            report["error"] = f"{stage}：{error_message(error)}"
            failure = failure or save_task_failure(setup, batch, name, db_id, stage, error)
            if not report["attempts"]:
                report["attempts"].append({"attempt": 1, "step": stage, "success": False,
                                           "message": error_message(error), "failure_report": failure.get("report_path")})
            if "diagnostics_error" in failure:
                report["diagnostics_error"] = failure["diagnostics_error"]
            if failure.get("report_path"):
                report["failure_report"] = failure["report_path"]
            setup.log(report["error"])
        finally:
            try:
                report["final_state"] = restore_device(setup, batch, name, target, started)
            except TASK_ERRORS as error:
                report["restore_error"] = error_message(error)
                setup.output_dir = directory / "restore-failure"
                failure = save_task_failure(setup, batch, name, db_id, "恢复云机状态", error)
                if "diagnostics_error" in failure:
                    report["restore_diagnostics_error"] = failure["diagnostics_error"]
                else:
                    report["restore_failure_report"] = failure["report_path"]
                setup.log(f"恢复状态失败：{report['restore_error']}")
            report["success"] = (not report.get("submission_uncertain")
                                 and "error" not in report and "restore_error" not in report)
            save_json(report_path, report)
    return report


def save_task_failure(setup, batch, name, db_id, stage, error, *, step_started=False):
    failure = read_failure(setup.output_dir / "failure.json", name, db_id)
    if failure:
        return failure
    publish_args = getattr(batch, "publish_args", None)
    uncertain = step_started and stage in ("发布", "发布作品") and getattr(publish_args, "publish", True)
    try:
        ui = ControlAPI(batch.host, db_id, proxy=setup)
        with closing(ui.session):
            return save_failure(ui, setup.output_dir, host=batch.host, name=name,
                                db_id=db_id, stage=stage, error=error,
                                submission_uncertain=uncertain)
    except TASK_ERRORS as capture_error:
        return {"name": name, "db_id": db_id, "stage": stage, "error": error_message(error),
                "submission_uncertain": uncertain,
                "diagnostics_error": error_message(capture_error)}


def prepare_batch(args, steps):
    profile = host_directory(args.host)
    main_path = profile / "config.json"
    main = read_json(main_path)
    if main.get("vmos", {}).get("host_ip") != args.host or main["vmos"].get("port") != 18182:
        raise ValueError("主配置中的 VMOS 地址或端口无效")
    host = f"http://{args.host}:18182"
    bindings, proxies = {}, {}
    operation = next((mode for step, mode in PROXY_OPERATIONS.items() if step in steps), None)
    if operation:
        bindings = runtime_bindings(args.names, args.bindings)
        _, _, proxies = load_resources({"host_ip": args.host}, args.names, args.bindings,
                                      operation, main_path, profile / "proxy_list.json", bindings_override=bindings,
                                      with_region="设置地区" in steps)
    apk = check_apk(main["tiktok"], ROOT) if {"初始化", "安装TK"}.intersection(steps) else None
    logs = ROOT / "日志" / args.host
    logs.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(host=host, main=main, steps=steps, bindings=bindings, proxies=proxies,
                           apk=apk, retry_failed=getattr(args, "retry_failed", False),
                           max_retries=getattr(args, "max_retries", 2),
                           package=main.get("tiktok", {}).get("package_name") or "com.zhiliaoapp.musically",
                           mapping=ROOT / "数据" / args.host / "device_mapping.json",
                           job=Path(tempfile.mkdtemp(prefix="pipeline-", dir=logs)),
                           publish_args=SimpleNamespace(db=DEFAULT_DB,
                                                        verify_public=getattr(args, "verify_public", False),
                                                        caption=read_caption(args.caption, getattr(args, "caption_file", None)),
                                                        publish=not args.preview))


def batch_targets(batch, names, created_ids):
    if not names:
        return {}
    reader = TikTokInstaller(batch.host)
    with closing(reader.session):
        def inspect():
            instances = reader.list_instances()
            select_live_devices(instances.values(), names)
            targets = resolve_instances(batch.host, names, instances=instances)
            if any(targets[name]["db_id"] != db_id for name, db_id in created_ids.items()):
                raise ValueError("创建后的实时云机身份与创建结果不一致")
            return instances, targets

        instances, targets = poll_readback(inspect, reader.log, "创建后的云机身份回查", timeout=30) if created_ids else inspect()
    save_live_inventory(batch.main["vmos"]["host_ip"], instances.values())
    if batch.bindings:
        devices = [{"user_name": name, "db_id": target["db_id"]} for name, target in targets.items()]
        _, failures = prepare_device_mapping(batch.host, batch.mapping, batch.job, devices, instances.values())
        if failures:
            raise ValueError("无法确认云机与设备映射的对应关系")
    return targets


def failure_category(result):
    failed_steps = [step.get("step") for step in result.get("steps", []) if step.get("success") is False]
    stage = failed_steps[0] if failed_steps else result.get("stage")
    if stage in ("名单预检", "素材预检"):
        return "预检失败"
    if stage == "创建":
        return "创建失败"
    if stage == "准备及开机":
        return "启动准备失败"
    if stage in STEPS:
        return "任务执行失败"
    if not failed_steps and not result.get("error") and result.get("restore_error"):
        return "状态恢复失败"
    return "其他失败"


def failure_directory(job, result):
    category = Path(failure_category(result))
    failed = next(((index, step) for index, step in enumerate(result.get("steps", []), 1)
                   if step.get("success") is False), None)
    if failed is None or failed[1].get("step") not in ("发布", "发布作品"):
        return Path(f"{failed[1]['step']}失败") if failed and failed[1].get("step") in STEPS else category
    index, step = failed
    details = {}
    db_id = result.get("db_id")
    if isinstance(db_id, str) and Path(db_id).name == db_id:
        instance = job / "instances" / db_id
        path = Path(result["failure_report"]) if result.get("failure_report") else (
            instance / f"{index:02d}-{step['step']}" / "failure.json")
        if path.resolve().is_relative_to((job / "instances").resolve()):
            details = read_failure(path, result.get("name"), db_id)
    if result.get("submission_uncertain") or details.get("submission_uncertain") is True:
        reason = "发布结果待确认"
    elif (isinstance(details.get("publish_failure_category"), str)
          and details["publish_failure_category"] in PUBLISH_FAILURE_CATEGORIES):
        reason = details["publish_failure_category"]
    else:
        reason = classify_publish_failure(details.get("stage"),
                                          details.get("error") or step.get("message") or result.get("error", ""))
    return Path(reason)


def copy_failed_instance(job, result):
    if result.get("success") is not False or not result.get("db_id"):
        return
    source = job / "instances" / result["db_id"]
    if source.is_dir():
        shutil.copytree(source, job / "失败合集" / failure_directory(job, result) / source.name,
                        dirs_exist_ok=True)


def run(args):
    if getattr(args, "verify_public", False):
        check_browser()
    creating = args.steps[0] == "创建"
    steps = args.steps[1:] if creating else args.steps
    if not steps:
        return create(args.config, selected_names=args.names, create_only=True, host=args.host)
    batch = prepare_batch(args, steps)
    print(f"批量任务结果：{batch.job}", flush=True)
    created_ids, results = {}, {}
    if creating:
        batch.curl, batch.media = plan_media(args, steps)
        creation = create(args.config, selected_names=args.names, create_only=True, host=args.host,
                          return_creation_summary=True)
        created_ids = {item["user_name"]: item["db_id"] for item in creation["devices"]}
        results = {item["name"]: {**item, "success": False, "stage": "创建"}
                   for item in creation["creation_failures"]}
    names = [name for name in args.names if name not in results]
    collected, collection_errors = set(), {}

    def save_summary():
        failed = [name for name in args.names if name in results and not results[name]["success"]]
        pending = [name for name in args.names if name not in results]

        def make_summary(selected, pending_names=()):
            devices = [results[name] for name in selected if name in results]
            failed_names = [item["name"] for item in devices if not item["success"]]
            pending_names = list(pending_names)
            return {"steps": args.steps, "success": not (failed_names or pending_names),
                    "success_count": sum(item["success"] is True for item in devices),
                    "failed_count": len(failed_names), "pending_count": len(pending_names),
                    "failed_names": failed_names, "pending_names": pending_names,
                    "devices": devices}

        summary = make_summary(args.names, pending)
        for name in failed:
            if name not in collected:
                try:
                    copy_failed_instance(batch.job, results[name])
                except OSError as error:
                    collection_errors[name] = error_message(error)
                collected.add(name)
        if failed:
            failure_summary = make_summary(failed)
            try:
                save_json(batch.job / "失败合集" / "batch_status.json", failure_summary)
            except OSError as error:
                collection_errors["batch_status"] = error_message(error)
            categories = {}
            for name in failed:
                category = failure_directory(batch.job, results[name])
                categories.setdefault(category, []).append(name)
            for category, category_names in categories.items():
                try:
                    save_json(batch.job / "失败合集" / category / "batch_status.json",
                              make_summary(category_names))
                except OSError as error:
                    collection_errors[f"{category}/batch_status.json"] = error_message(error)
        if collection_errors:
            summary["failure_collection_errors"] = collection_errors
        save_json(batch.job / "batch_status.json", summary)

    save_summary()
    stage = "名单预检"
    try:
        targets = batch_targets(batch, names, created_ids)
        if names and not creating:
            stage = "素材预检"
            batch.curl, batch.media = plan_media(args, steps)
    except TASK_ERRORS as error:
        for name in names:
            results[name] = {"name": name, "success": False, "stage": stage, "error": error_message(error)}
        save_summary()
        raise
    if names:
        with ThreadPoolExecutor(max_workers=min(args.workers, len(names))) as executor:
            futures = {executor.submit(run_device, batch, name, targets[name]): name for name in names}
            for future in as_completed(futures):
                name = futures[future]
                try:
                    results[name] = future.result()
                except TASK_ERRORS as error:
                    results[name] = {"name": name, "db_id": targets[name]["db_id"],
                                     "success": False, "error": error_message(error)}
                save_summary()
    succeeded = sum(result["success"] for result in results.values())
    print(f"批量任务结束：{succeeded}/{len(args.names)} 台完成。结果目录：{batch.job}", flush=True)
    return 0 if succeeded == len(args.names) else 1
