"""清空相册并确认本次上传的图片已进入 Android 媒体库。"""
import re
import shlex

from upload_materials import poll_readback, remote_files, upload_with_readback

ALBUM_DIRS = ("Download", "DCIM", "Pictures")
DESTINATION = "/sdcard/DCIM/Codex/"
STAGING = DESTINATION + ".queue/"
PHOTO_EXTENSIONS = {".png", ".jpg", ".jpeg"}
MEDIA_QUERY = "content query --uri content://media/external/file --projection _id:media_type:_data"


def shell(ui, command):
    data = ui.call("system/shell", {"command": command, "is_root": False})
    if (not isinstance(data, dict) or type(data.get("exit_code")) is not int
            or data["exit_code"] != 0 or data.get("error")
            or not isinstance(data.get("output"), str)):
        raise ValueError("Android 命令执行未确认")
    return data["output"].strip()


def wait_for(check, label, timeout=25):
    return poll_readback(check, lambda _: None, label, timeout=timeout,
                         interval=1, attempts=None, backoff=False)


def media_paths(ui):
    output = shell(ui, MEDIA_QUERY)
    if output == "No result found.":
        return []
    paths = []
    for line in output.splitlines():
        row = re.fullmatch(r"Row: \d+ _id=\d+,\s*media_type=(NULL|\d+),\s*_data=(.*)", line)
        if not row:
            raise ValueError("Android 媒体索引返回无法识别")
        kind, path = row.groups()
        if kind in ("1", "3"):
            paths.append(path.replace("/storage/emulated/0/", "/sdcard/", 1))
    if not output:
        raise ValueError("Android 媒体索引没有返回结果")
    return paths


def require_album(ui, expected):
    def inspect():
        if sorted(media_paths(ui)) != sorted(expected):
            raise ValueError("相册索引中的图片或视频与预期不一致")

    wait_for(inspect, "相册索引回查")


def scan_uploaded_photos(ui):
    files = remote_files(ui.session, ui.base, DESTINATION)
    if files is None:
        raise ValueError("云机素材目录读取失败，无法补建相册索引")
    paths, mime_types = [], []
    for item in files:
        name = item["name"]
        if (item.get("is_file") is not True or type(item.get("size")) is not int or item["size"] <= 0
                or name.startswith(".") or any(char in name for char in "/\\\r\n\0")
                or not name.lower().endswith(tuple(PHOTO_EXTENSIONS))
                or item.get("absolute_path") != DESTINATION + name):
            continue
        paths.append(DESTINATION + name)
        mime_types.append("image/png" if name.lower().endswith(".png") else "image/jpeg")
    if not paths:
        raise ValueError(f"云机相册索引为空，素材目录 {DESTINATION} 未找到可发布图片")
    ui.call("file/media_scan", {"paths": paths, "mime_types": mime_types})
    return paths


def clear_album(ui):
    # 固定目录，不接收用户提供的删除路径。
    directories = " ".join(f"/sdcard/{name}" for name in ALBUM_DIRS)
    remaining = shell(ui, f'set -e; for dir in {directories}; do '
                      'if [ -d "$dir" ]; then '
                      'rm -rf -- "$dir"/* "$dir"/.[!.]* "$dir"/..?*; '
                      'find "$dir" -mindepth 1 -maxdepth 1; fi; done')
    if remaining:
        raise ValueError("云机相册目录仍有残留文件")
    require_album(ui, [])


def upload_photo(ui, curl, asset, timeout):
    result = upload_with_readback(ui.session, curl, ui.base, asset, STAGING, timeout)
    if not result["success"]:
        raise ValueError(result.get("error", "素材上传未确认"))


def prepare_photo_queue(ui):
    shell(ui, f"mkdir -p {STAGING} && touch {STAGING}.nomedia")


def require_queued_photos(ui, assets):
    files = remote_files(ui.session, ui.base, STAGING)
    if files is None:
        raise ValueError("云机待发布目录未能回查")
    expected = {STAGING + asset["path"].name: asset["size_bytes"] for asset in assets}
    photos = [item for item in files if item.get("name") != ".nomedia"]
    if any(item.get("is_file") is not True or type(item.get("size")) is not int for item in photos):
        raise ValueError("待发布目录含有无法核对的文件或子目录")
    actual = [(item.get("absolute_path"), item["size"]) for item in photos]
    if len(actual) != len(expected) or dict(actual) != expected:
        raise ValueError("云机文件回查与本次上传的图片不一致")
    require_album(ui, [])


def stage_photos(ui, curl, assets, timeout, on_upload):
    prepare_photo_queue(ui)
    for asset in assets:
        upload_photo(ui, curl, asset, timeout)
        on_upload()
    require_queued_photos(ui, assets)


def expose_photo(ui, asset):
    name = asset["path"].name
    path = DESTINATION + name
    shell(ui, f"mv -- {shlex.quote(STAGING + name)} {shlex.quote(path)}")
    ui.call("file/media_scan", {"paths": [path], "mime_types": [asset["mime_type"]]})
    require_album(ui, [path])
    return path


def remove_photo(ui, path):
    shell(ui, "rm -- " + shlex.quote(path))
    require_album(ui, [])
