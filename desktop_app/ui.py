from __future__ import annotations

import io
import shutil
import json
import os
import runpy
import sqlite3
import sys
import contextlib
import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, List, Tuple, Dict, Any

# Optional dependency: PyMuPDF is used only for PDF preview.
# The app must still run if PyMuPDF fails to import (common in frozen builds).
try:
    import fitz  # type: ignore  # PyMuPDF
    HAS_FITZ = True
except Exception:
    fitz = None  # type: ignore
    HAS_FITZ = False
from PySide6 import QtCore, QtGui, QtWidgets

from desktop_app.runtime_paths import user_data_dir


# -----------------------------
# DB schema bootstrap
# -----------------------------
def _ensure_db_schema(conn: sqlite3.Connection) -> None:
    """Ensure the SQLite DB has required tables.

    In frozen builds, the DB file commonly does not exist on first launch.
    `sqlite3.connect()` will create an empty file, but queries will fail until
    the schema is created.

    We prefer the canonical migrator in `fs_learning.db`. If that import fails
    for any reason (packaging edge cases), we fall back to a minimal schema
    that is sufficient for the desktop UI to start.
    """
    try:
        # Canonical schema/migrations
        from fs_learning.db import migrate as _migrate  # type: ignore

        _migrate(conn)
        return
    except Exception:
        pass

    # Minimal fallback schema (UI needs: meta, document, run, statement_decision)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS document (
          document_id TEXT PRIMARY KEY,
          pdf_path TEXT NOT NULL,
          issuer_id TEXT,
          form_type TEXT,
          created_at TEXT NOT NULL
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS run (
          run_id TEXT PRIMARY KEY,
          document_id TEXT NOT NULL,
          started_at TEXT NOT NULL,
          ended_at TEXT,
          status TEXT NOT NULL,
          signature_pack_path TEXT,
          signature_pack_version TEXT,
          scoring_profile_version TEXT,
          scan_start INTEGER,
          scan_end INTEGER,
          toc_narrow INTEGER,
          engine TEXT,
          flavor TEXT,
          overall_confidence REAL,
          artifacts_dir TEXT,
          out_csv TEXT,
          error TEXT
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS statement_decision (
          run_id TEXT NOT NULL,
          statement_type TEXT NOT NULL,
          chosen_pages TEXT,
          anchor_page INTEGER,
          confidence REAL,
          score_best INTEGER,
          score_second INTEGER,
          reasons TEXT,
          evidence_path TEXT,
          PRIMARY KEY (run_id, statement_type)
        );
        """
    )
    cur.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('schema_version','0')")
    conn.commit()


# -----------------------------
# Utilities
# -----------------------------
def clean_arg(s: str) -> str:
    if s is None:
        return ""
    s = s.replace("\x00", "").replace("\r", "").replace("\n", "")
    return s.strip().strip('"').strip("'")


def ensure_dir(p: str) -> str:
    os.makedirs(p, exist_ok=True)
    return p


def repo_path(repo_root: str, *parts: str) -> str:
    return str(Path(repo_root, *parts))


def open_in_explorer(path: str) -> None:
    path = os.path.abspath(path)
    if sys.platform.startswith("win"):
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        os.system(f'open "{path}"')
    else:
        os.system(f'xdg-open "{path}"')


# -----------------------------
# DB queries (read-only helpers)
# -----------------------------
def db_connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    _ensure_db_schema(conn)
    return conn


def list_runs(conn: sqlite3.Connection, limit: int = 200) -> List[sqlite3.Row]:
    q = """
    SELECT r.run_id, r.started_at, r.status, r.overall_confidence,
           d.issuer_id, d.form_type, d.pdf_path, r.out_csv, r.artifacts_dir
    FROM run r
    JOIN document d ON d.document_id = r.document_id
    ORDER BY r.started_at DESC
    LIMIT ?
    """
    return list(conn.execute(q, (limit,)).fetchall())


def get_statement_decisions(conn: sqlite3.Connection, run_id: str) -> List[sqlite3.Row]:
    q = """
    SELECT statement_type, chosen_pages, reasons, evidence_path
    FROM statement_decision
    WHERE run_id = ?
    ORDER BY CASE statement_type WHEN 'IS' THEN 1 WHEN 'BS' THEN 2 WHEN 'CF' THEN 3 ELSE 9 END
    """
    return list(conn.execute(q, (run_id,)).fetchall())


# -----------------------------
# Pipeline runner (in-process)
# -----------------------------
class LogEmitter(io.TextIOBase):
    def __init__(self, signal: QtCore.SignalInstance):
        super().__init__()
        self._signal = signal

    def write(self, s: str) -> int:
        if s:
            self._signal.emit(s)
        return len(s)

    def flush(self) -> None:
        return


class PipelineWorker(QtCore.QObject):
    log = QtCore.Signal(str)
    finished = QtCore.Signal(int, str)  # code, message

    def __init__(self, repo_root: str, argv: List[str]):
        super().__init__()
        self.repo_root = repo_root
        self.argv = argv

    @QtCore.Slot()
    def run(self) -> None:
        # Run pipeline_v21_self_learning.py in-process to avoid Windows CreateProcess issues.
        script = repo_path(self.repo_root, "pipeline_v21_self_learning.py")
        old_argv = sys.argv[:]
        buf_msg = ""
        code = 0
        try:
            sys.argv = [script] + self.argv
            out = LogEmitter(self.log)
            err = LogEmitter(self.log)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                runpy.run_path(script, run_name="__main__")
        except SystemExit as e:
            try:
                code = int(e.code) if isinstance(e.code, int) else 1
            except Exception:
                code = 1
        except Exception as e:
            import traceback
            code = 1
            buf_msg = traceback.format_exc()
            self.log.emit(buf_msg + "\n")
        finally:
            sys.argv = old_argv
        self.finished.emit(code, buf_msg)


# -----------------------------
# PDF Preview Widget
# -----------------------------
class PdfPreview(QtWidgets.QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._doc: Optional[object] = None
        self._pdf_path: Optional[str] = None

        self.page_spin = QtWidgets.QSpinBox()
        self.page_spin.setMinimum(1)
        self.page_spin.setMaximum(1)
        self.page_spin.valueChanged.connect(self._render)

        self.zoom_spin = QtWidgets.QDoubleSpinBox()
        self.zoom_spin.setRange(0.5, 4.0)
        self.zoom_spin.setSingleStep(0.25)
        self.zoom_spin.setValue(1.5)
        self.zoom_spin.valueChanged.connect(self._render)

        top = QtWidgets.QHBoxLayout()
        top.addWidget(QtWidgets.QLabel("Page"))
        top.addWidget(self.page_spin)
        top.addSpacing(10)
        top.addWidget(QtWidgets.QLabel("Zoom"))
        top.addWidget(self.zoom_spin)
        top.addStretch(1)

        self.image_label = QtWidgets.QLabel()
        self.image_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)

        self.scroll = QtWidgets.QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(self.image_label)


        if not HAS_FITZ:
            # Keep the rest of the UI functional even if PDF preview is unavailable.
            self.page_spin.setEnabled(False)
            self.zoom_spin.setEnabled(False)
            self.image_label.setText(
                "PDF preview disabled (PyMuPDF not available).\n"
                "You can still run the pipeline and label pages by number."
            )
        layout = QtWidgets.QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.scroll)

    def load_pdf(self, pdf_path: str) -> None:
        if not HAS_FITZ:
            self.image_label.setText(
                "PDF preview disabled (PyMuPDF not available)."
            )
            return
        pdf_path = os.path.abspath(pdf_path)
        if not os.path.exists(pdf_path):
            self._doc = None
            self._pdf_path = None
            self.page_spin.setMaximum(1)
            self.image_label.setText("PDF not found.")
            return
        try:
            self._doc = fitz.open(pdf_path)
            self._pdf_path = pdf_path
            self.page_spin.setMaximum(self._doc.page_count)
            self.page_spin.setValue(1)
            self._render()
        except Exception as e:
            self._doc = None
            self._pdf_path = None
            self.image_label.setText(f"Failed to open PDF: {e}")

    def set_page(self, page_1based: int) -> None:
        self.page_spin.setValue(max(1, int(page_1based)))

    def _render(self) -> None:
        if not self._doc:
            return
        if not HAS_FITZ or fitz is None:
            return
        page_num = self.page_spin.value() - 1
        zoom = float(self.zoom_spin.value())
        try:
            page = self._doc.load_page(page_num)
            mat = fitz.Matrix(zoom, zoom)
            pix = page.get_pixmap(matrix=mat, alpha=False)
            fmt = QtGui.QImage.Format.Format_RGB888
            qimg = QtGui.QImage(pix.samples, pix.width, pix.height, pix.stride, fmt)
            # Copy to detach from pix memory
            qimg = qimg.copy()
            pixmap = QtGui.QPixmap.fromImage(qimg)
            self.image_label.setPixmap(pixmap)
            self.image_label.adjustSize()
        except Exception as e:
            self.image_label.setText(f"Render error: {e}")


# -----------------------------
# Main Window
# -----------------------------
@dataclass
class AppConfig:
    repo_root: str
    db_path: str
    artifacts_dir: str
    labels_dir: str
    signature_file_default: str
    issuer_overrides_dir: str


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, cfg: AppConfig):
        super().__init__()
        self.cfg = cfg
        self.setWindowTitle("Financial Statement Learning Console (Deterministic) - Desktop")
        self.resize(1200, 800)

        self.conn = db_connect(cfg.db_path)

        self.tabs = QtWidgets.QTabWidget()
        self.setCentralWidget(self.tabs)

        self._build_ingest_tab()
        self._build_runs_tab()
        self._build_diagnostics_tab()
        self._build_label_tab()
        self._build_settings_tab()

        self.refresh_runs()

    # ---------- Ingest ----------
    def _build_ingest_tab(self) -> None:
        w = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(w)

        form = QtWidgets.QFormLayout()
        self.pdf_path = QtWidgets.QLineEdit()
        btn_pdf = QtWidgets.QPushButton("Browse…")
        btn_pdf.clicked.connect(self.browse_pdf)
        pdf_row = QtWidgets.QHBoxLayout()
        pdf_row.addWidget(self.pdf_path)
        pdf_row.addWidget(btn_pdf)
        form.addRow("PDF path", pdf_row)

        self.company = QtWidgets.QLineEdit("NVIDIA")
        self.ticker = QtWidgets.QLineEdit("NVDA")
        self.form_type = QtWidgets.QComboBox()
        self.form_type.addItems(["10-K", "10-Q"])

        # Default to a user-writable folder (never inside the install dir).
        default_out = ensure_dir(str(Path(self.cfg.artifacts_dir) / "out"))
        self.out_dir = QtWidgets.QLineEdit(default_out)
        btn_out = QtWidgets.QPushButton("Browse…")
        btn_out.clicked.connect(self.browse_out)
        out_row = QtWidgets.QHBoxLayout()
        out_row.addWidget(self.out_dir)
        out_row.addWidget(btn_out)
        form.addRow("Output directory", out_row)

        self.out_csv = QtWidgets.QLineEdit("RAW_INPUT.csv")
        self.engine = QtWidgets.QComboBox(); self.engine.addItems(["auto","camelot","pdfplumber"])
        self.flavor = QtWidgets.QComboBox(); self.flavor.addItems(["stream","lattice"])

        self.scan_start = QtWidgets.QSpinBox(); self.scan_start.setRange(1, 5000); self.scan_start.setValue(1)
        self.scan_end = QtWidgets.QSpinBox(); self.scan_end.setRange(1, 5000); self.scan_end.setValue(160)

        self.toc_narrow = QtWidgets.QCheckBox("TOC narrow (recommended)")
        self.toc_narrow.setChecked(True)
        self.full_scan = QtWidgets.QCheckBox("Full scan")
        self.enable_learning = QtWidgets.QCheckBox("Enable learning sidecar (profiles + proposals)")
        self.enable_learning.setChecked(True)
        self.debug = QtWidgets.QCheckBox("Debug")

        form.addRow("Company", self.company)
        form.addRow("Ticker", self.ticker)
        form.addRow("Form type", self.form_type)
        form.addRow("Output CSV filename", self.out_csv)
        form.addRow("Engine", self.engine)
        form.addRow("Flavor", self.flavor)
        form.addRow("Scan start (page)", self.scan_start)
        form.addRow("Scan end (page)", self.scan_end)

        checks = QtWidgets.QHBoxLayout()
        checks.addWidget(self.toc_narrow)
        checks.addWidget(self.full_scan)
        checks.addWidget(self.enable_learning)
        checks.addWidget(self.debug)
        checks.addStretch(1)
        form.addRow("Options", checks)

        layout.addLayout(form)

        self.run_btn = QtWidgets.QPushButton("Run pipeline")
        self.run_btn.clicked.connect(self.run_pipeline)
        layout.addWidget(self.run_btn)

        self.log_box = QtWidgets.QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumBlockCount(5000)
        layout.addWidget(self.log_box, 1)

        self.tabs.addTab(w, "Ingest & Run")

    def browse_pdf(self) -> None:
        p, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Select PDF", "", "PDF Files (*.pdf)")
        if p:
            self.pdf_path.setText(p)
            # nice default CSV name
            base = Path(p).stem
            self.out_csv.setText(f"RAW_INPUT_{base}.csv")

    def browse_out(self) -> None:
        p = QtWidgets.QFileDialog.getExistingDirectory(self, "Select output directory")
        if p:
            self.out_dir.setText(p)

    def append_log(self, s: str) -> None:
        self.log_box.moveCursor(QtGui.QTextCursor.MoveOperation.End)
        self.log_box.insertPlainText(s)
        self.log_box.moveCursor(QtGui.QTextCursor.MoveOperation.End)

    def run_pipeline(self) -> None:
        pdf = clean_arg(self.pdf_path.text())
        if not pdf or not os.path.exists(pdf):
            QtWidgets.QMessageBox.warning(self, "Missing PDF", "Please select a valid PDF file.")
            return

        out_dir = ensure_dir(clean_arg(self.out_dir.text()))
        out_csv = clean_arg(self.out_csv.text()) or "RAW_INPUT.csv"

        argv = [
            os.path.abspath(pdf),
            "--company", clean_arg(self.company.text()),
            "--ticker", clean_arg(self.ticker.text()),
            "--form", self.form_type.currentText(),
            "--out", out_csv,
            "--out_dir", out_dir,
            "--db", self.cfg.db_path,
            "--artifacts_dir", self.cfg.artifacts_dir,
            "--issuer_overrides_dir", self.cfg.issuer_overrides_dir,
            "--engine", self.engine.currentText(),
            "--flavor", self.flavor.currentText(),
            "--scan_start", str(self.scan_start.value()),
            "--scan_end", str(self.scan_end.value()),
        ]

        if self.full_scan.isChecked():
            argv.append("--full_scan")
        if not self.toc_narrow.isChecked():
            argv.append("--no_toc_narrow")
        if self.enable_learning.isChecked():
            argv.append("--enable_learning")
        if self.debug.isChecked():
            argv.append("--debug")

        # optional signature file (default pack)
        sig = self.cfg.signature_file_default
        if sig and os.path.exists(sig):
            argv.extend(["--signature_file", sig])

        self.log_box.clear()
        self.append_log("Running pipeline...\n")
        self.run_btn.setEnabled(False)

        self.thread = QtCore.QThread()
        self.worker = PipelineWorker(self.cfg.repo_root, argv)
        self.worker.moveToThread(self.thread)

        self.worker.log.connect(self.append_log)
        self.worker.finished.connect(self.on_pipeline_finished)
        self.thread.started.connect(self.worker.run)
        self.thread.start()

    def on_pipeline_finished(self, code: int, msg: str) -> None:
        self.append_log(f"\n\nFinished with code={code}\n")
        if msg:
            self.append_log(msg + "\n")
        self.run_btn.setEnabled(True)
        try:
            self.thread.quit()
            self.thread.wait(2000)
        except Exception:
            pass
        self.refresh_runs()

    # ---------- Runs ----------
    def _build_runs_tab(self) -> None:
        w = QtWidgets.QWidget()
        layout = QtWidgets.QHBoxLayout(w)

        left = QtWidgets.QVBoxLayout()
        self.run_table = QtWidgets.QTableWidget(0, 6)
        self.run_table.setHorizontalHeaderLabels(["Started", "Status", "Conf", "Issuer", "Form", "PDF"])
        self.run_table.horizontalHeader().setStretchLastSection(True)
        self.run_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.run_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.run_table.itemSelectionChanged.connect(self.on_run_selected)
        left.addWidget(self.run_table, 1)

        btns = QtWidgets.QHBoxLayout()
        self.btn_refresh = QtWidgets.QPushButton("Refresh")
        self.btn_refresh.clicked.connect(self.refresh_runs)
        self.btn_open_artifacts = QtWidgets.QPushButton("Open artifacts folder")
        self.btn_open_artifacts.clicked.connect(self.open_artifacts)
        self.btn_open_pdf = QtWidgets.QPushButton("Open PDF")
        self.btn_open_pdf.clicked.connect(self.open_pdf)
        btns.addWidget(self.btn_refresh)
        btns.addWidget(self.btn_open_artifacts)
        btns.addWidget(self.btn_open_pdf)
        btns.addStretch(1)
        left.addLayout(btns)

        layout.addLayout(left, 2)

        right = QtWidgets.QVBoxLayout()
        self.decisions = QtWidgets.QTableWidget(0, 3)
        self.decisions.setHorizontalHeaderLabels(["Stmt", "Chosen pages", "Evidence"])
        self.decisions.horizontalHeader().setStretchLastSection(True)
        self.decisions.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.decisions.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.decisions.itemSelectionChanged.connect(self.on_decision_selected)
        right.addWidget(self.decisions, 0)

        self.pdf_preview = PdfPreview()
        right.addWidget(self.pdf_preview, 1)

        layout.addLayout(right, 3)

        self.tabs.addTab(w, "Runs & Evidence")

        self._selected_run: Optional[sqlite3.Row] = None
        self._selected_pdf_path: Optional[str] = None

    def refresh_runs(self) -> None:
        try:
            runs = list_runs(self.conn, limit=300)
        except Exception:
            self.conn.close()
            self.conn = db_connect(self.cfg.db_path)
            runs = list_runs(self.conn, limit=300)

        self._runs_cache = runs
        self.run_table.setRowCount(0)
        for r in runs:
            row = self.run_table.rowCount()
            self.run_table.insertRow(row)
            self.run_table.setItem(row, 0, QtWidgets.QTableWidgetItem(r["started_at"]))
            self.run_table.setItem(row, 1, QtWidgets.QTableWidgetItem(r["status"]))
            conf = "" if r["overall_confidence"] is None else f"{r['overall_confidence']:.3f}"
            self.run_table.setItem(row, 2, QtWidgets.QTableWidgetItem(conf))
            self.run_table.setItem(row, 3, QtWidgets.QTableWidgetItem(r["issuer_id"]))
            self.run_table.setItem(row, 4, QtWidgets.QTableWidgetItem(r["form_type"]))
            self.run_table.setItem(row, 5, QtWidgets.QTableWidgetItem(Path(r["pdf_path"]).name))

        self.run_table.resizeColumnsToContents()

    def on_run_selected(self) -> None:
        sel = self.run_table.selectionModel().selectedRows()
        if not sel:
            return
        idx = sel[0].row()
        run_row = self._runs_cache[idx]
        self._selected_run = run_row
        self._selected_pdf_path = run_row["pdf_path"]

        # load pdf preview
        self.pdf_preview.load_pdf(self._selected_pdf_path)

        # decisions
        dec = get_statement_decisions(self.conn, run_row["run_id"])
        self._dec_cache = dec
        self.decisions.setRowCount(0)
        for d in dec:
            row = self.decisions.rowCount()
            self.decisions.insertRow(row)
            self.decisions.setItem(row, 0, QtWidgets.QTableWidgetItem(d["statement_type"]))
            self.decisions.setItem(row, 1, QtWidgets.QTableWidgetItem(d["chosen_pages"] or ""))
            self.decisions.setItem(row, 2, QtWidgets.QTableWidgetItem(d["evidence_path"] or ""))
        self.decisions.resizeColumnsToContents()

        # Diagnostics
        try:
            self.load_diagnostics_for_selected_run()
        except Exception:
            pass

    def on_decision_selected(self) -> None:
        sel = self.decisions.selectionModel().selectedRows()
        if not sel:
            return
        idx = sel[0].row()
        d = self._dec_cache[idx]
        pages = d["chosen_pages"] or ""
        # chosen_pages is JSON string like "[48,49]" or "48"
        try:
            val = json.loads(pages) if pages.strip().startswith("[") else [int(pages)]
        except Exception:
            val = []
        if val:
            self.pdf_preview.set_page(int(val[0]))

    def open_artifacts(self) -> None:
        if not self._selected_run:
            return
        base = self._selected_run["artifacts_dir"] or self.cfg.artifacts_dir
        run_id = self._selected_run["run_id"]
        p = os.path.join(base, run_id)
        if os.path.exists(p):
            open_in_explorer(p)
        else:
            open_in_explorer(base)

    def open_pdf(self) -> None:
        if self._selected_pdf_path and os.path.exists(self._selected_pdf_path):
            open_in_explorer(self._selected_pdf_path)

    # ---------- Diagnostics & Fixes ----------
    def _build_diagnostics_tab(self) -> None:
        w = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(w)

        info = QtWidgets.QLabel(
            "Select a run in the Runs tab to view diagnostics and optional issuer-scoped fixes.\n"
            "Applied fixes are written to your per-user overrides folder and never mutate the global signature pack."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)

        # Left: diagnostics text
        left = QtWidgets.QWidget()
        left_layout = QtWidgets.QVBoxLayout(left)
        self.diag_run_label = QtWidgets.QLabel("Run: (none selected)")
        self.diag_run_label.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        left_layout.addWidget(self.diag_run_label)
        self.diag_text = QtWidgets.QPlainTextEdit()
        self.diag_text.setReadOnly(True)
        left_layout.addWidget(self.diag_text)
        splitter.addWidget(left)

        # Right: fix proposals
        right = QtWidgets.QWidget()
        right_layout = QtWidgets.QVBoxLayout(right)
        right_layout.addWidget(QtWidgets.QLabel("Proposed fixes (check to apply):"))

        self.fix_table = QtWidgets.QTableWidget(0, 4)
        self.fix_table.setHorizontalHeaderLabels(["Apply", "Kind", "Stmt", "Value / Detail"])
        self.fix_table.horizontalHeader().setStretchLastSection(True)
        right_layout.addWidget(self.fix_table)

        btns = QtWidgets.QHBoxLayout()
        self.btn_apply_fixes = QtWidgets.QPushButton("Apply selected fixes")
        self.btn_apply_fixes.clicked.connect(self.apply_selected_fixes)
        self.btn_apply_rerun = QtWidgets.QPushButton("Apply + rerun")
        self.btn_apply_rerun.clicked.connect(lambda: self.apply_selected_fixes(rerun=True))
        btns.addWidget(self.btn_apply_fixes)
        btns.addWidget(self.btn_apply_rerun)
        btns.addStretch(1)
        right_layout.addLayout(btns)

        self.overrides_path_label = QtWidgets.QLabel(f"Issuer overrides folder: {self.cfg.issuer_overrides_dir}")
        self.overrides_path_label.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        right_layout.addWidget(self.overrides_path_label)

        splitter.addWidget(right)
        splitter.setSizes([700, 500])

        layout.addWidget(splitter)

        self.tabs.addTab(w, "Diagnostics")

        self._fixes_cache: List[Dict[str, Any]] = []

    def _selected_run_dir(self) -> Optional[str]:
        if not self._selected_run:
            return None
        base = self._selected_run["artifacts_dir"] or self.cfg.artifacts_dir
        run_id = self._selected_run["run_id"]
        return os.path.join(base, run_id)

    def load_diagnostics_for_selected_run(self) -> None:
        run_dir = self._selected_run_dir()
        if not run_dir:
            self.diag_run_label.setText("Run: (none selected)")
            self.diag_text.setPlainText("")
            self.fix_table.setRowCount(0)
            self._fixes_cache = []
            return

        run_id = self._selected_run["run_id"] if self._selected_run else ""
        # sqlite3.Row does not implement .get(); access via mapping interface.
        try:
            issuer = self._selected_run["issuer_id"] if self._selected_run else ""
        except Exception:
            issuer = ""
        self.diag_run_label.setText(f"Run: {run_id} | Issuer: {issuer} | Artifacts: {run_dir}")

        diag_txt = os.path.join(run_dir, "diagnostics.txt")
        if os.path.exists(diag_txt):
            try:
                txt = Path(diag_txt).read_text(encoding="utf-8", errors="replace")
            except Exception:
                txt = "(failed to read diagnostics.txt)"
        else:
            txt = "No diagnostics file found for this run.\n\nTip: click 'Open artifacts' in the Runs tab to inspect run.json and evidence." 
        self.diag_text.setPlainText(txt)

        fixes_path = os.path.join(run_dir, "auto_fixes.json")
        fixes: List[Dict[str, Any]] = []
        if os.path.exists(fixes_path):
            try:
                fixes = json.loads(Path(fixes_path).read_text(encoding="utf-8")) or []
            except Exception:
                fixes = []

        self._fixes_cache = fixes
        self.fix_table.setRowCount(0)
        for fx in fixes:
            row = self.fix_table.rowCount()
            self.fix_table.insertRow(row)

            chk = QtWidgets.QTableWidgetItem("")
            chk.setFlags(QtCore.Qt.ItemFlag.ItemIsUserCheckable | QtCore.Qt.ItemFlag.ItemIsEnabled)
            chk.setCheckState(QtCore.Qt.CheckState.Unchecked)
            self.fix_table.setItem(row, 0, chk)

            self.fix_table.setItem(row, 1, QtWidgets.QTableWidgetItem(str(fx.get("kind", ""))))
            self.fix_table.setItem(row, 2, QtWidgets.QTableWidgetItem(str(fx.get("statement", ""))))

            detail = fx.get("value") or fx.get("engine") or fx.get("name") or ""
            if fx.get("kind") == "ENGINE_PREFERENCE":
                detail = f"{fx.get('engine')} / {fx.get('flavor')}"
            if fx.get("kind") == "CONFIG_HINT":
                detail = f"{fx.get('name')} = {fx.get('value')}"
            self.fix_table.setItem(row, 3, QtWidgets.QTableWidgetItem(str(detail)))

        self.fix_table.resizeColumnsToContents()

    def apply_selected_fixes(self, rerun: bool = False) -> None:
        if not self._selected_run:
            QtWidgets.QMessageBox.warning(self, "No run selected", "Select a run in the Runs tab first.")
            return

        try:
            issuer_val = self._selected_run["issuer_id"]
        except Exception:
            issuer_val = ""
        issuer = str(issuer_val or "").strip()
        if not issuer:
            QtWidgets.QMessageBox.warning(self, "Missing issuer", "Selected run is missing issuer_id.")
            return

        chosen: List[Dict[str, Any]] = []
        for i in range(self.fix_table.rowCount()):
            item = self.fix_table.item(i, 0)
            if item and item.checkState() == QtCore.Qt.CheckState.Checked:
                if i < len(self._fixes_cache):
                    chosen.append(self._fixes_cache[i])

        if not chosen:
            QtWidgets.QMessageBox.information(self, "No fixes selected", "Check at least one fix to apply.")
            return

        try:
            applied_n = self._apply_fixes_to_issuer_overrides(issuer, chosen)
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Failed", f"Failed to apply fixes: {e}")
            return

        QtWidgets.QMessageBox.information(self, "Applied", f"Applied {applied_n} fix(es) for {issuer}.\nOverrides saved to: {self.cfg.issuer_overrides_dir}")

        if rerun:
            self._rerun_selected_with_overrides()

    def _apply_fixes_to_issuer_overrides(self, issuer: str, fixes: List[Dict[str, Any]]) -> int:
        os.makedirs(self.cfg.issuer_overrides_dir, exist_ok=True)
        path = os.path.join(self.cfg.issuer_overrides_dir, f"{issuer}.json")
        if os.path.exists(path):
            try:
                data = json.loads(Path(path).read_text(encoding="utf-8")) or {}
            except Exception:
                data = {}
        else:
            data = {}

        if not isinstance(data, dict):
            data = {}

        data.setdefault("issuer_id", issuer)
        data.setdefault("signature_overrides", {})
        if not isinstance(data.get("signature_overrides"), dict):
            data["signature_overrides"] = {}

        sig_over: Dict[str, Any] = data["signature_overrides"]  # type: ignore
        sig_over.setdefault("title_keywords", {})
        if not isinstance(sig_over.get("title_keywords"), dict):
            sig_over["title_keywords"] = {}

        applied = 0
        for fx in fixes:
            kind = fx.get("kind")
            if kind == "ADD_TITLE_KEYWORD":
                stmt = str(fx.get("statement") or "").strip().upper()
                val = str(fx.get("value") or "").strip().upper()
                if stmt in ("IS", "BS", "CF") and val:
                    lst = sig_over["title_keywords"].get(stmt)
                    if not isinstance(lst, list):
                        lst = []
                    if val not in lst:
                        lst.append(val)
                        sig_over["title_keywords"][stmt] = lst
                        applied += 1
            elif kind == "ENGINE_PREFERENCE":
                eng = fx.get("engine")
                fla = fx.get("flavor")
                if eng in ("camelot", "pdfplumber"):
                    data["engine"] = eng
                    applied += 1
                if fla in ("stream", "lattice"):
                    data["flavor"] = fla
                    applied += 1
            elif kind == "CONFIG_HINT":
                # Stored for convenience; rerun uses UI settings.
                name = str(fx.get("name") or "").strip()
                data[name] = fx.get("value")
                applied += 1

        # Update timestamp
        data["updated_at"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')

        Path(path).write_text(json.dumps(data, indent=2), encoding="utf-8")
        return applied

    def _rerun_selected_with_overrides(self) -> None:
        """Rerun using the selected run's PDF and output location.

        We set engine to 'auto' so issuer engine preferences can take effect.
        """
        if not self._selected_run:
            return
        # sqlite3.Row does not implement .get(); access via mapping interface.
        try:
            pdf = self._selected_run["pdf_path"]
        except Exception:
            pdf = None
        try:
            out_csv_path = self._selected_run["out_csv"]
        except Exception:
            out_csv_path = None
        try:
            issuer = self._selected_run["issuer_id"]
        except Exception:
            issuer = None
        try:
            form = self._selected_run["form_type"]
        except Exception:
            form = None

        if pdf:
            self.pdf_path.setText(str(pdf))
        if issuer:
            self.ticker.setText(str(issuer))
        if form:
            # match combo text if possible
            for i in range(self.form_type.count()):
                if self.form_type.itemText(i) == str(form):
                    self.form_type.setCurrentIndex(i)
                    break

        if out_csv_path and os.path.isabs(str(out_csv_path)):
            out_dir = str(Path(out_csv_path).parent)
            out_name = str(Path(out_csv_path).name)
            self.out_dir.setText(out_dir)
            self.out_csv.setText(out_name)

        # Prefer auto so per-issuer engine preference can apply
        for i in range(self.engine.count()):
            if self.engine.itemText(i) == "auto":
                self.engine.setCurrentIndex(i)
                break

        # Jump to Ingest tab and run
        self.tabs.setCurrentIndex(0)
        self.run_pipeline()

    # ---------- Label ----------
    def _build_label_tab(self) -> None:
        w = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(w)

        top = QtWidgets.QHBoxLayout()
        self.lbl_run_id = QtWidgets.QLineEdit()
        self.lbl_run_id.setPlaceholderText("Paste/enter run_id or select a run in Runs tab and click 'Use selected'")
        btn_use = QtWidgets.QPushButton("Use selected run")
        btn_use.clicked.connect(self.use_selected_run_for_label)
        top.addWidget(QtWidgets.QLabel("Run ID"))
        top.addWidget(self.lbl_run_id, 1)
        top.addWidget(btn_use)
        layout.addLayout(top)

        form = QtWidgets.QFormLayout()
        self.gold_is = QtWidgets.QLineEdit()
        self.gold_bs = QtWidgets.QLineEdit()
        self.gold_cf = QtWidgets.QLineEdit()
        form.addRow("Gold IS pages (comma)", self.gold_is)
        form.addRow("Gold BS pages (comma)", self.gold_bs)
        form.addRow("Gold CF pages (comma)", self.gold_cf)
        layout.addLayout(form)

        btns = QtWidgets.QHBoxLayout()
        self.btn_save_label = QtWidgets.QPushButton("Save label JSON")
        self.btn_save_label.clicked.connect(self.save_label)
        self.btn_open_labels = QtWidgets.QPushButton("Open labels folder")
        self.btn_open_labels.clicked.connect(lambda: open_in_explorer(self.cfg.labels_dir))
        btns.addWidget(self.btn_save_label)
        btns.addWidget(self.btn_open_labels)
        btns.addStretch(1)
        layout.addLayout(btns)

        self.label_preview = PdfPreview()
        layout.addWidget(self.label_preview, 1)

        self.tabs.addTab(w, "Label")

    def use_selected_run_for_label(self) -> None:
        if not self._selected_run:
            QtWidgets.QMessageBox.information(self, "No run selected", "Select a run in the Runs tab first.")
            return
        run_id = self._selected_run["run_id"]
        self.lbl_run_id.setText(run_id)
        pdf = self._selected_run["pdf_path"]
        self.label_preview.load_pdf(pdf)

        # prefill from predicted chosen pages
        dec = get_statement_decisions(self.conn, run_id)
        def first_page(stmt: str) -> str:
            for d in dec:
                if d["statement_type"] == stmt and d["chosen_pages"]:
                    try:
                        pages = json.loads(d["chosen_pages"]) if d["chosen_pages"].strip().startswith("[") else [int(d["chosen_pages"])]
                        return str(pages[0]) if pages else ""
                    except Exception:
                        return ""
            return ""

        self.gold_is.setText(first_page("IS"))
        self.gold_bs.setText(first_page("BS"))
        self.gold_cf.setText(first_page("CF"))

    def _parse_pages(self, s: str) -> List[int]:
        s = clean_arg(s)
        if not s:
            return []
        parts = [p.strip() for p in s.split(",") if p.strip()]
        out = []
        for p in parts:
            try:
                out.append(int(p))
            except Exception:
                pass
        return out

    def save_label(self) -> None:
        run_id = clean_arg(self.lbl_run_id.text())
        if not run_id:
            QtWidgets.QMessageBox.warning(self, "Missing run_id", "Provide a run_id (or click 'Use selected run').")
            return

        # lookup document info
        q = """
        SELECT r.run_id, d.issuer_id, d.form_type, d.pdf_path
        FROM run r JOIN document d ON d.document_id = r.document_id
        WHERE r.run_id = ?
        """
        row = self.conn.execute(q, (run_id,)).fetchone()
        if not row:
            QtWidgets.QMessageBox.warning(self, "Unknown run_id", "Run not found in DB.")
            return

        pdf_path = row["pdf_path"]
        if not os.path.exists(pdf_path):
            QtWidgets.QMessageBox.warning(self, "PDF missing", f"PDF not found: {pdf_path}")
            return

        gold = {
            "IS": self._parse_pages(self.gold_is.text()),
            "BS": self._parse_pages(self.gold_bs.text()),
            "CF": self._parse_pages(self.gold_cf.text()),
        }

        doc_key = f"{row['issuer_id']}_{Path(pdf_path).stem}"
        label = {
            "document_key": doc_key,
            "pdf_path": pdf_path,
            "issuer_id": row["issuer_id"],
            "form_type": row["form_type"],
            "gold_pages": gold,
        }

        ensure_dir(self.cfg.labels_dir)
        out_path = os.path.join(self.cfg.labels_dir, f"{doc_key}.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(label, f, indent=2)

        QtWidgets.QMessageBox.information(self, "Saved", f"Saved label:\n{out_path}")
        open_in_explorer(self.cfg.labels_dir)

    # ---------- Settings ----------
    def _build_settings_tab(self) -> None:
        w = QtWidgets.QWidget()
        layout = QtWidgets.QFormLayout(w)

        self.db_edit = QtWidgets.QLineEdit(self.cfg.db_path)
        self.art_edit = QtWidgets.QLineEdit(self.cfg.artifacts_dir)
        self.lab_edit = QtWidgets.QLineEdit(self.cfg.labels_dir)
        self.ovr_edit = QtWidgets.QLineEdit(self.cfg.issuer_overrides_dir)

        btn_db = QtWidgets.QPushButton("Browse…")
        btn_db.clicked.connect(self.browse_db)
        row_db = QtWidgets.QHBoxLayout(); row_db.addWidget(self.db_edit); row_db.addWidget(btn_db)

        btn_art = QtWidgets.QPushButton("Browse…")
        btn_art.clicked.connect(self.browse_artifacts)
        row_art = QtWidgets.QHBoxLayout(); row_art.addWidget(self.art_edit); row_art.addWidget(btn_art)

        btn_lab = QtWidgets.QPushButton("Browse…")
        btn_lab.clicked.connect(self.browse_labels)
        row_lab = QtWidgets.QHBoxLayout(); row_lab.addWidget(self.lab_edit); row_lab.addWidget(btn_lab)

        btn_ovr = QtWidgets.QPushButton("Browse…")
        btn_ovr.clicked.connect(self.browse_overrides)
        row_ovr = QtWidgets.QHBoxLayout(); row_ovr.addWidget(self.ovr_edit); row_ovr.addWidget(btn_ovr)

        layout.addRow("SQLite DB path", row_db)
        layout.addRow("Artifacts dir", row_art)
        layout.addRow("Labels dir", row_lab)
        layout.addRow("Issuer overrides dir", row_ovr)

        btn_apply = QtWidgets.QPushButton("Apply settings")
        btn_apply.clicked.connect(self.apply_settings)
        layout.addRow(btn_apply)

        self.tabs.addTab(w, "Settings")

    def browse_db(self) -> None:
        p, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Select DB file", self.db_edit.text(), "SQLite (*.sqlite *.db)")
        if p:
            self.db_edit.setText(p)

    def browse_artifacts(self) -> None:
        p = QtWidgets.QFileDialog.getExistingDirectory(self, "Select artifacts directory")
        if p:
            self.art_edit.setText(p)

    def browse_labels(self) -> None:
        p = QtWidgets.QFileDialog.getExistingDirectory(self, "Select labels directory")
        if p:
            self.lab_edit.setText(p)

    def browse_overrides(self) -> None:
        p = QtWidgets.QFileDialog.getExistingDirectory(self, "Select issuer overrides directory")
        if p:
            self.ovr_edit.setText(p)

    def apply_settings(self) -> None:
        self.cfg.db_path = clean_arg(self.db_edit.text())
        self.cfg.artifacts_dir = ensure_dir(clean_arg(self.art_edit.text()))
        self.cfg.labels_dir = ensure_dir(clean_arg(self.lab_edit.text()))
        self.cfg.issuer_overrides_dir = ensure_dir(clean_arg(self.ovr_edit.text()))

        # reconnect
        try:
            self.conn.close()
        except Exception:
            pass
        self.conn = db_connect(self.cfg.db_path)
        QtWidgets.QMessageBox.information(self, "Applied", "Settings applied. Runs will refresh.")
        self.refresh_runs()


def _seed_user_files(repo_root: str, base: Path) -> tuple[str, str, str]:
    """Seed writable user folders/files from the bundled repo folder.

    Returns (signature_file_default, signature_packs_dir, labels_dir)
    """
    repo = Path(repo_root)

    # signature packs (optional for desktop UI, but useful for the "learning" workflow)
    packs_src = repo / "signature_packs"
    packs_dst = base / "signature_packs"
    if packs_src.exists() and not packs_dst.exists():
        shutil.copytree(packs_src, packs_dst)

    # labels templates
    labels_src = repo / "labels"
    labels_dst = base / "labels"
    labels_dst.mkdir(parents=True, exist_ok=True)
    if labels_src.exists():
        # copy only missing files (avoid clobbering user's labels)
        for f in labels_src.glob("*"):
            if f.is_file():
                target = labels_dst / f.name
                if not target.exists():
                    shutil.copy2(f, target)

    # default signature json
    sig_src = repo / "statement_signatures_default_v1.json"
    sig_dst = base / "statement_signatures_default_v1.json"
    if sig_src.exists() and not sig_dst.exists():
        shutil.copy2(sig_src, sig_dst)

    return str(sig_dst), str(packs_dst), str(labels_dst)


def run_app(repo_root: str) -> None:
    app = QtWidgets.QApplication(sys.argv)

    base = user_data_dir()
    sig_default, packs_dir, labels_dir = _seed_user_files(repo_root, base)

    cfg = AppConfig(
        repo_root=repo_root,
        db_path=str(base / "fs_learning.sqlite"),
        artifacts_dir=ensure_dir(str(base / "artifacts")),
        labels_dir=ensure_dir(labels_dir),
        signature_file_default=sig_default,
        issuer_overrides_dir=ensure_dir(str(base / "issuer_overrides")),
    )
    w = MainWindow(cfg)
    w.show()
    sys.exit(app.exec())
