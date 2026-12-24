"""按指定顺序对同一批云机执行多个操作。"""
import argparse
from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "阶段7-素材上传与内容发布"))
from device_pipeline import STEPS, run

POOL_STEPS = {"上传素材"}
PROXY_STEPS = {"初始化", "设置代理", "设置地区"}


def validate(parser, args):
    if args.workers < 1 or args.count < 1:
        parser.error("--workers 和 --count 必须为正整数")
    if args.max_retries < 0:
        parser.error("--max-retries 不能为负数")
    if not args.names:
        parser.error("云机名单中没有有效名称")
    if any(not re.fullmatch(r"[A-Za-z0-9_.-]{3,}", name) for name in args.names):
        parser.error("云机名单中有无效名称")
    if len({name.casefold() for name in args.names}) != len(args.names):
        parser.error("云机名单中有重复名称")
    if "创建" in args.steps and (args.steps[0] != "创建" or args.steps.count("创建") > 1):
        parser.error("创建只能作为第一步且只执行一次")
    if args.config is not None and ("创建" not in args.steps or not args.config.is_file()):
        parser.error("--config 仅用于创建，须指向现有创建清单")
    if args.bindings is not None and (not PROXY_STEPS.intersection(args.steps) or not args.bindings.is_file()):
        parser.error("--bindings 须指向现有代理绑定表，供初始化、设置代理或地区使用")
    if POOL_STEPS.intersection(args.steps) and (args.pool is None or not args.pool.is_dir()):
        parser.error("上传素材需要用 --pool 指定现有素材目录")
    publishing = {"发布", "发布作品"}.intersection(args.steps)
    if publishing and (sum(args.steps.count(step) for step in publishing) != 1 or args.count != 1):
        parser.error("同批只允许一个发布步骤，每台只发布1条")
    if args.publish and not {"发布", "发布作品"}.intersection(args.steps):
        parser.error("--publish 需要与发布或发布作品一起使用")
    if (args.caption is not None or args.caption_file is not None) and not publishing:
        parser.error("文案参数需要与发布或发布作品一起使用")
    if args.preview and not publishing:
        parser.error("--preview 仅用于发布或发布作品")
    if args.verify_public and (not publishing or args.preview):
        parser.error("--verify-public 仅用于正式发布")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("steps", nargs="+", choices=STEPS, help="按每台云机的执行顺序列出操作")
    parser.add_argument("--host", required=True, help="VMOS 主机 IP")
    targets = parser.add_mutually_exclusive_group(required=True)
    targets.add_argument("--names", nargs="+", help="本批云机名，空格分隔")
    targets.add_argument("--devices", type=Path, help="UTF-8 名单文件，每行一个云机名")
    parser.add_argument("--workers", type=int, default=1, help="同时执行整套步骤的云机数，默认 1")
    parser.add_argument("--retry-failed", action="store_true", help="失败时重新执行当前步骤，不重复已完成步骤")
    parser.add_argument("--max-retries", type=int, default=2, help="每台云机最多额外执行次数，默认 2；需开启 --retry-failed")
    parser.add_argument("--config", type=Path, help="创建清单 JSON，默认用主机配置里的清单")
    parser.add_argument("--bindings", type=Path, help="可选的云机名与代理组绑定表")
    parser.add_argument("--pool", type=Path, help="上传素材使用的素材目录")
    parser.add_argument("--count", type=int, default=1, help="上传或发布时每台使用的素材数量，默认 1")
    captions = parser.add_mutually_exclusive_group()
    captions.add_argument("--caption", help="每条作品使用的文案")
    captions.add_argument("--caption-file", type=Path, help="UTF-8 文案文本文件路径")
    submission = parser.add_mutually_exclusive_group()
    parser.add_argument("--verify-public", action="store_true", help="通过独立浏览器确认作品公开可见")
    submission.add_argument("--publish", action="store_true", help="提交作品（发布步骤默认提交）")
    submission.add_argument("--preview", action="store_true", help="仅到发布页，不提交作品")
    args = parser.parse_args(argv)
    try:
        if args.devices is not None:
            lines = args.devices.read_text(encoding="utf-8-sig").splitlines()
            names = (line.strip() for line in lines)
            args.names = [name for name in names if name and not name.startswith("#")]
        validate(parser, args)
        return run(args)
    except (OSError, ValueError) as error:
        parser.exit(1, f"批量任务未完成：{error}\n")


if __name__ == "__main__":
    sys.exit(main())
