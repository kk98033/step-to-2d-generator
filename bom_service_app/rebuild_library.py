"""用庫內原檔和網頁上傳的原檔重新解析，補上黃底資訊，並確認其他欄位和原本完全一致才寫回。"""
import json, os, re, sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import bom_parse as bp
LIB = Path(os.environ.get("BOM_LIBRARY_DIR", str(Path(__file__).parent / "library")))
UP = Path(os.environ.get("BOM_UPLOADS_DIR", str(Path(__file__).parent / "uploads")))
def one(d):
    ext = Path(d["filename"]).suffix.lower()
    n = bp.parse(((UP if d.get("uploaded_at") else LIB / "files") / (d["id"] + ext)).read_bytes(), d["filename"])
    strip = lambda sh: [{**s, "sections": [{**x, "rows": [{k: v for k, v in r.items() if k not in ("y", "qty_date", "qty")} for r in x["rows"]]} for x in s["sections"]]} for s in sh]
    same = n["id"] == d["id"] and strip(n["sheets"]) == strip(d["sheets"]) and n["n_rows"] == d["n_rows"]
    a, b = ([r["qty"] for sh in s for x in sh["sections"] for r in x["rows"]] for s in (d["sheets"], n["sheets"]))
    fixed = [(p, q) for p, q in zip(a, b) if p != q]
    same = same and all(re.fullmatch(r"\d{4}-(\d\d)-(\d\d)", p) and q == f"{int(p[5:7])}/{int(p[8:])}" for p, q in fixed)
    return {**d, "sheets": n["sheets"]}, same, len(fixed)
if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    L = json.loads((LIB / "index.json").read_text(encoding="utf-8")); F = sorted(UP.glob("*.json"))
    U = [json.loads(f.read_text(encoding="utf-8")) for f in F]
    with ProcessPoolExecutor(8) as ex: R = list(ex.map(one, L + U, chunksize=8))
    bad = [d["filename"] for d, ok, _ in R if not ok]
    print("重新解析", len(L), "份庫內、", len(U), "份上傳，內容不同", len(bad), bad[:5])
    if bad: sys.exit(1)
    for f, d in [(LIB / "index.json", [d for d, _, _ in R[:len(L)]]), *zip(F, (d for d, _, _ in R[len(L):]))]:
        t = f.with_suffix(".tmp"); t.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8"); t.replace(f)
    print("已寫回，日期還原成分數", sum(n for *_, n in R), "列")
