
"""
Streamlit Analyst Console (Deterministic)

Purpose:
- Make it easy to ingest PDFs, review deterministic decisions, create gold labels,
  inspect proposals, and run corpus replay — WITHOUT changing numbers or bypassing gating.

How it stays safe:
- The UI only calls your existing deterministic scripts and edits label/config files.
- No automatic promotion or config edits happen here unless you explicitly add them.
- Everything is auditable: runs are read from SQLite + artifacts, labels are JSON files.

Run:
  pip install -r requirements_ui.txt
  streamlit run ui_app.py

Notes:
- PDF rendering uses PyMuPDF ("fitz") if available; otherwise, the UI falls back to text-only.
"""
from __future__ import annotations

import os
import json
import sqlite3
import subprocess
import datetime as dt
from dataclasses import dataclass
from typing import Dict, Any, List, Optional, Tuple

import streamlit as st

# Optional PDF renderer
try:
    import fitz  # PyMuPDF
    _HAS_FITZ = True
except Exception:
    _HAS_FITZ = False


# -----------------------------
# Config helpers
# -----------------------------
def abs_path(p: str) -> str:
    return os.path.abspath(os.path.expanduser(p))

def now_utc() -> str:
    return dt.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"

def connect_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn

def fetchall(conn: sqlite3.Connection, q: str, args: Tuple = ()) -> List[sqlite3.Row]:
    cur = conn.cursor()
    cur.execute(q, args)
    return cur.fetchall()

def fetchone(conn: sqlite3.Connection, q: str, args: Tuple = ()) -> Optional[sqlite3.Row]:
    cur = conn.cursor()
    cur.execute(q, args)
    return cur.fetchone()

def safe_json_load(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None

def safe_json_dump(path: str, obj: Any) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)

def repo_root() -> str:
    return os.path.dirname(__file__)

def script_path(name: str) -> str:
    return os.path.join(repo_root(), name)


# -----------------------------
# PDF render
# -----------------------------
@st.cache_data(show_spinner=False)
def render_page_png(pdf_path: str, page_no_1based: int, zoom: float = 2.0) -> Optional[bytes]:
    if not _HAS_FITZ:
        return None
    try:
        doc = fitz.open(pdf_path)
        # your pipeline uses 1-based page numbers; fitz is 0-based
        idx = max(0, page_no_1based - 1)
        page = doc.load_page(idx)
        mat = fitz.Matrix(zoom, zoom)
        pix = page.get_pixmap(matrix=mat)
        return pix.tobytes("png")
    except Exception:
        return None

@st.cache_data(show_spinner=False)
def get_page_text_head(pdf_path: str, page_no_1based: int, max_chars: int = 3000) -> str:
    # fallback: quick text for review if images unavailable
    try:
        if _HAS_FITZ:
            doc = fitz.open(pdf_path)
            idx = max(0, page_no_1based - 1)
            page = doc.load_page(idx)
            txt = page.get_text("text") or ""
            return (txt[:max_chars]).strip()
    except Exception:
        pass
    return ""


# -----------------------------
# UI components
# -----------------------------
def banner() -> None:
    st.markdown("## Financial Statement Learning Console (Deterministic)")
    st.caption("Review runs, label gold pages, replay corpus metrics, and inspect proposals — without changing extracted numbers.")

def sidebar_settings() -> Dict[str, Any]:
    st.sidebar.header("Settings")
    default_db = abs_path(os.path.join(repo_root(), "fs_learning.sqlite"))
    default_artifacts = abs_path(os.path.join(repo_root(), "artifacts"))
    default_labels = abs_path(os.path.join(repo_root(), "labels"))
    default_replay_artifacts = abs_path(os.path.join(repo_root(), "artifacts_replay"))

    db_path = st.sidebar.text_input("SQLite DB", value=default_db)
    artifacts_dir = st.sidebar.text_input("Run artifacts dir", value=default_artifacts)
    labels_dir = st.sidebar.text_input("Labels dir", value=default_labels)
    replay_dir = st.sidebar.text_input("Replay artifacts dir", value=default_replay_artifacts)
    st.sidebar.divider()
    return {
        "db_path": db_path,
        "artifacts_dir": artifacts_dir,
        "labels_dir": labels_dir,
        "replay_dir": replay_dir,
    }

def run_subprocess(cmd: List[str], cwd: Optional[str] = None) -> Tuple[int, str]:
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    return proc.returncode, out


# -----------------------------
# Pages
# -----------------------------
def page_ingest(cfg: Dict[str, Any]) -> None:
    st.subheader("Ingest & Run")
    st.write("Run your deterministic pipeline wrapper and record artifacts/DB entries.")
    st.info("This UI calls `pipeline_v21_self_learning.py`. It does not modify your extraction logic.")

    pdf_path = st.text_input("PDF path", value="")
    company = st.text_input("Company name", value="")
    ticker = st.text_input("Ticker", value="")
    form = st.selectbox("Form type", ["10-K", "10-Q"])
    out_dir = st.text_input("Output directory", value=abs_path(os.path.join(repo_root(), "out")))
    out_csv = st.text_input("Output CSV filename", value=f"{ticker or 'output'}.csv")

    col1, col2 = st.columns(2)
    with col1:
        toc_narrow = st.checkbox("TOC narrow", value=True)
        enable_learning = st.checkbox("Enable learning sidecar (profiles + proposals)", value=True)
    with col2:
        full_scan = st.checkbox("Full scan", value=False)
        debug = st.checkbox("Debug", value=False)

    engine = st.selectbox("Engine", ["auto", "camelot", "pdfplumber"], index=0)
    flavor = st.selectbox("Flavor", ["stream", "lattice"], index=0)

    scan_start = st.number_input("Scan start (page)", min_value=1, value=1, step=1)
    default_scan_end = 160 if form == "10-K" else 60
    scan_end = st.number_input("Scan end (page)", min_value=1, value=int(default_scan_end), step=1)

    signature_file = st.text_input("Signature file (optional)", value="")
    fy_end_mmdd = st.text_input("FY end mm-dd (optional)", value="")

    if st.button("Run pipeline", type="primary", disabled=not pdf_path or not ticker or not company):
        os.makedirs(out_dir, exist_ok=True)
        cmd = [
            "python", script_path("pipeline_v21_self_learning.py"),
            abs_path(pdf_path),
            "--company", company,
            "--ticker", ticker,
            "--form", form,
            "--out", out_csv,
            "--out_dir", out_dir,
            "--db", cfg["db_path"],
            "--artifacts_dir", cfg["artifacts_dir"],
            "--engine", engine,
            "--flavor", flavor,
            "--scan_start", str(int(scan_start)),
            "--scan_end", str(int(scan_end)),
        ]
        if full_scan:
            cmd.append("--full_scan")
        if not toc_narrow:
            cmd.append("--no_toc_narrow")
        if debug:
            cmd.append("--debug")
        if enable_learning:
            cmd.append("--enable_learning")
        if signature_file.strip():
            cmd += ["--signature_file", signature_file.strip()]
        if fy_end_mmdd.strip():
            cmd += ["--fy_end_mmdd", fy_end_mmdd.strip()]

        code, out = run_subprocess(cmd, cwd=repo_root())
        if code == 0:
            st.success("Pipeline finished. See output + artifacts.")
        else:
            st.error(f"Pipeline failed (exit={code}).")
        st.code(out)

def page_runs(cfg: Dict[str, Any]) -> None:
    st.subheader("Runs")
    if not os.path.exists(cfg["db_path"]):
        st.warning("DB not found. Run ingestion first or point to an existing fs_learning.sqlite.")
        return
    conn = connect_db(cfg["db_path"])
    rows = fetchall(conn, "SELECT run_id, started_at, ended_at, status, overall_confidence, out_csv, artifacts_dir FROM run ORDER BY started_at DESC LIMIT 200")
    if not rows:
        st.info("No runs yet.")
        return

    # Select a run
    options = [f"{r['started_at']} | {r['status']} | conf={r['overall_confidence']:.3f} | {r['run_id']}" for r in rows]
    idx = st.selectbox("Select run", range(len(options)), format_func=lambda i: options[i])
    run_id = rows[idx]["run_id"]
    artifacts_dir = rows[idx]["artifacts_dir"]
    run_json_path = os.path.join(artifacts_dir, run_id, "run.json")

    st.markdown("### Run Summary")
    st.write({"run_id": run_id, "status": rows[idx]["status"], "overall_confidence": rows[idx]["overall_confidence"], "out_csv": rows[idx]["out_csv"]})
    run_json = safe_json_load(run_json_path)
    if not run_json:
        st.warning(f"Missing run.json at {run_json_path}")
        return

    st.markdown("### Decisions")
    st.json(run_json.get("decisions", {}), expanded=False)

    st.markdown("### Candidate pages (Top-k)")
    pdf_path = run_json.get("document", {}).get("pdf_path")
    if not pdf_path or not os.path.exists(pdf_path):
        st.warning("PDF path not found on disk for rendering.")
        pdf_path = None

    # Per statement viewer + label draft
    st.divider()
    st.markdown("### Review & Label (quick)")
    st.caption("Pick the correct pages and save a gold label JSON into labels/.")

    pred = run_json.get("decisions", {})
    default_is = pred.get("IS", {}).get("chosen_pages", []) if pred else []
    default_bs = pred.get("BS", {}).get("chosen_pages", []) if pred else []
    default_cf = pred.get("CF", {}).get("chosen_pages", []) if pred else []

    # Candidate lists
    topk = run_json.get("candidates_top", {})
    # Build page pool for widget options
    pool = set()
    for stmt in ("IS","BS","CF"):
        for c in (topk.get(stmt, []) or []):
            try:
                pool.add(int(c.get("page_no", 0)))
            except Exception:
                pass
        for p in (pred.get(stmt, {}).get("chosen_pages", []) or []):
            try:
                pool.add(int(p))
            except Exception:
                pass
    page_options = sorted([p for p in pool if p > 0])

    colA, colB, colC = st.columns(3)
    with colA:
        is_pages = st.multiselect("Gold IS pages", options=page_options, default=[p for p in default_is if p in page_options])
        is_period = st.selectbox("IS period", ["FY","Q1","Q2","Q3","Q4","YTD_Q1","YTD_Q2","YTD_Q3","POINT_IN_TIME","UNKNOWN"], index=0)
    with colB:
        bs_pages = st.multiselect("Gold BS pages", options=page_options, default=[p for p in default_bs if p in page_options])
        bs_period = st.selectbox("BS period", ["POINT_IN_TIME","FY","Q1","Q2","Q3","Q4","UNKNOWN"], index=0)
    with colC:
        cf_pages = st.multiselect("Gold CF pages", options=page_options, default=[p for p in default_cf if p in page_options])
        cf_period = st.selectbox("CF period", ["FY","Q1","Q2","Q3","Q4","YTD_Q1","YTD_Q2","YTD_Q3","UNKNOWN"], index=0)

    doc = run_json.get("document", {})
    issuer_id = doc.get("issuer_id", "")
    form_type = doc.get("form_type", "10-K")
    doc_key_default = f"{issuer_id}_{form_type.replace('-','')}_{os.path.basename(pdf_path)[:40] if pdf_path else run_id[:8]}"
    document_key = st.text_input("document_key", value=doc_key_default)

    notes_fp = st.text_input("notes_false_positive_pages (comma-separated)", value="")

    if st.button("Save gold label JSON", type="primary", disabled=not issuer_id or not document_key):
        os.makedirs(cfg["labels_dir"], exist_ok=True)
        label_path = os.path.join(cfg["labels_dir"], f"{document_key}.json")
        fp_pages = []
        if notes_fp.strip():
            try:
                fp_pages = [int(x.strip()) for x in notes_fp.split(",") if x.strip().isdigit()]
            except Exception:
                fp_pages = []

        label_obj = {
            "document_key": document_key,
            "pdf_path": pdf_path or doc.get("pdf_path") or "",
            "issuer_id": issuer_id,
            "form_type": form_type,
            "gold_pages": {"IS": sorted(is_pages), "BS": sorted(bs_pages), "CF": sorted(cf_pages)},
            "period_gold": {"IS": is_period, "BS": bs_period, "CF": cf_period},
            "notes_false_positive_pages": fp_pages
        }
        safe_json_dump(label_path, label_obj)
        st.success(f"Saved label: {label_path}")

    st.divider()
    st.markdown("### Page viewer")
    stmt = st.selectbox("Statement", ["IS","BS","CF"], index=0)
    candidates = topk.get(stmt, []) or []
    if not candidates:
        st.info("No candidates recorded in run.json.")
        return
    cand_pages = [int(c.get("page_no", 0)) for c in candidates if int(c.get("page_no", 0)) > 0]
    sel_page = st.selectbox("Candidate page", cand_pages, index=0)

    if pdf_path:
        img = render_page_png(pdf_path, sel_page, zoom=2.0)
        if img:
            st.image(img, caption=f"{stmt} candidate page {sel_page}", use_container_width=True)
        else:
            st.warning("PDF rendering unavailable. Showing text extract head.")
            st.text(get_page_text_head(pdf_path, sel_page))
    else:
        st.info("PDF path missing; cannot render pages.")
        st.json(candidates[0], expanded=False)

    st.markdown("**Candidate reasons / score**")
    chosen = [c for c in candidates if int(c.get("page_no", 0)) == sel_page]
    if chosen:
        st.json(chosen[0], expanded=False)

def page_replay(cfg: Dict[str, Any]) -> None:
    st.subheader("Replay (Corpus Metrics)")
    st.write("Runs deterministic replay using your labels and writes a replay report into SQLite + JSON artifact.")

    db_path = cfg["db_path"]
    labels_dir = cfg["labels_dir"]
    artifacts_dir = cfg["replay_dir"]

    corpus_id = st.text_input("corpus_id", value="local_corpus")
    scan_end_default = 160
    scan_end = st.number_input("scan_end", min_value=10, value=int(scan_end_default), step=10)
    toc_narrow = st.checkbox("TOC narrow", value=True)
    full_scan = st.checkbox("Full scan", value=False)

    if st.button("Run replay", type="primary"):
        os.makedirs(artifacts_dir, exist_ok=True)
        cmd = [
            "python", script_path("replay_runner.py"),
            "--db", db_path,
            "--labels_dir", labels_dir,
            "--corpus_id", corpus_id,
            "--artifacts_dir", artifacts_dir,
            "--scan_end", str(int(scan_end)),
        ]
        if full_scan:
            cmd.append("--full_scan")
        if not toc_narrow:
            cmd.append("--no_toc_narrow")

        code, out = run_subprocess(cmd, cwd=repo_root())
        if code == 0:
            st.success("Replay complete.")
        else:
            st.error(f"Replay failed (exit={code}).")
        st.code(out)

    # Show latest replay reports
    if os.path.exists(db_path):
        conn = connect_db(db_path)
        rows = fetchall(conn, "SELECT replay_report_id, created_at, corpus_id, status FROM replay_report ORDER BY created_at DESC LIMIT 50")
        if rows:
            st.markdown("### Recent replay reports")
            pick = st.selectbox("Select replay report", range(len(rows)), format_func=lambda i: f"{rows[i]['created_at']} | {rows[i]['corpus_id']} | {rows[i]['status']} | {rows[i]['replay_report_id']}")
            rid = rows[pick]["replay_report_id"]
            row = fetchone(conn, "SELECT metrics_json FROM replay_report WHERE replay_report_id=?", (rid,))
            if row:
                rep = json.loads(row["metrics_json"])
                st.markdown("### Aggregate metrics")
                st.json(rep.get("aggregate", {}), expanded=False)

                st.markdown("### Per-document")
                docs = rep.get("per_document", [])
                if docs:
                    # compact table
                    view_rows = []
                    for d in docs:
                        m = d.get("metrics", {}).get("macro", {})
                        view_rows.append({
                            "document_key": d.get("document_key"),
                            "issuer": d.get("issuer_id"),
                            "form": d.get("form_type"),
                            "anchor_exact_mean": m.get("anchor_exact_mean"),
                            "jaccard_mean": m.get("jaccard_mean"),
                            "topk_mean": m.get("topk_mean"),
                            "fp_rate": d.get("false_positive_rate"),
                            "runtime_sec": d.get("runtime_sec"),
                        })
                    st.dataframe(view_rows, use_container_width=True)

def page_proposals(cfg: Dict[str, Any]) -> None:
    st.subheader("Signature Proposals (Queue)")
    st.write("These are **suggestions only** created by the learning sidecar. They are not applied automatically.")

    if not os.path.exists(cfg["db_path"]):
        st.warning("DB not found.")
        return
    conn = connect_db(cfg["db_path"])
    rows = fetchall(conn, "SELECT proposal_id, created_at, issuer_id, form_type, target_pack, statement_type, proposal_kind, status FROM signature_proposal ORDER BY created_at DESC LIMIT 300")
    if not rows:
        st.info("No proposals yet. Run pipeline with --enable_learning.")
        return

    options = [f"{r['created_at']} | {r['status']} | {r['proposal_kind']} | {r['issuer_id']} | {r['proposal_id']}" for r in rows]
    idx = st.selectbox("Select proposal", range(len(options)), format_func=lambda i: options[i])
    proposal_id = rows[idx]["proposal_id"]
    row = fetchone(conn, "SELECT * FROM signature_proposal WHERE proposal_id=?", (proposal_id,))
    if not row:
        return

    st.markdown("### Proposal detail")
    st.write({k: row[k] for k in row.keys() if k not in ("proposed_change", "supporting_evidence")})
    st.markdown("**Proposed change**")
    st.json(json.loads(row["proposed_change"]), expanded=False)
    st.markdown("**Supporting evidence**")
    st.json(json.loads(row["supporting_evidence"]), expanded=False)

    
    st.divider()
    st.markdown("### Build candidate pack from proposals")
    st.caption("Select proposals, create a candidate signature pack JSON, then gate it by replay (baseline vs candidate).")

    # Multi-select proposals
    all_rows = fetchall(conn, "SELECT proposal_id, created_at, proposal_kind, issuer_id, status FROM signature_proposal ORDER BY created_at DESC LIMIT 300")
    id_to_label = {r["proposal_id"]: f"{r['created_at']} | {r['status']} | {r['proposal_kind']} | {r['issuer_id']}" for r in all_rows}
    selected_ids = st.multiselect("Select proposal_ids", options=list(id_to_label.keys()), format_func=lambda pid: id_to_label.get(pid, pid))

    base_sig_default = abs_path(os.path.join(repo_root(), "signature_packs", "statement_signatures_v1.json"))
    base_sig = st.text_input("Base signature file (absolute path)", value=base_sig_default)
    cand_out_dir = st.text_input("Candidate output dir", value=abs_path(os.path.join(repo_root(), "signature_packs", "candidates")))

    colx, coly = st.columns(2)
    with colx:
        if st.button("Apply selected proposals → create candidate", disabled=(len(selected_ids)==0), type="primary"):
            cmd = ["python", script_path("apply_proposals.py"),
                   "--db", cfg["db_path"],
                   "--proposal_ids", ",".join(selected_ids),
                   "--base_signature_file", base_sig,
                   "--out_dir", cand_out_dir]
            code, out = run_subprocess(cmd, cwd=repo_root())
            if code == 0:
                st.success("Candidate created.")
            else:
                st.error("Failed to create candidate.")
            st.code(out)

    # Show recent candidates
    st.markdown("### Candidates")
    cands = fetchall(conn, "SELECT candidate_id, created_at, status, candidate_signature_file, replay_baseline_id, replay_candidate_id FROM candidate_config ORDER BY created_at DESC LIMIT 50")
    if cands:
        cand_labels = [f"{c['created_at']} | {c['status']} | {c['candidate_id']}" for c in cands]
        pick = st.selectbox("Select candidate", range(len(cands)), format_func=lambda i: cand_labels[i])
        cand_id = cands[pick]["candidate_id"]
        st.write({
            "candidate_id": cand_id,
            "status": cands[pick]["status"],
            "candidate_signature_file": cands[pick]["candidate_signature_file"],
            "replay_baseline_id": cands[pick]["replay_baseline_id"],
            "replay_candidate_id": cands[pick]["replay_candidate_id"],
        })

        gate_scan_end = st.number_input("Gate scan_end", min_value=10, value=160, step=10)
        gate_toc_narrow = st.checkbox("Gate: TOC narrow", value=True, key="gate_toc")
        gate_full_scan = st.checkbox("Gate: Full scan", value=False, key="gate_full")

        colg1, colg2 = st.columns(2)
        with colg1:
            if st.button("Run gate (baseline vs candidate)"):
                cmd = ["python", script_path("gate_and_promote.py"),
                       "--db", cfg["db_path"],
                       "--candidate_id", cand_id,
                       "--labels_dir", cfg["labels_dir"],
                       "--artifacts_dir", cfg["replay_dir"],
                       "--scan_end", str(int(gate_scan_end))]
                if not gate_toc_narrow:
                    cmd.append("--no_toc_narrow")
                if gate_full_scan:
                    cmd.append("--full_scan")
                code, out = run_subprocess(cmd, cwd=repo_root())
                if code == 0:
                    st.success("Gate completed.")
                else:
                    st.error("Gate failed.")
                st.code(out)

        with colg2:
            if st.button("Auto-promote if pass"):
                cmd = ["python", script_path("gate_and_promote.py"),
                       "--db", cfg["db_path"],
                       "--candidate_id", cand_id,
                       "--labels_dir", cfg["labels_dir"],
                       "--artifacts_dir", cfg["replay_dir"],
                       "--scan_end", str(int(gate_scan_end)),
                       "--auto_promote",
                       "--approved_by", "ui_human"]
                if not gate_toc_narrow:
                    cmd.append("--no_toc_narrow")
                if gate_full_scan:
                    cmd.append("--full_scan")
                code, out = run_subprocess(cmd, cwd=repo_root())
                if code == 0:
                    st.success("Gate + promote finished.")
                else:
                    st.error("Gate/promote failed.")
                st.code(out)

    else:
        st.info("No candidates yet. Create one above.")


def page_about() -> None:
    st.subheader("About / Guardrails")
    st.markdown("""
**This console is designed to keep your system deterministic and auditable.**

- Final page selection remains your deterministic logic.
- “Learning” only produces:
  - issuer_profile aggregations (stats, preferences)
  - signature proposals (not applied)
- Replay is the gatekeeper: promote only after corpus replay improves or does not regress.

Recommended workflow:
1) Run pipeline → inspect run → save gold label
2) Build a small corpus of labels across issuers/forms
3) Run replay after every proposed change
""")

# -----------------------------
# App router
# -----------------------------
def main() -> None:
    st.set_page_config(page_title="FS Learning Console", layout="wide")
    banner()
    cfg = sidebar_settings()

    page = st.sidebar.radio("Navigate", ["Ingest", "Runs", "Replay", "Proposals", "About"], index=1)
    if page == "Ingest":
        page_ingest(cfg)
    elif page == "Runs":
        page_runs(cfg)
    elif page == "Replay":
        page_replay(cfg)
    elif page == "Proposals":
        page_proposals(cfg)
    else:
        page_about()

if __name__ == "__main__":
    main()
