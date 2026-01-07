from __future__ import annotations
import argparse, json, os, time, importlib.util
SRC_PATH = os.path.join(os.path.dirname(__file__), "python_extract_10k_pipeline_v20_with_outdir_tocdynamic_v6_mcd_fixes.py")
_spec = importlib.util.spec_from_file_location("orig_pipeline", SRC_PATH)
orig = importlib.util.module_from_spec(_spec)  # type: ignore
sys.modules[_spec.name] = orig  # ensure dataclasses can resolve module namespace
assert _spec and _spec.loader
_spec.loader.exec_module(orig)  # type: ignore

def main():
    p=argparse.ArgumentParser()
    p.add_argument("pdf_path")
    p.add_argument("--form", default="10-K", choices=["10-K","10-Q"])
    p.add_argument("--scan_start", type=int, default=1)
    p.add_argument("--scan_end", type=int, default=None)
    p.add_argument("--full_scan", action="store_true")
    p.add_argument("--no_toc_narrow", action="store_true")
    p.add_argument("--cluster_span", type=int, default=6)
    p.add_argument("--cluster_top_k", type=int, default=8)
    p.add_argument("--out_json", default=None)
    p.add_argument("--signature_file", default=None)
    a=p.parse_args()
    if (not a.full_scan) and a.scan_end is None:
        a.scan_end = 60 if a.form=="10-Q" else 160
    window=None; toc_dbg={}
    if (not a.no_toc_narrow) and (not a.full_scan):
        try:
            window, toc_dbg = orig.infer_scan_window_from_toc(a.pdf_path, form_type=a.form)
        except Exception as e:
            toc_dbg={"toc_status":"toc_error","error":f"{type(e).__name__}: {e}"}
    s0,e0=a.scan_start,a.scan_end
    if window: s0,e0=window
    t0=time.time()
    blocks, evidence = orig.detect_statement_pages(a.pdf_path, form_type=a.form, scan_start=s0, scan_end=e0, full_scan=a.full_scan, cluster_max_span_pages=a.cluster_span, cluster_top_k=a.cluster_top_k)
    elapsed=time.time()-t0
    topk={}
    for stmt in ("IS","BS","CF"):
        ev=evidence.get(stmt,[]) or []
        topk[stmt]=[int(getattr(x,"page_no",0)) for x in ev[:a.cluster_top_k]]
    out={"pdf_path":os.path.abspath(a.pdf_path),"form_type":a.form,"scan_window":[s0,e0],"toc_debug":toc_dbg,"predicted_pages":{k:blocks.get(k,[]) for k in ("IS","BS","CF")},"topk_candidates":topk,"runtime_sec":elapsed}
    s=json.dumps(out, indent=2); print(s)
    if a.out_json:
        with open(a.out_json,"w",encoding="utf-8") as wf: wf.write(s)
if __name__=="__main__":
    main()