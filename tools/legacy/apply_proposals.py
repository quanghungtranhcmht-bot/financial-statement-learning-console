
"""
Apply proposals to create a candidate signature pack (NO auto-promotion).

- Reads proposal rows from SQLite (signature_proposal)
- Applies their proposed_change into a base signature pack JSON
- Writes a candidate JSON into signature_packs/candidates/
- Records candidate_config row

Usage:
  python apply_proposals.py --db fs_learning.sqlite --proposal_ids <id1,id2,...>
"""
from __future__ import annotations
import argparse, json, os, uuid, datetime as dt
from typing import Any, Dict, List
from fs_learning import db as dbm

def utcnow() -> str:
    return dt.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"

def load_json(p: str) -> Any:
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)

def save_json(p: str, obj: Any) -> None:
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)

def get_active_signature_pack(conn) -> str:
    cur = conn.cursor()
    cur.execute("SELECT value FROM meta WHERE key='active_signature_pack'")
    r = cur.fetchone()
    return r["value"] if r else "signature_packs/statement_signatures_v1.json"

def apply_change(obj: Any, change: Dict[str, Any]) -> None:
    path = change.get("path") or []
    action = change.get("action")
    value = change.get("value")
    if not path or not action:
        return
    cur = obj
    for k in path[:-1]:
        if isinstance(cur, dict):
            cur = cur.setdefault(k, {})
        else:
            return
    leaf = path[-1]
    if action == "append_unique":
        if isinstance(cur, dict):
            cur.setdefault(leaf, [])
            if isinstance(cur[leaf], list) and value not in cur[leaf]:
                cur[leaf].append(value)
    elif action == "set":
        if isinstance(cur, dict):
            cur[leaf] = value
    elif action == "extend_unique":
        if isinstance(cur, dict):
            cur.setdefault(leaf, [])
            if isinstance(cur[leaf], list) and isinstance(value, list):
                for v in value:
                    if v not in cur[leaf]:
                        cur[leaf].append(v)

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", dest="db_path", default="fs_learning.sqlite")
    ap.add_argument("--proposal_ids", required=True, help="Comma-separated proposal ids")
    ap.add_argument("--base_signature_file", default=None, help="Override base signature pack (else uses active)")
    ap.add_argument("--out_dir", default="signature_packs/candidates")
    args = ap.parse_args()

    conn = dbm.connect(args.db_path)
    dbm.migrate(conn)

    proposal_ids = [x.strip() for x in args.proposal_ids.split(",") if x.strip()]
    if not proposal_ids:
        raise SystemExit("No proposal ids")

    base_path = args.base_signature_file or get_active_signature_pack(conn)
    if not os.path.isabs(base_path):
        base_path = os.path.join(os.path.dirname(__file__), base_path)
    base = load_json(base_path)

    cur = conn.cursor()
    proposals = []
    for pid in proposal_ids:
        cur.execute("SELECT proposal_id, proposed_change, status FROM signature_proposal WHERE proposal_id=?", (pid,))
        row = cur.fetchone()
        if not row:
            raise SystemExit(f"Proposal not found: {pid}")
        proposals.append(row)

    # Apply changes deterministically in given order
    for row in proposals:
        change = json.loads(row["proposed_change"])
        apply_change(base, change)

    # Write candidate file
    os.makedirs(args.out_dir, exist_ok=True)
    candidate_id = str(uuid.uuid4())
    out_path = os.path.join(args.out_dir, f"candidate_{candidate_id}.json")
    # set version field if present
    try:
        base["version"] = f"candidate:{candidate_id}"
    except Exception:
        pass
    save_json(out_path, base)

    # Record candidate_config
    conn.execute(
        "INSERT INTO candidate_config(candidate_id, created_at, base_signature_file, candidate_signature_file, proposal_ids, status) "
        "VALUES(?,?,?,?,?,?)",
        (candidate_id, utcnow(), os.path.relpath(base_path, os.path.dirname(__file__)), os.path.relpath(out_path, os.path.dirname(__file__)), json.dumps(proposal_ids), "CREATED")
    )

    # Update proposal statuses
    for row in proposals:
        conn.execute("UPDATE signature_proposal SET status=? WHERE proposal_id=?", ("QUEUED_FOR_REPLAY", row["proposal_id"]))
    conn.commit()

    print(json.dumps({"candidate_id": candidate_id, "candidate_signature_file": out_path, "base_signature_file": base_path}, indent=2))

if __name__ == "__main__":
    main()
