"""执行阶段 7 的批量相册清理入口。"""
from pathlib import Path
import runpy
import sys


if __name__ == "__main__":
    script = Path(__file__).resolve().parent / "阶段7-素材上传与内容发布" / "clear_albums.py"
    sys.path.insert(0, str(script.parent))
    runpy.run_path(str(script), run_name="__main__")
