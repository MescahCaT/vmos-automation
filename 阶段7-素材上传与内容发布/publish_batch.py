"""按实时云机名单清空相册、上传图片并发布。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import sys
from uuid import uuid4

import requests

from publish_preflight import (
    ControlAPI, DEFAULT_DB, ProxySetup, check_tiktok_home, live_batch, notification_permission,
    open_queue, record, resolve_instances,
)
from publish_media import (
    PHOTO_EXTENSIONS, clear_album, expose_photo, remove_photo, require_album, require_queued_photos, stage_photos,
    wait_for,
)
from upload_materials import archive_file, file_sha256, plan_pool_uploads

NETWORK_URL = "https://www.tiktok.com/"
POST_CONFIRMATIONS = {"your post has been published", "posted successfully", "publicado correctamente", "发布成功"}
DESCRIPTION_HINTS = {"add description", "add a description", "añade una descripción", "agrega una descripción",
                     "añadir descripción", "agregar descripción", "添加描述", "添加作品描述"}


def nodes(tree, package, resource_id):
    return [node for node in tree.iter("node") if node.get("package") == package
            and node.get("resource-id") == f"{package}:id/{resource_id}"]


def button(tree, package, resource_id, label=None):
    matches = [node for node in nodes(tree, package, resource_id) if node.get("clickable") == "true"
               and node.get("enabled") == "true" and (label is None or node.get("text") == label)]
    if len(matches) != 1:
        raise ValueError("未找到唯一可点击的预期控件")
    return matches[0]


def page_button(ui, package, resource_id, step, label=None):
    return wait_for(lambda: button(ui.dump(), package, resource_id, label), step)


def click_once(ui, node):
    try:
        ui.click(node)
    except (ValueError, requests.RequestException):
        pass  # 点击响应不明时由下一步只读回查。


def click_reject_notification(ui, tree):
    if notification_permission(tree):
        reject = [node for node in tree.iter("node") if node.get("text") in ("Don't allow", "Don’t allow")
                  and node.get("clickable") == "true" and node.get("enabled") == "true"]
        if len(reject) == 1:
            click_once(ui, reject[0])


def open_home(ui, package):
    # 重新打开 TikTok，使冷启和前一轮完成后的页面走同一条路径。
    ui.call("activity/start", {"package_name": package})
    click_reject_notification(ui, ui.dump())
    check_tiktok_home(ui, package)


def wait_post_button(ui, package):
    def check():
        tree = ui.dump()
        if len(nodes(tree, package, "g6x")) != 1 or len(nodes(tree, package, "g6t")) != 1:
            raise ValueError("TikTok 发布页未确认")
        return button(tree, package, "r4g", "Post")

    return wait_for(check, "TikTok 发布页")


def caption_field_candidates(tree, package):
    fields = [node for node in tree.iter("node") if node.get("package") == package
              and node.get("class") == "android.widget.EditText"
              and node.get("password", "false") == "false"]
    return [{"resource_id": node.get("resource-id", "").removeprefix(package + ":id/"),
             "enabled": node.get("enabled") == "true",
             "focused": node.get("focused") == "true",
             "hint_present": bool(node.get("hint")),
             "content_desc_present": bool(node.get("content-desc")),
             "text_present": bool(node.get("text"))}
            for node in fields]


def fill_caption(ui, package, caption):
    last_candidates = []

    def description_field():
        nonlocal last_candidates
        tree = ui.dump()
        last_candidates = caption_field_candidates(tree, package)
        edits = [node for node in tree.iter("node") if node.get("class") == "android.widget.EditText"]
        fields = [node for node in edits if node.get("package") == package and node.get("enabled") == "true"
                  and node.get("password", "false") == "false"
                  and any(node.get(key, "").strip().rstrip(".…").casefold() in DESCRIPTION_HINTS
                          for key in ("hint", "content-desc", "text"))]
        if len(fields) != 1:
            candidates = ", ".join(item["resource_id"] or "无资源ID" for item in last_candidates) or "无可访问文本框"
            raise ValueError(f"未找到唯一的 TikTok 作品描述输入框；候选={candidates}")
        resource_id = fields[0].get("resource-id")
        if resource_id:
            unique = sum(node.get("resource-id") == resource_id for node in tree.iter("node")) == 1
        else:
            unique = len(edits) == 1
        if not unique:
            raise ValueError("TikTok 作品描述输入框的定位不唯一")
        return fields[0]

    ui.fill(wait_for(description_field, "查找 TikTok 作品描述输入框"), caption)


def open_post_page(ui, package):
    click_once(ui, page_button(ui, package, "msk", "TikTok 创建入口"))
    click_once(ui, page_button(ui, package, "z41", "TikTok 相册入口"))

    def only_photo():
        tree = ui.dump()
        grid = nodes(tree, package, "idr")
        photos = nodes(tree, package, "n2f")
        if len(grid) != 1 or len(photos) != 1:
            raise ValueError("TikTok 相册没有显示唯一一张图片")
        parents = [node for node in grid[0].iter("node") if photos[0] in list(node)]
        if len(parents) != 1 or parents[0].get("enabled") != "true":
            raise ValueError("TikTok 相册选图控件未确认")
        return parents[0]

    click_once(ui, wait_for(only_photo, "核对 TikTok 相册"))

    def next_button():
        container = button(ui.dump(), package, "o2w")
        if not any(node.get("text") == "Next" for node in nodes(container, package, "o2z")):
            raise ValueError("TikTok 编辑页未确认")
        return container

    click_once(ui, wait_for(next_button, "TikTok 编辑页"))
    return wait_post_button(ui, package)


def claim_post(db, host, db_id, asset):
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS publish_claims ("
                   "host TEXT, device TEXT, sha256 TEXT, PRIMARY KEY (host, device, sha256))")
        claimed = db.execute("INSERT OR IGNORE INTO publish_claims VALUES (?, ?, ?)",
                             (host, db_id, asset["sha256"]))
        if claimed.rowcount != 1:
            raise ValueError("这张图片已有提交记录，请先到 TikTok 核实结果")


def submit_post(ui, package, post):
    click_once(ui, post)

    def confirmed():
        if not any(node.get("package") == package and node.get("text", "").strip().casefold() in POST_CONFIRMATIONS
                   for node in ui.dump().iter("node")):
            raise ValueError("未看到 TikTok 明确的发布成功提示")

    wait_for(confirmed, "核对发布结果，请先人工确认再重试", timeout=90)


def verify_sources(assets):
    for asset in assets:
        stat = asset["path"].stat()
        if (stat.st_size != asset["size_bytes"] or stat.st_mtime_ns != asset["mtime_ns"]
                or file_sha256(asset["path"]) != asset["sha256"]):
            raise ValueError("素材在生成计划后发生变化")


def process_device(args, host, package, name, target, assets, curl, *, album_already_clear=False, preuploaded=False):
    task_id = f"publish:{name[:55]}:{uuid4().hex}"
    stage = "android_ready"
    db_id = target["db_id"]
    caption = getattr(args, "caption", None)
    network_note = ""
    with closing(open_queue(args.db)) as db:
        def progress(next_stage, summary=None):
            nonlocal stage
            stage = next_stage
            record(db, "progress", task_id, stage=stage, summary=summary)

        record(db, "start", task_id, stage=stage, summary=f"{host} / {name}")
        try:
            setup = ProxySetup(host)
            ui = ControlAPI(host, db_id, proxy=setup)
            with closing(setup.session), closing(ui.session):
                setup.wait_android_ready(db_id, wait_time=30)
                current = resolve_instances(host, [name], instances=setup.device.list_instances())[name]
                if current != target or current["state"] != "running":
                    raise ValueError("云机标识或开机状态已变化")
                if preuploaded:
                    progress("verify_uploaded_photos")
                    require_queued_photos(ui, assets)
                else:
                    verify_sources(assets)
                    progress("clear_album")
                    if album_already_clear:
                        require_album(ui, [])
                    else:
                        clear_album(ui)
                    progress("upload_photos")
                    stage_photos(ui, curl, assets, args.timeout, lambda: progress("upload_photos"))
                progress("tiktok_network")
                try:
                    setup.cloud_http(db_id, NETWORK_URL, timeout=10)
                except (ValueError, requests.RequestException):
                    # Shell 网页探测与应用不同。保留结果并继续检查 App 页面。
                    network_note = "；TikTok 网页探测未通过"
                progress("tiktok_home")
                for index, asset in enumerate(assets, 1):
                    open_home(ui, package)
                    progress("select_photo")
                    path = expose_photo(ui, asset)
                    post = open_post_page(ui, package)
                    if caption:
                        progress("fill_caption")
                        fill_caption(ui, package, caption)
                    if not args.publish:
                        result = f"已核验 {len(assets)} 张图片，首张已到发布页"
                        break
                    if caption:
                        post = wait_post_button(ui, package)
                    progress("submit_post")
                    claim_post(db, host, db_id, asset)
                    submit_post(ui, package, post)
                    progress("post_confirmed", f"TikTok 已确认第 {index}/{len(assets)} 张")
                    if not preuploaded:
                        verify_sources([asset])
                        if not archive_file(asset["path"])["success"]:
                            raise ValueError("作品已发布，源文件归档未确认")
                    if index < len(assets):
                        remove_photo(ui, path)
                        progress("tiktok_home")
                else:
                    result = f"TikTok 已确认发布 {len(assets)} 条作品"
        except (ValueError, OSError, sqlite3.Error) as error:
            message = type(error).__name__ if isinstance(error, requests.RequestException) else str(error)
            summary = f"{stage}：{message}{network_note}"
            record(db, "fail", task_id, reason=stage + "_unconfirmed", summary=summary[:400])
            return name, False, summary
        result += network_note
        record(db, "finish", task_id, summary=result)
        return name, True, result


def run(args):
    if args.workers < 1 or args.count < 1 or args.timeout < 10:
        raise ValueError("--workers 和 --count 必须为正整数，--timeout 至少为 10 秒")
    curl = shutil.which("curl.exe") or shutil.which("curl")
    if not curl:
        raise ValueError("找不到 curl")
    host, package, names, targets = live_batch(args)
    if any(target["state"] != "running" for target in targets.values()):
        raise ValueError("请先开启清单上的所有目标云机")
    assets, _ = plan_pool_uploads(args.pool, names, args.count, extensions=PHOTO_EXTENSIONS)
    grouped = {name: [] for name in names}
    for asset in assets:
        grouped[asset["device"]].append(asset)
    with ThreadPoolExecutor(max_workers=min(args.workers, len(names))) as executor:
        results = list(executor.map(
            lambda name: process_device(args, host, package, name, targets[name], grouped[name], curl), names))
    for name, _, message in results:
        print(f"{name}：{message}")
    return 0 if all(ok for _, ok, _ in results) else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", help="VMOS 主机 IPv4")
    parser.add_argument("--devices", type=Path, required=True, help="每行一个实时云机名")
    parser.add_argument("--pool", type=Path, required=True, help="素材文件夹，只读取首层")
    parser.add_argument("--count", type=int, default=1, help="每台云机的图片作品数，默认 1")
    parser.add_argument("--workers", type=int, default=1, help="同时处理的云机数，默认 1")
    parser.add_argument("--timeout", type=int, default=600, help="单文件上传超时秒数，默认 600")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="与 Agent 监控共用的数据库")
    parser.add_argument("--caption", help="每条作品使用的文案，含空格或 # 时请加引号")
    parser.add_argument("--publish", action="store_true", help="提交作品，省略时停在首张图片的发布页")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (ValueError, OSError, sqlite3.Error) as error:
        message = type(error).__name__ if isinstance(error, requests.RequestException) else str(error)
        parser.exit(1, f"发布任务未完成：{message}\n")


if __name__ == "__main__":
    sys.exit(main())
