"""运行阶段 7 发布入口。"""
from pathlib import Path
import runpy
import sys


if __name__ == "__main__":
    entry = "publish_preflight.py" if "--preflight" in sys.argv[1:] else "publish_batch.py"
    script = Path(__file__).resolve().parent / "阶段7-素材上传与内容发布" / entry
    sys.path.insert(0, str(script.parent))
    runpy.run_path(str(script), run_name="__main__")
