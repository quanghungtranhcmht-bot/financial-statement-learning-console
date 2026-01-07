from __future__ import annotations
import argparse, json, os, time, datetime as dt, importlib.util
from typing import Dict, Any, List, Optional
from fs_learning import db as dbm
from fs_learning import replay as replaym
from fs_learning import artifacts as art

SRC_PATH = os.path.join(os.path.dirname(__file__), "python_extract_10k_pipeline_v20_with_outdir_tocdynamic_v6_mcd_fixes.py")
_spec = importlib.util.spec_from_file_location("orig_pipeline", SRC_PATH)
orig = importlib.util.module_from_spec(_spec)  # type: ignore
sys.modules[_spec.name] = orig  # ensure dataclasses can resolve module namespace
assert _spec and _spec.loader
_spec.loader.exec_module(orig)  # type: ignore

def utcnow() -> str:
    return dt.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"

def load_label_files(labels_dir: str) -> List[Dict[str, Any]]:
    out=[]
    for fn in os.listdir(labels_dir):
        if fn.lower().endswith(".json"):
            path=os.path.join(labels_dir, fn)
            with open(path,"r",encoding="utf-8") as rf:
                obj=json.load(rf)
            obj["_label_path"]=path
            out.append(obj)
    return out

def detect(pdf_path: str, form_type: str, scan_start: int, scan_end: int, toc_narrow: bool, full_scan: bool, cluster_span: int, top_k: int):
    window=None; toc_dbg={}
    if toc_narrow and (not full_scan):
        try:
            window, toc_dbg = orig.infer_scan_window_from_toc(pdf_path, form_type=form_type)
        except Exception as e:
            toc_dbg={"toc_status":"toc_error","error":f"{type(e).__name__}: {e}"}
    s0,e0=scan_start,scan_end
    if window: s0,e0=window
    blocks, evidence = orig.detect_statement_pages(pdf_path, form_type=form_type, scan_start=s0, scan_end=e0, full_scan=full_scan, cluster_max_span_pages=cluster_span, cluster_top_k=top_k)
    topk={}
    for stmt in ("IS","BS","CF"):
        ev=evidence.get(stmt,[]) or []
        topk[stmt]=[int(getattr(x,"page_no",0)) for x in ev[:top_k]]
    return ({"IS":blocks.get("IS",[]),"BS":blocks.get("BS",[]),"CF":blocks.get("CF",[])}, topk, {"scan_window":[s0,e0],"toc_debug":toc_dbg})

def compute_false_positive(pred_pages: Dict[str, List[int]], fp_pages: List[int]) -> Optional[float]:
    if not fp_pages: return None
    fp=set(fp_pages)
    chosen=[]
    for stmt in ("IS","BS","CF"): chosen += list(pred_pages.get(stmt) or [])
    if not chosen: return 0.0
    return sum(1 for p in chosen if p in fp)/len(chosen)

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--db", dest="db_path", default="fs_learning.sqlite")
    ap.add_argument("--labels_dir", default="labels")
    ap.add_argument("--signature_file", default=None)
    ap.add_argument("--corpus_id", default="local_corpus")
    ap.add_argument("--baseline_ref", default="active")
    ap.add_argument("--candidate_ref", default="active")
    ap.add_argument("--artifacts_dir", default="artifacts_replay")
    ap.add_argument("--scan_start", type=int, default=1)
    ap.add_argument("--scan_end", type=int, default=160)
    ap.add_argument("--full_scan", action="store_true")
    ap.add_argument("--no_toc_narrow", action="store_true")
    ap.add_argument("--cluster_span", type=int, default=6)
    ap.add_argument("--top_k", type=int, default=8)
    a=ap.parse_args()

    os.makedirs(a.artifacts_dir, exist_ok=True)
    conn=dbm.connect(a.db_path); dbm.migrate(conn)
    if a.signature_file:
        try:
            orig.load_signatures(a.signature_file)
        except Exception as e:
            print(f"[WARN] failed to load signatures: {type(e).__name__}: {e}")

    items=load_label_files(a.labels_dir)

    per_doc=[]; runtimes=[]; fp_rates=[]
    t_all=time.time()
    for item in items:
        pdf_path=item.get("pdf_path")
        if not pdf_path: continue
        if not os.path.isabs(pdf_path):
            pdf_path=os.path.join(os.path.dirname(__file__), pdf_path)
        form_type=item.get("form_type","10-K")
        gold_pages=item.get("gold_pages") or {}
        fp_pages=item.get("notes_false_positive_pages") or []

        t0=time.time()
        pred_pages, topk, dbg = detect(pdf_path, form_type, a.scan_start, a.scan_end if a.scan_end else (60 if form_type=="10-Q" else 160), (not a.no_toc_narrow), a.full_scan, a.cluster_span, a.top_k)
        elapsed=time.time()-t0
        runtimes.append(elapsed)
        metrics=replaym.compute_statement_metrics(pred_pages, gold_pages, topk=topk, k=3)
        fpr=compute_false_positive(pred_pages, fp_pages)
        if fpr is not None: fp_rates.append(fpr)

        per_doc.append({
            "document_key": item.get("document_key") or os.path.basename(pdf_path),
            "label_path": item.get("_label_path"),
            "pdf_path": os.path.abspath(pdf_path),
            "issuer_id": item.get("issuer_id"),
            "form_type": form_type,
            "pred": pred_pages,
            "gold": gold_pages,
            "topk": topk,
            "metrics": metrics,
            "false_positive_rate": fpr,
            "debug": dbg,
            "runtime_sec": elapsed
        })

    total_elapsed=time.time()-t_all
    anchor_means=[d["metrics"]["macro"]["anchor_exact_mean"] for d in per_doc if d["metrics"]["macro"]["anchor_exact_mean"] is not None]
    jacc_means=[d["metrics"]["macro"]["jaccard_mean"] for d in per_doc if d["metrics"]["macro"]["jaccard_mean"] is not None]
    topk_means=[d["metrics"]["macro"].get("topk_mean") for d in per_doc if d["metrics"]["macro"].get("topk_mean") is not None]

    agg={
        "docs": len(per_doc),
        "anchor_exact_mean": (sum(anchor_means)/len(anchor_means)) if anchor_means else None,
        "jaccard_mean": (sum(jacc_means)/len(jacc_means)) if jacc_means else None,
        "top3_mean": (sum(topk_means)/len(topk_means)) if topk_means else None,
        "false_positive_rate_mean": (sum(fp_rates)/len(fp_rates)) if fp_rates else None,
        "runtime_sec_total": total_elapsed,
        "runtime_sec_mean": (sum(runtimes)/len(runtimes)) if runtimes else None
    }

    report={"replay_report_id": None,"created_at": utcnow(),"corpus_id": a.corpus_id,"baseline_ref": a.baseline_ref,"candidate_ref": a.candidate_ref,"aggregate": agg,"per_document": per_doc}
    replay_id=replaym.record_replay_report(conn, a.corpus_id, a.baseline_ref, a.candidate_ref, report, "OK", "")
    report["replay_report_id"]=replay_id
    out_path=os.path.join(a.artifacts_dir, f"replay_{replay_id}.json")
    art.write_json(out_path, report)
    print(json.dumps({"replay_report_id": replay_id, "aggregate": agg, "report_path": os.path.abspath(out_path)}, indent=2))

if __name__=="__main__":
    main()