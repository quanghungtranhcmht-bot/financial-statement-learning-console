
"""
Automated Financial Statement Extractor (IS/BS/CF) for 10-K / 10-Q PDFs

Design principles:
- Deterministic logic (no AI inference of financial meaning)
- Auditability: each value traceable to PDF page + header evidence
- Extensible: multi-company, multi-year, supports 10-K (FY) and 10-Q (Quarter + YTD)
- Scope (current): IS / BS / CF only

Pipeline:
  1) Detect statement pages (IS / BS / CF) using pdfplumber + strong header signatures
  2) Extract tables from those pages
       - Prefer Camelot if available and compatible
       - Fallback to pdfplumber.extract_tables() (robust in environments where Camelot breaks)
  3) Build column Period metadata deterministically from page header text (not from table grid)
  4) Normalize into long-form rows and export to CSV
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import json
import os
from dataclasses import dataclass
from typing import Dict, List, Tuple, Optional, Any

import pdfplumber
import pandas as pd

# Yield / diagnostics stats for the most recent run (set by run_pipeline).
# The wrapper (pipeline_v21_self_learning.py) reads this after run_pipeline()
# returns, so it can write a unified yield.json into the run artifacts.
LAST_RUN_YIELD: Dict[str, Any] = {}
LAST_RUN_YIELD: Dict[str, Any] = {}

# -------------------------
# Statement Signature Pack (Option A) + Suggestions (Option B)
# -------------------------
# Option A: load statement-page detection signatures from JSON (scalable, non-AI).
# Option B: when detection fails/low confidence, emit a deterministic suggestion JSON
#           listing likely pages + title-like lines to add to the signature pack.

DEFAULT_SIGNATURE_FILENAME = 'statement_signatures_default_v1.json'

SIGNATURES: dict = {}
TOC_LABEL_PATTERNS: Dict[str, List[str]] = {}
NEGATIVE_PAGE_PATTERNS: List[str] = []

TOC_ANCHOR_SIGNATURES: Dict[str, dict] = {}

def _default_toc_anchor_signatures() -> Dict[str, dict]:
    """Deterministic, configurable patterns for finding the TOC anchor item line."""
    return {
        "10-K": {
            # Prefer Item 8 (most common) but keep wording flexible.
            "item_patterns": [
                r"\bITEM\s+8\b",
                r"^\s*8\.",
            ],
            "positive_patterns": [
                r"FINANCIAL\s+STATEMENTS?",
                r"SUPPLEMENTARY\s+(DATA|INFORMATION)",
                r"FINANCIAL\s+STATEMENT\s+SCHEDULES?",
                r"INDEX\s+TO\s+(CONSOLIDATED\s+)?FINANCIAL\s+STATEMENTS?",
                r"CONSOLIDATED\s+FINANCIAL\s+STATEMENTS?",
            ],
            "negative_patterns": [
                r"MANAGEMENT\S*\s+DISCUSSION",
                r"QUANTITATIVE\s+AND\s+QUALITATIVE",
                r"CONTROLS\s+AND\s+PROCEDURES",
                r"SELECTED\s+FINANCIAL\s+DATA",
                r"FINANCIAL\s+HIGHLIGHTS",
                r"NOTES\s+TO\s+FINANCIAL\s+STATEMENTS?",
                r"EXHIBITS?",
            ],
            # Weights/threshold are deterministic knobs.
            "item_weight": 100,
            "positive_weight": 30,
            "negative_weight": 40,
            "min_score": 120,
        },
        "10-Q": {
            # Prefer Part I, Item 1 when present; otherwise Item 1.
            "item_patterns": [
                r"\bPART\s+I\b.*\bITEM\s+1\b",
                r"\bITEM\s+1\b",
            ],
            "positive_patterns": [
                r"FINANCIAL\s+STATEMENTS?",
                r"FINANCIAL\s+INFORMATION",
                r"UNAUDITED",
                r"CONDENSED\s+CONSOLIDATED\s+FINANCIAL\s+STATEMENTS?",
            ],
            "negative_patterns": [
                r"MANAGEMENT\S*\s+DISCUSSION",
                r"QUANTITATIVE\s+AND\s+QUALITATIVE",
                r"CONTROLS\s+AND\s+PROCEDURES",
                r"RISK\s+FACTORS",
                r"EXHIBITS?",
            ],
            "item_weight": 100,
            "positive_weight": 30,
            "negative_weight": 40,
            "min_score": 110,
        },
    }


def load_signatures(signature_path: str) -> dict:
    with open(signature_path, 'r', encoding='utf-8') as f:
        sig = json.load(f)
    if not isinstance(sig, dict):
        raise ValueError('Signature file must be a JSON object')
    return sig

def apply_signatures(sig: dict) -> None:
    """Apply signature pack to module globals used in page detection gates."""
    global SIGNATURES, TITLE_KEYWORDS, UNIT_GATES, TOC_LABEL_PATTERNS, NEGATIVE_PAGE_PATTERNS, TOC_ANCHOR_SIGNATURES, CONTENT_ANCHOR_BUCKETS, COMPILED_CONTENT_ANCHORS
    SIGNATURES = sig or {}
    if isinstance(sig.get('title_keywords'), dict):
        for k, v in sig['title_keywords'].items():
            TITLE_KEYWORDS[k] = [str(x).upper() for x in v]
    if isinstance(sig.get('unit_gates'), dict):
        for k, v in sig['unit_gates'].items():
            UNIT_GATES[k] = [str(x).upper() for x in v]
    TOC_LABEL_PATTERNS = sig.get('toc_label_patterns', {}) or {}
    NEGATIVE_PAGE_PATTERNS = sig.get('negative_page_patterns', []) or []
    TOC_ANCHOR_SIGNATURES = sig.get('toc_anchor_signatures', {}) or {}

    # Content anchors (scoring boosts) - optional, JSON-driven
    raw_ca = sig.get('content_anchor_buckets')
    if isinstance(raw_ca, dict):
        norm_ca = _normalize_content_anchor_buckets(raw_ca)
        if norm_ca:
            # Replace per-statement buckets; keep built-ins for statements not provided.
            for k, v in norm_ca.items():
                CONTENT_ANCHOR_BUCKETS[k] = v

    _compile_content_anchor_buckets()


def resolve_default_signature_path() -> Optional[str]:
    try:
        here = os.path.dirname(os.path.abspath(__file__))
    except Exception:
        return None
    p = os.path.join(here, DEFAULT_SIGNATURE_FILENAME)
    return p if os.path.exists(p) else None

def maybe_apply_default_signatures(debug: bool = False) -> Optional[str]:
    p = resolve_default_signature_path()
    if not p:
        return None
    try:
        apply_signatures(load_signatures(p))
        if debug:
            print(f"[SIG] Loaded default signatures: {p}")
        return p
    except Exception as e:
        if debug:
            print(f"[SIG] Failed to load default signatures ({p}): {e}")
        return None

def write_page_detection_suggestions(
    pdf_path: str,
    form_type: str,
    scan_start: int,
    scan_end: int,
    missing_or_lowconf: List[str],
    out_path: str,
    *,
    max_pages_per_stmt: int = 10,
) -> None:
    """Deterministic report to help you update signature JSON without guesswork."""
    def _title_like(lines_: List[str]) -> List[str]:
        keep = []
        for l in lines_[:120]:
            u = (l or '').strip()
            if not u:
                continue
            U = u.upper()
            if any(w in U for w in ['STATEMENT', 'STATEMENTS', 'BALANCE', 'INCOME', 'OPERATIONS', 'CASH', 'FLOWS', 'FINANCIAL POSITION']):
                if len(U) <= 160:
                    keep.append(U)
        out=[]; seen=set()
        for x in keep:
            if x not in seen:
                seen.add(x); out.append(x)
        return out[:25]

    def _soft_score(stmt: str, text_upper: str, header_upper: str) -> Tuple[int, List[str]]:
        score = 0
        reasons = []
        kws = TITLE_KEYWORDS.get(stmt, [])
        if kws and (any(k in header_upper for k in kws) or any(k in text_upper for k in kws)):
            score += 120; reasons.append('title_anywhere')
        ug = UNIT_GATES.get(stmt, [])
        if ug and (any(k in header_upper for k in ug) or any(k in text_upper for k in ug)):
            score += 60; reasons.append('units_anywhere')
        d = _dollar_density(text_upper)
        m = _money_density(text_upper)
        score += int(min(70, d*8 + m*0.6))
        if d >= MIN_DOLLAR_SIGNS or m >= MIN_MONEY_MATCHES:
            reasons.append('table_density')
        gates = PERIOD_GATES_BY_FORM.get(form_type.upper().strip(), PERIOD_GATES_BY_FORM['10-K'])
        if _passes_period_gate(header_upper, gates, stmt=stmt):
            score += 25; reasons.append('period_shape')
        if stmt == 'CF':
            b = _cf_bucket_hits(text_upper)
            score += b * 25
            if b: reasons.append(f'cf_buckets:{b}')
        for pat in NEGATIVE_PAGE_PATTERNS:
            try:
                if re.search(pat, header_upper, flags=re.IGNORECASE):
                    score -= 200; reasons.append('negative'); break
            except Exception:
                continue
        return score, reasons

    report = {
        'pdf_path': pdf_path,
        'form_type': form_type,
        'scan_window': [scan_start, scan_end],
        'statements': missing_or_lowconf,
        'top_candidates': {},
        'suggested_title_additions': {},
    }

    with pdfplumber.open(pdf_path) as pdf:
        n_pages = len(pdf.pages)
        s = max(1, scan_start)
        e = min(n_pages, scan_end)
        for stmt in missing_or_lowconf:
            rows = []
            sug = []
            for i in range(s-1, e):
                raw = (pdf.pages[i].extract_text() or '')
                if not raw.strip():
                    continue
                lines_ = raw.splitlines()
                header_upper = '\n'.join(lines_[:120]).upper()
                text_upper = raw.upper()
                sc, rs = _soft_score(stmt, text_upper, header_upper)
                if sc <= 0:
                    continue
                tl = _title_like(lines_)
                sug.extend(tl)
                rows.append({
                    'page': i+1,
                    'soft_score': sc,
                    'reasons': rs,
                    'title_like_lines': tl[:10],
                    'snippet': ' '.join([x.strip() for x in lines_[:25] if x.strip()])[:600],
                })
            rows.sort(key=lambda x: x['soft_score'], reverse=True)
            report['top_candidates'][stmt] = rows[:max_pages_per_stmt]
            ded=[]; seen=set()
            for t in sug:
                if t not in seen:
                    seen.add(t); ded.append(t)
            report['suggested_title_additions'][stmt] = ded[:40]

    os.makedirs(os.path.dirname(out_path) or '.', exist_ok=True)
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(report, f, indent=2)


# Camelot is optional; we import lazily in the extractor



# -------------------------
# TOC-Based Narrowing (Deterministic)
# -------------------------
#
# Goal: reduce "Notes" false positives by narrowing the scan window to the filing's
# Financial Statements section (Item 8 in 10-K, Item 1 in 10-Q) and/or specific
# statement entries in the Table of Contents.
#
# This is deterministic (no AI) and works because most SEC filings include a TOC,
# though not all. If TOC parsing fails, we fall back to the default bounded scan.

TOC_MAX_PAGES_DEFAULT = 25          # only search TOC near the front of the PDF
FOOTER_MATCH_MAX_PAGES_DEFAULT = 400  # cap footer mapping scan for printed page numbers

_TOC_LINE_PAGE_RE = re.compile(r"(?:\.{2,}\s*|\s+)(\d{1,4})\s*$")  # rightmost page number

def _looks_like_toc_page(lines: List[str]) -> bool:
    """Heuristic TOC detector (deterministic).

    We intentionally avoid treating every page that contains a running header 'Table of Contents'
    as a TOC page. Some filers repeat that header across many pages.
    Therefore we require TOC-like structure (many lines that end with page numbers + TOC-ish prefixes).

    Supports both formats:
      - 'ITEM 1A ... 20' (ITEM-style)
      - '1A. Risk Factors 20' (numeric-style, e.g., Chevron)
      - dotted leaders (...... 20)
    """
    if not lines:
        return False

    head = " ".join(lines[:80]).upper()

    dotted = sum(1 for l in lines if ".." in l)
    right_nums = sum(1 for l in lines if _TOC_LINE_PAGE_RE.search(l))

    itemish = sum(1 for l in lines if re.search(r"\bITEM\s+\d+[A-Z]?\b", l, re.IGNORECASE))
    num_itemish = sum(1 for l in lines if re.search(r"^\s*\d{1,2}[A-Z]?\.\s+\S", l))
    partish = sum(1 for l in lines if re.search(r"\bPART\s+[IVX]+\b", l, re.IGNORECASE))

    if "TABLE OF CONTENTS" in head:
        # For explicit TOC header pages, we still require TOC-like structure.
        # Some filers (e.g., McDonald's) use a narrative TOC without dotted leaders or ITEM markers,
        # but still present many lines ending with a right-aligned page number and a "Page" label.
        has_page_label = (
            any(re.fullmatch(r"PAGE", (l or "").strip(), flags=re.IGNORECASE) for l in lines[:120])
            or " PAGE" in head
        )
        simple_list_style = has_page_label and right_nums >= 10

        # (Chevron, for example, uses numeric-style lines without 'ITEM' or dotted leaders.)
        return (right_nums >= 6) and (
            dotted >= 3 or itemish >= 4 or num_itemish >= 6 or partish >= 2 or simple_list_style
        )

    # Without an explicit header, be stricter to avoid false positives.
    return (dotted >= 8 and right_nums >= 8) or ((itemish >= 10 or num_itemish >= 10) and right_nums >= 8)



def _extract_printed_page_num_from_line(line: str) -> Optional[int]:
    m = _TOC_LINE_PAGE_RE.search(line.strip())
    if not m:
        return None
    try:
        return int(m.group(1))
    except Exception:
        return None


def _compile_patterns(patterns: List[str]) -> List[re.Pattern]:
    out: List[re.Pattern] = []
    for p in patterns or []:
        try:
            out.append(re.compile(p, re.IGNORECASE))
        except Exception:
            continue
    return out

def _score_toc_anchor_line(line: str, cfg: dict, *, precompiled: Optional[dict] = None) -> Tuple[int, List[str]]:
    """Return deterministic score + reasons for a potential TOC anchor line."""
    reasons: List[str] = []
    score = 0
    pre = precompiled or {}
    item_res = pre.get("item_res") or _compile_patterns(cfg.get("item_patterns", []))
    pos_res  = pre.get("pos_res")  or _compile_patterns(cfg.get("positive_patterns", []))
    neg_res  = pre.get("neg_res")  or _compile_patterns(cfg.get("negative_patterns", []))

    item_weight = int(cfg.get("item_weight", 100))
    pos_weight  = int(cfg.get("positive_weight", 30))
    neg_weight  = int(cfg.get("negative_weight", 40))

    if any(rx.search(line) for rx in item_res):
        score += item_weight
        reasons.append("item_match")

    for rx in pos_res:
        if rx.search(line):
            score += pos_weight
            reasons.append(f"pos:{rx.pattern}")

    for rx in neg_res:
        if rx.search(line):
            score -= neg_weight
            reasons.append(f"neg:{rx.pattern}")

    # Small deterministic boost if the line has both 'FINANCIAL' and 'STATEMENTS' tokens
    u = line.upper()
    if "FINANCIAL" in u and "STATEMENT" in u:
        score += 15
        reasons.append("token_boost")

    return score, reasons

def _best_toc_anchor_printed_page(toc_lines: List[str], form_type: str) -> Tuple[Optional[int], Dict[str, str]]:
    """
    Pick the best TOC anchor printed-page number using a deterministic scoring model.
    Handles common TOC formatting quirks where the description may wrap across lines.
    """
    debug: Dict[str, str] = {}

    cfg_all = TOC_ANCHOR_SIGNATURES or {}
    cfg = cfg_all.get(form_type.upper()) or _default_toc_anchor_signatures().get(form_type.upper()) or {}

    if not cfg:
        return None, debug

    pre = {
        "item_res": _compile_patterns(cfg.get("item_patterns", [])),
        "pos_res": _compile_patterns(cfg.get("positive_patterns", [])),
        "neg_res": _compile_patterns(cfg.get("negative_patterns", [])),
    }
    min_score = int(cfg.get("min_score", 120))
    # Some filers reorder the 10-K into a narrative structure without "Item 8" markers.
    # In those cases, the anchor line can still be reliably identified by strong
    # "Financial Statements" wording. We allow a lower threshold when there is no
    # explicit Item/Part match.
    min_score_no_item = int(cfg.get("min_score_no_item", max(70, min_score - 50)))

    best = (float("-inf"), None, "")  # (score, printed_page, line_used)
    best_has_item = False
    best_no_item = (float("-inf"), None, "")
    prev_no_page: Optional[str] = None

    for line in toc_lines:
        page_num = _extract_printed_page_num_from_line(line)
        if page_num is None:
            # keep a short previous line candidate in case of wrapped TOC entries
            prev_no_page = line.strip() if line and len(line.strip()) <= 200 else None
            continue

        # evaluate current line
        s1, r1 = _score_toc_anchor_line(line, cfg, precompiled=pre)
        # evaluate merged previous+current (wrap)
        merged_line = None
        s2 = float("-inf"); r2: List[str] = []
        if prev_no_page:
            merged_line = f"{prev_no_page} {line}"
            s2, r2 = _score_toc_anchor_line(merged_line, cfg, precompiled=pre)
            r2 = ["wrapped"] + r2

        # choose the better representation for this page number
        if s2 > s1:
            score, reasons, used = s2, r2, merged_line or line
        else:
            score, reasons, used = s1, r1, line

        has_item = any(r == "item_match" for r in reasons)
        if (not has_item) and score > best_no_item[0]:
            best_no_item = (score, page_num, used)

        if score > best[0]:
            best = (score, page_num, used)
            best_has_item = has_item
            debug["anchor_best_score"] = str(score)
            debug["anchor_best_line"] = used[:240]
            debug["anchor_best_reasons"] = ",".join(reasons)[:600]

        prev_no_page = None

    if best[1] is not None and best[0] >= min_score:
        debug["anchor_status"] = "ok"
        return int(best[1]), debug

    # If we didn't meet the main threshold, allow a "no-item" anchor for narrative TOCs.
    if (not best_has_item) and best_no_item[1] is not None and best_no_item[0] >= min_score_no_item:
        u = (best_no_item[2] or "").upper()
        if ("FINANCIAL" in u and "STATEMENT" in u):
            debug["anchor_status"] = "ok_no_item"
            debug["anchor_best_score"] = str(best_no_item[0])
            debug["anchor_best_line"] = (best_no_item[2] or "")[:240]
            debug["anchor_best_reasons"] = "no_item_threshold"
            return int(best_no_item[1]), debug

    debug["anchor_status"] = "no_anchor_above_threshold"
    debug["anchor_best_score"] = str(best[0])
    return None, debug

def _parse_toc_for_entries(toc_lines: List[str], form_type: str) -> Dict[str, int]:
    """
    Parse TOC lines to find printed page numbers for:
      - anchor: Item 8 (10-K) or Item 1 (10-Q), using a deterministic scoring model
      - statement entries: BS / IS / CF (if present)

    Returns dict of printed page nums (not PDF pages): keys in {"ANCHOR","BS","IS","CF"}.
    """
    entries: Dict[str, int] = {}

    # Determine anchor printed page using dynamic patterns / scoring.
    anchor_page, _anchor_dbg = _best_toc_anchor_printed_page(toc_lines, form_type=form_type)
    if anchor_page is not None:
        entries["ANCHOR"] = anchor_page

    # Statement title variants that often appear in TOC
    # Statement title variants for TOC/Index pages: prefer signature pack patterns if present.
    if TOC_LABEL_PATTERNS:
        bs_title = re.compile('(?:' + '|'.join(TOC_LABEL_PATTERNS.get('BS', [])) + ')', re.IGNORECASE)
        is_title = re.compile('(?:' + '|'.join(TOC_LABEL_PATTERNS.get('IS', [])) + ')', re.IGNORECASE)
        cf_title = re.compile('(?:' + '|'.join(TOC_LABEL_PATTERNS.get('CF', [])) + ')', re.IGNORECASE)
    else:
        bs_title = re.compile(r"\bBALANCE\s+SHEETS?\b|\bSTATEMENTS?\s+OF\s+FINANCIAL\s+POSITION\b", re.IGNORECASE)
        is_title = re.compile(
            r"\bINCOME\s+STATEMENTS?\b"
            r"|\bSTATEMENTS?\s+OF\s+(INCOME|OPERATIONS|EARNINGS)\b"
            r"|\bSTATEMENTS?\s+OF\s+OPERATIONS\b",
            re.IGNORECASE,
        )
        cf_title = re.compile(
            r"\bCASH\s+FLOWS?\s+STATEMENTS?\b"
            r"|\bSTATEMENTS?\s+OF\s+CASH\s+FLOWS?\b"
            r"|\bCASH\s+FLOW\s+STATEMENTS?\b",
            re.IGNORECASE,
        )


    for line in toc_lines:
        page_num = _extract_printed_page_num_from_line(line)
        if page_num is None:
            continue


        if "BS" not in entries and bs_title.search(line):
            entries["BS"] = page_num
        if "IS" not in entries and is_title.search(line):
            entries["IS"] = page_num
        if "CF" not in entries and cf_title.search(line):
            entries["CF"] = page_num

    return entries

def _footer_candidates(text: str) -> List[str]:
    """Return likely footer lines (last ~12 non-empty lines)."""
    if not text:
        return []
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    return lines[-12:] if lines else []

def _find_pdf_page_by_printed_page(pdf: pdfplumber.PDF, printed_page: int, max_pages: int) -> Optional[int]:
    """
    Map a printed page number (from TOC) to a PDF page number (1-indexed),
    by scanning footers for an isolated matching number.

    Returns a PDF page number (1-indexed) or None.
    """
    target = str(printed_page)
    best = (0, None)  # (score, pdf_page_no)
    n = min(len(pdf.pages), max_pages)
    for i in range(n):
        try:
            page_text = pdf.pages[i].extract_text() or ""
        except Exception:
            continue

        # Avoid false matches on TOC/Index pages (their last lines often include many page numbers).
        lines = [l.strip() for l in page_text.splitlines() if l.strip()]
        if _looks_like_toc_page(lines):
            continue

        foot_lines = _footer_candidates(page_text)
        # score higher if the number appears as a standalone footer token; next best if it is a
        # short footer line that ends with the number (common "Annual Report ... 40" style).
        score = 0
        for l in foot_lines:
            if re.fullmatch(r"\d{1,4}", l) and l == target:
                score = 10
                break
            if len(l) <= 90 and re.search(rf"\b{re.escape(target)}\b\s*$", l):
                score = max(score, 6)
            elif re.search(rf"\b{re.escape(target)}\b", l):
                score = max(score, 2)

        if score > best[0]:
            best = (score, i + 1)
            if score >= 10:
                return i + 1

    # Only accept weak matches if we found at least a boundary hit.
    return best[1] if best[0] >= 2 else None

def infer_scan_window_from_toc(
    pdf_path: str,
    form_type: str,
    *,
    toc_max_pages: int = TOC_MAX_PAGES_DEFAULT,
    map_max_pages: int = FOOTER_MATCH_MAX_PAGES_DEFAULT,
    pad_before: int = 3,
    pad_after: int = 25,
    toc_stmt_within_pages: int = 20,
) -> Tuple[Optional[Tuple[int, int]], Dict[str, str]]:
    """
    Try to infer a narrowed scan window (start,end) in PDF page numbers (1-indexed).
    Uses TOC entries where possible, otherwise anchor item page.

    Returns:
      ( (scan_start, scan_end) or None, debug_info dict )
    """
    debug: Dict[str, str] = {}
    try:
        with pdfplumber.open(pdf_path) as pdf:
            n_pages = len(pdf.pages)
            # Find TOC pages near front
            toc_lines_all: List[str] = []
            toc_pages = []
            for i in range(min(toc_max_pages, n_pages)):
                t = pdf.pages[i].extract_text() or ""
                lines = [l.strip() for l in t.splitlines() if l.strip()]
                if _looks_like_toc_page(lines):
                    toc_pages.append(i + 1)
                    toc_lines_all.extend(lines)

            debug["toc_pages"] = ",".join(map(str, toc_pages)) if toc_pages else ""

            toc_cap_end = min(n_pages, (max(toc_pages) + toc_stmt_within_pages)) if toc_pages else n_pages

            if not toc_lines_all:
                debug["toc_status"] = "no_toc_detected"
                return None, debug

            entries = _parse_toc_for_entries(toc_lines_all, form_type=form_type)
            debug["toc_entries"] = str(entries)
            _ap, _adbg = _best_toc_anchor_printed_page(toc_lines_all, form_type=form_type)
            for k,v in _adbg.items():
                debug[f"toc_{k}"] = v

            # Prefer direct statement entries if present
            mapped_pages: Dict[str, int] = {}
            for k in ["BS", "IS", "CF"]:
                if k in entries:
                    mapped = _find_pdf_page_by_printed_page(pdf, entries[k], max_pages=map_max_pages)
                    if mapped:
                        mapped_pages[k] = mapped
            # If we mapped >=2 statements, use their span
            if len(mapped_pages) >= 2:
                s = max(1, min(mapped_pages.values()) - pad_before)
                e = min(n_pages, max(mapped_pages.values()) + pad_after)
                # If we can directly map statement pages, do NOT cap relative to TOC pages.
                # The mapped pages are already deterministic and TOC distance varies widely across filings.
                debug["toc_window_reason"] = f"mapped_statements:{mapped_pages}"
                return (s, e), debug

            # Fallback: use anchor item if present
            if "ANCHOR" in entries:
                mapped = _find_pdf_page_by_printed_page(pdf, entries["ANCHOR"], max_pages=map_max_pages)
                if mapped:
                    s = max(1, mapped - pad_before)
                    # Your intended refinement: once the anchor is mapped, scan only the next N pages.
                    # Example: anchor 47 and toc_stmt_within_pages=20 => scan up to page 67.
                    e = min(n_pages, mapped + toc_stmt_within_pages)
                    debug["toc_window_reason"] = f"mapped_anchor:{mapped}"
                    return (s, e), debug

            # If we found TOC pages but could not map printed->PDF page numbers deterministically,
            # still narrow the scan window to within N pages after the TOC pages (scalable guardrail).
            if toc_pages:
                s = max(1, min(toc_pages) - pad_before)
                e = min(n_pages, toc_cap_end)
                debug["toc_window_reason"] = "toc_pages_fallback"
                return (s, e), debug

            debug["toc_status"] = "toc_found_but_not_mapped"
            return None, debug
    except Exception as e:
        debug["toc_status"] = f"toc_error:{type(e).__name__}"
        return None, debug


# -------------------------
# Phase 1: Page Detection
# -------------------------

TITLE_KEYWORDS = {
    "IS": [
        # Income statement / operations
        "CONSOLIDATED STATEMENTS OF INCOME",
        "CONSOLIDATED STATEMENT OF INCOME",
        "CONSOLIDATED STATEMENTS OF OPERATIONS",
        "CONSOLIDATED STATEMENT OF OPERATIONS",
        "CONSOLIDATED STATEMENTS OF EARNINGS",
        "CONSOLIDATED STATEMENT OF EARNINGS",
        "STATEMENTS OF INCOME",
        "STATEMENT OF INCOME",
        "STATEMENTS OF OPERATIONS",
        "STATEMENT OF OPERATIONS",
    ],
    "BS": [
        # Balance sheet
        "CONSOLIDATED BALANCE SHEETS",
        "CONSOLIDATED BALANCE SHEET",
        "BALANCE SHEETS",
        "BALANCE SHEET",
    ],
    "CF": [
        # Cash flow
        "CONSOLIDATED STATEMENTS OF CASH FLOWS",
        "CONSOLIDATED STATEMENT OF CASH FLOWS",
        "STATEMENTS OF CASH FLOWS",
        "STATEMENT OF CASH FLOWS",
    ],
}


# Unit-line variants (common SEC)
UNIT_GATES = {
    # Keep deterministic: only accept common unit/scale signals.
    "IS": [
        "(IN MILLIONS", "(IN THOUSANDS", "(IN BILLIONS",
        "MILLIONS OF DOLLARS", "MILLION OF DOLLARS", "MILLIONS", "MILLION",
        "THOUSANDS OF DOLLARS", "THOUSAND OF DOLLARS", "THOUSANDS", "THOUSAND",
        "EXCEPT PER SHARE", "PER SHARE",
        "DOLLARS IN MILLIONS", "DOLLARS IN THOUSANDS",
    ],
    "BS": [
        "(IN MILLIONS", "(IN THOUSANDS", "(IN BILLIONS",
        "MILLIONS OF DOLLARS", "MILLION OF DOLLARS", "MILLIONS", "MILLION",
        "THOUSANDS OF DOLLARS", "THOUSAND OF DOLLARS", "THOUSANDS", "THOUSAND",
        "EXCEPT PAR VALUE",
        "DOLLARS IN MILLIONS", "DOLLARS IN THOUSANDS",
    ],
    "CF": [
        "(IN MILLIONS", "(IN THOUSANDS", "(IN BILLIONS",
        "MILLIONS OF DOLLARS", "MILLION OF DOLLARS", "MILLIONS", "MILLION",
        "THOUSANDS OF DOLLARS", "THOUSAND OF DOLLARS", "THOUSANDS", "THOUSAND",
        "DOLLARS IN MILLIONS", "DOLLARS IN THOUSANDS",
    ],
}

# -------------------------
# Content anchor buckets (scoring boosts; scalable via JSON)
# -------------------------
# These are deterministic "content signals" that tend to appear inside each statement table.
# They are NOT hard gates by default (to avoid brittleness); they only boost the score so
# oddly-titled statements still win over nearby tables.

# Each statement maps to a list of buckets. A bucket "hits" if ANY of its patterns match the page text.
# When a bucket hits, we add its weight to the page score.
CONTENT_ANCHOR_BUCKETS: Dict[str, List[dict]] = {
    "IS": [
        {"name": "revenue", "patterns": [r"\b(TOTAL|NET)\s+REVENUE(S)?\b", r"\bREVENUE(S)?\b"], "weight": 12},
        {"name": "gross_profit", "patterns": [r"\bGROSS\s+PROFIT\b", r"\bGROSS\s+MARGIN\b"], "weight": 10},
        {"name": "operating_income", "patterns": [r"\bOPERATING\s+INCOME\b", r"\bINCOME\s+FROM\s+OPERATIONS\b"], "weight": 10},
        {"name": "net_income", "patterns": [r"\bNET\s+(INCOME|LOSS)\b"], "weight": 12},
        {"name": "eps", "patterns": [r"\bEARNINGS\s+PER\s+SHARE\b", r"\bDILUTED\b.*\bPER\s+SHARE\b"], "weight": 8},
    ],
    "BS": [
        {"name": "assets", "patterns": [r"\bTOTAL\s+ASSETS\b", r"\bCURRENT\s+ASSETS\b", r"\bASSETS\b"], "weight": 16},
        {"name": "liabilities", "patterns": [r"\bTOTAL\s+LIABILITIES\b", r"\bCURRENT\s+LIABILITIES\b", r"\bLIABILITIES\b"], "weight": 16},
        {"name": "equity", "patterns": [r"\b(STOCKHOLDERS'|SHAREHOLDERS')\s+EQUITY\b", r"\bTOTAL\s+EQUITY\b", r"\bEQUITY\b"], "weight": 14},
    ],
    "CF": [
        {"name": "net_cash", "patterns": [r"\bNET\s+CASH\s+(PROVIDED\s+BY|USED\s+IN)\b"], "weight": 10},
        {"name": "cash_equivalents", "patterns": [r"\bCASH\s+AND\s+CASH\s+EQUIVALENTS\b"], "weight": 8},
        {"name": "begin_end_cash", "patterns": [r"\bBEGINNING\s+OF\s+PERIOD\b", r"\bEND\s+OF\s+PERIOD\b"], "weight": 6},
    ],
}

# Compiled version for speed: stmt -> list of (bucket_name, weight, [compiled_regex...])
COMPILED_CONTENT_ANCHORS: Dict[str, List[Tuple[str, int, List[re.Pattern]]]] = {}

def _normalize_content_anchor_buckets(raw: object) -> Dict[str, List[dict]]:
    """Normalize JSON-driven content anchors into {stmt: [{name, patterns, weight}, ...]}.

    Accepts:
      - { "IS": [ {"name":..., "patterns":[...], "weight": 10}, ... ], ... }
      - { "IS": [ ["PAT1","PAT2"], ... ] }  (auto-names buckets)
      - { "IS": [ "PATTERN", ... ] }        (single-pattern buckets)
    """
    out: Dict[str, List[dict]] = {}
    if not isinstance(raw, dict):
        return out
    for stmt, buckets in raw.items():
        s = str(stmt).upper().strip()
        if s not in ("IS", "BS", "CF"):
            continue
        norm_list: List[dict] = []
        if not isinstance(buckets, list):
            continue
        auto_i = 0
        for b in buckets:
            if isinstance(b, dict):
                name = str(b.get("name") or f"bucket_{auto_i}").strip()
                pats = b.get("patterns") or b.get("pattern") or []
                if isinstance(pats, str):
                    pats = [pats]
                if not isinstance(pats, list):
                    pats = []
                pats = [str(p) for p in pats if str(p).strip()]
                w = b.get("weight")
                try:
                    w_int = int(w) if w is not None else 10
                except Exception:
                    w_int = 10
                if pats:
                    norm_list.append({"name": name, "patterns": pats, "weight": w_int})
                    auto_i += 1
                continue

            # list bucket: ["PAT1","PAT2"]
            if isinstance(b, list):
                pats = [str(p) for p in b if str(p).strip()]
                if pats:
                    norm_list.append({"name": f"bucket_{auto_i}", "patterns": pats, "weight": 10})
                    auto_i += 1
                continue

            # string bucket: "PAT"
            if isinstance(b, str) and b.strip():
                norm_list.append({"name": f"bucket_{auto_i}", "patterns": [b.strip()], "weight": 10})
                auto_i += 1
        if norm_list:
            out[s] = norm_list
    return out

def _compile_content_anchor_buckets() -> None:
    global COMPILED_CONTENT_ANCHORS
    compiled: Dict[str, List[Tuple[str, int, List[re.Pattern]]]] = {}
    for stmt, buckets in (CONTENT_ANCHOR_BUCKETS or {}).items():
        s = str(stmt).upper().strip()
        if s not in ("IS", "BS", "CF"):
            continue
        compiled_list: List[Tuple[str, int, List[re.Pattern]]] = []
        if not isinstance(buckets, list):
            continue
        for b in buckets:
            if not isinstance(b, dict):
                continue
            name = str(b.get("name") or "").strip() or "bucket"
            try:
                weight = int(b.get("weight", 10))
            except Exception:
                weight = 10
            pats = b.get("patterns") or []
            if isinstance(pats, str):
                pats = [pats]
            if not isinstance(pats, list):
                continue
            regs: List[re.Pattern] = []
            for p in pats:
                try:
                    regs.append(re.compile(str(p), flags=re.IGNORECASE))
                except re.error:
                    # fall back to literal substring match via escaped regex
                    regs.append(re.compile(re.escape(str(p)), flags=re.IGNORECASE))
            if regs:
                compiled_list.append((name, weight, regs))
        if compiled_list:
            compiled[s] = compiled_list
    COMPILED_CONTENT_ANCHORS = compiled

# Compile built-in content anchors at import time (may be overridden by signature pack later)
_compile_content_anchor_buckets()


def _content_anchor_boost(text_upper: str, stmt: str) -> Tuple[int, List[str]]:
    """Return (boost_score, hit_bucket_names) for statement content anchors."""
    s = (stmt or "").upper().strip()
    buckets = COMPILED_CONTENT_ANCHORS.get(s, [])
    if not buckets:
        return 0, []
    boost = 0
    hits: List[str] = []
    for name, weight, regs in buckets:
        if any(r.search(text_upper) for r in regs):
            boost += int(weight)
            hits.append(name)
    return boost, hits




MONTH_TOKENS = ["JAN","FEB","MAR","APR","MAY","JUN","JUL","AUG","SEP","SEPT","OCT","NOV","DEC"]
YEAR_TOKEN_RE = re.compile(r"\b(?:19|20)\d{2}\b")

CF_SECTION_BUCKETS = {
    "OPERATING": ["CASH FLOWS FROM OPERATING ACTIVITIES", "OPERATING ACTIVITIES"],
    "INVESTING": ["CASH FLOWS FROM INVESTING ACTIVITIES", "INVESTING ACTIVITIES"],
    "FINANCING": ["CASH FLOWS FROM FINANCING ACTIVITIES", "FINANCING ACTIVITIES"],
}

def _cf_bucket_hits(text_upper: str) -> int:
    """
    Return number of CF section "buckets" present (operating/investing/financing).
    Many filings omit the 'Cash flows from ...' prefix and simply use 'Operating activities', etc.
    """
    hits = 0
    for phrases in CF_SECTION_BUCKETS.values():
        if any(p in text_upper for p in phrases):
            hits += 1
    return hits


MONEY_TOKEN_RE = re.compile(r"\(?\d{1,3}(?:,\d{3})+(?:\.\d+)?\)?")

MIN_DOLLAR_SIGNS = 3
MIN_MONEY_MATCHES = 10


@dataclass(frozen=True)
class PageEvidence:
    page_no: int
    score: int
    reasons: List[str]


def _month_hits(text_upper: str) -> int:
    return sum(text_upper.count(m) for m in MONTH_TOKENS)

def _unique_years(text_upper: str) -> int:
    return len(set(YEAR_TOKEN_RE.findall(text_upper)))

def _count_occurrences(text_upper: str, needles: List[str]) -> int:
    return sum(1 for n in needles if n in text_upper)

def _money_density(text_upper: str) -> int:
    return len(MONEY_TOKEN_RE.findall(text_upper))

def _dollar_density(text_upper: str) -> int:
    return text_upper.count("$")


def _passes_period_gate(header_upper: str, gates_form: dict, stmt: Optional[str] = None) -> bool:
    """Check period-shape gates against header text.

    gates_form is PERIOD_GATES_BY_FORM[form_type] dict or a stmt-level dict.
    If stmt is provided, apply gates_form[stmt]. If not, return True if any stmt gate passes.
    """
    hu = (header_upper or "").upper()
    if not hu.strip():
        return False

    def _ok(g: dict) -> bool:
        must_any = g.get("must_any") or []
        if must_any and not any(x in hu for x in must_any):
            return False
        mh = _month_hits(hu)
        yh = _unique_years(hu)
        if mh < max(0, int(g.get("min_month_hits", 0))):
            return False
        if yh < max(0, int(g.get("min_years", 0))):
            return False
        return True

    # If a stmt was provided, use its gate
    if stmt:
        g = (gates_form or {}).get(stmt.upper().strip(), None) if isinstance(gates_form, dict) else None
        return _ok(g) if isinstance(g, dict) else False

    # Otherwise, try all stmt gates
    if isinstance(gates_form, dict):
        for k in ("IS","BS","CF"):
            g = gates_form.get(k)
            if isinstance(g, dict) and _ok(g):
                return True
    return False


def soft_score_page(stmt: str, text_upper: str, header_upper: str, form_type: str) -> Tuple[int, List[str]]:
    """Soft scoring fallback used when hard gates miss.

    Deterministic: title anywhere + units anywhere (optional) + density + period-shape + CF buckets
    minus strong penalties for negative patterns.
    """
    score = 0
    reasons: List[str] = []
    stmt = (stmt or "").upper().strip()
    ft = (form_type or "10-K").upper().strip()

    # title anywhere (not only short lines)
    kws = TITLE_KEYWORDS.get(stmt, [])
    if kws and (any(k in header_upper for k in kws) or any(k in text_upper for k in kws)):
        score += 120
        reasons.append("title_anywhere")

    # units anywhere (we do NOT require it in soft fallback)
    ug = UNIT_GATES.get(stmt, [])
    if ug and (any(k in header_upper for k in ug) or any(k in text_upper for k in ug)):
        score += 40
        reasons.append("units_anywhere")

    # density
    d = _dollar_density(text_upper)
    m = _money_density(text_upper)
    score += int(min(70, d * 8 + m * 0.6))
    if d >= MIN_DOLLAR_SIGNS or m >= MIN_MONEY_MATCHES:
        reasons.append("table_density")

    # period shape (header window)
    gates_form = PERIOD_GATES_BY_FORM.get(ft, PERIOD_GATES_BY_FORM["10-K"])
    if _passes_period_gate(header_upper, gates_form, stmt=stmt):
        score += 25
        reasons.append("period_shape")

    # CF buckets
    if stmt == "CF":
        b = _cf_bucket_hits(text_upper)
        score += b * 25
        if b:
            reasons.append(f"cf_buckets:{b}")

    # Content anchors: deterministic scoring boosts (helps when titles/units are missing)
    boost, hit_names = _content_anchor_boost(text_upper, stmt)
    if boost:
        score += boost
        for hn in hit_names:
            reasons.append(f"anchor:{hn}")

    # negatives (see nuance above: don't punish statement pages with running 'Table of Contents' headers)
    for pat in NEGATIVE_PAGE_PATTERNS:
        try:
            if re.search(pat, header_upper or "", flags=re.IGNORECASE):
                pu = (pat or "").upper()
                if ("TABLE" in pu and "CONTENTS" in pu) or ("INDEX" in pu and "FINANCIAL" in pu):
                    if _looks_like_toc_page((header_upper or "").splitlines()):
                        score -= 200
                        reasons.append("negative")
                        break
                    continue
                score -= 200
                reasons.append("negative")
                break
        except Exception:
            continue

    return score, reasons


def _is_notes_like(lead_upper: str) -> bool:
    lead = (lead_upper or "").strip()
    if not lead:
        return False
    if "NOTES TO" in lead:
        return True
    if lead.startswith("NOTE ") or lead.startswith("NOTES"):
        return True
    return False


def _has_keyword_in_short_line(
    lead_lines: List[str],
    keywords: List[str],
    *,
    max_len: int = 90,
    max_words: int = 10,
) -> bool:
    """
    Require that the keyword appears as a short "header" line (prevents Notes false positives).
    """
    scan = lead_lines[:16] if lead_lines else []
    for line in scan:
        s = line.strip()
        if not s:
            continue
        if len(s) > max_len or len(s.split()) > max_words:
            continue
        u = s.upper()
        if any(k in u for k in keywords):
            # reject narrative patterns
            if "THE FOLLOWING" in u or "LINE ITEM" in u or "IN THE " in u:
                continue
            return True
    return False


# Form-specific header gates (loose month requirement for 10-K across companies)
# Form-specific header gates (loose month requirement for 10-K across companies)
PERIOD_GATES_BY_FORM = {
    "10-K": {
        # Annual: typically "Year(s) ended <Month> <Day>, <Year>"
        "IS": {"must_any": ["YEAR ENDED", "YEARS ENDED"], "min_month_hits": 1, "min_years": 2},
        "BS": {"must_any": [], "min_month_hits": 1, "min_years": 1},
        "CF": {"must_any": ["YEAR ENDED", "YEARS ENDED"], "min_month_hits": 1, "min_years": 2},
    },
    "10-Q": {
        # Quarterly/YTD: typically "Three/Six/Nine months ended ..."
        "IS": {"must_any": ["MONTHS ENDED", "THREE MONTH", "SIX MONTH", "NINE MONTH", "QUARTER ENDED"], "min_month_hits": 1, "min_years": 1},
        "BS": {"must_any": [], "min_month_hits": 1, "min_years": 1},
        "CF": {"must_any": ["MONTHS ENDED", "THREE MONTH", "SIX MONTH", "NINE MONTH", "QUARTER ENDED"], "min_month_hits": 1, "min_years": 1},
    },
}



def passes_hard_gates(
    text_upper: str,
    lead_upper: str,
    lead_lines: List[str],
    stmt: str,
    form_type: str,
    *,
    header_upper: Optional[str] = None,
    relaxed: bool = False,
) -> Tuple[bool, List[str]]:
    """
    Hard gates (deterministic):
      A) Statement title present (strict: in short header lines; relaxed: anywhere in header/page)
      B) Unit/scale signal present (strict: in header; relaxed: in header/page)
      C) Table density ($ or money tokens)
      D) Period-shape gates (10-K vs 10-Q) based on header text
      E) CF: at least 2 CF section headers somewhere on page
      F) Reject notes-like headers and TOC pages
    """
    reasons: List[str] = []
    stmt = stmt.upper().strip()
    form_type = form_type.upper().strip()

    # Additional negative-page patterns from signature pack
    # IMPORTANT scalability nuance:
    # Some filers repeat "Table of Contents" in running headers even on statement pages.
    # Therefore, only reject TOC/Index-like patterns when the page also looks like a TOC page.
    for pat in NEGATIVE_PAGE_PATTERNS:
        try:
            if re.search(pat, lead_upper or '', flags=re.IGNORECASE):
                pu = (pat or "").upper()
                if ("TABLE" in pu and "CONTENTS" in pu) or ("INDEX" in pu and "FINANCIAL" in pu):
                    # reject only if it truly looks like a TOC/Index page
                    if _looks_like_toc_page(lead_lines or []):
                        return False, reasons
                    # otherwise ignore this negative hit (likely a running header)
                    continue
                return False, reasons
        except Exception:
            continue
    if _is_notes_like(lead_upper):
        return False, reasons

    header_upper = header_upper or lead_upper or ""

    # A) Title
    title_ok = _has_keyword_in_short_line(lead_lines, TITLE_KEYWORDS[stmt], max_len=110, max_words=14)
    if relaxed and not title_ok:
        # relaxed: allow title anywhere in the first ~60 lines, and as a last resort anywhere on page
        title_ok = any(k in header_upper for k in TITLE_KEYWORDS[stmt]) or any(k in (text_upper or "") for k in TITLE_KEYWORDS[stmt])
    if not title_ok:
        return False, reasons
    reasons.append("title")

    # B) Units / scale
    unit_ok = _has_keyword_in_short_line(lead_lines, UNIT_GATES[stmt], max_len=120, max_words=18) or any(k in header_upper for k in UNIT_GATES[stmt])
    if relaxed and not unit_ok:
        unit_ok = any(k in (text_upper or "") for k in UNIT_GATES[stmt])
    if not unit_ok:
        return False, reasons
    reasons.append("units")

    # C) Table density
    dollars = _dollar_density(text_upper or "")
    money_matches = _money_density(text_upper or "")
    if dollars < MIN_DOLLAR_SIGNS and money_matches < MIN_MONEY_MATCHES:
        return False, reasons
    reasons.append("table_density")

    # D) Period shape gates (look at header window, not full page)
    gates = PERIOD_GATES_BY_FORM.get(form_type, PERIOD_GATES_BY_FORM["10-K"]).get(stmt, None)
    if gates:
        gate_text = header_upper  # header window is more reliable than full page
        must_any = gates.get("must_any") or []
        if must_any and not any(x in gate_text for x in must_any):
            return False, reasons
        mh = _month_hits(gate_text)
        yh = _unique_years(gate_text)
        if mh < max(1, gates.get("min_month_hits", 0) - 1):
            return False, reasons
        if yh < max(1, gates.get("min_years", 0)):
            return False, reasons
    reasons.append("period_shape")

    # E) CF sections
    if stmt == "CF":
        if _cf_bucket_hits(text_upper or "") < 2:
            return False, reasons
        reasons.append("cf_sections")

    return True, reasons

def passes_continuation_gates(text_upper: str, lead_upper: str, stmt: str, form_type: str) -> bool:
    if "TABLE OF CONTENTS" in text_upper:
        return False
    if _is_notes_like(lead_upper):
        return False
    dollars = _dollar_density(text_upper)
    money_matches = _money_density(text_upper)
    if dollars < MIN_DOLLAR_SIGNS and money_matches < MIN_MONEY_MATCHES:
        return False

    gates = PERIOD_GATES_BY_FORM.get(form_type.upper().strip(), PERIOD_GATES_BY_FORM["10-K"]).get(stmt.upper().strip(), None)
    if gates:
        mh = _month_hits(lead_upper)
        yh = _unique_years(lead_upper)
        if mh < max(1, gates.get("min_month_hits", 0) - 1):
            return False
        if yh < max(1, gates.get("min_years", 0)):
            return False

    if stmt.upper().strip() == "CF":
        if _cf_bucket_hits(text_upper) < 1:
            return False
    return True


def score_page(text_upper: str, lead_upper: str, stmt: str, form_type: str, gate_reasons: List[str]) -> int:
    stmt = stmt.upper().strip()
    form_type = form_type.upper().strip()

    score = 0
    for t in TITLE_KEYWORDS[stmt]:
        if t in lead_upper:
            score += 30
    for u in UNIT_GATES[stmt]:
        if u in lead_upper:
            score += 8

    score += min(_money_density(text_upper), 60)
    score += min(_dollar_density(text_upper) * 2, 24)
    score += min(_month_hits(lead_upper) * 4, 32)
    score += min(_unique_years(lead_upper) * 6, 24)

    if form_type == "10-K":
        if "YEAR ENDED" in lead_upper or "YEARS ENDED" in lead_upper:
            score += 10
    else:
        if ("MONTHS ENDED" in lead_upper) or ("QUARTER ENDED" in lead_upper):
            score += 12
        if "THREE MONTH" in lead_upper:
            score += 6
        if "UNAUDITED" in lead_upper:
            score += 4

    if stmt == "CF":
        score += _cf_bucket_hits(text_upper) * 10

    # Content anchors: deterministic scoring boosts (helps when titles vary)
    boost, hit_names = _content_anchor_boost(text_upper, stmt)
    if boost:
        score += boost
        for hn in hit_names:
            gate_reasons.append(f"anchor:{hn}")

    if "title@lead" in gate_reasons:
        score += 2

    return score



# -------------------------
# Cross-statement clustering (IS/BS/CF should be near each other)
# -------------------------

def choose_joint_statement_anchors(
    candidates: Dict[str, List[PageEvidence]],
    *,
    required: Tuple[str, ...] = ("IS", "BS", "CF"),
    top_k: int = 8,
    max_span_pages: int = 6,
) -> Dict[str, Optional[PageEvidence]]:
    """
    Pick one anchor page per statement jointly, preferring combinations where all anchors
    sit close together (financial statements are typically adjacent in SEC filings).

    Deterministic search over the top-K candidates per statement.

    Returns dict stmt -> chosen PageEvidence (or None).
    """
    import itertools

    # Take top-K per statement
    pools: Dict[str, List[PageEvidence]] = {s: (candidates.get(s, [])[:top_k]) for s in required}

    # If any statement has no candidates, fall back to independent bests (no clustering possible)
    if any(len(pools[s]) == 0 for s in required):
        return {s: (pools[s][0] if pools[s] else None) for s in required}

    best_hard = None  # ((total_score, -span, order_score), combo)
    for combo in itertools.product(*(pools[s] for s in required)):
        pages = [e.page_no for e in combo]
        span = max(pages) - min(pages)
        if span > max_span_pages:
            continue
        total = sum(e.score for e in combo)
        # Tie-breaker (only after score + span): prefer anchors in the common order IS -> BS -> CF
        order_score = 0
        try:
            i_is = required.index("IS")
            i_bs = required.index("BS")
            i_cf = required.index("CF")
            p_is = combo[i_is].page_no
            p_bs = combo[i_bs].page_no
            p_cf = combo[i_cf].page_no
            order_score = 1 if (p_is < p_bs < p_cf) else 0
        except ValueError:
            order_score = 0
        obj = (total, -span, order_score)
        if best_hard is None or obj > best_hard[0]:
            best_hard = (obj, combo)

    if best_hard is not None:
        combo = best_hard[1]
        return {required[i]: combo[i] for i in range(len(required))}

    # If nothing satisfies the hard span, choose the best overall with a strong span penalty,
    # so we still prefer nearby anchors even when the filing layout is odd.
    best_soft = None  # ((total_minus_penalty, -span, order_score), combo)
    for combo in itertools.product(*(pools[s] for s in required)):
        pages = [e.page_no for e in combo]
        span = max(pages) - min(pages)
        total = sum(e.score for e in combo)
        total_minus_penalty = total - (span * 10)
        # Tie-breaker (only after score + span): prefer anchors in the common order IS -> BS -> CF
        order_score = 0
        try:
            i_is = required.index("IS")
            i_bs = required.index("BS")
            i_cf = required.index("CF")
            p_is = combo[i_is].page_no
            p_bs = combo[i_bs].page_no
            p_cf = combo[i_cf].page_no
            order_score = 1 if (p_is < p_bs < p_cf) else 0
        except ValueError:
            order_score = 0
        obj = (total_minus_penalty, -span, order_score)
        if best_soft is None or obj > best_soft[0]:
            best_soft = (obj, combo)

    combo = best_soft[1]
    return {required[i]: combo[i] for i in range(len(required))}

def detect_statement_pages(
    pdf_path: str,
    form_type: str = "10-K",
    *,
    scan_start: int = 1,
    scan_end: Optional[int] = None,
    full_scan: bool = False,
    cluster_max_span_pages: int = 6,
    cluster_top_k: int = 8,
) -> Tuple[Dict[str, List[int]], Dict[str, List[PageEvidence]]]:
    candidates: Dict[str, List[PageEvidence]] = {k: [] for k in TITLE_KEYWORDS}
    final_blocks: Dict[str, List[int]] = {}
    relaxed_used = False

    with pdfplumber.open(pdf_path) as pdf:
        n_pages = len(pdf.pages)
        if full_scan:
            start_idx = 0
            end_idx = n_pages - 1
        else:
            start_idx = max(0, int(scan_start) - 1)
            if scan_end is None:
                end_idx = n_pages - 1
            else:
                end_idx = min(n_pages - 1, int(scan_end) - 1)
        if start_idx > end_idx:
            start_idx, end_idx = 0, n_pages - 1

        for i in range(start_idx, end_idx + 1):
            page = pdf.pages[i]
            raw_text = (page.extract_text() or "")
            if not raw_text.strip():
                continue
            text_upper = raw_text.upper()
            lines = raw_text.splitlines()
            lead_upper = "\n".join(lines[:16]).upper()
            lead_lines = [l.strip() for l in lines[:16] if str(l).strip()]
            header_upper = "\n".join(lines[:60]).upper()

            page_no = i + 1
            for stmt in TITLE_KEYWORDS.keys():
                ok, reasons = passes_hard_gates(text_upper, lead_upper, lead_lines, stmt, form_type, header_upper=header_upper, relaxed=False)
                if not ok:
                    continue
                sc = score_page(text_upper, lead_upper, stmt, form_type, reasons)
                candidates[stmt].append(PageEvidence(page_no=page_no, score=sc, reasons=reasons))


        # If nothing matched under strict header/unit gates, rerun a relaxed pass.
        # This helps companies whose statement titles / unit strings appear slightly lower on the page
        # or use singular forms (e.g., "Balance Sheet").
        if sum(len(v) for v in candidates.values()) == 0:
            relaxed_used = True
            candidates = {k: [] for k in TITLE_KEYWORDS}
            for i in range(start_idx, end_idx + 1):
                page = pdf.pages[i]
                raw_text = (page.extract_text() or "")
                if not raw_text.strip():
                    continue
                text_upper = raw_text.upper()
                lines = raw_text.splitlines()
                lead_upper = "\n".join(lines[:16]).upper()
                lead_lines = [l.strip() for l in lines[:60] if str(l).strip()]
                header_upper = "\n".join(lines[:60]).upper()

                page_no = i + 1
                for stmt in TITLE_KEYWORDS.keys():
                    ok, reasons = passes_hard_gates(
                        text_upper, lead_upper, lead_lines, stmt, form_type,
                        header_upper=header_upper, relaxed=True
                    )
                    if not ok:
                        continue
                    sc = score_page(text_upper, lead_upper, stmt, form_type, reasons)
                    candidates[stmt].append(PageEvidence(page_no=page_no, score=sc, reasons=reasons))

        # --- Soft fallback: if any statement is still missing candidates, score pages deterministically ---
        missing_stmts = [s for s in TITLE_KEYWORDS.keys() if len(candidates.get(s, [])) == 0]
        if missing_stmts:
            for i in range(start_idx, end_idx + 1):
                page = pdf.pages[i]
                raw_text = (page.extract_text() or "")
                if not raw_text.strip():
                    continue
                lines = raw_text.splitlines()
                header_upper = "\n".join(lines[:120]).upper()
                text_upper = raw_text.upper()
                page_no = i + 1
                for stmt in missing_stmts:
                    sc, rs = soft_score_page(stmt, text_upper, header_upper, form_type)
                    if sc <= 0:
                        continue
                    candidates[stmt].append(PageEvidence(page_no=page_no, score=sc, reasons=rs))


        for stmt in candidates:
            candidates[stmt] = sorted(candidates[stmt], key=lambda e: e.score, reverse=True)

        # Jointly choose anchors so IS/BS/CF land near each other (reduces false positives)
        chosen = choose_joint_statement_anchors(
            candidates,
            required=("IS", "BS", "CF"),
            top_k=cluster_top_k,
            max_span_pages=cluster_max_span_pages,
        )

        for stmt in TITLE_KEYWORDS.keys():
            ev = chosen.get(stmt) if chosen else None
            if ev is None:
                ev_list = candidates.get(stmt, [])
                if not ev_list:
                    continue
                ev = ev_list[0]

            anchor = ev.page_no

            block = {anchor}

            for neighbor in [anchor + 1, anchor + 2]:
                if neighbor < 1 or neighbor > len(pdf.pages):
                    continue
                n_raw = (pdf.pages[neighbor - 1].extract_text() or "")
                if not n_raw.strip():
                    continue
                n_text = n_raw.upper()
                n_lines = n_raw.splitlines()
                n_lead = "\n".join(n_lines[:16]).upper()
                n_lead_lines = [l.strip() for l in n_lines[:16] if str(l).strip()]
                n_header = "\n".join(n_lines[:60]).upper()

                other_stmts = [s for s in TITLE_KEYWORDS.keys() if s != stmt]
                if any(_has_keyword_in_short_line(n_lead_lines, TITLE_KEYWORDS[os], max_len=110, max_words=14) for os in other_stmts):
                    continue

                # Scope guard: don't bleed into other statements we aren't ingesting now
                if any(x in n_lead for x in ["COMPREHENSIVE INCOME", "STOCKHOLDERS", "SHAREHOLDERS", "EQUITY"]):
                    continue

                ok_hard, _ = passes_hard_gates(n_text, n_lead, n_lead_lines, stmt, form_type, header_upper=n_header, relaxed=relaxed_used)

                if form_type.upper().strip() == "10-Q":
                    if ok_hard:
                        block.add(neighbor)
                else:
                    if ok_hard or passes_continuation_gates(n_text, n_lead, stmt, form_type):
                        block.add(neighbor)

            final_blocks[stmt] = sorted(block)

    return final_blocks, candidates


# -------------------------
# Phase 2: Extraction
# -------------------------

def extract_tables(pdf_path: str, pages: List[int], *, engine: str = "auto", flavor: str = "stream") -> List[pd.DataFrame]:
    """
    Extract tables from given pages.
    - engine="camelot": use camelot-py
    - engine="pdfplumber": use pdfplumber.extract_tables
    - engine="auto": try camelot, fallback to pdfplumber

    Note: In some Python environments, camelot can fail due to PyPDF2 API removals.
    """
    engine = (engine or "auto").lower().strip()
    if not pages:
        return []

    if engine in ("auto", "camelot"):
        try:
            import camelot  # type: ignore
            page_str = ",".join(str(p) for p in pages)
            tables = camelot.read_pdf(pdf_path, pages=page_str, flavor=flavor)
            dfs: List[pd.DataFrame] = []
            for t in tables:
                df = t.df.copy()
                df = df.dropna(how="all")
                dfs.append(df)
            if dfs:
                return dfs
        except Exception:
            if engine == "camelot":
                raise
            # fall through to pdfplumber fallback

    # pdfplumber fallback
    dfs: List[pd.DataFrame] = []
    with pdfplumber.open(pdf_path) as pdf:
        for p in pages:
            page = pdf.pages[p - 1]
            # default table settings work surprisingly well on many SEC filings
            tables = page.extract_tables() or []
            for t in tables:
                if not t:
                    continue
                dfs.append(pd.DataFrame(t))
    return dfs


def extract_tables_with_stats(
    pdf_path: str,
    pages: List[int],
    *,
    engine: str = "auto",
    flavor: str = "stream",
) -> Tuple[List[pd.DataFrame], Dict[str, Any]]:
    """Extract tables and return lightweight, deterministic extraction stats.

    This function is used for yield-aware diagnostics. It is intentionally
    structural-only (no financial meaning).
    """
    engine = (engine or "auto").lower().strip()
    flavor = (flavor or "stream").lower().strip()

    stats: Dict[str, Any] = {
        "engine_requested": engine,
        "engine_used": None,
        "engine_mode": flavor if engine in ("auto", "camelot") else "n/a",
        "engine_available": False,
        "pages_attempted": list(pages or []),
        "tables_found": 0,
        "cells_total": 0,
        "rows_total": 0,
        "cols_max": 0,
        "nonempty_cells": 0,
        "numeric_cells": 0,
        "numeric_density": 0.0,
        "errors": [],
    }

    if not pages:
        stats["engine_used"] = None
        return [], stats

    # Try Camelot first (if requested or auto)
    dfs: List[pd.DataFrame] = []
    if engine in ("auto", "camelot"):
        try:
            import camelot  # type: ignore
            stats["engine_available"] = True
            page_str = ",".join(str(p) for p in pages)
            tables = camelot.read_pdf(pdf_path, pages=page_str, flavor=flavor)
            for t in tables:
                df = t.df.copy()
                df = df.dropna(how="all")
                dfs.append(df)
            if dfs:
                stats["engine_used"] = "camelot"
        except Exception as e:
            stats["errors"].append({"where": "camelot", "error": f"{type(e).__name__}: {e}"})
            if engine == "camelot":
                raise

    # pdfplumber fallback
    if not dfs:
        try:
            stats["engine_used"] = "pdfplumber"
            with pdfplumber.open(pdf_path) as pdf:
                for p in pages:
                    page = pdf.pages[p - 1]
                    tables = page.extract_tables() or []
                    for t in tables:
                        if not t:
                            continue
                        dfs.append(pd.DataFrame(t))
        except Exception as e:
            stats["errors"].append({"where": "pdfplumber", "error": f"{type(e).__name__}: {e}"})
            dfs = []

    # Compute structural table stats (counts only)
    stats["tables_found"] = int(len(dfs))
    if dfs:
        cells_total = 0
        rows_total = 0
        cols_max = 0
        nonempty = 0
        numeric = 0
        for df in dfs:
            try:
                r, c = int(df.shape[0]), int(df.shape[1])
                rows_total += r
                cols_max = max(cols_max, c)
                cells_total += r * c
                # Flatten to strings for analysis
                for x in df.to_numpy().ravel().tolist():
                    s = "" if x is None else str(x).strip()
                    if s:
                        nonempty += 1
                        if clean_num(s) is not None:
                            numeric += 1
            except Exception:
                continue
        stats["cells_total"] = int(cells_total)
        stats["rows_total"] = int(rows_total)
        stats["cols_max"] = int(cols_max)
        stats["nonempty_cells"] = int(nonempty)
        stats["numeric_cells"] = int(numeric)
        stats["numeric_density"] = float(numeric / nonempty) if nonempty else 0.0

    return dfs, stats


# -------------------------
# Phase 3: Period parsing (from PAGE TEXT, not table grid)
# -------------------------

MONTH_NAME_RE = r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
DATE_MD_RE = re.compile(rf"\b{MONTH_NAME_RE}\.?\s+(\d{{1,2}})\b", re.IGNORECASE)
DATE_FULL_RE = re.compile(rf"\b{MONTH_NAME_RE}\.?\s+(\d{{1,2}}),\s*(20\d{{2}})\b", re.IGNORECASE)

DUR_PATTERNS = [
    (3, re.compile(r"\bTHREE\s+MONTH", re.IGNORECASE)),
    (6, re.compile(r"\bSIX\s+MONTH", re.IGNORECASE)),
    (9, re.compile(r"\bNINE\s+MONTH", re.IGNORECASE)),
    (12, re.compile(r"\bYEAR\s+ENDED\b|\bYEARS\s+ENDED\b|\bTWELVE\s+MONTH", re.IGNORECASE)),
]

def _parse_month_day(text: str) -> Optional[Tuple[int,int]]:
    m = DATE_MD_RE.search(text or "")
    if not m:
        return None
    mon = m.group(1).lower().replace(".", "")
    day = int(m.group(2))
    mm = {
        "jan":1,"january":1,
        "feb":2,"february":2,
        "mar":3,"march":3,
        "apr":4,"april":4,
        "may":5,
        "jun":6,"june":6,
        "jul":7,"july":7,
        "aug":8,"august":8,
        "sep":9,"sept":9,"september":9,
        "oct":10,"october":10,
        "nov":11,"november":11,
        "dec":12,"december":12,
    }[mon[:3] if mon[:3] in {"jan","feb","mar","apr","may","jun","jul","aug","sep","oct","nov","dec"} else mon]
    return (mm, day)

def _parse_end_md_from_lead(lead_lines: List[str], period_line: Optional[str]) -> Optional[Tuple[int, int]]:
    """
    Many SEC headers split like:
        'Three Months Ended'
        'June 30,'
        '2024 2023'
    So month/day may be on a different line than the '... Ended' descriptor.
    We search for the first Month-Day token *at or after* the period descriptor line.
    """
    lines = [str(x) for x in (lead_lines or [])]
    start = 0
    if period_line:
        for i, ln in enumerate(lines):
            if ln.strip() == str(period_line).strip():
                start = i
                break
    for ln in lines[start:start+10]:
        md = _parse_month_day(ln)
        if md:
            return md
    for ln in lines[:25]:
        md = _parse_month_day(ln)
        if md:
            return md
    return None


def _parse_full_dates_from_text(text: str) -> List[dt.date]:
    dates = []
    for m in DATE_FULL_RE.finditer(text or ""):
        mon = m.group(1).lower().replace(".", "")
        day = int(m.group(2))
        year = int(m.group(3))
        mm = {
            "jan":1,"january":1,"feb":2,"february":2,"mar":3,"march":3,"apr":4,"april":4,"may":5,
            "jun":6,"june":6,"jul":7,"july":7,"aug":8,"august":8,"sep":9,"sept":9,"september":9,
            "oct":10,"october":10,"nov":11,"november":11,"dec":12,"december":12,
        }[mon[:3]]
        dates.append(dt.date(year, mm, day))
    return dates

def _detect_durations_from_header_line(line: str) -> List[int]:
    up = (line or "").upper()
    durs = []
    for months, pat in DUR_PATTERNS:
        if pat.search(up):
            durs.append(months)
    # preserve order common in 10-Q: Three, Six, Nine
    order = [3,6,9,12]
    durs_sorted = [d for d in order if d in durs]
    return durs_sorted


def _infer_fy_end_mmdd_from_bs_text(bs_lead_lines: List[str]) -> Optional[str]:
    """
    Deterministic fiscal-year-end inference from a 10-Q Balance Sheet header.

    Handles two common header layouts:
      A) Full dates on one line:
           "As of June 30, 2024 and December 31, 2023"
      B) Split month/day and years across two lines:
           "June 30, December 31,"
           "2024 2023"

    We interpret the *second* (prior-year) column as fiscal year end,
    and return its MM-DD (e.g., 12-31).
    """
    lead = [str(x).strip() for x in (bs_lead_lines or []) if str(x).strip()]
    text = " ".join(lead[:30])

    # Layout A: explicit full dates
    dates = _parse_full_dates_from_text(text)
    if len(dates) >= 2:
        # For 10-Q BS headers, one column is the current quarter end and the other is the prior fiscal year end.
        # The order varies by filer, so choose the OLDER of the first two full dates deterministically.
        d = min(dates[:2], key=lambda x: x.year)
        return f"{d.month:02d}-{d.day:02d}"

    # Layout B: month/day line + years line
    md_line_idx = None
    md_pairs: List[Tuple[int,int]] = []
    for i, ln in enumerate(lead[:30]):
        # Find a line with at least two month/day mentions (e.g. "June 30, December 31,")
        mds = []
        for mmdd in DATE_MD_RE.finditer(ln):
            mon = mmdd.group(1)
            day = int(mmdd.group(2))
            # reuse _parse_month_day by feeding it the matched span
            md = _parse_month_day(f"{mon} {day}")
            if md:
                mds.append(md)
        if len(mds) >= 2:
            md_line_idx = i
            md_pairs = mds[:2]
            break

    if md_line_idx is not None:
        # Find the next line containing at least two years (e.g. "2024 2023")
        for j in range(md_line_idx + 1, min(md_line_idx + 6, len(lead))):
            yrs = YEAR_TOKEN_RE.findall(lead[j])
            if len(yrs) >= 2:
                # prior-year column is second year + second month/day
                prior_year = int(yrs[1])
                mm, dd = md_pairs[1]
                try:
                    _ = dt.date(prior_year, mm, dd)  # validate
                    return f"{mm:02d}-{dd:02d}"
                except Exception:
                    return f"{mm:02d}-{dd:02d}"

    return None



def _fy_end_on_or_after(end_date: dt.date, fy_end_mmdd: str) -> dt.date:
    mm, dd = [int(x) for x in fy_end_mmdd.split("-")]
    # candidate FY end in end_date's calendar year
    cand = dt.date(end_date.year, mm, dd)
    # move forward in 52-week steps until it's on/after end_date
    while cand < end_date:
        cand = cand + dt.timedelta(weeks=52)
    # also consider 53-week adjustment
    cand2 = cand + dt.timedelta(weeks=1)
    # choose the closer FY end candidate to end_date
    return cand if abs((cand - end_date).days) <= abs((cand2 - end_date).days) else cand2


def _fiscal_quarter_label(end_date: dt.date, fy_end_mmdd: str) -> Tuple[str,int,dt.date]:
    """
    Week-based quarter assignment:
      Q4 ends at FY end.
      Q3 ends ~13w before.
      Q2 ends ~26w before.
      Q1 ends ~39w before.
    Choose nearest quarter-end candidate.
    Returns (fy_label, quarter_number, fy_end_date_used)
    """
    fy_end = _fy_end_on_or_after(end_date, fy_end_mmdd)
    candidates = {
        4: fy_end,
        3: fy_end - dt.timedelta(weeks=13),
        2: fy_end - dt.timedelta(weeks=26),
        1: fy_end - dt.timedelta(weeks=39),
    }
    q = min(candidates.keys(), key=lambda k: abs((end_date - candidates[k]).days))
    fy = fy_end.year
    return (str(fy), q, fy_end)


@dataclass(frozen=True)
class PeriodMeta:
    label: Optional[str]            # e.g., 2024-FY, 2024-Q2, 2024-YTD-Q2, 2024-06-30 (BS fallback)
    end_date: Optional[str]         # ISO
    period_type: str                # FY | QTR | YTD | AS_OF | UNKNOWN
    frequency: str                  # Annual | Quarterly | YTD | PointInTime | Unknown
    duration_months: Optional[int]
    confidence: str                 # high | year_only | low
    header_evidence: str


def infer_periods_from_page_header(
    page_text_lines: List[str],
    stmt: str,
    form_type: str,
    fy_end_mmdd: Optional[str],
) -> List[PeriodMeta]:
    """
    Deterministic period parsing from the page's extracted text.
    Works well for many SEC filings because headers are present in the extracted text lines.

    Returns one PeriodMeta per numeric value column for the primary statement table.
    """
    stmt = stmt.upper().strip()
    form_type = form_type.upper().strip()

    # take the top portion only (avoid notes narrative)
    lead_lines = page_text_lines[:25]
    lead_text = "\n".join(lead_lines)
    lead_upper = lead_text.upper()

    # Identify a "period descriptor" line (contains YEAR ENDED / MONTHS ENDED / QUARTER ENDED)
    period_line = None
    for ln in lead_lines:
        u = (ln or "").upper()
        if any(x in u for x in ["YEAR ENDED", "YEARS ENDED", "MONTHS ENDED", "QUARTER ENDED"]):
            period_line = ln
            break

    # Identify a "years line": a line that is mostly 20xx tokens.
    # Note: some filers embed years into a longer unit/descriptor line (e.g.,
    # "In millions ... Years ended December 31, 2024 2023 2022").
    # We therefore use this only as a *hint* and fall back to period_line/lead_text.
    years_line = None
    for ln in lead_lines:
        yrs = YEAR_TOKEN_RE.findall((ln or ""))
        if len(yrs) >= 2 and len(ln.strip().split()) <= 20:
            years_line = ln
            break

    # Many filers split headers across lines:
    #   "Year ended December 31" (period_line)
    #   "2024 2023 2022" (years line)
    # If our generic scan didn't pick the years line (or picked the wrong one),
    # search a few lines *after* the period descriptor.
    if period_line:
        try:
            idx = next(i for i, ln in enumerate(lead_lines) if (ln or "").strip() == (period_line or "").strip())
        except StopIteration:
            idx = None
        if idx is not None:
            for j in range(idx + 1, min(idx + 8, len(lead_lines))):
                ln = lead_lines[j]
                yrs = YEAR_TOKEN_RE.findall((ln or ""))
                if len(yrs) >= 2 and len((ln or "").strip().split()) <= 30:
                    years_line = ln
                    break

    # Balance sheet period parsing:
    # Prefer explicit full dates; otherwise handle split month/day + years layout.
    if stmt == "BS":
        dates = _parse_full_dates_from_text(lead_text)
        # Layout A: "As of June 30, 2024 and December 31, 2023"
        if len(dates) >= 2:
            bs_dates = dates[:2]
        elif len(dates) == 1:
            # Common 10-K layout: only the first column repeats the full date;
            # subsequent columns provide year only (same month/day).
            # Example: "December 31, 2024 2023"
            md0 = (dates[0].month, dates[0].day)
            yrs = YEAR_TOKEN_RE.findall(lead_text)
            yrs_ord: List[str] = []
            for y in yrs:
                if y not in yrs_ord:
                    yrs_ord.append(y)
            # Build the first two columns deterministically using the detected month/day.
            bs_dates = []
            for y in yrs_ord[:2]:
                try:
                    bs_dates.append(dt.date(int(y), md0[0], md0[1]))
                except Exception:
                    continue
        else:
            # Layout B:
            #   "June 30, December 31,"
            #   "2024 2023"
            bs_dates = []
            md_line_idx = None
            md_pairs: List[Tuple[int,int]] = []
            for i, ln in enumerate(lead_lines[:30]):
                mds = []
                for mmdd in DATE_MD_RE.finditer(ln):
                    mon = mmdd.group(1)
                    day = int(mmdd.group(2))
                    md = _parse_month_day(f"{mon} {day}")
                    if md:
                        mds.append(md)
                if len(mds) >= 2:
                    md_line_idx = i
                    md_pairs = mds[:2]
                    break

            years_seq: List[str] = []
            if md_line_idx is not None:
                for j in range(md_line_idx + 1, min(md_line_idx + 6, len(lead_lines))):
                    yrs = YEAR_TOKEN_RE.findall(lead_lines[j])
                    if len(yrs) >= 2:
                        years_seq = yrs[:2]
                        break

            if md_pairs and years_seq:
                try:
                    d1 = dt.date(int(years_seq[0]), md_pairs[0][0], md_pairs[0][1])
                    d2 = dt.date(int(years_seq[1]), md_pairs[1][0], md_pairs[1][1])
                    bs_dates = [d1, d2]
                except Exception:
                    bs_dates = []

        if len(bs_dates) >= 2:
            metas: List[PeriodMeta] = []
            for d in bs_dates[:2]:
                end_iso = d.isoformat()
                conf = "high"
                if form_type == "10-K":
                    label = f"{d.year}-FY"
                else:
                    if not fy_end_mmdd:
                        label = end_iso
                    else:
                        fy, q, _ = _fiscal_quarter_label(d, fy_end_mmdd)
                        label = f"{fy}-Q{q}"
                metas.append(PeriodMeta(
                    label=label,
                    end_date=end_iso,
                    period_type="AS_OF",
                    frequency="PointInTime",
                    duration_months=None,
                    confidence=conf,
                    header_evidence=(lead_lines[0] if lead_lines else "")[:160],
                ))
            return metas
    # For IS/CF and also BS when dates aren't directly parsed:
    # Prefer the compact "years line" when available, but fall back to period_line or lead_text.
    years = YEAR_TOKEN_RE.findall((years_line or period_line or lead_text))
    # keep order, dedupe
    years_ord: List[str] = []
    for y in years:
        if y not in years_ord:
            years_ord.append(y)

    durations = _detect_durations_from_header_line(period_line or "")
    md = _parse_end_md_from_lead(lead_lines, period_line)

# 10-K: typically 2-3 year columns. If we have a month/day end, we can emit full end dates.
    if form_type == "10-K":
        metas = []
        for y in years_ord:
            label = f"{y}-FY"
            end_iso = None
            conf = "year_only"
            if md:
                try:
                    end_iso = dt.date(int(y), md[0], md[1]).isoformat()
                    conf = "high"
                except Exception:
                    end_iso = None
            metas.append(PeriodMeta(
                label=label,
                end_date=end_iso,
                period_type=("AS_OF" if stmt=="BS" else "FY"),
                frequency=("PointInTime" if stmt=="BS" else "Annual"),
                duration_months=(12 if stmt!="BS" else None),
                confidence=conf,
                header_evidence=(period_line or years_line or "")[:160],
            ))
        return metas

    # 10-Q: need per-column duration (3 vs 6 vs 9) and end date (month/day + year)
    if not years_ord:
        # last fallback: try to extract years directly from lead text
        yrs = YEAR_TOKEN_RE.findall(lead_text)
        years_ord = []
        for y in yrs:
            if y not in years_ord:
                years_ord.append(y)

    if not durations:
        # If header doesn't say "three/six months", assume quarterly for IS/CF
        durations = [3]

    # Often years line repeats years for each duration segment, e.g. "2024 2023 2024 2023"
    # Build a per-column year list in order of appearance (including repeats).
    years_seq = YEAR_TOKEN_RE.findall((years_line or ""))
    if len(years_seq) < len(years_ord):
        years_seq = years_ord

    ncols = len(years_seq)
    segs = len(durations)
    if segs > 0 and ncols % segs == 0:
        seg_size = ncols // segs
        per_col_dur = []
        for s in range(segs):
            per_col_dur.extend([durations[s]] * seg_size)
    else:
        # fallback: assume all columns share first duration
        per_col_dur = [durations[0]] * ncols

    metas: List[PeriodMeta] = []
    for i in range(ncols):
        y = int(years_seq[i])
        dur = per_col_dur[i] if i < len(per_col_dur) else None

        end_iso = None
        conf = "year_only"
        if md:
            end_dt = dt.date(y, md[0], md[1])
            end_iso = end_dt.isoformat()
            conf = "high"
        label = None
        ptype = "UNKNOWN"
        freq = "Unknown"

        if stmt == "BS":
            ptype = "AS_OF"
            freq = "PointInTime"
            if end_iso:
                if fy_end_mmdd:
                    fy, q, _ = _fiscal_quarter_label(dt.date.fromisoformat(end_iso), fy_end_mmdd)
                    label = f"{fy}-Q{q}"
                else:
                    label = end_iso
            else:
                label = f"{y}-FY"
        else:
            if not fy_end_mmdd and end_iso:
                # for calendar-year filers, fallback could be calendar quarters, but we keep deterministic:
                # require fy_end_mmdd for Qn labels; otherwise label as ISO end date with suffix.
                label = f"{end_iso}-Q?" if dur == 3 else f"{end_iso}-YTD?"
                ptype = "QTR" if dur == 3 else "YTD"
                freq = "Quarterly" if dur == 3 else "YTD"
            elif end_iso and fy_end_mmdd:
                fy, q, _ = _fiscal_quarter_label(dt.date.fromisoformat(end_iso), fy_end_mmdd)
                if dur == 3:
                    label = f"{fy}-Q{q}"
                    ptype = "QTR"
                    freq = "Quarterly"
                elif dur in (6,9):
                    label = f"{fy}-YTD-Q{q}"
                    ptype = "YTD"
                    freq = "YTD"
                elif dur == 12:
                    label = f"{fy}-FY"
                    ptype = "FY"
                    freq = "Annual"
                else:
                    label = end_iso
                    ptype = "UNKNOWN"
                    freq = "Unknown"
            else:
                # no end date, year only
                label = f"{y}-FY"
                ptype = "FY"
                freq = "Annual"

        metas.append(PeriodMeta(
            label=label,
            end_date=end_iso,
            period_type=ptype if stmt!="BS" else "AS_OF",
            frequency=freq if stmt!="BS" else "PointInTime",
            duration_months=(dur if stmt!="BS" else None),
            confidence=conf,
            header_evidence=(period_line or years_line or "")[:160],
        ))

    return metas


# -------------------------
# Phase 4: Long-form shaping
# -------------------------

CELL_NUMBER_RE = re.compile(r"^\(?-?\$?\d{1,3}(?:,\d{3})*(?:\.\d+)?\)?$")

def clean_num(x) -> Optional[float]:
    if x is None:
        return None
    s = str(x).strip()
    if s == "" or s.lower() in {"nan", "none", "-"}:
        return None
    s2 = s.replace(" ", "")
    if not CELL_NUMBER_RE.match(s2):
        return None
    neg = False
    if s2.startswith("(") and s2.endswith(")"):
        neg = True
        s2 = s2[1:-1].strip()
    s2 = s2.replace("$", "").replace(",", "")
    try:
        val = float(s2)
        return -val if neg else val
    except Exception:
        return None

def _extract_row_values(row_cells: List[str]) -> List[float]:
    vals: List[float] = []
    for c in row_cells:
        v = clean_num(c)
        if v is not None:
            vals.append(v)
    return vals


def table_to_long_from_rows(
    table_df: pd.DataFrame,
    stmt: str,
    company: str,
    ticker: str,
    form_type: str,
    page_no: int,
    page_lines: List[str],
    fy_end_mmdd: Optional[str],
    table_index: int,
    *,
    yield_norm: Optional[Dict[str, Any]] = None,
) -> pd.DataFrame:
    """
    Convert a raw table dataframe (possibly messy column structure from pdfplumber) to long rows.
    We do NOT assume numeric columns are aligned; we extract numeric tokens in order per row.
    Period metas come from page header text.
    """
    stmt = stmt.upper().strip()
    form_type = form_type.upper().strip()

    # Build column metas from page header
    col_metas = infer_periods_from_page_header(page_lines, stmt=stmt, form_type=form_type, fy_end_mmdd=fy_end_mmdd)
    ncols = len(col_metas)

    # normalize dataframe cells to strings (avoid pandas applymap deprecation)
    df = table_df.copy()
    try:
        df = df.map(lambda x: "" if x is None else str(x).strip())
    except Exception:
        df = df.applymap(lambda x: "" if x is None else str(x).strip())
    if df.shape[1] < 2:
        return pd.DataFrame()

    # yield helpers
    def _fail(reason: str, n: int = 1) -> None:
        if not yield_norm:
            return
        yield_norm["rows_candidate"] = int(yield_norm.get("rows_candidate") or 0) + int(n)
        yield_norm["rows_dropped"] = int(yield_norm.get("rows_dropped") or 0) + int(n)
        dr = dict(yield_norm.get("drop_reasons") or {})
        dr[reason] = int(dr.get(reason) or 0) + int(n)
        yield_norm["drop_reasons"] = dr

    def _drop(reason: str, n: int = 1) -> None:
        if not yield_norm:
            return
        yield_norm["rows_dropped"] = int(yield_norm.get("rows_dropped") or 0) + int(n)
        dr = dict(yield_norm.get("drop_reasons") or {})
        dr[reason] = int(dr.get(reason) or 0) + int(n)
        yield_norm["drop_reasons"] = dr

    # For yield reporting: expose detected period labels
    if yield_norm is not None:
        try:
            yield_norm["periods_detected"] = [pm.label for pm in col_metas if pm and pm.label]
            yield_norm["units_detected"] = "USD_millions"
        except Exception:
            pass

    rows_out: List[dict] = []
    SKIP_METRICS = {
        "COSTS AND EXPENSES:",
        "EARNINGS PER SHARE:",
        "WEIGHTED-AVERAGE SHARES USED TO COMPUTE EARNINGS PER SHARE:",
    }

    for _, r in df.iterrows():
        row_cells = ["" if x is None else str(x).strip() for x in r.tolist()]
        if not any(c for c in row_cells):
            continue

        # Find first numeric cell index (robust to leading blank columns)
        first_num_idx: Optional[int] = None
        for i, c in enumerate(row_cells):
            if clean_num(c) is not None:
                first_num_idx = i
                break

        if first_num_idx is None:
            _fail("NOT_NUMERIC")
            continue

        metric_parts = [c for c in row_cells[:first_num_idx] if c]
        metric = " ".join(metric_parts).strip()
        if not metric:
            # fallback: allow the first non-empty cell before numeric, even if there are blanks
            for c in row_cells[:first_num_idx]:
                if c:
                    metric = c.strip()
                    break
        if not metric:
            _fail("MISSING_METRIC")
            continue
        if metric.upper() in SKIP_METRICS:
            _fail("HEADER_ROW")
            continue

        # Extract numeric values from cells at/after first numeric cell
        values = _extract_row_values([str(x) for x in row_cells[first_num_idx:]])
        if not values:
            _fail("NOT_NUMERIC")
            continue

        # If row has more numeric tokens than we have columns, keep leftmost ncols (most filings)
        use_ncols = ncols if ncols else len(values)
        values = values[:use_ncols]

        for j, v in enumerate(values):
            if yield_norm is not None:
                yield_norm["rows_candidate"] = int(yield_norm.get("rows_candidate") or 0) + 1
            pm = col_metas[j] if j < len(col_metas) else PeriodMeta(None, None, "UNKNOWN", "Unknown", None, "low", "")
            if not pm.label:
                _drop("MISSING_PERIOD", n=1)
                continue
            if yield_norm is not None:
                yield_norm["rows_emitted"] = int(yield_norm.get("rows_emitted") or 0) + 1

            rows_out.append({
                "Company": company,
                "Ticker": ticker,
                "Statement": stmt,
                "Metric_Name": metric,
                "Period": pm.label,
                "Period_End": pm.end_date,
                "Period_Type": pm.period_type if stmt != "BS" else "AS_OF",
                "Duration_Months": pm.duration_months,
                "Frequency": pm.frequency,
                "Value": v,
                "Unit": "USD_millions",
                "Period_Header_Evidence": pm.header_evidence,
                "Period_Confidence": pm.confidence,
                "PDF_Page": page_no,
                "Source": f"{ticker} {form_type} page={page_no} table={table_index}",
            })

    return pd.DataFrame(rows_out)


# -------------------------
# Orchestrator
# -------------------------

def run_pipeline(
    pdf_path: str,
    company: str,
    ticker: str,
    out_csv: str,
    *,
    engine: str = "auto",
    flavor: str = "stream",
    form_type: str = "10-K",
    fy_end_mmdd: Optional[str] = None,
    scan_start: int = 1,
    scan_end: Optional[int] = None,
    full_scan: bool = False,
    toc_narrow: bool = True,
    cluster_max_span_pages: int = 6,
    cluster_top_k: int = 8,
    signature_file: Optional[str] = None,
    suggest_out: Optional[str] = None,
    debug: bool = False,
) -> None:
    # Option A: load signature pack (JSON) for scalable page detection
    if signature_file:
        try:
            apply_signatures(load_signatures(signature_file))
            if debug:
                print(f"[SIG] Loaded signatures: {signature_file}")
        except Exception as e:
            if debug:
                print(f"[SIG] Failed to load signatures ({signature_file}): {e}. Using built-in defaults.")
    else:
        maybe_apply_default_signatures(debug=debug)

    
    # TOC-based narrowing (deterministic, non-AI)
    # Only used when enabled and the caller did not explicitly choose a scan window.
    if toc_narrow and (not full_scan):
        window, toc_dbg = infer_scan_window_from_toc(pdf_path, form_type=form_type)
        if window is not None:
            scan_start, scan_end = window
        if debug:
            print(f"[TOC] toc_narrow={toc_narrow} window={window} debug={toc_dbg}")

    blocks, evidence = detect_statement_pages(
        pdf_path,
        form_type=form_type,
        scan_start=scan_start,
        scan_end=scan_end,
        full_scan=full_scan,
        cluster_max_span_pages=cluster_max_span_pages,
        cluster_top_k=cluster_top_k,
    )

    # Scope guard: only IS/BS/CF
    blocks = {k: blocks.get(k, []) for k in ["IS", "BS", "CF"]}

    # Option B: if detection is missing statements or low confidence, emit suggestions JSON
    missing = [s for s in ['IS','BS','CF'] if not blocks.get(s)]
    low_conf = []
    for s in ['IS','BS','CF']:
        ev = evidence.get(s, [])
        if ev:
            best = max(e.score for e in ev)
            if best < 140:
                low_conf.append(s)
    if missing or low_conf:
        out_sug = suggest_out or (out_csv + '.page_detection_suggestions.json')
        try:
            write_page_detection_suggestions(
                pdf_path=pdf_path,
                form_type=form_type,
                scan_start=scan_start,
                scan_end=scan_end or (scan_start + 200),
                missing_or_lowconf=sorted(set(missing + low_conf)),
                out_path=out_sug,
            )
            if debug:
                print(f"[SUG] Wrote page-detection suggestions: {out_sug}")
        except Exception as e:
            if debug:
                print(f"[SUG] Failed to write suggestions: {e}")


    inferred_fy = fy_end_mmdd
    if form_type.upper().strip() == "10-Q" and not inferred_fy:
        # infer from BS header text
        with pdfplumber.open(pdf_path) as pdf:
            bs_pages = blocks.get("BS", [])
            if bs_pages:
                p = bs_pages[0]
                lines = (pdf.pages[p-1].extract_text() or "").splitlines()
                inferred_fy = _infer_fy_end_mmdd_from_bs_text(lines)
                if debug and inferred_fy:
                    print("Inferred fy_end_mmdd from BS header:", inferred_fy)

    if debug:
        print("\nFinal blocks:", blocks)
        print("\nTop candidates (page, score, reasons):")
        for stmt, ev_list in evidence.items():
            print(f"\n[{stmt}]")
            for e in ev_list[:6]:
                print(f"  p{e.page_no:>4}  score={e.score:>3}  reasons={e.reasons}")

    all_rows: List[pd.DataFrame] = []

    # Yield stats for diagnostics (structural only)
    yield_statements: Dict[str, Dict[str, Any]] = {"IS": {}, "BS": {}, "CF": {}}

    with pdfplumber.open(pdf_path) as pdf:
        for stmt, pages in blocks.items():
            # extract tables for the whole block (may include multiple pages)
            dfs, ex_stats = extract_tables_with_stats(pdf_path, pages, engine=engine, flavor=flavor)

            norm_stats: Dict[str, Any] = {
                "rows_candidate": 0,
                "rows_emitted": 0,
                "rows_dropped": 0,
                "drop_rate": 0.0,
                "drop_reasons": {},
                "periods_detected": [],
                "units_detected": None,
            }

            # Build a map page_no -> page text lines for stable header parsing
            page_lines_map: Dict[int, List[str]] = {}
            for p in pages:
                page_lines_map[p] = (pdf.pages[p-1].extract_text() or "").splitlines()

            for k, df in enumerate(dfs, start=1):
                # Heuristic: pick the first page in the block for header parsing
                # (Statements typically repeat header; if not, anchor page is first)
                page_no_for_header = pages[0] if pages else None
                if page_no_for_header is None:
                    continue
                long_df = table_to_long_from_rows(
                    df, stmt, company, ticker, form_type, page_no_for_header,
                    page_lines_map.get(page_no_for_header, []),
                    inferred_fy, k,
                    yield_norm=norm_stats,
                )
                if not long_df.empty:
                    all_rows.append(long_df)

            # finalize per-statement yield
            try:
                rc = int(norm_stats.get("rows_candidate") or 0)
                re_ = int(norm_stats.get("rows_emitted") or 0)
                rd = int(norm_stats.get("rows_dropped") or 0)
                if rc > 0:
                    norm_stats["drop_rate"] = float(rd) / float(rc)
                else:
                    norm_stats["drop_rate"] = 0.0
            except Exception:
                pass

            yield_statements[stmt] = {
                "extract": ex_stats,
                "normalize": norm_stats,
            }

    out_df = pd.concat(all_rows, ignore_index=True) if all_rows else pd.DataFrame()
    print("\nDetected blocks:", blocks)
    print("Output rows:", len(out_df))
    out_df.to_csv(out_csv, index=False)
    print("Saved:", out_csv)

    # Publish yield stats for the wrapper / diagnostics
    global LAST_RUN_YIELD
    LAST_RUN_YIELD = {
        "pdf_path": os.path.abspath(pdf_path),
        "ticker": str(ticker),
        "form": str(form_type),
        "engine_requested": str(engine),
        "flavor": str(flavor),
        "scan_start": int(scan_start),
        "scan_end": int(scan_end or 0),
        "statements": yield_statements,
        "output_rows": int(len(out_df)),
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("pdf_path", help="Path to 10-K or 10-Q PDF")
    p.add_argument("--company", required=True)
    p.add_argument("--ticker", required=True)
    p.add_argument("--out", required=True, help="Output CSV filename or path")
    p.add_argument("--out_dir", default=".", help="Output directory (created if missing). If --out is a relative filename, it will be written inside this folder.")
    p.add_argument("--outdir", dest="out_dir", help=argparse.SUPPRESS)
    p.add_argument("--form", default="10-K", choices=["10-K", "10-Q"])
    p.add_argument("--signature_file", default=None, help="Path to statement signature JSON. If omitted, auto-loads statement_signatures_default_v1.json from the script folder when present.")
    p.add_argument("--suggest_out", default=None, help="Write page-detection suggestion JSON when IS/BS/CF is missing or low confidence. Default: <out>.page_detection_suggestions.json")
    p.add_argument("--no_toc_narrow", action="store_true", help="Disable TOC-based narrowing (deterministic). Default: TOC narrowing is enabled when possible.")
    p.add_argument("--fy_end_mmdd", default=None, help="MM-DD fiscal year end (10-Q quarter labels). If omitted, inferred from BS header when possible.")
    p.add_argument("--scan_start", type=int, default=1, help="First page (1-indexed) to scan for statement headers. Default: 1")
    p.add_argument("--scan_end", type=int, default=None, help="Last page (1-indexed) to scan. Default: bounded by form (10-Q: 60, 10-K: 160)")
    p.add_argument("--full_scan", action="store_true", help="Scan the full PDF (overrides scan_start/scan_end defaults).")

    p.add_argument("--cluster_span", type=int, default=6, help="Max span (in PDF pages) allowed between IS/BS/CF anchor pages. Helps avoid false positives. Suggest 5 for strict adjacency.")
    p.add_argument("--cluster_top_k", type=int, default=8, help="Top-K candidates per statement to consider in clustering search.")
    p.add_argument("--engine", default="auto", choices=["auto", "camelot", "pdfplumber"], help="Table extraction engine.")
    p.add_argument("--flavor", default="stream", choices=["stream", "lattice"], help="Camelot flavor (if using camelot).")
    p.add_argument("--debug", action="store_true")
    args = p.parse_args()

    # Output destination control:
    # - If --out is relative, write it under --out_dir.
    # - If --out is absolute, --out_dir is ignored for the CSV (but still used for relative --suggest_out).
    out_dir = args.out_dir or "."
    os.makedirs(out_dir, exist_ok=True)

    out_csv = args.out
    if out_csv and (not os.path.isabs(out_csv)):
        out_csv = os.path.join(out_dir, out_csv)

    suggest_out = args.suggest_out
    if suggest_out and (not os.path.isabs(suggest_out)):
        suggest_out = os.path.join(out_dir, suggest_out)

    user_provided_scan_end = args.scan_end is not None
    user_provided_scan_start = args.scan_start != 1

    # Bounded scan by default (faster and less likely to lock onto Notes deep in the filing)
    if not args.full_scan and args.scan_end is None:
        args.scan_end = 60 if args.form == "10-Q" else 160

    run_pipeline(
        pdf_path=args.pdf_path,
        company=args.company,
        ticker=args.ticker,
        out_csv=out_csv,
        scan_start=args.scan_start,
        scan_end=args.scan_end,
        full_scan=args.full_scan,
        toc_narrow=(not args.no_toc_narrow) and (not user_provided_scan_end) and (not user_provided_scan_start) and (not args.full_scan),
        engine=args.engine,
        flavor=args.flavor,
        form_type=args.form,
        fy_end_mmdd=args.fy_end_mmdd,
        cluster_max_span_pages=args.cluster_span,
        cluster_top_k=args.cluster_top_k,
        signature_file=args.signature_file,
        suggest_out=suggest_out,
        debug=args.debug,
    )

if __name__ == "__main__":
    main()