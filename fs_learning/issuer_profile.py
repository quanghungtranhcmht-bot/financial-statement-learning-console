
from __future__ import annotations
import json, datetime as dt
from typing import Dict, Any, Optional, List, Tuple
import sqlite3

def _now() -> str:
    return dt.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"

def load_profile(conn: sqlite3.Connection, issuer_id: str) -> Dict[str, Any]:
    cur = conn.cursor()
    cur.execute("SELECT profile_json FROM issuer_profile WHERE issuer_id=?", (issuer_id,))
    row = cur.fetchone()
    if not row:
        return {
            "issuer_id": issuer_id,
            "profile_version": 0,
            "observations": {"statements": {}, "toc": {}, "period_formats": {}},
            "guards": {
                "max_influence": {
                    "scan_window_pages_override_cap": 30,
                    "engine_preference_requires_min_successes": 3
                }
            }
        }
    return json.loads(row["profile_json"])

def save_profile(conn: sqlite3.Connection, profile: Dict[str, Any]) -> None:
    issuer_id = profile.get("issuer_id")
    if not issuer_id:
        return
    cur = conn.cursor()
    cur.execute("SELECT profile_version FROM issuer_profile WHERE issuer_id=?", (issuer_id,))
    row = cur.fetchone()
    prev_v = int(row["profile_version"]) if row else 0
    new_v = prev_v + 1
    profile["profile_version"] = new_v
    cur.execute(
        "INSERT INTO issuer_profile(issuer_id, profile_version, profile_json, updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(issuer_id) DO UPDATE SET profile_version=excluded.profile_version, profile_json=excluded.profile_json, updated_at=excluded.updated_at",
        (issuer_id, new_v, json.dumps(profile), _now())
    )
    conn.commit()

def _inc_counter(d: Dict[str, Any], path: List[str], key: str, inc: int = 1) -> None:
    cur = d
    for p in path:
        cur = cur.setdefault(p, {})
    cur[key] = int(cur.get(key, 0)) + inc

def update_from_run(
    conn: sqlite3.Connection,
    issuer_id: str,
    form_type: str,
    *,
    toc_debug: Dict[str, str],
    decisions: Dict[str, Dict[str, Any]],
    engine: str,
    scan_window: Tuple[int, int],
) -> Dict[str, Any]:
    """
    Deterministic aggregation only.
    - Records successful TOC narrowing patterns and mapped offsets.
    - Records observed title variants / unit variants from evidence snippets (if supplied).
    """
    prof = load_profile(conn, issuer_id)
    obs = prof.setdefault("observations", {})
    toc = obs.setdefault("toc", {})
    stmts = obs.setdefault("statements", {})

    # TOC success / style
    if toc_debug:
        _inc_counter(toc, ["stats"], "runs", 1)
        if toc_debug.get("toc_status") not in ("no_toc_detected", "toc_error"):
            _inc_counter(toc, ["stats"], "toc_detected", 1)
        if toc_debug.get("toc_window_reason", "").startswith("mapped_"):
            _inc_counter(toc, ["stats"], "printed_to_pdf_mapped", 1)

        # Track toc_pages fingerprints (very lightweight)
        tp = toc_debug.get("toc_pages", "")
        if tp:
            _inc_counter(toc, ["toc_pages_seen"], tp, 1)

    # Engine success counts
    _inc_counter(obs, ["engine_success", form_type.upper()], engine, 1)

    # Statement page offsets relative to scan start (useful for issuer-specific priors)
    s0, e0 = scan_window
    for stmt, info in decisions.items():
        if not info.get("anchor_page"):
            continue
        off = int(info["anchor_page"]) - int(s0)
        key = f"offset_{off:+d}"
        _inc_counter(stmts, [stmt, "anchor_offsets"], key, 1)

        # Observed header evidence (safe string aggregation)
        header = (info.get("header_evidence") or "").strip()
        if header:
            # Store the top observed headers, count occurrences
            _inc_counter(stmts, [stmt, "header_evidence_counts"], header[:160], 1)

    save_profile(conn, prof)
    return prof
