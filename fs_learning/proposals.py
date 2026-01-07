
from __future__ import annotations
import json, datetime as dt, re, uuid
from typing import Dict, Any, List, Tuple, Optional
import sqlite3

def _now() -> str:
    # timezone-aware UTC timestamp (avoids deprecated utcnow())
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')

def _safe_upper(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip()).upper()

def enqueue_title_keyword_proposals(
    conn: sqlite3.Connection,
    issuer_id: str,
    form_type: str,
    decisions: Dict[str, Dict[str, Any]],
    *,
    min_confidence: float = 0.75,
) -> List[str]:
    """
    Deterministically propose new TITLE_KEYWORDS additions when:
      - run confidence is high for that statement
      - header evidence contains 'STATEMENT'/'STATEMENTS' + a finance keyword
    Proposals are NOT auto-applied; they go into signature_proposal queue.
    """
    cur = conn.cursor()
    created: List[str] = []

    for stmt, info in decisions.items():
        conf = float(info.get("confidence") or 0.0)
        if conf < min_confidence:
            continue
        header = _safe_upper(info.get("header_evidence") or "")
        if not header:
            continue

        # High-signal phrase extraction: keep only shortish header lines that look like titles.
        # Deterministic: no embedding/ML.
        if ("STATEMENT" not in header) and ("BALANCE SHEET" not in header):
            continue
        if len(header) > 170:
            header = header[:170]

        change = {
            "path": ["title_keywords", stmt],
            "action": "append_unique",
            "value": header
        }
        evidence = {
            "issuer_id": issuer_id,
            "form_type": form_type,
            "statement": stmt,
            "anchor_page": info.get("anchor_page"),
            "score_best": info.get("score_best"),
            "score_second": info.get("score_second"),
            "header_evidence": header
        }

        proposal_id = str(uuid.uuid4())
        cur.execute(
            "INSERT INTO signature_proposal(proposal_id, created_at, issuer_id, form_type, target_pack, statement_type, proposal_kind, proposed_change, supporting_evidence, status) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                proposal_id, _now(), issuer_id, form_type, "statement_signatures", stmt,
                "ADD_TITLE_KEYWORD", json.dumps(change), json.dumps(evidence), "NEW"
            )
        )
        created.append(proposal_id)

    conn.commit()
    return created

def enqueue_negative_pattern_proposals(
    conn: sqlite3.Connection,
    issuer_id: str,
    form_type: str,
    false_positive_pages: List[Dict[str, Any]],
) -> List[str]:
    """
    Optional: when human labels identify false positives, propose negatives.
    Here we only accept explicit, user-provided false_positive_pages inputs (HITL),
    NOT inferred from the model/run.
    """
    cur = conn.cursor()
    created: List[str] = []
    for fp in false_positive_pages:
        phrase = fp.get("phrase")
        if not phrase:
            continue
        # Deterministic regex: escape phrase, allow flexible whitespace.
        pat = re.escape(_safe_upper(phrase))
        pat = pat.replace(r"\ ", r"\s+")
        change = {"path": ["negative_page_patterns"], "action": "append_unique", "value": pat}
        evidence = {"issuer_id": issuer_id, "form_type": form_type, "page": fp.get("page"), "phrase": phrase}
        proposal_id = str(uuid.uuid4())
        cur.execute(
            "INSERT INTO signature_proposal(proposal_id, created_at, issuer_id, form_type, target_pack, statement_type, proposal_kind, proposed_change, supporting_evidence, status) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (proposal_id, _now(), issuer_id, form_type, "statement_signatures", None,
             "ADD_NEGATIVE_PATTERN", json.dumps(change), json.dumps(evidence), "NEW")
        )
        created.append(proposal_id)
    conn.commit()
    return created
