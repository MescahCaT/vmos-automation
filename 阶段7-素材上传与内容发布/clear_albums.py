"""按实时云机名单批量清空相册。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sys

import requests

from publish_media import ALBUM_DIRS, clear_album
from publish_preflight import ControlAPI, ProxySetup, live_batch, resolve_instances


def check_target(setup, host, name, db_id):
    target = resolve_instances(host, [name], instances=setup.device.list_instances())[name]
    if target["db_id"] != db_id:
        raise ValueError("云机名称对应的实例已变化")
    return target["state"]


def error_message(error):
    return type(error).__name__ if isinstance(error, requests.RequestException) else str(error)


def clear_device(host, name, target):
    db_id = target["db_id"]
    setup = ProxySetup(host)
    started = False
    failures = []
    with closing(setup.session):
        try:
            state = check_target(setup, host, name, db_id)
            if state != target["state"]:
                raise ValueError("云机开机状态已变化")
            if state == "stopped":
                started = True
                try:
                    setup.device.post_action("run", [db_id])
                except (ValueError, requests.RequestException):
                    pass  # 启动响应不明时只回查，不重复启动。
                if setup.device.wait_ready([db_id], timeout=120) != [db_id]:
                    raise ValueError("云机未启动就绪")
            setup.wait_android_ready(db_id, wait_time=120 if started else 30)
            if check_target(setup, host, name, db_id) != "running":
                raise ValueError("清理前云机已停止运行")
            ui = ControlAPI(host, db_id, proxy=setup)
            with closing(ui.session):
                clear_album(ui)
        except (ValueError, OSError) as error:
            failures.append(error_message(error))
        finally:
            if started:
                try:
                    check_target(setup, host, name, db_id)
                    if not setup.device.restore_stopped([db_id], timeout=120)["success"]:
                        raise ValueError("未确认已停机")
                except (ValueError, OSError) as error:
                    failures.append("恢复停机失败：" + error_message(error))
    return name, failures


def run(args):
    if args.workers < 1:
        raise ValueError("--workers 必须为正整数")
    host, _, names, targets = live_batch(args)
    with ThreadPoolExecutor(max_workers=min(args.workers, len(names))) as executor:
        results = list(executor.map(lambda name: clear_device(host, name, targets[name]), names))
    succeeded = 0
    for name, failures in results:
        print(f"{name}：{'；'.join(failures) if failures else '相册已清空并核验'}")
        succeeded += not failures
    print(f"清空相册完成：{succeeded}/{len(names)} 台")
    return 0 if succeeded == len(names) else 1


def main(argv=None):
    directories = "、".join(f"/sdcard/{name}/" for name in ALBUM_DIRS)
    parser = argparse.ArgumentParser(description=f"清空指定云机的 {directories} 并核验相册")
    parser.add_argument("--host", required=True, help="VMOS 主机 IPv4")
    parser.add_argument("--devices", type=Path, required=True, help="每行一个实时云机名")
    parser.add_argument("--workers", type=int, default=1, help="同时处理的云机数，默认 1")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (ValueError, OSError) as error:
        parser.exit(1, f"清空相册未完成：{error_message(error)}\n")


if __name__ == "__main__":
    sys.exit(main())
