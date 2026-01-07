"""Deterministic diagnostics + auto-fix suggestions.

Goals
-----
- Explain *why* confidence is low in a traceable way.
- Compare observed evidence against the current signature dictionary.
- Propose safe, issuer-scoped fixes (option 1) that can be accepted by the user.

Non-negotiables
---------------
- No inference of financial meaning.
- No modification of extracted numbers.
- Suggestions only touch detection/parsing configuration (signatures + engine prefs).
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def now_utc_z() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


# -----------------------------
# Helpers
# -----------------------------

def _reasons_set(reasons: List[str]) -> set[str]:
    return {str(r or '').strip().lower() for r in (reasons or []) if str(r or '').strip()}


def _has_prefix(reasons: List[str], prefix: str) -> bool:
    p = prefix.lower()
    return any(str(r).lower().startswith(p) for r in (reasons or []))


def _has_any(reasons: List[str], keys: List[str]) -> bool:
    s = _reasons_set(reasons)
    return any(k.lower() in s for k in keys)


def _anchor_hits(reasons: List[str]) -> List[str]:
    hits: List[str] = []
    for r in reasons or []:
        rr = str(r).strip()
        if rr.lower().startswith('anchor:'):
            hits.append(rr.split(':', 1)[1].strip().lower())
    return hits


def canonicalize_title_line(line: str) -> str:
    """Canonicalize a header/title line deterministically.

    Removes:
    - excessive whitespace
    - UNAUDITED
    - common units parentheticals
    - trailing period/date phrases

    Returns a short, stable phrase suitable for `title_keywords`.
    """
    s = (line or "").strip().upper()
    s = re.sub(r"\s+", " ", s)
    if not s:
        return ""

    # remove unaudited
    s = s.replace("UNAUDITED", "").strip()

    # remove common unit parentheticals (best-effort, safe)
    s = re.sub(r"\(IN (MILLIONS|THOUSANDS|BILLIONS)[^)]*\)", "", s).strip()

    # remove common trailing date/period tails
    # (keep this conservative to avoid accidental deletions)
    tails = [
        r"\b(THREE|SIX|NINE|TWELVE)\s+MONTHS\s+ENDED\b.*$",
        r"\b(YEAR|YEARS|QUARTER|QUARTERS)\s+ENDED\b.*$",
        r"\bAS\s+OF\b.*$",
        r"\bFOR\s+THE\s+(YEAR|YEARS|QUARTER|QUARTERS)\b.*$",
        r"\bENDED\b\s+\w+\s+\d{1,2},\s*\d{4}.*$",
    ]
    for pat in tails:
        s = re.sub(pat, "", s).strip()

    # clip length (deterministic)
    s = s[:170].strip()
    s = re.sub(r"\s+", " ", s)

    return s


def extract_title_candidate(header_snippet: str) -> str:
    """Pick the best title-like line from a header snippet."""
    if not header_snippet:
        return ""
    lines = [re.sub(r"\s+", " ", ln.strip()) for ln in header_snippet.splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return ""

    # Prefer lines containing these high-signal tokens
    tokens = [
        "STATEMENT", "STATEMENTS", "BALANCE SHEET", "CASH FLOWS", "FINANCIAL POSITION",
        "OPERATIONS", "INCOME", "EARNINGS",
    ]

    def score_line(ln: str) -> Tuple[int, int]:
        u = ln.upper()
        tok_hits = sum(1 for t in tokens if t in u)
        # penalize lines that look like pure dates/periods
        date_pen = 1 if re.search(r"\b\d{4}\b", u) and ("STATEMENT" not in u and "BALANCE" not in u) else 0
        return (tok_hits * 10 - date_pen * 3, -len(u))

    best = max(lines, key=score_line)
    return canonicalize_title_line(best)


# -----------------------------
# Confidence model
# -----------------------------

@dataclass
class StatementConfidence:
    statement: str
    coverage: float
    margin: float
    confidence: float
    missing_signals: List[str]
    best_score: int
    second_score: int


def _margin_score(best: int, second: int) -> float:
    if best <= 0:
        return 0.0
    m = (best - second) / max(best, 1)
    if m <= 0.05:
        return 0.0
    if m >= 0.25:
        return 1.0
    return (m - 0.05) / (0.25 - 0.05)


def _coverage_for_stmt(stmt: str, reasons: List[str]) -> Tuple[float, List[str]]:
    rset = _reasons_set(reasons)

    def present(name: str, keys: List[str]) -> bool:
        return any(k.lower() in rset for k in keys) or _has_prefix(reasons, name)

    # Map existing reason strings used by the extractor
    has_title = present("title", ["title", "title_anywhere"])
    has_units = present("units", ["units", "units_anywhere"])
    has_table = present("table_density", ["table_density"])
    has_period = present("period_shape", ["period_shape"])

    anchors = set(_anchor_hits(reasons))

    missing: List[str] = []

    if stmt == "IS":
        # anchors expected are generic (deterministic): revenue + net_income
        want_anchors = {"revenue", "net_income"}
        w = {
            "title": 0.25,
            "period": 0.20,
            "table": 0.15,
            "anchors": 0.30,
            "units": 0.10,
        }
        cov = 0.0
        if has_title: cov += w["title"]
        else: missing.append("title")
        if has_period: cov += w["period"]
        else: missing.append("period_shape")
        if has_table: cov += w["table"]
        else: missing.append("table_density")
        # anchors split evenly
        anchor_score = 0.0
        for a in want_anchors:
            if a in anchors:
                anchor_score += w["anchors"] / len(want_anchors)
        cov += anchor_score
        if anchor_score < w["anchors"]:
            missing.append("anchors")
        if has_units: cov += w["units"]
        else: missing.append("units")
        return min(1.0, cov), missing

    if stmt == "BS":
        want_anchors = {"assets", "liabilities"}
        w = {
            "title": 0.25,
            "period": 0.20,
            "table": 0.15,
            "anchors": 0.30,
            "units": 0.10,
        }
        cov = 0.0
        if has_title: cov += w["title"]
        else: missing.append("title")
        if has_period: cov += w["period"]
        else: missing.append("period_shape")
        if has_table: cov += w["table"]
        else: missing.append("table_density")
        anchor_score = 0.0
        for a in want_anchors:
            if a in anchors:
                anchor_score += w["anchors"] / len(want_anchors)
        cov += anchor_score
        if anchor_score < w["anchors"]:
            missing.append("anchors")
        if has_units: cov += w["units"]
        else: missing.append("units")
        return min(1.0, cov), missing

    # CF
    want_anchors = {"operating", "investing", "financing"}
    has_cf_sections = "cf_sections" in rset or any(str(r).lower().startswith("cf_buckets") for r in reasons)
    w = {
        "title": 0.20,
        "period": 0.20,
        "table": 0.15,
        "anchors": 0.25,
        "cf_sections": 0.10,
        "units": 0.10,
    }
    cov = 0.0
    if has_title: cov += w["title"]
    else: missing.append("title")
    if has_period: cov += w["period"]
    else: missing.append("period_shape")
    if has_table: cov += w["table"]
    else: missing.append("table_density")
    anchor_score = 0.0
    for a in want_anchors:
        if a in anchors:
            anchor_score += w["anchors"] / len(want_anchors)
    cov += anchor_score
    if anchor_score < w["anchors"]:
        missing.append("anchors")
    if has_cf_sections: cov += w["cf_sections"]
    else: missing.append("cf_sections")
    if has_units: cov += w["units"]
    else: missing.append("units")
    return min(1.0, cov), missing


def compute_statement_confidence(stmt: str, best_score: int, second_score: int, reasons: List[str]) -> StatementConfidence:
    coverage, missing = _coverage_for_stmt(stmt, reasons)
    margin = _margin_score(best_score, second_score)
    conf = 0.65 * coverage + 0.35 * margin
    conf = max(0.0, min(1.0, conf))
    return StatementConfidence(
        statement=stmt,
        coverage=coverage,
        margin=margin,
        confidence=conf,
        missing_signals=sorted(set(missing)),
        best_score=best_score,
        second_score=second_score,
    )


def compute_coherence(chosen_pages: Dict[str, List[int]]) -> Dict[str, Any]:
    pages = [p for k in ("IS", "BS", "CF") for p in (chosen_pages.get(k) or [])[:1] if isinstance(p, int)]
    if len(pages) < 2:
        return {"coherence": 0.0, "span": None, "order_bonus": 0.0}
    span = max(pages) - min(pages)
    if span <= 4:
        prox = 1.0
    elif span >= 12:
        prox = 0.0
    else:
        prox = 1.0 - (span - 4) / (12 - 4)

    order_bonus = 0.0
    try:
        pis = (chosen_pages.get("IS") or [None])[0]
        pbs = (chosen_pages.get("BS") or [None])[0]
        pcf = (chosen_pages.get("CF") or [None])[0]
        if all(isinstance(x, int) for x in (pis, pbs, pcf)) and (pis <= pbs <= pcf):
            order_bonus = 0.05
    except Exception:
        order_bonus = 0.0

    return {
        "coherence": max(0.0, min(1.0, prox + order_bonus)),
        "span": span,
        "order_bonus": order_bonus,
        "proximity": prox,
    }


# -----------------------------
# Diagnostics + suggestions
# -----------------------------

def build_diagnostics(
    *,
    run_id: str,
    ticker: str,
    form_type: str,
    decisions: Dict[str, Dict[str, Any]],
    toc_debug: Dict[str, Any],
    header_snippets: Dict[str, str],
    yield_stats: Optional[Dict[str, Any]] = None,
    output_rows: Optional[int] = None,
) -> Dict[str, Any]:
    """Build a deterministic diagnostics report + auto-fix suggestions."""

    stmt_reports: Dict[str, Any] = {}
    chosen_pages = {k: list(v.get("chosen_pages") or []) for k, v in decisions.items()}

    # per statement confidence (locate confidence only)
    stmt_conf: Dict[str, StatementConfidence] = {}
    for stmt in ("IS", "BS", "CF"):
        info = decisions.get(stmt) or {}
        reasons = list(info.get("reasons") or [])
        best = int(info.get("score_best") or 0)
        second = int(info.get("score_second") or 0)
        sc = compute_statement_confidence(stmt, best, second, reasons)
        stmt_conf[stmt] = sc
        stmt_reports[stmt] = {
            "coverage": sc.coverage,
            "margin": sc.margin,
            "locate_confidence": sc.confidence,
            "confidence": sc.confidence,
            "missing_signals": sc.missing_signals,
            "best_score": sc.best_score,
            "second_score": sc.second_score,
            "chosen_pages": chosen_pages.get(stmt) or [],
        }

    # --- Yield-aware stage confidences (extraction + normalization) ---
    def _extract_conf(s: Dict[str, Any]) -> float:
        ex = (s or {}).get("extract") or {}
        tables = int(ex.get("tables_found") or 0)
        nonempty = int(ex.get("nonempty_cells") or 0)
        density = float(ex.get("numeric_density") or 0.0)
        if tables <= 0 or nonempty <= 0:
            return 0.0
        # density: 0 at 0.15, 1 at 0.50+
        density_score = (density - 0.15) / (0.50 - 0.15)
        density_score = max(0.0, min(1.0, density_score))
        tables_score = 1.0 if tables >= 1 else 0.0
        return max(0.0, min(1.0, 0.7 * density_score + 0.3 * tables_score))

    def _normalize_conf(s: Dict[str, Any]) -> float:
        nm = (s or {}).get("normalize") or {}
        emitted = int(nm.get("rows_emitted") or 0)
        candidate = int(nm.get("rows_candidate") or 0)
        if emitted <= 0:
            return 0.0
        if candidate <= 0:
            return 1.0
        ratio = float(emitted) / float(max(candidate, 1))
        return max(0.0, min(1.0, ratio))

    yield_by_stmt = yield_stats or {}
    stage_conf_min = 1.0
    for stmt in ("IS", "BS", "CF"):
        ys = (yield_by_stmt.get(stmt) if isinstance(yield_by_stmt, dict) else None) or {}
        ex_conf = _extract_conf(ys)
        nm_conf = _normalize_conf(ys)
        locate_conf = float(stmt_reports[stmt].get("locate_confidence") or 0.0)
        stmt_final = min(locate_conf, ex_conf, nm_conf)
        stmt_reports[stmt]["extract_confidence"] = ex_conf
        stmt_reports[stmt]["normalize_confidence"] = nm_conf
        stmt_reports[stmt]["confidence"] = stmt_final
        # convenience fields for UI
        try:
            stmt_reports[stmt]["yield"] = {
                "extract": (ys.get("extract") or {}),
                "normalize": (ys.get("normalize") or {}),
            }
        except Exception:
            pass
        stage_conf_min = min(stage_conf_min, stmt_final)

    coh = compute_coherence(chosen_pages)

    # Overall: conservative blend of (a) weighted mean and (b) weakest-stage floor.
    mean_conf = 0.30 * float(stmt_reports["IS"]["confidence"]) + 0.30 * float(stmt_reports["BS"]["confidence"]) + 0.30 * float(stmt_reports["CF"]["confidence"]) + 0.10 * float(coh["coherence"])
    overall = min(mean_conf, float(stage_conf_min))
    if output_rows is not None and int(output_rows) <= 0:
        overall = 0.0

    # determine if TOC narrow worked
    toc_found = bool(toc_debug.get("toc_found")) or bool(toc_debug.get("toc_page"))
    window = toc_debug.get("window")

    # root causes: deficits
    deficits: List[Tuple[float, str, str]] = []
    deficits.append((1.0 - float(coh["coherence"]), "RUN", "coherence"))
    for stmt in ("IS", "BS", "CF"):
        # locate deficits
        deficits.append((1.0 - stmt_conf[stmt].coverage, stmt, "coverage"))
        deficits.append((1.0 - stmt_conf[stmt].margin, stmt, "margin"))
        # yield deficits
        try:
            deficits.append((1.0 - float(stmt_reports[stmt].get("extract_confidence") or 0.0), stmt, "extract_yield"))
            deficits.append((1.0 - float(stmt_reports[stmt].get("normalize_confidence") or 0.0), stmt, "normalize_yield"))
        except Exception:
            pass
    if not toc_found:
        deficits.append((0.3, "RUN", "toc_not_found"))
    if output_rows is not None and int(output_rows) <= 0:
        deficits.append((1.0, "RUN", "empty_output"))

    deficits.sort(reverse=True, key=lambda x: x[0])

    # Build explanation text
    lines: List[str] = []
    lines.append(f"Run: {run_id}")
    lines.append(f"Issuer: {ticker} | Form: {form_type}")
    lines.append(f"Overall confidence: {overall:.3f}")
    lines.append("")
    lines.append("Top causes (ranked):")

    shown = 0
    for d, scope, kind in deficits:
        if d <= 0.01:
            continue
        if kind == "empty_output":
            lines.append("- [RUN] Output CSV is empty → extraction or normalization produced zero rows")
            shown += 1
        elif kind == "extract_yield":
            lines.append(f"- [{scope}] Extraction yield is low → engine returned few/no numeric cells")
            shown += 1
        elif kind == "normalize_yield":
            lines.append(f"- [{scope}] Normalization yield is low → many rows dropped (period/metric parsing)")
            shown += 1
        elif kind == "toc_not_found":
            lines.append(f"- [RUN] TOC not found or not usable → scan window may be wide → near ties more likely")
            shown += 1
        elif kind == "coherence":
            span = coh.get("span")
            lines.append(f"- [RUN] IS/BS/CF pages not tightly clustered (span={span})")
            shown += 1
        elif kind == "coverage":
            miss = ", ".join(stmt_conf[scope].missing_signals) if scope in stmt_conf else ""
            lines.append(f"- [{scope}] Weak evidence coverage. Missing: {miss}")
            shown += 1
        elif kind == "margin":
            sc = stmt_conf[scope]
            best, second = sc.best_score, sc.second_score
            ratio = 0.0 if best <= 0 else (best - second) / max(best, 1)
            lines.append(f"- [{scope}] Near-tie candidates (best={best}, second={second}, margin_ratio={ratio:.3f})")
            shown += 1
        if shown >= 6:
            break

    # Auto-fix suggestions (issuer scoped)
    fixes: List[Dict[str, Any]] = []

    # Title keyword suggestion if title missing
    for stmt in ("IS", "BS", "CF"):
        sc = stmt_conf[stmt]
        if "title" in sc.missing_signals:
            cand = extract_title_candidate(header_snippets.get(stmt) or "")
            if cand and ("STATEMENT" in cand or "BALANCE SHEET" in cand or "CASH FLOWS" in cand or "FINANCIAL POSITION" in cand):
                fixes.append({
                    "kind": "ADD_TITLE_KEYWORD",
                    "statement": stmt,
                    "value": cand,
                    "scope": "issuer",
                    "why": "Title signal missing; observed header title not in dictionary.",
                })

    # Engine hint when extraction yield is low (often extraction issue)
    # This is advisory and only applied if user accepts. We do not auto-switch.
    if any(float(stmt_reports[s].get("extract_confidence") or 0.0) <= 0.15 for s in ("IS", "BS", "CF")):
        fixes.append({
            "kind": "ENGINE_PREFERENCE",
            "engine": "camelot",
            "flavor": "lattice",
            "scope": "issuer",
            "why": "Table structure signal weak; try an alternate extraction engine setting for this issuer.",
        })

    # Period parsing hint when normalization yield suggests missing periods
    for stmt in ("IS", "BS", "CF"):
        y = (stmt_reports.get(stmt) or {}).get("yield") or {}
        nm = (y.get("normalize") or {}) if isinstance(y, dict) else {}
        dr = (nm.get("drop_reasons") or {}) if isinstance(nm, dict) else {}
        if int(dr.get("MISSING_PERIOD") or 0) >= 5 and float(stmt_reports[stmt].get("normalize_confidence") or 0.0) <= 0.20:
            fixes.append({
                "kind": "LAYOUT_HINT",
                "statement": stmt,
                "name": "period_header_split",
                "scope": "issuer",
                "why": "Many values were dropped due to missing period labels; header may split '... Ended' and years across lines.",
            })

    # TOC hint
    if not toc_found:
        fixes.append({
            "kind": "CONFIG_HINT",
            "name": "full_scan",
            "value": True,
            "scope": "issuer",
            "why": "TOC not found; full scan may reduce misses for this issuer.",
        })

    diagnostics = {
        "run_id": run_id,
        "issuer": ticker,
        "form_type": form_type,
        "created_at": now_utc_z(),
        "overall_confidence": overall,
        "output_rows": int(output_rows or 0) if output_rows is not None else None,
        "statements": stmt_reports,
        "coherence": coh,
        "toc": {
            "found": toc_found,
            "window": window,
            "debug": toc_debug or {},
        },
        "why_text": "\n".join(lines),
        "auto_fixes": fixes,
    }

    return diagnostics


def write_diagnostics(run_dir: str, diagnostics: Dict[str, Any]) -> None:
    p = Path(run_dir)
    p.mkdir(parents=True, exist_ok=True)

    (p / "diagnostics.json").write_text(json.dumps(diagnostics, indent=2), encoding="utf-8")
    (p / "diagnostics.txt").write_text(diagnostics.get("why_text", ""), encoding="utf-8")
    (p / "auto_fixes.json").write_text(json.dumps(diagnostics.get("auto_fixes", []), indent=2), encoding="utf-8")
