"""检查已有云机是否具备发布条件。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from upload_materials import (
    ALLOWED_EXTENSIONS, DEFAULT_DESTINATION, ROOT, ProxySetup, normalize_destination,
    parse_device_list, read_json, remote_files, resolve_config_paths, resolve_instances,
)
import requests

sys.path.insert(0, str(ROOT / "阶段6-TikTok自动登录"))
sys.path.insert(0, str(ROOT / "阶段9-脚本开发与集成"))
from agent_bridge import DEFAULT_DB, open_queue, record
from auto_login import labels, login_entry_page, notification_permission, page_kind
from check_vmos_connection import poll_readback
from control_api import ControlAPI


STAGE_ERRORS = {
    "android_ready": "Android 就绪未确认",
    "media_check": "云机素材目录或素材数量未确认",
    "tiktok_home": "TikTok 首页未确认，请检查登录状态或弹窗",
    "tiktok_network": "云机未确认可访问 TikTok 网页",
}


class PreflightError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def check_media(setup, db_id, destination, count):
    files = remote_files(setup.session, setup.control_base(db_id), destination)
    if files is None:
        raise PreflightError("media_list_unavailable", "云机素材目录读取失败")
    available = sum(item.get("is_file") is True and type(item.get("size")) is int
                    and item["size"] > 0 and Path(item["name"]).suffix.lower() in ALLOWED_EXTENSIONS
                    for item in files)
    if available < count:
        raise PreflightError("media_insufficient", f"云机素材不足，找到 {available} 个，需要 {count} 个")
    return available


def check_tiktok_home(ui, package):
    def inspect(tree):
        if notification_permission(tree):
            return "notification_permission"
        if package not in {node.get("package") for node in tree.iter("node")}:
            return None
        state = page_kind(tree)
        if state != "unknown":
            return state
        if login_entry_page(tree, package):
            return "login_required"
        names = {label.casefold() for label in labels(tree)}
        if any(tabs <= names for tabs in ({"home", "create", "profile"}, {"inicio", "crear", "perfil"})):
            return "home"
        return None

    def wait_for_page():
        state = inspect(ui.dump())
        if state is None:
            raise ValueError("TikTok 首页未就绪")
        return state

    tree = ui.dump()
    state = inspect(tree)
    if state is None:
        if package not in {node.get("package") for node in tree.iter("node")}:
            try:
                ui.call("activity/start", {"package_name": package})
            except (requests.RequestException, ValueError):
                pass  # 启动响应不明确时只回查页面。
        state = poll_readback(wait_for_page, lambda _: None, "TikTok 首页", timeout=30, interval=2, attempts=8)
    if state != "home":
        prompts = {"notification_permission": "TikTok 有通知权限弹窗", "login_required": "TikTok 需要登录",
                   "captcha_required": "TikTok 要求人机验证", "rate_limited": "TikTok 显示操作频率限制",
                   "app_unavailable": "TikTok 显示网络或服务异常", "login_request_failed": "TikTok 显示网络或登录异常"}
        raise PreflightError(state, prompts.get(state, STAGE_ERRORS["tiktok_home"]))


def preflight_device(host, name, target, package, destination, count, db_path):
    task_id = f"publish:{name[:55]}:{uuid4().hex}"
    stage = "android_ready"
    db_id = target["db_id"]
    with closing(open_queue(db_path)) as db:
        record(db, "start", task_id, stage=stage)
        try:
            if target["state"] != "running":
                raise PreflightError("device_stopped", "云机未开机")
            setup = ProxySetup(host)
            with closing(setup.session):
                setup.wait_android_ready(db_id, wait_time=30)
                stage = "tiktok_home"
                record(db, "progress", task_id, stage=stage)
                ui = ControlAPI(host, db_id, proxy=setup)
                with closing(ui.session):
                    check_tiktok_home(ui, package)
                stage = "tiktok_network"
                record(db, "progress", task_id, stage=stage)
                setup.cloud_http(db_id, "https://www.tiktok.com/", timeout=10)
                stage = "media_check"
                record(db, "progress", task_id, stage=stage)
                available = check_media(setup, db_id, destination, count)
        except (ValueError, OSError, requests.RequestException) as error:
            code = error.code if isinstance(error, PreflightError) else stage + "_unconfirmed"
            message = str(error) if isinstance(error, PreflightError) else STAGE_ERRORS[stage]
            record(db, "fail", task_id, reason=code, summary=message)
            return name, False, message
        record(db, "finish", task_id)
        return name, True, f"预检通过，目录内有 {available} 个素材"


def live_batch(args):
    _, config_path, _, host_ip = resolve_config_paths(args.host, None)
    config = read_json(config_path)
    if config.get("vmos", {}).get("host_ip") != host_ip or config["vmos"].get("port") != 18182:
        raise ValueError("主配置中的 VMOS 地址或端口无效")
    host = f"http://{host_ip}:18182"
    package = config.get("tiktok", {}).get("package_name") or "com.zhiliaoapp.musically"
    setup = ProxySetup(host)
    with closing(setup.session):
        instances = setup.device.list_instances()
    live_names = [item.get("user_name") or item.get("name") for item in instances.values()]
    names = parse_device_list(args.devices, set(live_names))
    targets = resolve_instances(host, names, instances=instances)
    return host, package, names, targets


def run(args):
    if args.workers < 1 or args.count < 1:
        raise ValueError("--workers 和 --count 必须为正整数")
    destination = normalize_destination(args.destination)
    host, package, names, targets = live_batch(args)
    with ThreadPoolExecutor(max_workers=min(args.workers, len(names))) as executor:
        results = list(executor.map(
            lambda name: preflight_device(host, name, targets[name], package, destination, args.count, args.db),
            names))
    for name, _, message in results:
        print(f"{name}：{message}")
    return 0 if all(ok for _, ok, _ in results) else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preflight", action="store_true", required=True, help="执行发布预检")
    parser.add_argument("--host", help="VMOS 主机 IPv4")
    parser.add_argument("--devices", type=Path, required=True, help="每行一个实时云机名")
    parser.add_argument("--workers", type=int, default=1, help="同时预检的云机数量，默认 1")
    parser.add_argument("--count", type=int, default=1, help="每台云机所需素材数量下限，默认 1")
    parser.add_argument("--destination", default=DEFAULT_DESTINATION, help="云机素材目录")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="与 Agent 监控共用的数据库")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (ValueError, OSError, sqlite3.Error) as error:
        message = type(error).__name__ if isinstance(error, requests.RequestException) else str(error)
        parser.exit(1, f"发布预检未完成：{message}\n")


if __name__ == "__main__":
    sys.exit(main())
