"""解析力致 BOM 原檔（.xls／.xlsx）：表頭、各區塊、ECN 版次表、簽核，並做基本檢查。不猜值，原檔空白就是空白。"""
import datetime as dt
import hashlib
import io
import re
from collections import Counter

COLS = {"3D版別": "rev3d", "2D版別": "rev2d", "材料版別": "rev3d", "版別": "rev3d", "料號版別": "rev3d", "代號": "item",
        "料號": "part_no", "品名": "name", "規格": "spec", "製程": "spec", "數量": "qty", "廠商": "supplier", "組件": "assembly", "備註": "note"}
ECN = {"Rev.": "rev", "ECN No.": "ecn", "Date": "date", "Design": "design", "Checked": "checked", "Approval": "approval"}
ROLES = ("Approval", "Checked", "Design", "Drawn")
ITEM = re.compile(r"[A-FX]\d+")
NON_3D = ("6S", "7S", "8S", "8L", "9S", "0H")   # 原料／耗材／包材／標籤／替代料，不會出現在 3D
MAX_ROWS, MAX_COLS = 3000, 60


def _txt(v):
    if v is None:
        return ""
    if isinstance(v, float):
        return str(int(v)) if v == int(v) else repr(round(v, 6))
    if isinstance(v, (dt.datetime, dt.date)):
        return v.strftime("%Y-%m-%d")
    return re.sub(r"[ \t\r\n]+", " ", str(v)).strip()


def _md(v, fmt):
    """分數 1/18 被 Excel 存成日期時，格式只有月/日、沒有年；還原成畫面上看到的 1/18。"""
    return f"{v.month}/{v.day}" if isinstance(v, (dt.datetime, dt.date)) and "y" not in (fmt or "").lower() else None


def _yellow(rgb):
    return bool(rgb) and rgb[0] > 200 and rgb[1] > 180 and rgb[2] < 160


def _xls_yellow(wb, s, r, c):
    b = wb.xf_list[s.cell_xf_index(r, c)].background
    return b.fill_pattern > 0 and _yellow(wb.colour_map.get(b.pattern_colour_index))


def _xlsx_yellow(cell):
    f = getattr(cell, "fill", None)
    if not f or f.fill_type != "solid":
        return False
    c = f.fgColor
    if c.type == "rgb" and isinstance(c.rgb, str):
        return _yellow(tuple(int(c.rgb[-6:][i:i + 2], 16) for i in (0, 2, 4)))
    return c.type == "indexed" and c.indexed in (5, 13, 34, 43)


def _grids(data, filename):
    """回傳 (工作表名, 文字列, 每列黃底的欄號, 每列「分數存成日期」的欄號)。黃底是力致標示設變的方式。"""
    if filename.lower().endswith(".xls"):
        import xlrd
        wb = xlrd.open_workbook(file_contents=data, formatting_info=True)
        for s in wb.sheets():
            rows, ys, ds = [], [], []
            for r in range(min(s.nrows, MAX_ROWS)):
                row = []; ds.append(set())
                for c in range(min(s.ncols, MAX_COLS)):
                    x = s.cell(r, c)
                    if x.ctype == xlrd.XL_CELL_DATE:
                        v = xlrd.xldate_as_datetime(x.value, wb.datemode)
                        t = _md(v, wb.format_map[wb.xf_list[s.cell_xf_index(r, c)].format_key].format_str)
                        row.append(t or _txt(v))
                        if t:
                            ds[-1].add(c)
                    elif x.ctype in (xlrd.XL_CELL_ERROR, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_EMPTY):
                        row.append("")
                    else:
                        row.append(_txt(x.value))
                rows.append(row)
                ys.append({c for c in range(len(row)) if _xls_yellow(wb, s, r, c)})
            yield s.name, rows, ys, ds
    else:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        for s in wb.worksheets:
            rows, ys, ds = [], [], []
            for r in s.iter_rows(max_row=MAX_ROWS, max_col=MAX_COLS):
                t = [_md(x.value, getattr(x, "number_format", "y")) for x in r]
                rows.append([a or _txt(x.value) for a, x in zip(t, r)]); ds.append({c for c, a in enumerate(t) if a}); ys.append({c for c, x in enumerate(r) if _xlsx_yellow(x)})
            yield s.title, rows, ys, ds


def _header(row):
    keys = {c: COLS[re.sub(r"\s", "", v)] for c, v in enumerate(row) if re.sub(r"\s", "", v) in COLS}
    return keys if {"item", "part_no", "name"} <= set(keys.values()) else None


def _date(v):
    if re.fullmatch(r"\d{5}", v) and 30000 < int(v) < 60000:
        return (dt.date(1899, 12, 30) + dt.timedelta(int(v))).isoformat()
    return v


def qty_num(s):
    m = re.fullmatch(r"\s*([\d.]+)\s*(?:/\s*([\d.]+))?\s*", s or "")
    try:
        return float(m[1]) / float(m[2] or 1) if m else None
    except (ValueError, ZeroDivisionError):
        return None


def formula(s):
    return ITEM.findall(re.sub(r"[(（][^)）]*[)）]", "", s or "").upper())


def parse_sheet(name, rows, ys, ds):
    out = {"sheet": name, "title": "", "customer": "", "machine": "", "doc_no": "", "sections": [], "ecn": [], "sign": {}}
    cur = cols = None
    ecn_at = None
    for i, row in enumerate(rows):
        row = row + [""] * 2
        filled = [v for v in row if v]
        if not filled:
            continue
        h = _header(row)
        if h:
            label = re.sub(r"\s", "", row[0]) if 0 not in h else ""
            cols = h
            cur = {"label": label or "未標示", "columns": [[k, re.sub(r"\s", "", row[c])] for c, k in h.items()], "rows": []}
            out["sections"].append(cur)
            continue
        if cur is None:
            for c, v in enumerate(row):
                if not v:
                    continue
                if m := re.match(r"客戶\s*[:：]\s*(.*)", v):
                    out["customer"] = m[1] or next((x for x in row[c + 1:] if x and not re.match(r"機種|文件編號", x)), "")
                if m := re.match(r"機種\s*[:：]?\s*(.*)", v):
                    out["machine"] = m[1]
                if m := re.search(r"文件編號\s*[:：]\s*(.*)", v):
                    out["doc_no"] = m[1] or next((x for x in row[c + 1:] if x), "")
            if not out["title"] and not re.match(r"客戶|機種|文件編號", filled[0]):
                out["title"] = filled[0]
            continue
        if "ECN No." in row:
            ecn_at = [c for c, v in enumerate(row) if v == "Rev."]
            ecn_cols = {c: ECN[v] for c, v in enumerate(row) if v in ECN}
            cols = None
        if ecn_at is not None:
            for c, v in enumerate(row):
                if v in ROLES and c > max(ecn_at) + 5 or (v in ROLES and "ECN No." not in row):
                    out["sign"][v] = next((x for x in row[c + 1:] if x), "")
            if "ECN No." in row:
                continue
            for n, start in enumerate(ecn_at):
                end = ecn_at[n + 1] if n + 1 < len(ecn_at) else 10 ** 6
                e = {k: row[c] for c, k in ecn_cols.items() if start <= c < end and c < len(row) and row[c] not in ROLES}
                if re.fullmatch(r"[A-Z]\d{1,2}", e.get("rev", "")):
                    e["date"] = _date(e.get("date", ""))
                    out["ecn"].append(e)
            continue
        if cols is None or re.match(r"forcecon tech", filled[0], re.I):
            continue
        rec = {k: "" for k in ("rev3d", "rev2d", "item", "part_no", "name", "spec", "qty", "supplier", "assembly", "note")}
        for c, k in cols.items():
            rec[k] = row[c]
        rec["y"] = [k for c, k in cols.items() if c in ys[i]]
        rec["qty_date"] = any(k == "qty" and c in ds[i] for c, k in cols.items())
        if not (rec["item"] or rec["part_no"] or rec["name"]):
            continue
        if not any(rec[k] for k in rec if k not in ("item", "rev3d", "rev2d", "y", "qty_date")):
            continue   # 只有代號的預留空列
        pno = rec["part_no"].upper().replace(" ", "")
        if re.search(r"[^\x00-\x7f]", pno) and not rec["name"]:
            rec["name"], pno = rec["part_no"], ""   # 說明文字寫在料號欄
        rec["part_no"] = pno
        cur["rows"].append(rec)
    # 風扇 BOM 的半成品區把組件公式寫在「廠商」欄
    for s in out["sections"]:
        if "成品" in s["label"] and not any(k == "assembly" for k, _ in s["columns"]):
            for r in s["rows"]:
                if formula(r["supplier"]):
                    r["assembly"], r["supplier"] = r["supplier"], ""
                    r["y"] = ["assembly" if k == "supplier" else k for k in r["y"]]
            if any(r["assembly"] for r in s["rows"]):
                s["columns"] = [["assembly", "組件"] if k == "supplier" else [k, v] for k, v in s["columns"]]
    out["ecn"].sort(key=lambda e: e["rev"])
    return out if any(s["rows"] for s in out["sections"]) else None


def parse(data, filename):
    sheets = [p for x in _grids(data, filename) if (p := parse_sheet(*x))]
    if not sheets:
        raise ValueError("檔案內找不到 BOM 表（需要有「代號、料號、品名」的表頭）")
    stem = re.sub(r"\.xlsx?$", "", filename, flags=re.I)
    m = re.search(r"(?<![A-Z0-9])([0-9][A-Z0-9]{8,12})(?![A-Z0-9])", stem.upper()) or re.search(r"(0[A-Z0-9]{8,12})", sheets[0]["title"].upper())
    r = re.search(r"-([A-Z]\d{1,2})(?=[-_. ()（]|$)", stem.upper()) or re.match(r"([A-Z]\d{2})", sheets[0]["doc_no"].upper())
    return {"id": hashlib.sha256(data).hexdigest()[:16], "filename": filename, "product_no": m[1] if m else "", "revision": r[1] if r else "",
            "sheets": sheets, "n_rows": sum(len(s["rows"]) for sh in sheets for s in sh["sections"])}
