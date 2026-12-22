# -*- coding: utf-8 -*-
"""
bom_service.py — FCN BOM 對帳服務（出圖系統側）
===============================================
把成大 FCN BOM 一致性驗證系統（系統 A，D:/YaoClaude/Repos/ncku-fcn）的產出
接進本出圖系統：
  1. 出圖時把 BOM 品名/料號/機種灌進 A3 標題欄（batch_generate 的 assembly_info）
  2. 提供對帳結果給前端（/api/bom/reconcile/{model_id}）

相依原則（很重要）：
  * 本模組只用 Python 標準庫（json / csv / re / os）即可完成主要路徑。
  * 資料來源是 ncku-fcn/bom_export.py 產出的 bom_export_latest.json 快照，
    不 import 系統 A 的任何 .py（run_system_v4.py 等已凍結列管）。
    料號抽取規則是照 run_system_v4.py:162-178 的 extract_tokens/resolve_pno
    「讀規則重寫」，不是 import，因此系統 A 可獨立凍結。
  * pandas / openpyxl 為「可選」相依：
      - openpyxl 只在 xlsx 匯出、或找不到 JSON 快照要退回讀 xlsx 時才需要。
      - pandas 完全不需要。
    任何缺件都以 BomServiceUnavailable 明確報錯，絕不在 import 期噴錯把
    整個 FastAPI server 拖掛。

環境變數：
  FCN_BOM_ENABLED   由 server.py 判讀；'1' 才啟用 BOM 注入與對帳端點
  FCN_BOM_EXPORT    覆寫 bom_export_latest.json 路徑
  FCN_BOM_REPO      覆寫 ncku-fcn repo 根目錄（預設 D:/YaoClaude/Repos/ncku-fcn）
"""

import csv
import json
import os
import re
import threading

# ══════════════════════════════════════════════
#  設定
# ══════════════════════════════════════════════
DEFAULT_REPO = r"D:\YaoClaude\Repos\ncku-fcn"

REPO_DIR = os.environ.get("FCN_BOM_REPO", DEFAULT_REPO)
EXPORT_JSON = os.environ.get(
    "FCN_BOM_EXPORT", os.path.join(REPO_DIR, "bom_export", "bom_export_latest.json")
)
FALLBACK_CSV = os.path.join(REPO_DIR, "dataset_20260721.csv")
FALLBACK_SENS_XLSX = os.path.join(REPO_DIR, "Sensitivity_20260721.xlsx")
FALLBACK_SYSTEM_XLSX = os.path.join(REPO_DIR, "System_20260721_accuracy.xlsx")

RECONCILE_XLSX_NAME = "BOM_Reconcile.xlsx"
RATIO_ND = 4

# 與 ncku-fcn/run_system_v4.py:59 / :230 相同定義
NON_3D_PREFIX = ("6S", "7S", "8S", "8L", "9S", "0H")
PHYSICAL_LEAF_SECTIONS = ("材料", "附材料")

# status 列舉（契約鐵則 3，固定四值）
ST_MATCHED = "matched"
ST_NO_PNO = "unmatched_no_pno"
ST_PNO_NOT_IN_BOM = "unmatched_pno_not_in_bom"
ST_BOM_ONLY = "bom_only"


class BomServiceUnavailable(RuntimeError):
    """資料來源或可選相依缺件；呼叫端應轉成 HTTP 503 並原樣顯示訊息。"""


def enabled() -> bool:
    return os.environ.get("FCN_BOM_ENABLED", "") == "1"


# ══════════════════════════════════════════════
#  料號抽取（照 run_system_v4.py:162-178 重寫，行為等價）
# ══════════════════════════════════════════════
_PNO_PAT = re.compile(r"[0-9][A-Z0-9]{7,}")
_EXT_PAT = re.compile(r"\.(STP|STEP|ASM|PRT|DWG)$")
_TAIL_PAT = re.compile(r"(_+\d+|_ASM)+_*$")


def extract_tokens(raw: str) -> set:
    """run_system_v4.py:164-168 同規則：去副檔名 → 去實例尾碼 → 抓料號樣式"""
    name = (raw or "").upper()
    name = _EXT_PAT.sub("", name)
    name = _TAIL_PAT.sub("", name)
    return set(_PNO_PAT.findall(name))


def resolve_pno(token: str, bom_pnos) -> str:
    """run_system_v4.py:171-178 同規則：精確相等，或 BOM 料號(≥10碼)為 token 前綴。

    差別：v4 在單一案別 BOM 內解析；此處跨全域 BOM，前綴命中取最長者，
    避免短前綴誤配（v4 迴圈取任一，因案內料號集合小不會歧義）。
    """
    if not token:
        return None
    if token in bom_pnos:
        return token
    best = None
    for b in bom_pnos:
        if len(b) >= 10 and token.startswith(b):
            if best is None or len(b) > len(best):
                best = b
    return best


def is_physical_leaf(section, part_no) -> bool:
    return (section in PHYSICAL_LEAF_SECTIONS
            and not (part_no or "").startswith(NON_3D_PREFIX))


def _ratio(v):
    if v is None:
        return None
    try:
        return round(float(v), RATIO_ND)
    except (TypeError, ValueError):
        return None


# ══════════════════════════════════════════════
#  資料載入（快取 + mtime 失效）
# ══════════════════════════════════════════════
_lock = threading.Lock()
_cache = {"key": None, "data": None}


def _load_from_json(path):
    with open(path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    if "models" not in payload or "gates" not in payload:
        raise BomServiceUnavailable(
            f"BOM 匯出檔格式不符（缺 models/gates）：{path}；"
            f"請在 ncku-fcn repo 執行 `python bom_export.py` 重新產生。"
        )
    payload["_source"] = {"mode": "export_json", "path": path}
    return payload


def _load_gates_from_xlsx():
    """退回路徑：直接讀 Sensitivity_20260721.xlsx『Gate敏感度』（需 openpyxl）。"""
    try:
        from openpyxl import load_workbook
    except ImportError as e:
        raise BomServiceUnavailable(
            "找不到 BOM 匯出快照，退回讀 xlsx 又缺 openpyxl。"
            f"（詳細：{e}）解法二選一："
            f" (1) 在 ncku-fcn repo 執行 `python bom_export.py` 產生 "
            f"{EXPORT_JSON}；(2) 於 pyoccenv 安裝 openpyxl。"
        )
    if not os.path.exists(FALLBACK_SENS_XLSX):
        raise BomServiceUnavailable(f"找不到三口徑來源：{FALLBACK_SENS_XLSX}")
    wb = load_workbook(FALLBACK_SENS_XLSX, read_only=True, data_only=True)
    ws = wb["Gate敏感度"]
    rows = list(ws.iter_rows(values_only=True))
    header = [str(c).strip() if c is not None else "" for c in rows[0]]
    gates = []
    for r in rows[1:]:
        if r is None or r[0] is None:
            continue
        rec = dict(zip(header, r))
        gates.append({
            "gate": str(rec.get("gate", "")).strip(),
            "cases": int(rec.get("cases") or 0),
            "recall": _ratio(rec.get("recall")),
            "qty": _ratio(rec.get("qty")),
            "prec": _ratio(rec.get("prec")),
        })
    wb.close()
    return gates


def _load_metrics_from_xlsx():
    try:
        from openpyxl import load_workbook
    except ImportError:
        return {}
    if not os.path.exists(FALLBACK_SYSTEM_XLSX):
        return {}
    wb = load_workbook(FALLBACK_SYSTEM_XLSX, read_only=True, data_only=True)
    ws = wb["各案指標"]
    rows = list(ws.iter_rows(values_only=True))
    header = [str(c).strip() if c is not None else "" for c in rows[0]]
    out = {}
    for r in rows[1:]:
        if r is None:
            continue
        rec = dict(zip(header, r))
        model = str(rec.get("model") or "").strip()
        if model:
            out[model] = rec
    wb.close()
    return out


def _load_from_csv():
    """退回路徑：純標準庫 csv 讀 dataset_20260721.csv，組出與 JSON 快照同形狀的結構。"""
    if not os.path.exists(FALLBACK_CSV):
        raise BomServiceUnavailable(
            f"找不到 BOM 匯出快照（{EXPORT_JSON}），退回來源 {FALLBACK_CSV} 也不存在。"
            f" 請在 ncku-fcn repo 執行 `python bom_export.py`。"
        )
    metrics = _load_metrics_from_xlsx()
    models = {}
    pno_index = {}
    with open(FALLBACK_CSV, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            model = (row.get("model") or "").strip()
            pno = (row.get("part_no") or "").strip().upper()
            if not model or not pno:
                continue
            m = models.setdefault(model, {
                "model": model,
                "family": (row.get("family") or "").strip(),
                "product_name": (row.get("product_name") or "").strip(),
                "revision": (row.get("revision") or "").strip(),
                "top_pno": None,
                "metrics": metrics.get(model),
                "items": {},
                "formula": {},
                "parts": [],
            })
            item = (row.get("item") or "").strip().upper()
            section = (row.get("section") or "").strip()
            qty_raw = (row.get("qty") or "").strip()
            try:
                qty_num = float(qty_raw)
            except ValueError:
                qty_num = None
            assembly = (row.get("assembly") or "").strip()
            m["parts"].append({
                "item": item or None,
                "part_no": pno,
                "part_type": (row.get("part_type") or "").strip() or None,
                "name": (row.get("name") or "").strip() or None,
                "spec": (row.get("spec") or "").strip() or None,
                "qty": qty_raw or None,
                "qty_num": qty_num,
                "section": section or None,
                "assembly": assembly or None,
                "is_physical_leaf": is_physical_leaf(section, pno),
            })
            if item:
                m["items"][item] = pno
                if assembly:
                    main = re.sub(r"\([^)]*\)", "", assembly)
                    toks = re.findall(r"[A-FX]\d+", main.upper())
                    if toks:
                        m["formula"][item] = toks
            pno_index.setdefault(pno, [])
            if model not in pno_index[pno]:
                pno_index[pno].append(model)

    return {
        "schema_version": "1.0-csv-fallback",
        "gates": _load_gates_from_xlsx(),
        "models": models,
        "pno_index": pno_index,
        "_source": {"mode": "csv_fallback", "path": FALLBACK_CSV},
    }


def load_bom():
    """載入 BOM 快照；優先讀 bom_export_latest.json（純標準庫），失敗才退回 csv+xlsx。"""
    path = EXPORT_JSON
    key = None
    if os.path.exists(path):
        key = ("json", path, os.path.getmtime(path))
    elif os.path.exists(FALLBACK_CSV):
        key = ("csv", FALLBACK_CSV, os.path.getmtime(FALLBACK_CSV))
    else:
        raise BomServiceUnavailable(
            f"BOM 來源皆不存在：{path} / {FALLBACK_CSV}。"
            f" 請在 ncku-fcn repo 執行 `python bom_export.py`。"
        )

    with _lock:
        if _cache["key"] == key and _cache["data"] is not None:
            return _cache["data"]
        data = _load_from_json(path) if key[0] == "json" else _load_from_csv()
        data["_pno_set"] = set(data["pno_index"].keys())
        _cache["key"] = key
        _cache["data"] = data
        return data


def source_info():
    """診斷用：目前資料來源與可選相依狀態。"""
    info = {"export_json": EXPORT_JSON, "export_json_exists": os.path.exists(EXPORT_JSON),
            "fallback_csv": FALLBACK_CSV, "fallback_csv_exists": os.path.exists(FALLBACK_CSV)}
    for mod in ("openpyxl", "pandas"):
        try:
            __import__(mod)
            info[f"has_{mod}"] = True
        except ImportError:
            info[f"has_{mod}"] = False
    return info


# ══════════════════════════════════════════════
#  BOM 查詢
# ══════════════════════════════════════════════
_REV_PAT = re.compile(r"[_-](R\d{1,2})(?:[_-]|$)", re.IGNORECASE)


def strip_batch_suffix(model_id: str) -> str:
    """出圖系統輸出目錄名為 <model_name>_batch；還原成 STEP 檔名主幹。"""
    return model_id[:-6] if model_id.endswith("_batch") else model_id


def _find_part(data, model, pno):
    for p in data["models"][model]["parts"]:
        if p["part_no"] == pno:
            return p
    return None


def lookup_by_model(model_name: str) -> dict:
    """用 STEP 檔名（或 <name>_batch 目錄名）解出料號並查 BOM。

    例：BLADE_ASSY-1AC085000H-R01 → token 1AC085000H → AJ0A / 葉片組合。
    找不到時回 {"found": False, ...}，不丟例外（出圖流程不能被 BOM 卡死）。
    """
    data = load_bom()
    stem = strip_batch_suffix(model_name or "")
    tokens = sorted(extract_tokens(stem))

    matched_pno = None
    for t in tokens:
        p = resolve_pno(t, data["_pno_set"])
        if p:
            matched_pno = p
            break

    if not matched_pno:
        return {"found": False, "family": None, "model": None, "part_no": None,
                "scope": None, "category": None, "name": None, "spec": None,
                "section": None, "qty": None, "revision": None,
                "tokens": tokens, "candidate_models": []}

    models = data["pno_index"].get(matched_pno, [])
    # 同料號跨機種時，優先取有逐案指標的機種（可對帳），其次字典序
    chosen = None
    for m in sorted(models):
        if data["models"].get(m, {}).get("metrics"):
            chosen = m
            break
    if chosen is None and models:
        chosen = sorted(models)[0]

    entry = data["models"].get(chosen, {})
    metrics = entry.get("metrics") or {}
    part = _find_part(data, chosen, matched_pno) if chosen else None
    rev_m = _REV_PAT.search(stem)

    return {
        "found": True,
        "family": entry.get("family"),
        "model": chosen,
        "part_no": matched_pno,
        "scope": metrics.get("scope"),
        "category": metrics.get("category"),
        "name": (part or {}).get("name"),
        "spec": (part or {}).get("spec"),
        "section": (part or {}).get("section"),
        "qty": (part or {}).get("qty_num"),
        "revision": (rev_m.group(1).upper() if rev_m else entry.get("revision")),
        "tokens": tokens,
        "candidate_models": sorted(models),
    }


def closure_leaves(model: str, top_pno: str) -> list:
    """自組立料號沿 BOM 組件公式遞迴展開，回傳物理葉零件（照 run_system_v4.py:252-265）。"""
    data = load_bom()
    entry = data["models"].get(model)
    if not entry:
        return []
    items, formula = entry["items"], entry["formula"]
    pno2items = {}
    for it, p in items.items():
        pno2items.setdefault(p, []).append(it)

    out, seen = [], set()
    stack = list(pno2items.get(top_pno, []))
    visited_items = set()
    while stack:
        it = stack.pop()
        if it in visited_items:
            continue
        visited_items.add(it)
        pno = items.get(it)
        if pno and pno not in seen:
            part = _find_part(data, model, pno)
            if part and part.get("is_physical_leaf"):
                seen.add(pno)
                out.append(part)
        stack.extend(formula.get(it, []))
    # 頂層本身不列入期望（run_system_v4.py:396 同規則）
    return [p for p in out if p["part_no"] != top_pno]


# ══════════════════════════════════════════════
#  assembly_info（餵給 batch_generate → title_block）
# ══════════════════════════════════════════════
class AssemblyInfo(dict):
    """batch_generate 只用 .get(part_prefix, {}) 取值。

    除了預先填好的 '_assembly'，對未知的零件 prefix 做「延遲解析」：
    若該 prefix 本身帶得回 BOM 料號（客戶 3D 有照規範命名時），
    即時查 BOM 補上品名/圖號；解不出來就回 {}，
    batch_generate 走原本的預設值（行為與整合前一致）。
    """

    def __init__(self, base=None, model=None):
        super().__init__(base or {})
        self._model = model
        self._resolved = {}

    def get(self, key, default=None):
        if dict.__contains__(self, key):
            return dict.__getitem__(self, key)
        if key in self._resolved:
            return self._resolved[key]
        info = {}
        try:
            data = load_bom()
            entry = data["models"].get(self._model) or {}
            pnos = {p["part_no"] for p in entry.get("parts", [])} or data["_pno_set"]
            for t in sorted(extract_tokens(str(key))):
                pno = resolve_pno(t, pnos)
                if not pno:
                    continue
                model = self._model
                if not model or not _find_part(data, model, pno):
                    cands = data["pno_index"].get(pno) or []
                    model = sorted(cands)[0] if cands else None
                part = _find_part(data, model, pno) if model else None
                if part:
                    info = {
                        "name": part.get("name") or key,
                        "drawing_no": pno,
                        "revision": (data["models"][model].get("revision") or "R00"),
                        "material": "---",
                        "model_code": model,
                    }
                    break
        except Exception:
            info = {}
        self._resolved[key] = info
        return info if info else (default if default is not None else {})


def build_assembly_info(model_name: str) -> dict:
    """回傳 batch_generate(step_path, output_dir, assembly_info) 吃的格式。

    key = part_file_prefix（'_assembly' 為組合件總圖），
    value = {name, drawing_no, revision, material, model_code}
    —— 由 auto_2d_drawing/batch_generate.py:161-171 / :178-194 直接取用，
       再進 title_block.py:67 TitleBlock.draw() 印在 A3 標題欄。

    注意：material 一律 '---'。力致 BOM（dataset_20260721.csv）沒有材質欄，
    spec 欄是尺寸/製程描述（如「ψ3×21.4L」「埋入射出」），
    塞進工程圖 MATERIAL 欄會是事實錯誤，寧可留白。
    """
    m = lookup_by_model(model_name)
    stem = strip_batch_suffix(model_name or "")
    if not m["found"]:
        return AssemblyInfo({}, None)
    return AssemblyInfo({
        "_assembly": {
            "name": m["name"] or "組合件",
            "drawing_no": m["part_no"] or stem,
            "revision": m["revision"] or "R00",
            "material": "---",
            "model_code": m["model"] or "---",
        }
    }, m["model"])


# ══════════════════════════════════════════════
#  3D 側：讀出圖輸出目錄
# ══════════════════════════════════════════════
def _output_root():
    try:
        from auto_2d_drawing.config import OUTPUT_DIR
        return OUTPUT_DIR
    except Exception:
        here = os.path.dirname(os.path.abspath(__file__))
        root = os.path.dirname(os.path.dirname(here))
        return os.path.join(root, "auto_2d_drawing", "output")


def _walk_tree(node, cb, depth=0):
    if not isinstance(node, dict):
        return
    cb(node, depth)
    for c in node.get("children") or []:
        _walk_tree(c, cb, depth + 1)


def read_3d_parts(model_id: str, output_dir=None) -> list:
    """從出圖輸出目錄取零件清單與 3D 出現次數。

    part_id 來源 = _parts/*.stp 檔名（= step_reader.py:40 的 file_prefix），
    數量以 assembly_tree.json 中「[實例]」節點計次。
    """
    output_dir = output_dir or os.path.join(_output_root(), model_id)
    parts_dir = os.path.join(output_dir, "_parts")
    part_ids = []
    if os.path.isdir(parts_dir):
        for fn in sorted(os.listdir(parts_dir)):
            if fn.lower().endswith(".stp") and fn != "_full_assembly.stp":
                part_ids.append(os.path.splitext(fn)[0])

    counts = {}
    tree_path = os.path.join(parts_dir, "assembly_tree.json")
    if os.path.exists(tree_path):
        inst, any_ref = {}, {}

        def cb(node, depth):
            fp = node.get("file_prefix")
            if not fp or fp == "_full_assembly":
                return
            name = str(node.get("name") or "")
            if name.startswith("[實例]"):
                inst[fp] = inst.get(fp, 0) + 1
            any_ref[fp] = any_ref.get(fp, 0) + 1

        try:
            with open(tree_path, "r", encoding="utf-8") as f:
                _walk_tree(json.load(f), cb)
        except (OSError, ValueError):
            pass
        for pid in part_ids:
            counts[pid] = inst.get(pid) or any_ref.get(pid) or 1

    return [{"part_id": pid, "qty_3d": int(counts.get(pid, 1))} for pid in part_ids]


# ══════════════════════════════════════════════
#  對帳
# ══════════════════════════════════════════════
def gates() -> list:
    """三口徑，永遠三筆全給（契約鐵則 1：禁止只回 G2）。"""
    data = load_bom()
    out = []
    for g in data["gates"]:
        out.append({
            "gate": g.get("gate"),
            "cases": g.get("cases"),
            "recall": _ratio(g.get("recall")),
            "qty": _ratio(g.get("qty")),
            "prec": _ratio(g.get("prec")),
        })
    if len(out) != 3:
        raise BomServiceUnavailable(
            f"三口徑資料異常：實得 {len(out)} 筆，應為 3 筆（G0/G1/G2）。"
            f" 客戶驗收裁決明文要求三口徑並列，拒絕以單口徑回應。"
        )
    return out


def _case_metrics(matched):
    """契約鐵則 2：bom_matched.found=false 時 case_metrics 給 null。"""
    if not matched.get("found") or not matched.get("model"):
        return None
    data = load_bom()
    m = (data["models"].get(matched["model"]) or {}).get("metrics")
    if not m:
        return None

    def _i(k):
        v = m.get(k)
        try:
            return int(round(float(v)))
        except (TypeError, ValueError):
            return None

    return {
        "recall": _ratio(m.get("recall")),
        "qty_acc": _ratio(m.get("qty_acc")),
        "precision": _ratio(m.get("precision")),
        "pno_rate": _ratio(m.get("pno_rate")),
        "expected": _i("expected"),
        "found": _i("found"),
        "n3d": _i("n3d"),
        "hit3d": _i("hit3d"),
    }


TOLERANCE_CAVEAT = ("records 通道口徑（鏈 C 經鏈 B feature records 判定），"
                    "缺 dp_*/t_*/angle 特徵，與生產包原生管線 0.9613/0.9610 不同義，不可混用")


def _tolerance_coverage(model_id: str) -> dict:
    """讀鏈 C 回寫的 _annotations，彙整公差覆蓋率。

    委派給 ncku-fcn/tolerance_merge.py（唯一實作處，避免兩邊各算一次而口徑分歧）。
    取不到一律回 available=False，絕不讓 reconcile 因公差缺席而失敗。
    """
    try:
        import sys
        repo = os.environ.get("FCN_BOM_REPO", DEFAULT_REPO)
        if repo not in sys.path:
            sys.path.insert(0, repo)
        import tolerance_merge
        return tolerance_merge.coverage_for_model(model_id)
    except Exception as e:
        return {"available": False,
                "reason": f"{type(e).__name__}: {e}",
                "note": TOLERANCE_CAVEAT}


def reconcile(model_id: str, output_dir=None) -> dict:
    """產生對帳結果（欄位嚴格照 API 契約，不得增刪改名）。"""
    data = load_bom()
    matched = lookup_by_model(model_id)

    parts, violations, missing = [], [], []
    seen_pnos = set()

    bom_pnos = data["_pno_set"]
    if matched["found"] and matched["model"]:
        entry = data["models"].get(matched["model"]) or {}
        scoped = {p["part_no"] for p in entry.get("parts", [])}
        if scoped:
            bom_pnos = scoped

    for item in read_3d_parts(model_id, output_dir):
        pid = item["part_id"]
        tokens = sorted(extract_tokens(pid))
        rec = {"part_id": pid, "matched_pno": None, "bom_name": None,
               "qty_bom": None, "qty_3d": item["qty_3d"], "status": ST_NO_PNO}
        if not tokens:
            violations.append({"part_id": pid, "reason": "3D 內部名稱未攜帶料號"})
            parts.append(rec)
            continue

        pno = None
        for t in tokens:
            pno = resolve_pno(t, bom_pnos)
            if pno:
                break
        if not pno:
            rec["status"] = ST_PNO_NOT_IN_BOM
            violations.append({
                "part_id": pid,
                "reason": f"3D 名稱料號 {'/'.join(tokens)} 無法對回 BOM",
            })
            parts.append(rec)
            continue

        model = matched["model"] if matched["found"] else None
        if not model or not _find_part(data, model, pno):
            cands = data["pno_index"].get(pno) or []
            model = sorted(cands)[0] if cands else None
        part = _find_part(data, model, pno) if model else None
        rec.update({
            "matched_pno": pno,
            "bom_name": (part or {}).get("name"),
            "qty_bom": (part or {}).get("qty_num"),
            "status": ST_MATCHED,
        })
        seen_pnos.add(pno)
        parts.append(rec)

    # BOM 有、3D 沒有：以匹配料號的組件公式閉包（物理葉）為範圍
    if matched["found"] and matched["model"] and matched["part_no"]:
        for p in closure_leaves(matched["model"], matched["part_no"]):
            if p["part_no"] in seen_pnos:
                continue
            missing.append({"pno": p["part_no"], "name": p.get("name"),
                            "qty_bom": p.get("qty_num")})
            parts.append({"part_id": None, "matched_pno": p["part_no"],
                          "bom_name": p.get("name"), "qty_bom": p.get("qty_num"),
                          "qty_3d": 0, "status": ST_BOM_ONLY})

    return {
        "model_id": model_id,
        "bom_matched": {
            "found": matched["found"],
            "family": matched["family"],
            "model": matched["model"],
            "part_no": matched["part_no"],
            "scope": matched["scope"],
            "category": matched["category"],
        },
        "gates": gates(),
        "case_metrics": _case_metrics(matched),
        "parts": parts,
        "naming_violations": violations,
        "missing_in_3d": missing,
        "tolerance": _tolerance_coverage(model_id),
        "report_xlsx_url": f"/api/files/{model_id}/{RECONCILE_XLSX_NAME}",
    }


# ══════════════════════════════════════════════
#  xlsx 匯出（openpyxl 為可選相依）
# ══════════════════════════════════════════════
def export_reconcile_xlsx(model_id: str, output_dir=None) -> str:
    """把對帳結果寫成 xlsx，回傳實體檔案路徑。缺 openpyxl 時明確報錯。"""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except ImportError as e:
        raise BomServiceUnavailable(
            "xlsx 匯出需要 openpyxl，但目前直譯器沒有安裝"
            f"（{e}）。請在 pyoccenv 安裝：pyoccenv\\python.exe -m pip install openpyxl。"
            " 對帳 JSON（GET /api/bom/reconcile/{model_id}）不受影響，仍可正常使用。"
        )

    result = reconcile(model_id, output_dir)
    output_dir = output_dir or os.path.join(_output_root(), model_id)
    if not os.path.isdir(output_dir):
        raise BomServiceUnavailable(f"找不到模型輸出目錄：{output_dir}")

    wb = Workbook()
    bold = Font(bold=True)

    ws = wb.active
    ws.title = "對帳摘要"
    bm = result["bom_matched"]
    for row in [
        ("model_id", result["model_id"]),
        ("BOM 匹配", "是" if bm["found"] else "否"),
        ("產品線 family", bm["family"]),
        ("機種 model", bm["model"]),
        ("料號 part_no", bm["part_no"]),
        ("範圍 scope", bm["scope"]),
        ("案件分類 category", bm["category"]),
        ("3D 零件數", sum(1 for p in result["parts"] if p["part_id"])),
        ("命名違規數", len(result["naming_violations"])),
        ("BOM 有 3D 無", len(result["missing_in_3d"])),
    ]:
        ws.append(list(row))
    for c in ws["A"]:
        c.font = bold

    ws = wb.create_sheet("三口徑")
    ws.append(["gate", "cases", "recall", "qty", "prec"])
    for c in ws[1]:
        c.font = bold
    for g in result["gates"]:
        ws.append([g["gate"], g["cases"], g["recall"], g["qty"], g["prec"]])
    ws.append([])
    ws.append(["※ 驗收裁決要求三口徑並列，單報最高值等於造假爭議，本表不得刪列。"])

    ws = wb.create_sheet("逐案指標")
    cm = result["case_metrics"]
    ws.append(["指標", "值"])
    for c in ws[1]:
        c.font = bold
    if cm:
        for k in ("recall", "qty_acc", "precision", "pno_rate",
                  "expected", "found", "n3d", "hit3d"):
            ws.append([k, cm[k]])
    else:
        ws.append(["(無)", "未匹配到 BOM 案件，逐案指標不適用"])

    ws = wb.create_sheet("零件對帳")
    ws.append(["part_id", "matched_pno", "bom_name", "qty_bom", "qty_3d", "status"])
    for c in ws[1]:
        c.font = bold
    for p in result["parts"]:
        ws.append([p["part_id"], p["matched_pno"], p["bom_name"],
                   p["qty_bom"], p["qty_3d"], p["status"]])

    ws = wb.create_sheet("命名違規")
    ws.append(["part_id", "reason"])
    for c in ws[1]:
        c.font = bold
    for v in result["naming_violations"]:
        ws.append([v["part_id"], v["reason"]])

    ws = wb.create_sheet("BOM有3D無")
    ws.append(["pno", "name", "qty_bom"])
    for c in ws[1]:
        c.font = bold
    for m in result["missing_in_3d"]:
        ws.append([m["pno"], m["name"], m["qty_bom"]])

    path = os.path.join(output_dir, RECONCILE_XLSX_NAME)
    wb.save(path)
    return path


if __name__ == "__main__":
    import sys as _sys
    _sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    target = _sys.argv[1] if len(_sys.argv) > 1 else "BLADE_ASSY-1AC085000H-R01_batch"
    print(json.dumps(source_info(), ensure_ascii=False, indent=1))
    print(json.dumps(reconcile(target), ensure_ascii=False, indent=1))
