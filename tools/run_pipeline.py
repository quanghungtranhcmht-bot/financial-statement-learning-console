import runpy
from pathlib import Path

if __name__ == "__main__":
    legacy = Path(__file__).resolve().parent / "legacy" / "pipeline_v21_self_learning.py"
    runpy.run_path(str(legacy), run_name="__main__")
