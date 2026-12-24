"""保存失败原因和当时的云机截图。"""
from datetime import datetime
from pathlib import Path

import requests

from upload_materials import save_json


PUBLISH_FAILURE_RULES = (
    ("接口超时", ("timeout", "timed out", "超时")),
    ("重复发布保护", ("已有提交", "待确认记录", "未重复发布")),
    ("发布结果待确认", ("发布结果待确认", "发布成功提示", "网页核验", "公开作品")),
    ("弹窗阻挡", ("link email", "弹窗", "授权")),
    ("文案异常", ("文案", "描述输入框", "作品描述", "键盘")),
    ("音乐异常", ("音乐", "曲名", "add sound", "选曲")),
    ("选图异常", ("相册图片分类", "相册显示数量", "相册图片控件", "选图前发生变化", "素材在提交前发生变化")),
    ("页面定位失败", ("未找到唯一的", "控件", "发布页", "发布按钮", "编辑页", "相册入口", "页面")),
    ("素材缺失", ("没有已上传图片", "素材缺失", "素材不存在", "图片不存在", "相册为空")),
    ("闪退恢复失败", ("闪退", "重新打开tiktok", "恢复已达")),
    ("云机或参数异常", ("云机", "rom", "android", "包名", "--workers", "--count", "主配置")),
)
PUBLISH_FAILURE_CATEGORIES = {category for category, _ in PUBLISH_FAILURE_RULES} | {"其他发布失败"}


def classify_publish_failure(stage, error, submission_uncertain=False):
    if submission_uncertain is True:
        return "发布结果待确认"
    if isinstance(error, (requests.Timeout, TimeoutError)):
        return "接口超时"
    message = str(error).casefold()
    for category, fragments in PUBLISH_FAILURE_RULES:
        if any(fragment in message for fragment in fragments):
            return category
    stages = {
        "android_ready": "云机或参数异常", "verify_existing_photos": "素材缺失",
        "launch": "页面定位失败", "home": "页面定位失败", "camera": "页面定位失败",
        "gallery": "选图异常", "editor": "音乐异常", "sound_picker": "音乐异常",
        "fill_caption": "文案异常", "post": "页面定位失败", "pre_submit": "页面定位失败",
        "recover_publish": "闪退恢复失败", "submit_post": "发布结果待确认",
    }
    return stages.get(stage, "其他发布失败") if isinstance(stage, str) else "其他发布失败"


def error_message(error):
    return type(error).__name__ if isinstance(error, requests.RequestException) else str(error)


def save_failure(ui, directory, *, host, name, db_id, stage, error, submission_uncertain=False,
                 publish_failure_category=None):
    directory = Path(directory)
    report_path = directory / "failure.json"
    report = {"time": datetime.now().astimezone().isoformat(timespec="seconds"),
              "host": host, "name": name, "db_id": db_id, "stage": stage,
              "error_type": type(error).__name__, "error": error_message(error),
              "submission_uncertain": submission_uncertain,
              "report_path": str(report_path)}
    if isinstance(publish_failure_category, str) and publish_failure_category in PUBLISH_FAILURE_CATEGORIES:
        report["publish_failure_category"] = publish_failure_category
    try:
        save_json(report_path, report)
    except OSError as write_error:
        report["diagnostics_error"] = error_message(write_error)
        return report
    if ui is None:
        report["screenshot_error"] = "UI接口尚未建立，无法截图"
    else:
        try:
            screenshot = directory / "failure.png"
            ui.screenshot(screenshot)
            report["screenshot"] = str(screenshot)
        except (ValueError, OSError) as screenshot_error:
            report["screenshot_error"] = error_message(screenshot_error)
    try:
        save_json(report_path, report)
    except OSError as write_error:
        report["diagnostics_error"] = error_message(write_error)
    return report
