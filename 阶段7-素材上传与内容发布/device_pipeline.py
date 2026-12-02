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
from publish_batch import DEFAULT_DB, process_device, verify_sources
from publish_media import PHOTO_EXTENSIONS, STAGING, clear_album, prepare_photo_queue, require_queued_photos, shell
from publish_preflight import ControlAPI
from upload_materials import (
    DEFAULT_DESTINATION, ProxySetup, archive_file, plan_pool_uploads, read_json,
    resolve_instances, save_json, upload_device, validate_remote_names,
)


STEPS = ("创建", "初始化", "设置代理", "设置地区", "安装TK", "清空相册", "上传素材", "发布作品", "发布")
PROXY_OPERATIONS = {"初始化": "initialize_existing", "设置代理": "proxy", "设置地区": "region"}
TRANSFER_TIMEOUT = 600
TASK_ERRORS = (ValueError, OSError, sqlite3.Error)


def error_message(error):
    return type(error).__name__ if isinstance(error, requests.RequestException) else str(error)


def plan_media(args, steps):
    grouped = {name: {} for name in args.names}
    excluded = set()
    curl = None
    staged_for_publish = "发布作品" in steps
    for index, step in enumerate(steps, 1):
        if step not in ("上传素材", "发布"):
            continue
        curl = curl or shutil.which("curl.exe") or shutil.which("curl")
        if not curl:
            raise ValueError("找不到 curl")
        options = {"extensions": PHOTO_EXTENSIONS} if staged_for_publish or step == "发布" else {}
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


def execute_step(batch, setup, name, target, index, step, already_clear):
    db_id = target["db_id"]
    proxy = batch.proxies.get(batch.bindings.get(name))
    if step == "清空相册":
        ui = ControlAPI(batch.host, db_id, proxy=setup)
        with closing(ui.session):
            clear_album(ui)
        return "相册已清空并核验"
    if step == "上传素材":
        destination = STAGING if batch.publish_upload is not None else DEFAULT_DESTINATION
        ui = ControlAPI(batch.host, db_id, proxy=setup)
        with closing(ui.session):
            if destination == STAGING:
                prepare_photo_queue(ui)
                require_queued_photos(ui, [])
            else:
                shell(ui, f"mkdir -p {destination}")
        return transfer_media(batch, name, target, batch.media[name][index],
                              setup.output_dir / "upload_status.json", destination)
    if step in ("发布", "发布作品"):
        preuploaded = step == "发布作品"
        assets = batch.media[name][batch.publish_upload if preuploaded else index]
        _, success, message = process_device(batch.publish_args, batch.host, batch.package, name,
                                             target, assets, batch.curl, album_already_clear=already_clear,
                                             preuploaded=preuploaded)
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


def run_device(batch, name, target):
    db_id = target["db_id"]
    directory = batch.job / "instances" / db_id
    report_path = directory / "status.json"
    report = {"name": name, "db_id": db_id, "original_state": target["state"],
              "steps": [], "success": False}
    setup = ProxySetup(batch.host, output_dir=directory, mapping_path=batch.mapping)
    log = setup.log
    setup.log = setup.device.log = lambda message: log(f"{name}：{message}")
    started = False
    stage = "准备及开机"
    save_json(report_path, report)
    with closing(setup.session):
        try:
            for assets in batch.media[name].values():
                verify_sources(assets)
            if current_target(setup, name, db_id) != target:
                raise ValueError("云机开机状态已变化")
            if target["state"] == "stopped":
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
            for index, stage in enumerate(batch.steps, 1):
                setup.output_dir = directory / f"{index:02d}-{stage}"
                current = current_target(setup, name, db_id)
                if current["state"] != "running":
                    raise ValueError("云机未运行")
                setup.control_bases.clear()
                setup.log(f"开始 {stage}")
                already_clear = index > 1 and batch.steps[index - 2] == "清空相册"
                message = execute_step(batch, setup, name, current, index, stage, already_clear)
                report["steps"].append({"step": stage, "success": True, "message": message})
                save_json(report_path, report)
                setup.log(f"{stage}：{message}")
        except TASK_ERRORS as error:
            report["steps"].append({"step": stage, "success": False, "message": error_message(error)})
            report["error"] = f"{stage}：{error_message(error)}"
            setup.log(report["error"])
        finally:
            try:
                report["final_state"] = restore_device(setup, batch, name, target, started)
            except TASK_ERRORS as error:
                report["restore_error"] = error_message(error)
                setup.log(f"恢复状态失败：{report['restore_error']}")
            report["success"] = "error" not in report and "restore_error" not in report
            save_json(report_path, report)
    return report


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
    publish_upload = steps.index("上传素材") + 1 if "发布作品" in steps else None
    logs = ROOT / "日志" / args.host
    logs.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(host=host, main=main, steps=steps, bindings=bindings, proxies=proxies,
                           apk=apk, publish_upload=publish_upload,
                           package=main.get("tiktok", {}).get("package_name") or "com.zhiliaoapp.musically",
                           mapping=ROOT / "数据" / args.host / "device_mapping.json",
                           job=Path(tempfile.mkdtemp(prefix="pipeline-", dir=logs)),
                           publish_args=SimpleNamespace(db=DEFAULT_DB, timeout=TRANSFER_TIMEOUT,
                                                        caption=args.caption,
                                                        publish=(not args.preview if publish_upload else args.publish)))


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


def run(args):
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

    def save_summary():
        failed = [name for name in args.names if name in results and not results[name]["success"]]
        pending = [name for name in args.names if name not in results]
        save_json(batch.job / "batch_status.json", {"steps": args.steps, "success": not (failed or pending),
                  "failed_names": failed, "pending_names": pending,
                  "devices": [results[name] for name in args.names if name in results]})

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
                    results[name] = {"name": name, "success": False, "error": error_message(error)}
                save_summary()
    succeeded = sum(result["success"] for result in results.values())
    print(f"批量任务结束：{succeeded}/{len(args.names)} 台完成。结果目录：{batch.job}", flush=True)
    return 0 if succeeded == len(args.names) else 1
