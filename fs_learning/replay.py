
from __future__ import annotations
import json, datetime as dt, uuid
from typing import Dict, Any, List, Optional, Tuple
import sqlite3

def _now() -> str:
    return dt.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"

def compute_statement_metrics(pred: Dict[str, List[int]], gold: Dict[str, List[int]], topk: Optional[Dict[str, List[int]]] = None, k: int = 3) -> Dict[str, Any]:
    """
    Metrics per statement:
      - anchor_exact: 1 if predicted anchor page matches gold anchor page (first page)
      - jaccard: overlap / union for page blocks
    """
    out: Dict[str, Any] = {"per_statement": {}, "macro": {}}
    anchors = []
    jaccs = []
    for stmt in ("IS","BS","CF"):
        p = pred.get(stmt) or []
        g = gold.get(stmt) or []
        p_anchor = p[0] if p else None
        g_anchor = g[0] if g else None
        anchor_exact = 1 if (p_anchor is not None and g_anchor is not None and p_anchor == g_anchor) else 0
        s_p, s_g = set(p), set(g)
        inter = len(s_p & s_g)
        union = len(s_p | s_g) if (s_p or s_g) else 0
        jacc = (inter / union) if union else None
        out["per_statement"][stmt] = {
            "pred": p, "gold": g, "pred_anchor": p_anchor, "gold_anchor": g_anchor,
            "anchor_exact": anchor_exact, "jaccard": jacc
        }
        if g_anchor is not None:
            anchors.append(anchor_exact)
        if jacc is not None:
            jaccs.append(jacc)

    out["macro"]["anchor_exact_mean"] = sum(anchors)/len(anchors) if anchors else None
    out["macro"]["jaccard_mean"] = sum(jaccs)/len(jaccs) if jaccs else None

    out["macro"]["topk_mean"] = None
    if topk:
        hits = []
        for stmt in ("IS","BS","CF"):
            g = gold.get(stmt) or []
            if not g:
                continue
            g_anchor = g[0]
            cand = (topk.get(stmt) or [])[:k]
            hits.append(1 if g_anchor in cand else 0)
        out["macro"]["topk_mean"] = (sum(hits)/len(hits)) if hits else None
    return out

def record_replay_report(
    conn: sqlite3.Connection,
    corpus_id: str,
    baseline_ref: str,
    candidate_ref: str,
    metrics: Dict[str, Any],
    status: str,
    notes: str = ""
) -> str:
    replay_id = str(uuid.uuid4())
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO replay_report(replay_report_id, created_at, corpus_id, baseline_ref, candidate_ref, metrics_json, status, notes) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (replay_id, _now(), corpus_id, baseline_ref, candidate_ref, json.dumps(metrics), status, notes)
    )
    conn.commit()
    return replay_id
