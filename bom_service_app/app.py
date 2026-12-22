"""DrawBridge BOM 服務：獨立行程，只讀 DrawBridge 輸出；登入、角色與模型權限一律向 DrawBridge 查。"""
import io, json, os, re, sys, threading, urllib.error, urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response

HERE = Path(__file__).resolve().parent
_VENDORED_LIB = HERE / "lib"
if _VENDORED_LIB.is_dir() and str(_VENDORED_LIB) not in sys.path:
    sys.path.insert(0, str(_VENDORED_LIB))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import bom_parse as bp
import bom_service as bs   # 只用料號抽取與 3D 零件讀取

LIB = Path(os.environ.get("BOM_LIBRARY_DIR", str(HERE / "library")))
UP = Path(os.environ.get("BOM_UPLOADS_DIR", str(HERE / "uploads")))
UP.mkdir(parents=True, exist_ok=True)
DRAWBRIDGE = os.environ.get("DRAWBRIDGE_URL", "http://127.0.0.1:8000")
OUTPUT = Path(os.environ.get("CAD_OUTPUT_DIR", str(Path.home() / "drawbridge-data/output")))
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_UPLOAD = 20 * 1024 * 1024
app = FastAPI(title="DrawBridge BOM", docs_url=None, redoc_url=None, openapi_url=None)
lock = threading.RLock()
_INDEX_FILE = LIB / "index.json"
DOCS = {d["id"]: d for d in json.loads(_INDEX_FILE.read_text(encoding="utf-8"))} if _INDEX_FILE.is_file() else {}
for f in UP.glob("*.json"):
    d = json.loads(f.read_text(encoding="utf-8")); DOCS[d["id"]] = d


# ---------- 登入與權限 ----------
def upstream(path, request):
    cookie = request.cookies.get("cad_session")
    if not cookie or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", cookie):
        raise HTTPException(401, "請先登入 DrawBridge")
    req = urllib.request.Request(DRAWBRIDGE + path, headers={"Cookie": f"cad_session={cookie}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise HTTPException(e.code if e.code in (401, 403) else 502, "請先登入 DrawBridge" if e.code in (401, 403) else "DrawBridge 驗證失敗")
    except OSError:
        raise HTTPException(502, "DrawBridge 沒有回應")


def user(request: Request):
    return upstream("/api/auth/me", request)["user"]


def admin(request: Request, u=Depends(user)):
    if u.get("role") != "ADMIN":
        raise HTTPException(403, "只有管理員可以更新 BOM")
    if request.headers.get("x-drawbridge-bom") != "1":   # 擋跨站表單
        raise HTTPException(403, "不接受的來源")
    return u


# ---------- 資料 ----------
def rev_key(d):
    m = re.fullmatch(r"([A-Z])(\d+)", d["revision"] or "")
    # 力致版次 A 為開發版、R 為發行版（原檔標示 R00=A00），所以 R 在 A 之後
    return (m[1] == "R", m[1], int(m[2])) if m else (False, "", -1), not d.get("old"), d.get("uploaded_at", "")


def products():
    g = defaultdict(list)
    with lock:
        for d in DOCS.values():
            g[d["product_no"] or d["filename"]].append(d)
    for v in g.values():
        v.sort(key=rev_key, reverse=True)
    return g


def brief(d):
    return {"id": d["id"], "revision": d["revision"], "filename": d["filename"], "rows": d["n_rows"], "checks": len(d["checks"]), "uploaded": bool(d.get("uploaded_at"))}


def get(doc_id):
    d = DOCS.get(doc_id)
    if not d:
        raise HTTPException(404, "找不到這份 BOM")
    return d


def rows_of(d):
    return [(s["label"], r) for sh in d["sheets"] for s in sh["sections"] for r in s["rows"]]


# ---------- 比較與對帳 ----------
FIELDS = [("item", "代號"), ("name", "品名"), ("spec", "規格／製程"), ("qty", "數量"), ("supplier", "廠商"), ("assembly", "組件"), ("rev3d", "3D版別"), ("rev2d", "2D版別"), ("note", "備註")]


def diff(a, b):
    def index(d):
        out, seen = {}, defaultdict(int)
        for label, r in rows_of(d):
            k = r["part_no"] or f'{r["item"]} {r["name"]}'
            out[(k, seen[k])] = (label, r); seen[k] += 1
        return out
    A, B = index(a), index(b)
    row = lambda kind, label, r, ch=(): {"kind": kind, "section": label, "item": r["item"], "part_no": r["part_no"], "name": r["name"], "qty": r["qty"], "changes": list(ch)}
    res = [row("新增", *B[k]) for k in B if k not in A] + [row("刪除", *A[k]) for k in A if k not in B]
    for k in B:
        if k in A:
            ch = [{"field": t, "old": A[k][1][f], "new": B[k][1][f]} for f, t in FIELDS if A[k][1][f] != B[k][1][f]]
            if ch:
                res.append(row("修改", *B[k], ch))
    return {"a": brief(a), "b": brief(b), "product_no": b["product_no"], "same": len(set(A) & set(B)) - sum(r["kind"] == "修改" for r in res), "rows": res}


def model_parts(model_id, request):
    if model_id not in [m["id"] for m in upstream("/api/models", request)["models"]]:
        raise HTTPException(404, "找不到模型")
    return bs.read_3d_parts(model_id, str(OUTPUT / model_id))


def match(text, pnos):
    for t in sorted(bs.extract_tokens(text)):
        if p := bs.resolve_pno(t, pnos):
            return p


def stem(model_id):
    return re.sub(r"_[0-9a-f]{8}$", "", re.sub(r"_batch$", "", model_id))


def candidates(model_id, parts):
    """每個產品取最新版；先比模型檔名，再比 3D 內零件命中數。"""
    out = []
    for v in products().values():
        d = v[0]; pnos = {r["part_no"] for _, r in rows_of(d) if r["part_no"]}
        top = match(stem(model_id), pnos)
        hit = len({p for x in parts if (p := match(x["part_id"], pnos))})
        if top or hit:
            out.append((bool(top), hit, d))
    out.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [x[2] for x in out[:20]]


def reconcile(model_id, parts, d):
    rows = rows_of(d)
    first, by_item = {}, {}
    for label, r in rows:
        if r["part_no"]:
            first.setdefault(r["part_no"], (label, r))
        if r["item"]:
            by_item.setdefault(r["item"], (label, r))
    top = match(stem(model_id), set(first))
    # 模型是半成品時，只檢查組成它的料件
    scope, todo = set(), [first[top][1]["item"]] if top else []
    while todo:
        i = todo.pop()
        if i in scope or i not in by_item:
            continue
        scope.add(i); todo += bp.formula(by_item[i][1]["assembly"])
    out, seen = [], defaultdict(int)
    for x in parts:
        p = match(x["part_id"], set(first))
        has = bs.extract_tokens(x["part_id"])
        rec = {"part_3d": x["part_id"], "qty_3d": x["qty_3d"], "part_no": p or "", "name": "", "qty_bom": "", "rev_3d": "", "rev_bom": "", "status": ""}
        if m := re.search(r"[-_]([RA]\d{2})(?![0-9A-Z])", x["part_id"].upper()):
            rec["rev_3d"] = m[1]
        if not p:
            rec["status"] = "料號不在 BOM" if has else "3D 名稱沒有料號"
        else:
            r = first[p][1]; seen[p] += x["qty_3d"]
            rec.update(name=r["name"], qty_bom=r["qty"], rev_bom=r["rev3d"], status="相符")
        out.append(rec)
    for rec in out:
        if rec["status"] == "相符":
            q = bp.qty_num(rec["qty_bom"])
            if q is not None and abs(q - seen[rec["part_no"]]) > 1e-6:
                rec["status"] = "數量不同"
            elif rec["rev_3d"] and rec["rev_bom"] and rec["rev_3d"] not in re.split(r"\s*=\s*", rec["rev_bom"]):
                rec["status"] = "版別不同"
    for label, r in rows:
        p = r["part_no"]
        if not p or p in seen or label != "材料" and label != "附材料" or p.startswith(bp.NON_3D) or re.search(r"替用|替代", r["note"] + r["item"]):
            continue
        if scope and r["item"] not in scope:
            continue
        out.append({"part_3d": "", "qty_3d": 0, "part_no": p, "name": r["name"], "qty_bom": r["qty"], "rev_3d": "", "rev_bom": r["rev3d"], "status": "BOM 有、3D 沒有"})
    return {"model_id": model_id, "bom": {**brief(d), "product_no": d["product_no"]}, "top": top or "", "rows": out}


# ---------- Excel ----------
def xlsx(title, head, rows, name):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook(); ws = wb.active; ws.title = "BOM"
    for r in [[title], head, *rows]:
        ws.append([""] * len(r))
        for c, v in enumerate(r, 1):
            cell = ws.cell(ws.max_row, c); cell.value = v
            if isinstance(v, str):
                cell.data_type = "s"   # 以 = 開頭的文字不可變成公式
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    ws["A1"].font = Font(bold=True, size=13); ws["A1"].alignment = Alignment(wrap_text=False)
    for c in ws[2]:
        c.font = Font(bold=True); c.fill = PatternFill("solid", fgColor="E8EDF0")
    for i in range(len(head)):
        w = max([len(str(head[i])) * 2] + [len(str(r[i])) * 1.4 for r in rows[:300]])
        ws.column_dimensions[chr(65 + i)].width = min(max(w, 8), 46)
    ws.freeze_panes = "A3"
    b = io.BytesIO(); wb.save(b)
    return attach(b.getvalue(), name, XLSX)


def attach(data, name, mime):
    return Response(data, media_type=mime, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


# ---------- API ----------
@app.get("/api/health")
def health():
    return {"status": "ok", "service": "drawbridge-bom", "products": len(products()), "documents": len(DOCS)}


@app.get("/api/bom/me")
def me(u=Depends(user)):
    return {"admin": u.get("role") == "ADMIN"}


@app.get("/api/bom/products", dependencies=[Depends(user)])
def list_products():
    return [{"product_no": k, "family": v[0].get("family", ""), "case": v[0].get("case", ""), "title": v[0]["sheets"][0]["title"],
             "customer": v[0]["sheets"][0]["customer"], "versions": [brief(d) for d in v]} for k, v in sorted(products().items())]


@app.get("/api/bom/doc/{doc_id}", dependencies=[Depends(user)])
def doc(doc_id: str):
    return get(doc_id)


@app.get("/api/bom/file/{doc_id}", dependencies=[Depends(user)])
def original(doc_id: str):
    d = get(doc_id); ext = Path(d["filename"]).suffix.lower()
    for folder in (LIB / "files", UP):
        if (folder / (d["id"] + ext)).is_file():
            return attach((folder / (d["id"] + ext)).read_bytes(), d["filename"], "application/octet-stream")
    raise HTTPException(404, "原檔不存在")


def search_rows(q, all_versions):
    words = q.upper().split()
    if not words or len("".join(words)) < 2:
        raise HTTPException(400, "請至少輸入 2 個字")
    out = []
    for k, v in sorted(products().items()):
        for d in v if all_versions else v[:1]:
            for label, r in rows_of(d):
                t = " ".join((r["part_no"], r["name"], r["spec"], r["supplier"])).upper()
                if all(w in t for w in words):
                    out.append({"product_no": k, "case": d.get("case", ""), "doc": d["id"], "revision": d["revision"], "section": label, **{f: r[f] for f in ("item", "part_no", "name", "spec", "qty", "supplier")}})
    return out


@app.get("/api/bom/search", dependencies=[Depends(user)])
def search(q: str, all: bool = False, export: bool = False):
    r = search_rows(q, all)
    if export:
        keys = ["product_no", "case", "revision", "section", "item", "part_no", "name", "spec", "qty", "supplier"]
        return xlsx(f"料號搜尋：{q}", ["產品料號", "案件", "BOM 版次", "區塊", "代號", "料號", "品名", "規格／製程", "數量", "廠商"], [[x[k] for k in keys] for x in r], "BOM_料號搜尋.xlsx")
    return {"total": len(r), "products": len({x["product_no"] for x in r}), "rows": r[:500]}


@app.get("/api/bom/compare", dependencies=[Depends(user)])
def compare(a: str, b: str, export: bool = False):
    r = diff(get(a), get(b))
    if export:
        return xlsx(f'{r["product_no"]} {r["a"]["revision"]} → {r["b"]["revision"]}', ["變更", "區塊", "代號", "料號", "品名", "數量", "差異"],
                    [[x["kind"], x["section"], x["item"], x["part_no"], x["name"], x["qty"], "\n".join(f'{c["field"]}：{c["old"] or "（空）"} → {c["new"] or "（空）"}' for c in x["changes"])] for x in r["rows"]],
                    f'BOM_比較_{r["product_no"]}_{r["a"]["revision"]}_{r["b"]["revision"]}.xlsx')
    return r


@app.get("/api/bom/models", dependencies=[Depends(user)])
def models(request: Request):
    return [m["id"] for m in upstream("/api/models", request)["models"]]


@app.get("/api/bom/reconcile/{model_id}", dependencies=[Depends(user)])
def api_reconcile(model_id: str, request: Request, doc: str = "", export: bool = False):
    parts = model_parts(model_id, request)
    cand = candidates(model_id, parts)
    d = get(doc) if doc else (cand[0] if cand else None)
    if not d:
        return {"model_id": model_id, "bom": None, "candidates": [], "rows": []}
    r = reconcile(model_id, parts, d)
    if export:
        keys = ["status", "part_3d", "part_no", "name", "qty_bom", "qty_3d", "rev_bom", "rev_3d"]
        return xlsx(f'{stem(model_id)} 對 {d["product_no"]} {d["revision"]}', ["結果", "3D 零件", "料號", "品名", "BOM 數量", "3D 數量", "BOM 3D版別", "3D 檔名版別"], [[x[k] for k in keys] for x in r["rows"]], f'BOM_3D對帳_{d["product_no"]}_{d["revision"]}.xlsx')
    r["candidates"] = [{"id": c["id"], "product_no": c["product_no"], "revision": c["revision"], "case": c.get("case", "")} for c in cand]
    return r


@app.post("/api/bom/upload")
async def upload(request: Request, filename: str, u=Depends(admin)):
    name = re.split(r"[\\/]", filename)[-1][:150]
    if not re.search(r"\.xlsx?$", name, re.I):
        raise HTTPException(400, "只接受 .xls 或 .xlsx")
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, "檔案超過 20 MB")
    from starlette.concurrency import run_in_threadpool
    try:
        d = await run_in_threadpool(bp.parse, bytes(data), name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception:
        raise HTTPException(400, "檔案讀不出來，請確認是 Excel BOM 表")
    with lock:
        if d["id"] in DOCS:
            return {"status": "exists", **brief(DOCS[d["id"]]), "product_no": DOCS[d["id"]]["product_no"]}
        same = products().get(d["product_no"])
        d.update(family=same[0].get("family", "") if same else "", case=same[0].get("case", "") if same else d["sheets"][0]["machine"],
                 old=False, source="網頁上傳", uploaded_at=datetime.now().isoformat(timespec="seconds"), uploaded_by=u.get("email") or u.get("id"))
        (UP / (d["id"] + Path(name).suffix.lower())).write_bytes(data)
        tmp = UP / (d["id"] + ".tmp"); tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8"); tmp.replace(UP / (d["id"] + ".json"))
        DOCS[d["id"]] = d
    return {"status": "added", **brief(d), "product_no": d["product_no"], "check_list": d["checks"]}


@app.delete("/api/bom/doc/{doc_id}")
def remove(doc_id: str, u=Depends(admin)):
    with lock:
        d = get(doc_id)
        if not d.get("uploaded_at"):
            raise HTTPException(409, "原始交付的 BOM 不能移除")
        (UP / "removed").mkdir(exist_ok=True)
        for f in UP.glob(doc_id + ".*"):
            f.replace(UP / "removed" / f.name)
        del DOCS[doc_id]
    return {"status": "removed"}


@app.get("/")
def index():
    return FileResponse(HERE / "index.html", headers={"Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'self'"})
