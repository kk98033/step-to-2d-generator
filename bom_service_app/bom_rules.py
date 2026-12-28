"""力致 BOM 準則檢查與版次差異。依據 FCN 兩份「BOM 新增/修改範例說明」：模組版 rev11（2026-09-21）、風扇&PCB 版（2023-12-18）。

只檢查能從 Excel 內容與黃底判斷的規則；紅字、綠字、藍字不檢查。
"""
import re
from collections import Counter, defaultdict

import bom_parse as bp

FIELDS = [("item", "代號"), ("name", "品名"), ("spec", "規格／製程"), ("qty", "數量"), ("supplier", "廠商"), ("assembly", "組件"), ("rev3d", "3D版別"), ("rev2d", "2D版別"), ("note", "備註")]
REV = ("rev3d", "rev2d")
PAGE = {"模組": "模組準則", "風扇": "風扇準則", "PCB": "風扇／PCB 準則"}
LETTERS = {"模組": {"材料": "AB", "成品/半成品": "CD", "包裝": "E", "耗材": "F"}, "風扇": {"材料": "A", "半成品": "D", "包裝": "E", "耗材": "F"}}
LETTERS["PCB"] = LETTERS["風扇"]


def rows_all(d):
    return [(s["label"], r) for sh in d["sheets"] for s in sh["sections"] for r in s["rows"]]


def removed(r):
    """代號 X，或整列註明「此料移出此機種」：這一版已不用的料。"""
    return r["item"].strip().upper() == "X" or bool(re.search(r"此[料物][件號]*移[出除]此機種", r["spec"] + r["supplier"] + r["assembly"] + r["note"]))


def rows_of(d):
    return [(label, r) for label, r in rows_all(d) if not removed(r)]


def kind_of(d):
    c = d["product_no"][1:2]
    if c == "P" or "PCB" in d["sheets"][0]["title"].upper():
        return "PCB"
    return "風扇" if c in tuple("AFQ") else "模組"


def same_rev(a, b):
    """R00=A01 表示發行 R00、內容沿用 A01，兩邊有任何一個版次相同就不算設變。"""
    A, B = (set(filter(None, re.split(r"\s*=\s*", x.strip().upper()))) for x in (a, b))
    return bool(A & B) or A == B


def diff(a, b):
    def index(rows):
        out, seen = {}, defaultdict(int)
        for label, r in rows:
            k = r["part_no"] or f'{r["item"]} {r["name"]}'
            out[(k, seen[k])] = (label, r); seen[k] += 1
        return out
    A, B = index(rows_of(a)), index(rows_of(b))
    marked = {r["part_no"] for _, r in rows_all(b) if removed(r) and r["part_no"]}
    row = lambda kind, label, r, ch=(), mark="": {"kind": kind, "section": label, "item": r["item"], "part_no": r["part_no"], "name": r["name"], "qty": r["qty"], "changes": list(ch), "mark": mark}
    res = [row("新增", *B[k], mark="" if B[k][1].get("y") else "沒有標黃") for k in B if k not in A]
    res += [row("刪除", *A[k], mark="已標示移出" if k[0] in marked else "沒有標示移出") for k in A if k not in B]
    release = 0
    for k in B:
        if k not in A:
            continue
        o, n, ch = A[k][1], B[k][1], []
        for f, t in FIELDS:
            if o[f] == n[f]:
                continue
            if f in REV and same_rev(o[f], n[f]):
                continue
            ch.append({"field": t, "old": o[f], "new": n[f], "yellow": f in n.get("y", [])})
        if ch:
            res.append(row("修改", *B[k], ch, "" if all(c["yellow"] for c in ch) else "沒有標黃"))
        elif any(o[f] != n[f] for f in REV):
            release += 1
    return {"rows": res, "same": len(set(A) & set(B)) - sum(r["kind"] == "修改" for r in res), "release": release}


def consecutive(a, b):
    x, y = (re.fullmatch(r"([A-Z])(\d+)", d["revision"] or "") for d in (a, b))
    return bool(x and y and x[1] == y[1] and int(y[2]) == int(x[2]) + 1)


def checks(d, prev=None):
    """回傳 [{level: 要改/提醒, text, rule}]。prev 是前一版；只有版次相連才檢查標色與移除標示。"""
    kind, res = kind_of(d), []
    P = PAGE[kind]; mod = kind == "模組"
    page = lambda m, f: f"{P} P.{m if mod else f}"
    def add(level, text, rule=""):
        res.append({"level": level, "text": text, "rule": rule})
    for sh in d["sheets"]:
        pre = f'{sh["sheet"]}：' if len(d["sheets"]) > 1 else ""
        rows = [(s["label"], r) for s in sh["sections"] for r in s["rows"] if not removed(r)]
        items = Counter(r["item"] for _, r in rows if bp.ITEM.fullmatch(r["item"]))
        if dup := [k for k, n in items.items() if n > 1]:
            add("要改", f'{pre}代號重複：{"、".join(dup)}')
        rev = d["revision"]
        if rev and sh["doc_no"] and (m := re.match(r"[A-Z]\d{2}", sh["doc_no"].upper())) and m[0] != rev:
            add("要改", f'{pre}文件編號寫 {m[0]}，檔名是 {rev}', page(7, 12))
        if rev and sh["ecn"]:
            e = next((e for e in sh["ecn"] if e["rev"] == rev), None)
            if not e:
                add("要改", f"{pre}簽核欄沒有 {rev} 的紀錄", page(9, 9))
            elif rev[0] == "R" and rev != "R00" and not e.get("ecn"):
                add("提醒", f"{pre}{rev} 沒有填 ECN 編號", page(2, 9))
        for label, r in rows:
            if not bp.ITEM.fullmatch(r["item"]):
                continue
            who, pn = f'{pre}{r["item"]} {r["name"]}'.strip(), r["part_no"]
            if (ok := LETTERS[kind].get(label)) and r["item"][0] not in ok:
                add("要改", f'{who} 在「{label}」區，代號應該是 {"、".join(ok)} 開頭', page("3～6", "5～8"))
            if "未發行" in r["spec"]:   # 風扇還沒發行時，準則允許不填料號
                continue
            if not pn:
                add("要改", f"{who} 沒有料號")
            if not r["qty"]:
                add("要改", f"{who} 沒有數量")
            elif r.get("qty_date"):
                add("要改", f'{who} 的數量 {r["qty"]} 被 Excel 存成日期，請把儲存格改成文字或分數', page(6, 8))
            elif label == "包裝" and "/" not in r["qty"]:
                add("提醒", f'{who} 的包裝數量是 {r["qty"]}，準則要寫成分數', page(6, 8))
            if miss := sorted({x for x in bp.formula(r["assembly"]) if x not in items}):
                add("要改", f'{who} 的組件用到不存在的代號：{"、".join(miss)}', page(8, 13))
            for x in re.findall(r"([A-F]\d+)\s*替[代用]料", r["note"].upper()):
                if x not in items:
                    add("要改", f"{who} 寫 {x} 替代料，但表內沒有 {x}", page(4, 6))
            if pn[:2] in ("3S", "5S") and not r["note"]:
                add("提醒", f"{who}（{pn}）是共用料，備註要寫原始機種", page(4, 5))
            if "塑膠格盤" in r["name"] and not r["note"]:
                add("提醒", f"{who} 的備註要寫材質與厚度", page(6, 8))
            if mod and re.search("錫[銲焊]組合", r["name"]) and not re.search(r"2000[0H]$", pn):
                add("提醒", f"{who}（{pn}）錫銲組合料號後五碼應為 20000 或 2000H", page(5, 0))
    if prev and consecutive(prev, d):
        for x in diff(prev, d)["rows"]:
            who = f'{x["item"]} {x["name"]}（{x["part_no"]}）'
            if x["kind"] == "刪除" and x["part_no"] and x["mark"] == "沒有標示移出":
                add("要改", f"{who} 上一版還在，這版直接不見，沒有用 X 標示移出", page(7, 12))
            elif x["kind"] == "新增" and x["mark"]:
                add("要改", f"{who} 是新增料件，整列沒有標黃", page(8, 14))
            elif x["kind"] == "修改" and x["mark"]:
                f = "、".join(c["field"] for c in x["changes"] if not c["yellow"])
                add("要改", f"{who} 改了{f}，但沒有標黃", page("7～10" if "備註" in f else "7～9", "12～15"))
        old = {r["part_no"] for _, r in rows_all(prev) if removed(r) and r["part_no"]}
        for _, r in rows_all(d):
            if removed(r) and r["part_no"] in old:
                add("要改", f'{r["name"]}（{r["part_no"]}）上一版已標示移出，這版應該刪掉整列', page(7, 12))
    return sorted(res, key=lambda x: x["level"] != "要改")
