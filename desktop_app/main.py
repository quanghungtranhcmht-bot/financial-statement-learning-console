"""
Deterministic Financial Statement Learning Console - Desktop (PySide6)

Desktop UI for the deterministic pipeline (pipeline_v21_self_learning.py).

Key design points:
- Runs the pipeline IN-PROCESS (avoids Windows CreateProcess / path issues).
- Stores DB/artifacts in a per-user writable folder (see runtime_paths.user_data_dir).
- PDF preview is optional (PyMuPDF). The app still runs without it.

Run (source):
  python -m desktop_app.main
"""

from __future__ import annotations

import logging
import sys
import traceback
from pathlib import Path

from desktop_app.runtime_paths import resource_root, user_data_dir


def _setup_logging() -> Path:
    """Log to a stable, user-writable location so frozen apps have diagnostics."""
    base = user_data_dir()
    log_path = base / "FinancialLearningConsole.log"
    # Avoid multiple handlers if reloaded in dev.
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
            handlers=[logging.FileHandler(log_path, encoding="utf-8")],
        )
    return log_path


def main() -> None:
    repo_root = resource_root()
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    log_path = _setup_logging()

    def _excepthook(exc_type, exc, tb):
        logging.critical("Unhandled exception", exc_info=(exc_type, exc, tb))
        # Try to show a friendly message box (best effort).
        try:
            from PySide6 import QtWidgets  # noqa: WPS433

            created = False
            app = QtWidgets.QApplication.instance()
            if app is None:
                app = QtWidgets.QApplication(sys.argv)
                created = True

            QtWidgets.QMessageBox.critical(
                None,
                "FinancialLearningConsole crashed",
                "An unexpected error occurred.\n\n"                f"A log was written to:\n{log_path}",
            )
            if created:
                app.processEvents()
        except Exception:
            # Fall back to stderr (visible when running from a console).
            print("Unhandled exception. Log:", log_path, file=sys.stderr)
            traceback.print_exception(exc_type, exc, tb)

    sys.excepthook = _excepthook

    # Import AFTER excepthook/logging so import-time issues are captured.
    from desktop_app.ui import run_app  # noqa: WPS433

    run_app(repo_root=str(repo_root))


if __name__ == "__main__":
    main()
