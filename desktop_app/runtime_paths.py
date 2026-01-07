"""Runtime path helpers for frozen (PyInstaller) and source runs.

Goals
-----
* When packaged as an .exe, NEVER write databases/artifacts inside the install folder
  (often under Program Files -> permission issues).
* Store user-writable data in a stable per-user data directory by default.
* Keep a simple "portable mode": if a file named PORTABLE_MODE exists next to the
  executable, store data in that same folder.

This file is intentionally tiny and dependency-light. If `platformdirs` is
installed, we use it. Otherwise we fall back to sensible OS defaults.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


APP_NAME = "FinancialLearningConsole"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _user_data_dir_fallback() -> Path:
    """Best-effort per-user data directory."""
    home = Path.home()
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        return base / APP_NAME
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / APP_NAME
    # linux / other
    base = Path(os.environ.get("XDG_DATA_HOME", str(home / ".local" / "share")))
    return base / APP_NAME


def user_data_dir() -> Path:
    """Return a writable directory for DB/artifacts/labels.

    Portable mode: create a file named `PORTABLE_MODE` next to the exe.
    """
    if is_frozen():
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / "PORTABLE_MODE").exists():
            exe_dir.mkdir(parents=True, exist_ok=True)
            return exe_dir

    try:
        from platformdirs import user_data_dir as _udd  # type: ignore

        p = Path(_udd(APP_NAME, appauthor=False))
    except Exception:
        p = _user_data_dir_fallback()

    p.mkdir(parents=True, exist_ok=True)
    return p


def resource_root() -> Path:
    """Root folder for bundled read-only resources.

    - In source runs: repo root (one level above desktop_app/)
    - In PyInstaller onefile: sys._MEIPASS
    - In PyInstaller onefolder: the folder where embedded scripts/data are collected
    """
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
        return Path(sys.executable).resolve().parent

    return Path(__file__).resolve().parents[1]


def _ensure_sys_path() -> None:
    """Make sure bundled resource root is on sys.path in frozen builds.

    PyInstaller onefile extracts data (including python packages we ship as datas)
    under sys._MEIPASS. Those are not guaranteed to be importable unless the
    resource root is on sys.path.
    """
    if not is_frozen():
        return
    root = resource_root()
    s = str(root)
    if s and s not in sys.path:
        sys.path.insert(0, s)


# Run at import time (runtime hook)
_ensure_sys_path()
