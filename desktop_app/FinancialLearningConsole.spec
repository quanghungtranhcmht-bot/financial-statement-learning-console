# PyInstaller spec for Financial Statement Learning Console (PySide6)
#
# You can run this from ANY working directory:
#   pyinstaller "/mnt/data/fs_rebuild_v2/fs_self_learning_mvp/desktop_app/FinancialLearningConsole.spec"
#
# This spec anchors all paths relative to the spec file location to avoid
# the common "desktop_app\desktop_app\main.py not found" issue.

from pathlib import Path
import sys
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

block_cipher = None

def _infer_paths():
    """Infer SPEC_DIR and PROJECT_ROOT without relying on __file__.

    Some PyInstaller versions execute spec files via exec() without defining
    __file__. We infer paths from the current working directory instead.
    """
    cwd = Path.cwd().resolve()

    # Case A: PyInstaller changed cwd to the spec directory (common).
    if (cwd / "FinancialLearningConsole.spec").exists() and (cwd / "main.py").exists():
        spec_dir = cwd
        project_root = spec_dir.parent
        return spec_dir, project_root

    # Case B: cwd is the project root (e.g., user runs pyinstaller from root).
    if (cwd / "desktop_app" / "FinancialLearningConsole.spec").exists() and (cwd / "desktop_app" / "main.py").exists():
        project_root = cwd
        spec_dir = project_root / "desktop_app"
        return spec_dir, project_root

    # Fallback: walk up a few levels looking for the expected layout.
    cur = cwd
    for _ in range(6):
        if (cur / "desktop_app" / "FinancialLearningConsole.spec").exists() and (cur / "desktop_app" / "main.py").exists():
            project_root = cur
            spec_dir = project_root / "desktop_app"
            return spec_dir, project_root
        cur = cur.parent

    # Last resort: assume current directory is project root.
    return cwd, cwd


SPEC_DIR, PROJECT_ROOT = _infer_paths()
# Ensure project root is importable while collecting hidden imports
sys.path.insert(0, str(PROJECT_ROOT))

def p(*parts):
    return str(PROJECT_ROOT.joinpath(*parts))

# Extra data files that must be present at runtime (read-only resources)
# NOTE: Your desktop UI runs some scripts via runpy.run_path, so we must
# bundle them explicitly as data.
DATA_FILES = [
    (p("pipeline_v21_self_learning.py"), "."),
    (p("python_extract_10k_pipeline_v20_with_outdir_tocdynamic_v6_mcd_fixes.py"), "."),
    (p("detect_only.py"), "."),
    (p("replay_runner.py"), "."),
    (p("apply_proposals.py"), "."),
    (p("gate_and_promote.py"), "."),
    (p("statement_signatures_default_v1.json"), "."),
    (p("signature_packs"), "signature_packs"),
    (p("labels"), "labels"),
    (p("README.txt"), "."),
]

# fs_learning is bundled as a normal python package (no Tree copy) to avoid import ambiguity.

# Hidden imports:
# Avoid blanket-collecting PySide6 + pandas submodules (can trigger noisy warnings
# and unnecessary bloat). Collect only where dynamic imports are common.
HIDDEN = []
HIDDEN += collect_submodules("pdfplumber")
HIDDEN += collect_submodules("fitz")
try:
    # Optional table extraction engine. If not installed, runtime falls back to pdfplumber.
    HIDDEN += collect_submodules("camelot")
except Exception:
    pass
try:
    HIDDEN += collect_submodules("fs_learning")
except Exception:
    HIDDEN += ["fs_learning", "fs_learning.artifacts", "fs_learning.db", "fs_learning.issuer_profile", "fs_learning.proposals", "fs_learning.replay"]

# Collect non-Python resources used by some libs (safe + helps on Windows)
DATA_FILES += collect_data_files("pdfplumber")

# Optional: some pandas installs use data files; keeping this light helps stability.
# (Does NOT pull pandas.tests.)
try:
    DATA_FILES += collect_data_files("pandas")
except Exception:
    pass

a = Analysis(
    [p("desktop_app", "main.py")],
    pathex=[str(PROJECT_ROOT)],
    binaries=[],
    datas=DATA_FILES,
    hiddenimports=HIDDEN,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[p("desktop_app", "runtime_paths.py")],
    excludes=[
        "pytest",
        "pandas.tests",
        "PySide6.scripts.deploy_lib",
        "project_lib",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="FinancialLearningConsole",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="FinancialLearningConsole",
)