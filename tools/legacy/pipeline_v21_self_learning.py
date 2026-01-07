
"""
Self-learning MVP wrapper around your existing deterministic extractor.

What this adds (without changing your extraction logic):
- SQLite run registry + artifacts folder (run.json + decision traces)
- Issuer profile aggregation (advisory only)
- Signature proposal queue (suggestions only; never auto-applied)
- Replay-friendly metadata (run_id, config refs)

This wrapper imports your original pipeline module and calls its run_pipeline(),
then records decisions + evidence in an auditable way.

Source algorithm file: python_extract_10k_pipeline_v20_with_outdir_tocdynamic_v6_mcd_fixes.py
"""
from __future__ import annotations

import argparse
import json
import os
import uuid
import datetime as dt
from typing import Dict, Any, List, Tuple, Optional

import sqlite3

# Import your existing implementation (kept intact)
import importlib.util
import sys

# Ensure bundled sibling packages (fs_learning, etc.) are importable when running via runpy in a frozen app
THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if THIS_DIR and THIS_DIR not in sys.path:
    sys.path.insert(0, THIS_DIR)

SRC_PATH = os.path.join(os.path.dirname(__file__), "python_extract_10k_pipeline_v20_with_outdir_tocdynamic_v6_mcd_fixes.py")
_spec = importlib.util.spec_from_file_location("orig_pipeline", SRC_PATH)
orig = importlib.util.module_from_spec(_spec)  # type: ignore
sys.modules[_spec.name] = orig  # ensure dataclasses can resolve module namespace
assert _spec and _spec.loader
_spec.loader.exec_module(orig)  # type: ignore

import fs_learning.db as dbm
import fs_learning.artifacts as art
import fs_learning.issuer_profile as ip
import fs_learning.proposals as prop
from fs_learning.signature_merge import deep_merge
from fs_learning.diagnostics import build_diagnostics, write_diagnostics

# Best-effort header snippet extraction for diagnostics/fix proposals.
try:
    import pdfplumber  # type: ignore
    HAS_PDFPLUMBER = True
except Exception:
    pdfplumber = None  # type: ignore
    HAS_PDFPLUMBER = False

def utcnow() -> str:
    # timezone-aware UTC timestamp (avoids deprecated utcnow())
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def extract_header_snippet(pdf_path: str, page_1based: int, *, max_lines: int = 80) -> str:
    """Extract a small header snippet from a page.

    Deterministic, best-effort. If pdfplumber is unavailable or extraction fails,
    returns an empty string.
    """
    if not HAS_PDFPLUMBER or pdfplumber is None:
        return ""
    try:
        with pdfplumber.open(pdf_path) as pdf:
            p = pdf.pages[max(0, int(page_1based) - 1)]
            text = p.extract_text() or ""
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            return "\n".join(lines[:max_lines])
    except Exception:
        return ""


def count_csv_rows(path: str) -> int:
    """Count data rows in a CSV (excluding header). Deterministic and fast."""
    try:
        if not path or not os.path.exists(path):
            return 0
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            n = -1
            for n, _ in enumerate(f):
                pass
        return max(0, n)  # n is last index; subtract header => n
    except Exception:
        return 0

def compute_stmt_confidence(ev_list: List[Any]) -> Tuple[float, Optional[int], Optional[int], Optional[List[str]]]:
    """
    Deterministic confidence proxy from score margin:
      conf = sigmoid((best-second)/25) clipped.
    Returns (conf, best, second, reasons_of_best)
    """
    if not ev_list:
        return 0.0, None, None, None
    best = ev_list[0]
    best_score = int(getattr(best, "score", 0))
    best_reasons = list(getattr(best, "reasons", []) or [])
    second_score = int(getattr(ev_list[1], "score", 0)) if len(ev_list) > 1 else 0
    margin = max(0, best_score - second_score)
    # simple sigmoid-ish mapping (deterministic, no ML)
    conf = margin / (margin + 25.0)
    conf = max(0.0, min(1.0, conf))
    return conf, best_score, second_score, best_reasons

def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("pdf_path")
    p.add_argument("--company", required=True)
    p.add_argument("--ticker", required=True)
    p.add_argument("--form", default="10-K", choices=["10-K", "10-Q"])
    p.add_argument("--out", required=True)
    p.add_argument("--out_dir", default=".")
    p.add_argument("--signature_file", default=None)
    p.add_argument("--engine", default="auto", choices=["auto","camelot","pdfplumber"])
    p.add_argument("--flavor", default="stream", choices=["stream","lattice"])
    p.add_argument("--fy_end_mmdd", default=None)
    p.add_argument("--scan_start", type=int, default=1)
    p.add_argument("--scan_end", type=int, default=None)
    p.add_argument("--full_scan", action="store_true")
    p.add_argument("--no_toc_narrow", action="store_true")
    p.add_argument("--cluster_span", type=int, default=6)
    p.add_argument("--cluster_top_k", type=int, default=8)
    p.add_argument("--debug", action="store_true")

    # new: self-learning plumbing
    p.add_argument("--db", dest="db_path", default=os.path.join(".", "fs_learning.sqlite"), help="SQLite DB path")
    p.add_argument("--artifacts_dir", default=os.path.join(".", "artifacts"), help="Run artifacts root folder")
    p.add_argument("--enable_learning", action="store_true", help="If set, update issuer_profile and enqueue proposals (still gated; no auto-apply).")

    # Option 1: issuer-scoped overrides only (no global pack mutation)
    p.add_argument(
        "--issuer_overrides_dir",
        default=None,
        help="Folder containing issuer override JSON files (<TICKER>.json).",
    )

    args = p.parse_args()
    os.makedirs(args.out_dir, exist_ok=True)
    os.makedirs(args.artifacts_dir, exist_ok=True)

    out_csv = args.out if os.path.isabs(args.out) else os.path.join(args.out_dir, args.out)
    suggest_out = out_csv + ".page_detection_suggestions.json"

    # Bound scan by default (same as your original CLI)
    if not args.full_scan and args.scan_end is None:
        args.scan_end = 60 if args.form == "10-Q" else 160

    run_id = str(uuid.uuid4())
    started_at = utcnow()

    # -----------------------------
    # Load + merge signatures (global pack + issuer override)
    # -----------------------------
    base_sig: Dict[str, Any] = {}
    base_sig_path = args.signature_file
    if base_sig_path and os.path.exists(base_sig_path):
        try:
            base_sig = orig.load_signatures(base_sig_path)
        except Exception:
            base_sig = {}
    else:
        # fall back to extractor default signatures if present
        try:
            p0 = orig.resolve_default_signature_path()
            if p0 and os.path.exists(p0):
                base_sig_path = p0
                base_sig = orig.load_signatures(p0)
        except Exception:
            pass

    issuer_override: Dict[str, Any] = {}
    issuer_override_path = None
    if args.issuer_overrides_dir:
        try:
            os.makedirs(args.issuer_overrides_dir, exist_ok=True)
            issuer_override_path = os.path.join(args.issuer_overrides_dir, f"{args.ticker}.json")
            if os.path.exists(issuer_override_path):
                with open(issuer_override_path, "r", encoding="utf-8") as f:
                    issuer_override = json.load(f) or {}
        except Exception:
            issuer_override = {}

    sig_over = issuer_override.get("signature_overrides") if isinstance(issuer_override, dict) else None
    merged_sig = deep_merge(base_sig, sig_over) if isinstance(sig_over, dict) else base_sig

    # Apply merged signatures for all downstream functions (TOC + page detection)
    try:
        orig.apply_signatures(merged_sig)
    except Exception:
        pass

    # Engine preference overrides (issuer-scoped). Only applied when user selects engine=auto.
    if isinstance(issuer_override, dict) and args.engine == "auto":
        eng = issuer_override.get("engine")
        fla = issuer_override.get("flavor")
        if eng in ("camelot", "pdfplumber"):
            args.engine = str(eng)
        if fla in ("stream", "lattice"):
            args.flavor = str(fla)

    # ---- DB init ----
    conn = dbm.connect(args.db_path)
    dbm.migrate(conn)

    document_id = f"{args.ticker}:{os.path.abspath(args.pdf_path)}"
    conn.execute(
        "INSERT OR IGNORE INTO document(document_id, pdf_path, issuer_id, form_type, created_at) VALUES(?,?,?,?,?)",
        (document_id, os.path.abspath(args.pdf_path), args.ticker, args.form, started_at)
    )
    conn.execute(
        "INSERT INTO run(run_id, document_id, started_at, status, signature_pack_path, scan_start, scan_end, toc_narrow, engine, flavor, artifacts_dir, out_csv) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run_id,
            document_id,
            started_at,
            "RUNNING",
            base_sig_path,
            args.scan_start,
            args.scan_end,
            0 if args.no_toc_narrow else 1,
            args.engine,
            args.flavor,
            os.path.abspath(args.artifacts_dir),
            os.path.abspath(out_csv),
        ),
    )
    conn.commit()

    run_dir = os.path.join(args.artifacts_dir, run_id)
    art.ensure_dir(run_dir)

    # Persist merged signatures for traceability
    merged_sig_path = os.path.join(run_dir, "merged_signatures.json")
    try:
        art.write_json(merged_sig_path, merged_sig)
        # Update run row to point at the merged pack for traceability
        conn.execute("UPDATE run SET signature_pack_path=? WHERE run_id=?", (merged_sig_path, run_id))
        conn.commit()
    except Exception:
        merged_sig_path = None

    # ---- Run your pipeline (unchanged logic) ----
    error = None
    blocks = {}
    evidence = {}
    toc_dbg = {}
    scan_start_used, scan_end_used = int(args.scan_start), int(args.scan_end or 0)
    try:
        # TOC debug + scan window
        window = None
        scan_start_used, scan_end_used = int(args.scan_start), int(args.scan_end or 0)
        if (not args.no_toc_narrow) and (not args.full_scan):
            # Always attempt TOC narrowing when enabled; deterministic.
            window, toc_dbg = orig.infer_scan_window_from_toc(args.pdf_path, form_type=args.form)
            if window:
                scan_start_used, scan_end_used = int(window[0]), int(window[1])

        # Detect pages within the actually-used scan window (after optional TOC narrowing).
        blocks, evidence = orig.detect_statement_pages(
            args.pdf_path,
            form_type=args.form,
            scan_start=scan_start_used,
            scan_end=scan_end_used,
            full_scan=args.full_scan,
            cluster_max_span_pages=args.cluster_span,
            cluster_top_k=args.cluster_top_k,
        )

        # Persist the actually used scan window (after TOC narrowing) for traceability
        try:
            conn.execute("UPDATE run SET scan_start=?, scan_end=? WHERE run_id=?", (int(scan_start_used), int(scan_end_used or 0), run_id))
            conn.commit()
        except Exception:
            pass

        # Run full extraction (writes CSV).
        # IMPORTANT: Pass the SAME scan window used for detection.
        # We disable TOC narrowing in the extractor to avoid double-narrow inconsistencies.
        orig.run_pipeline(
            pdf_path=args.pdf_path,
            company=args.company,
            ticker=args.ticker,
            out_csv=out_csv,
            engine=args.engine,
            flavor=args.flavor,
            form_type=args.form,
            fy_end_mmdd=args.fy_end_mmdd,
            scan_start=scan_start_used,
            scan_end=scan_end_used,
            full_scan=args.full_scan,
            toc_narrow=False,
            cluster_max_span_pages=args.cluster_span,
            cluster_top_k=args.cluster_top_k,
            signature_file=(merged_sig_path or args.signature_file),
            suggest_out=suggest_out,
            debug=args.debug,
        )
    except Exception as e:
        error = f"{type(e).__name__}: {e}"

    # Pull yield stats reported by the deterministic extractor (best-effort)
    yield_stats: Dict[str, Any] = {}
    try:
        yield_stats = getattr(orig, "LAST_RUN_YIELD", {}) or {}
    except Exception:
        yield_stats = {}
    output_rows = int(yield_stats.get("output_rows") or count_csv_rows(out_csv))

    # ---- Build auditable run artifact ----
    decisions: Dict[str, Dict[str, Any]] = {}
    overall_conf = 1.0
    header_snippets: Dict[str, str] = {}
    for stmt in ("IS","BS","CF"):
        ev_list = evidence.get(stmt, []) or []
        conf, best_score, second_score, reasons = compute_stmt_confidence(ev_list)
        overall_conf = min(overall_conf, conf) if ev_list else 0.0
        chosen_pages = blocks.get(stmt, []) or []
        anchor_page = chosen_pages[0] if chosen_pages else None

        # Header snippet for diagnostics / fix proposals
        header_snippets[stmt] = extract_header_snippet(args.pdf_path, int(anchor_page or 1)) if anchor_page else ""

        # Preserve old field for DB/profile usage; prefer real header snippet when available.
        header_evidence = header_snippets[stmt].splitlines()[0].strip() if header_snippets[stmt] else (" | ".join(reasons[:6]) if reasons else "")

        decisions[stmt] = {
            "chosen_pages": chosen_pages,
            "anchor_page": anchor_page,
            "confidence": conf,
            "score_best": best_score,
            "score_second": second_score,
            "reasons": reasons or [],
            "header_evidence": header_evidence or ""
        }

    # Deterministic diagnostics + issuer-scoped fix suggestions
    diagnostics = build_diagnostics(
        run_id=run_id,
        ticker=args.ticker,
        form_type=args.form,
        decisions=decisions,
        toc_debug=toc_dbg or {},
        header_snippets=header_snippets,
        yield_stats=(yield_stats.get("statements") if isinstance(yield_stats, dict) else None),
        output_rows=output_rows,
    )
    try:
        write_diagnostics(run_dir, diagnostics)
    except Exception:
        pass

    # Prefer diagnostics confidence for DB and UI
    try:
        overall_conf = float(diagnostics.get("overall_confidence", overall_conf))
        for stmt in ("IS", "BS", "CF"):
            if stmt in diagnostics.get("statements", {}):
                decisions[stmt]["confidence"] = float(diagnostics["statements"][stmt].get("confidence", decisions[stmt]["confidence"]))
    except Exception:
        pass

    run_json = {
        "run_id": run_id,
        "document": {
            "pdf_path": os.path.abspath(args.pdf_path),
            "issuer_id": args.ticker,
            "company": args.company,
            "form_type": args.form
        },
        "config": {
            "signature_file": args.signature_file,
            "base_signature_file": base_sig_path,
            "merged_signature_file": merged_sig_path,
            "issuer_overrides_file": issuer_override_path,
            "engine": args.engine,
            "flavor": args.flavor,
            "scan_start": int(scan_start_used),
            "scan_end": int(scan_end_used),
            "full_scan": args.full_scan,
            "toc_narrow": (not args.no_toc_narrow),
            "cluster_span": args.cluster_span,
            "cluster_top_k": args.cluster_top_k
        },
        "toc_debug": toc_dbg,
        "decisions": decisions,
        "candidates_top": {
            k: [
                {"page_no": int(getattr(e, "page_no", 0)), "score": int(getattr(e, "score", 0)), "reasons": list(getattr(e, "reasons", []) or [])}
                for e in (evidence.get(k, []) or [])[:10]
            ]
            for k in ("IS","BS","CF")
        },
        "created_at": started_at
    }
    art.write_json(os.path.join(run_dir, "run.json"), run_json)

    # Yield report (why output is empty / low-yield, engine behavior, drop reasons)
    try:
        yield_report = {
            "run_id": run_id,
            "created_at": started_at,
            "ticker": args.ticker,
            "form": args.form,
            "pdf_path": os.path.abspath(args.pdf_path),
            "out_csv": os.path.abspath(out_csv),
            "output_rows": int(output_rows),
            "locate": {
                s: {
                    "chosen_pages": decisions.get(s, {}).get("chosen_pages"),
                    "anchor_page": decisions.get(s, {}).get("anchor_page"),
                    "score_best": decisions.get(s, {}).get("score_best"),
                    "score_second": decisions.get(s, {}).get("score_second"),
                    "reasons": decisions.get(s, {}).get("reasons"),
                }
                for s in ("IS", "BS", "CF")
            },
            "extract_normalize": (yield_stats.get("statements") if isinstance(yield_stats, dict) else None),
        }
        art.write_json(os.path.join(run_dir, "yield.json"), yield_report)
    except Exception:
        pass

    # ---- Persist to DB ----
    ended_at = utcnow()
    if error:
        status = "FAILED"
    elif int(output_rows) <= 0:
        status = "EMPTY_OUTPUT"
        overall_conf = 0.0
    else:
        status = "OK"
    conn.execute(
        "UPDATE run SET ended_at=?, status=?, overall_confidence=?, error=? WHERE run_id=?",
        (ended_at, status, float(overall_conf), error, run_id)
    )
    for stmt, info in decisions.items():
        conn.execute(
            "INSERT OR REPLACE INTO statement_decision(run_id, statement_type, chosen_pages, anchor_page, confidence, score_best, score_second, reasons, evidence_path) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                run_id, stmt, json.dumps(info["chosen_pages"]), info["anchor_page"], float(info["confidence"] or 0.0),
                info["score_best"], info["score_second"], json.dumps(info["reasons"]),
                os.path.join(run_dir, "run.json")
            )
        )
    conn.commit()

    # ---- Learning (safe areas only) ----
    if args.enable_learning and (not error) and status == "OK":
        # update issuer profile (aggregation only)
        ip.update_from_run(
            conn,
            issuer_id=args.ticker,
            form_type=args.form,
            toc_debug=toc_dbg or {},
            decisions=decisions,
            engine=args.engine,
            scan_window=(int(scan_start_used), int(scan_end_used or 0))
        )
        # enqueue proposals (suggestions only)
        prop.enqueue_title_keyword_proposals(conn, args.ticker, args.form, decisions)

    print(f"[RUN] run_id={run_id} status={status} overall_confidence={overall_conf:.3f}")
    print(f"[RUN] artifacts: {os.path.abspath(run_dir)}")
    if error:
        print(f"[RUN] error: {error}")

if __name__ == "__main__":
    main()