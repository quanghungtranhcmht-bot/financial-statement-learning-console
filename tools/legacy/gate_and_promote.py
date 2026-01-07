
"""
Gate a candidate signature pack by replaying baseline vs candidate.
Optionally promote candidate to become the active signature pack IF gates pass.

Usage:
  python gate_and_promote.py --db fs_learning.sqlite --candidate_id <uuid> --labels_dir labels --artifacts_dir artifacts_replay --auto_promote

Gates (deterministic):
- anchor_exact_mean must not decrease
- top3_mean must not decrease (if available)
- false_positive_rate_mean must not increase (if available)
- runtime_sec_mean must not increase by >10% (if available)

Promotion:
- writes signature_packs/statement_signatures_vN.json
- updates meta.active_signature_pack
- records promotion_event
"""
from __future__ import annotations
import argparse, json, os, subprocess, datetime as dt, uuid
from typing import Dict, Any, Optional
from fs_learning import db as dbm

def utcnow() -> str:
    return dt.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"

def run(cmd, cwd) -> Dict[str, Any]:
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    out = (p.stdout or "") + ("\n" + p.stderr if p.stderr else "")
    if p.returncode != 0:
        raise RuntimeError(f"Command failed: {cmd}\n{out}")
    # last JSON object printed by replay_runner is parseable
    m = None
    for line in out.splitlines()[::-1]:
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                m = json.loads(line)
                break
            except Exception:
                continue
    if not m:
        raise RuntimeError(f"Could not parse replay output JSON.\n{out}")
    return m

def get_meta(conn, key: str, default: str) -> str:
    cur = conn.cursor()
    cur.execute("SELECT value FROM meta WHERE key=?", (key,))
    r = cur.fetchone()
    return r["value"] if r else default

def set_meta(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    conn.commit()

def load_report_metrics(conn, replay_id: str) -> Dict[str, Any]:
    cur = conn.cursor()
    cur.execute("SELECT metrics_json FROM replay_report WHERE replay_report_id=?", (replay_id,))
    r = cur.fetchone()
    if not r:
        raise RuntimeError(f"Missing replay_report {replay_id}")
    return json.loads(r["metrics_json"])

def gate(b: Dict[str, Any], c: Dict[str, Any]) -> Dict[str, Any]:
    bm = b.get("aggregate", {})
    cm = c.get("aggregate", {})

    def val(x):
        return None if x is None else float(x)

    rules = []
    # anchor exact
    rules.append(("anchor_exact_mean", val(cm.get("anchor_exact_mean")), val(bm.get("anchor_exact_mean")), "non_decrease"))
    # top3
    if bm.get("top3_mean") is not None or cm.get("top3_mean") is not None:
        rules.append(("top3_mean", val(cm.get("top3_mean")), val(bm.get("top3_mean")), "non_decrease"))
    # fp rate
    if bm.get("false_positive_rate_mean") is not None or cm.get("false_positive_rate_mean") is not None:
        rules.append(("false_positive_rate_mean", val(cm.get("false_positive_rate_mean")), val(bm.get("false_positive_rate_mean")), "non_increase"))
    # runtime mean
    if bm.get("runtime_sec_mean") is not None and cm.get("runtime_sec_mean") is not None:
        rules.append(("runtime_sec_mean", val(cm.get("runtime_sec_mean")), val(bm.get("runtime_sec_mean")), "cap_1.10"))

    passed = True
    detail = []
    for name, cand, base, kind in rules:
        ok = True
        if base is None or cand is None:
            ok = True
        elif kind == "non_decrease":
            ok = cand >= base - 1e-9
        elif kind == "non_increase":
            ok = cand <= base + 1e-9
        elif kind == "cap_1.10":
            ok = cand <= base * 1.10 + 1e-9
        detail.append({"metric": name, "baseline": base, "candidate": cand, "rule": kind, "pass": ok})
        if not ok:
            passed = False

    return {"passed": passed, "detail": detail}

def promote(conn, candidate_sig_rel: str, repo_dir: str) -> str:
    # determine next version
    next_v = int(get_meta(conn, "next_signature_pack_version", "2"))
    old_active = get_meta(conn, "active_signature_pack", "signature_packs/statement_signatures_v1.json")

    # load candidate JSON
    cand_abs = os.path.join(repo_dir, candidate_sig_rel)
    with open(cand_abs, "r", encoding="utf-8") as f:
        obj = json.load(f)
    obj["version"] = f"v{next_v}"

    new_rel = f"signature_packs/statement_signatures_v{next_v}.json"
    new_abs = os.path.join(repo_dir, new_rel)
    os.makedirs(os.path.dirname(new_abs), exist_ok=True)
    with open(new_abs, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)

    # update pointers
    set_meta(conn, "active_signature_pack", new_rel)
    set_meta(conn, "next_signature_pack_version", str(next_v + 1))

    # update ACTIVE_SIGNATURE_PACK.txt for humans
    try:
        with open(os.path.join(repo_dir, "signature_packs", "ACTIVE_SIGNATURE_PACK.txt"), "w", encoding="utf-8") as f:
            f.write(os.path.basename(new_rel) + "\n")
    except Exception:
        pass

    return new_rel, old_active

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", dest="db_path", default="fs_learning.sqlite")
    ap.add_argument("--candidate_id", required=True)
    ap.add_argument("--labels_dir", default="labels")
    ap.add_argument("--artifacts_dir", default="artifacts_replay")
    ap.add_argument("--scan_end", type=int, default=160)
    ap.add_argument("--no_toc_narrow", action="store_true")
    ap.add_argument("--full_scan", action="store_true")
    ap.add_argument("--auto_promote", action="store_true")
    ap.add_argument("--approved_by", default="human")
    args = ap.parse_args()

    repo_dir = os.path.dirname(__file__)
    os.makedirs(os.path.join(repo_dir, args.artifacts_dir), exist_ok=True)

    conn = dbm.connect(args.db_path)
    dbm.migrate(conn)

    cur = conn.cursor()
    cur.execute("SELECT * FROM candidate_config WHERE candidate_id=?", (args.candidate_id,))
    cand = cur.fetchone()
    if not cand:
        raise SystemExit(f"candidate_id not found: {args.candidate_id}")

    base_sig = cand["base_signature_file"]
    cand_sig = cand["candidate_signature_file"]

    base_abs = base_sig if os.path.isabs(base_sig) else os.path.join(repo_dir, base_sig)
    cand_abs = cand_sig if os.path.isabs(cand_sig) else os.path.join(repo_dir, cand_sig)

    # Run baseline replay
    cmd_base = [
        "python", os.path.join(repo_dir, "replay_runner.py"),
        "--db", args.db_path,
        "--labels_dir", args.labels_dir,
        "--corpus_id", "gate_baseline",
        "--baseline_ref", "baseline",
        "--candidate_ref", "baseline",
        "--artifacts_dir", args.artifacts_dir,
        "--scan_end", str(int(args.scan_end)),
        "--signature_file", base_abs
    ]
    if args.full_scan: cmd_base.append("--full_scan")
    if args.no_toc_narrow: cmd_base.append("--no_toc_narrow")
    base_out = run(cmd_base, cwd=repo_dir)
    rid_base = base_out["replay_report_id"]

    # Run candidate replay
    cmd_cand = [
        "python", os.path.join(repo_dir, "replay_runner.py"),
        "--db", args.db_path,
        "--labels_dir", args.labels_dir,
        "--corpus_id", "gate_candidate",
        "--baseline_ref", "candidate",
        "--candidate_ref", "candidate",
        "--artifacts_dir", args.artifacts_dir,
        "--scan_end", str(int(args.scan_end)),
        "--signature_file", cand_abs
    ]
    if args.full_scan: cmd_cand.append("--full_scan")
    if args.no_toc_narrow: cmd_cand.append("--no_toc_narrow")
    cand_out = run(cmd_cand, cwd=repo_dir)
    rid_cand = cand_out["replay_report_id"]

    b = load_report_metrics(conn, rid_base)
    c = load_report_metrics(conn, rid_cand)
    g = gate(b, c)

    status = "GATE_PASS" if g["passed"] else "GATE_FAIL"
    conn.execute(
        "UPDATE candidate_config SET status=?, replay_baseline_id=?, replay_candidate_id=?, gate_result=?, gate_notes=? WHERE candidate_id=?",
        (status, rid_base, rid_cand, "PASS" if g["passed"] else "FAIL", json.dumps(g), args.candidate_id)
    )
    conn.commit()

    promoted = None
    if g["passed"] and args.auto_promote:
        new_rel, old_rel = promote(conn, cand_sig, repo_dir)
        promotion_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO promotion_event(promotion_id, created_at, config_type, old_signature_file, new_signature_file, candidate_id, replay_report_id, approved_by) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (promotion_id, utcnow(), "signature_pack", old_rel, new_rel, args.candidate_id, rid_cand, args.approved_by)
        )
        conn.commit()
        promoted = {"promotion_id": promotion_id, "new_active_signature_pack": new_rel, "old_active_signature_pack": old_rel}

    print(json.dumps({
        "candidate_id": args.candidate_id,
        "baseline_replay_id": rid_base,
        "candidate_replay_id": rid_cand,
        "gate": g,
        "promoted": promoted
    }, indent=2))

if __name__ == "__main__":
    main()
