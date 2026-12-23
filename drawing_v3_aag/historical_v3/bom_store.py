"""V4 Structured Parent-Child BOM & Full Engineering Notes Store.

Extends the V3/V4 SQLite historical knowledge base with:
- `bom_documents`: BOM file/header metadata with `product_code`, `family`, `revision`, `is_blind_holdout`, `batch_id`.
- `bom_items`: Full parent-child BOM hierarchy (`parent_item_id`, `level`, `assembly`, `item_code`,
  `part_no`, `rev3d`, `rev2d`, `name`, `spec`, `qty`, `qty_raw`, `unit`, `section_label`,
  `substitute_group`, `is_substitute`, `supplier`, `note`, `batch_id`).
- `bom_assembly_edges`: Lossless DAG edges for multi-parent / substitute assembly references.
- `bom_drawing_links`: Cross-links between BOM items/roots and `drawings(drawing_file)`.
- `drawing_notes_items`: Full per-item parsed engineering Notes from DXF files, classified into
  canonical categories with normalized templates for empirical frequency analysis.

Supports idempotent `batch_id` ingestion and full atomic `rollback_batch(batch_id)` leaving zero
orphaned rows across all BOM, Notes, Drawing, and Tolerance tables.
Zero runtime imports from `experimental_lab`.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .schema_store import HistoricalToleranceStoreV3


# =============================================================================
# Part Number / Product Code / Revision Normalization
# =============================================================================

_NON_PRODUCT_PREFIXES = ("6S", "7S", "8S", "8L", "9S", "0H", "AS", "BS")

# 6-char product code: e.g. 0X00001AA000 -> X00001, 0M000020000X -> M00002
_RE_PROD_6 = re.compile(r"(?:^|[^A-Z0-9])[0-9]?([A-Z]\d{5})(?:[A-Z0-9]{2,6})?(?:$|[^A-Z0-9])")
# 4-char product code inside standard 10-char part number: e.g. 1DEMO5000X -> DEMO, 0MOD10000X -> MOD1
_RE_PROD_4_IN_PNO = re.compile(r"(?:^|[^A-Z0-9])[0-9]([A-Z][A-Z0-9]{3})\d{4}[A-Z0-9](?:$|[^A-Z0-9])")
# 4-char product code at start of folder/case name: e.g. DEMO-blower-..., MOD1-axial
_RE_PROD_4_HEAD = re.compile(r"^([A-Z][A-Z0-9]{3})(?:[-_ ]|$)")

# Full part number patterns (ordered most specific -> general)
_RE_PART_NO_12 = re.compile(r"(?<![A-Z0-9])([0-9][A-Z]\d{5}[A-Z0-9]{4,5})(?![A-Z0-9])")
_RE_PART_NO_10 = re.compile(r"(?<![A-Z0-9])([0-9][A-Z][A-Z0-9]{3}\d{4}[A-Z0-9])(?![A-Z0-9])")
_RE_PART_NO_GEN = re.compile(r"(?<![A-Z0-9])([0-9][A-Z0-9]{7,13})(?![A-Z0-9])")
_RE_REV_TOKEN = re.compile(r"(?:[-_ ]|^)((?:R|A|V|E|P)\d{2})(?:[-_ .]|$)", re.IGNORECASE)
_RE_REV_EQ = re.compile(r"([A-Z]\d{2})", re.IGNORECASE)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stable_hash(*parts: str, length: int = 16) -> str:
    raw = "|".join(str(p or "") for p in parts)
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:length].upper()


def extract_part_no_and_rev(text: str) -> Tuple[str, str]:
    """Extract normalized (part_no_base, revision) from a CAD filename or part string."""
    if not text:
        return ("", "")
    stem = Path(str(text)).stem if ("/" in str(text) or "\\" in str(text) or "." in str(text)) else str(text)
    upper = stem.strip().upper()
    # Strip trailing _1, (1), etc. only after checking revision
    part_no = ""
    rev = ""
    for rx in (_RE_PART_NO_12, _RE_PART_NO_10, _RE_PART_NO_GEN):
        m = rx.search(upper)
        if m:
            cand = m.group(1)
            # Avoid pure timestamps like 20260731
            if cand.isdigit():
                continue
            part_no = cand
            tail = upper[m.end():]
            mr = _RE_REV_TOKEN.search(tail)
            if mr:
                rev = mr.group(1).upper()
            break

    if not rev:
        mr = _RE_REV_TOKEN.search(upper)
        if mr:
            rev = mr.group(1).upper()

    return (part_no, rev)


def normalize_revision(raw_rev: str) -> str:
    """Normalize BOM/filename revision strings like 'R00=A01' -> 'R00' or 'A02'."""
    if not raw_rev:
        return ""
    s = str(raw_rev).strip().upper()
    m = _RE_REV_EQ.search(s)
    return m.group(1).upper() if m else s[:12]


def extract_product_code(text: str, *, allow_head_4: bool = True) -> str:
    """Extract product_code (6-char e.g. X00001/M00002 or 4-char e.g. DEMO/MOD1)."""
    if not text:
        return ""
    u = str(text).strip().upper()
    # Reject raw consumables/packaging/standard hardware part prefixes when given a raw part_no
    if re.match(r"^[0-9A-Z]{8,14}$", u) and u[:2] in _NON_PRODUCT_PREFIXES:
        return ""

    m6 = _RE_PROD_6.search(u)
    if m6:
        code = m6.group(1)
        if code[:2] not in _NON_PRODUCT_PREFIXES:
            return code

    m4 = _RE_PROD_4_IN_PNO.search(u)
    if m4:
        code = m4.group(1)
        # Skip raw-material codes like 6S0000001X (6 + S000 + 0001 + X)
        full = m4.group(0).strip("-_ /\\")
        if full[:2] not in _NON_PRODUCT_PREFIXES:
            return code

    if allow_head_4:
        mh = _RE_PROD_4_HEAD.match(u)
        if mh:
            code = mh.group(1)
            # Exclude generic non-product 4-letter directory labels
            if code not in {"MAIL", "TEST", "DATA", "DOCS", "TEMP", "PART", "NONE", "FILE"}:
                return code

    return ""


# =============================================================================
# Structured BOM Hierarchy & Substitute Parser
# =============================================================================

_RE_ITEM_CODE = re.compile(r"^[A-Z]{1,2}\d{1,3}(?:[-.]\d{1,2})?$")
_RE_ASM_TOKEN = re.compile(r"([A-Z]{1,2}\d{1,3}(?:[-.]\d{1,2})?)(\s*\([^)]*\))?")
_RE_SUB_NOTE_BEFORE = re.compile(
    r"([A-Z]{1,2}\d{1,3})\s*(?:之|的)?\s*(?:替代料|替用料|取代料|替代品|替用|替代|取代)",
    re.IGNORECASE,
)
_RE_SUB_NOTE_AFTER = re.compile(
    r"(?:替代料|替用料|取代料|替代|替用|取代)\s*[:：]?\s*([A-Z]{1,2}\d{1,3})",
    re.IGNORECASE,
)
_RE_FRAC_QTY = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*$")
_RE_NUM_QTY = re.compile(r"([+-]?\d+(?:\.\d+)?)")


def parse_qty_and_unit(qty_raw: Any, note: str = "", spec: str = "") -> Tuple[Optional[float], str, str]:
    """Parse raw BOM qty string (including fractions like '2/60') and infer engineering unit."""
    raw = str(qty_raw if qty_raw is not None else "").strip()
    qty_val: Optional[float] = None

    if raw:
        mf = _RE_FRAC_QTY.match(raw)
        if mf:
            num = float(mf.group(1))
            den = float(mf.group(2))
            if den > 0:
                qty_val = round(num / den, 6)
        else:
            mn = _RE_NUM_QTY.search(raw.replace(",", ""))
            if mn:
                try:
                    qty_val = float(mn.group(1))
                except ValueError:
                    qty_val = None

    # Infer unit from note -> qty_raw -> default 'pcs'
    unit = "pcs"
    note_s = str(note or "")
    raw_low = raw.lower()

    # Explicit "單位:g" / "單位g" / "unit: kg"
    m_unit = re.search(
        r"(?:單位|单位|unit)\s*[:：]?\s*(kg|mg|ml|mm|cm|m|g|pcs|pc|set|ea|roll|sheet|張|個|支|條|片)",
        note_s,
        re.IGNORECASE,
    )
    if m_unit:
        u = m_unit.group(1).lower()
        unit = {"pc": "pcs", "ea": "pcs", "個": "pcs", "支": "pcs", "條": "pcs", "片": "pcs", "張": "sheet"}.get(u, u)
    elif re.search(r"\d\s*g\s*/\s*pcs", note_s, re.IGNORECASE) or re.search(r"\b(?:g|gram)\b", raw_low):
        unit = "g"
    elif re.search(r"\b(?:kg)\b", raw_low):
        unit = "kg"
    elif re.search(r"\b(?:mm)\b", raw_low):
        unit = "mm"
    elif re.search(r"\b(?:ml)\b", raw_low):
        unit = "ml"
    elif re.search(r"\b(?:set)\b", raw_low):
        unit = "set"

    return (qty_val, raw, unit)


def parse_assembly_expression(expr: str) -> Tuple[List[str], List[Tuple[str, str]]]:
    """Parse BOM `assembly` column such as 'C1+A1(A2)+A3(A4/A5)(VendorA)+D1'.

    Returns:
        primary_codes: ordered unique primary child item codes (e.g. ['C1', 'A1', 'A3', 'D1'])
        substitute_pairs: list of (primary_code, substitute_code) (e.g. [('A1', 'A2'), ('A3', 'A4'), ('A3', 'A5')])
    """
    if not expr or not str(expr).strip():
        return ([], [])

    s = str(expr).strip()
    # Normalize full-width punctuation
    s = s.replace("（", "(").replace("）", ")").replace("＋", "+").replace("、", ",").replace("，", ",")

    primary_codes: List[str] = []
    seen_primary: Set[str] = set()
    sub_pairs: List[Tuple[str, str]] = []
    seen_sub: Set[Tuple[str, str]] = set()

    # Split on '+' at top level (outside parentheses)
    parts: List[str] = []
    buf: List[str] = []
    depth = 0
    for ch in s:
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "+" and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())

    for part in parts:
        if not part:
            continue
        # Extract leading primary item code
        m_head = re.match(r"^([A-Z]{1,2}\d{1,3}(?:[-.]\d{1,2})?)", part.upper())
        if not m_head:
            continue
        pcode = m_head.group(1).upper()
        if pcode not in seen_primary:
            primary_codes.append(pcode)
            seen_primary.add(pcode)

        # Inspect parenthetical groups after primary code for substitute item codes
        rest = part[m_head.end():]
        for grp in re.findall(r"\(([^)]+)\)", rest):
            for tok in re.split(r"[/,;+\s]+", grp.strip().upper()):
                tok = tok.strip()
                if _RE_ITEM_CODE.match(tok) and tok != pcode:
                    pair = (pcode, tok)
                    if pair not in seen_sub:
                        sub_pairs.append(pair)
                        seen_sub.add(pair)

    return (primary_codes, sub_pairs)


def extract_substitute_target_from_note(note: str, own_item_code: str = "") -> str:
    """Detect substitute target item_code from Chinese BOM notes like 'A7替代料/單位g' or '單位g(A6替用料)'."""
    if not note:
        return ""
    own = (own_item_code or "").strip().upper()
    for rx in (_RE_SUB_NOTE_BEFORE, _RE_SUB_NOTE_AFTER):
        m = rx.search(str(note))
        if m:
            cand = m.group(1).upper()
            if _RE_ITEM_CODE.match(cand) and cand != own:
                return cand
    return ""


def parse_bom_document_hierarchy(record: Dict[str, Any]) -> Dict[str, Any]:
    """Parse one structured BOM record (e.g. from bom_database/index.json) into normalized
    document metadata, parent-child `items`, and lossless `edges`.
    """
    filename = str(record.get("filename") or "").strip()
    product_no_raw = str(record.get("product_no") or "").strip().upper()
    product_no_base, prod_rev_from_no = extract_part_no_and_rev(product_no_raw)
    if not product_no_base:
        product_no_base = product_no_raw
    revision = normalize_revision(str(record.get("revision") or prod_rev_from_no or ""))
    case_name = str(record.get("case") or "").strip()
    family = str(record.get("family") or "").strip().upper() or "UNKNOWN"

    product_code = (
        extract_product_code(product_no_base)
        or extract_product_code(case_name)
        or extract_product_code(filename)
    )

    bom_id = str(record.get("id") or "").strip()
    if not bom_id:
        bom_id = "BOM_" + _stable_hash(product_no_base, revision, filename, length=16)

    sheets = record.get("sheets") or []
    first_sheet = sheets[0] if sheets and isinstance(sheets[0], dict) else {}
    doc_meta = {
        "bom_id": bom_id,
        "filename": filename,
        "product_no": product_no_base,
        "product_code": product_code,
        "revision": revision,
        "family": family,
        "case_name": case_name,
        "source": str(record.get("source") or "").strip(),
        "title": str(first_sheet.get("title") or "").strip(),
        "customer": str(first_sheet.get("customer") or "").strip(),
        "machine": str(first_sheet.get("machine") or "").strip(),
        "doc_no": str(first_sheet.get("doc_no") or "").strip(),
        "is_old": 1 if record.get("old") else 0,
        "is_dup": 1 if record.get("dup") else 0,
        "raw_meta": {
            "checks": record.get("checks"),
            "sheet_count": len(sheets),
            "sheet_names": [str(sh.get("sheet") or "") for sh in sheets if isinstance(sh, dict)],
        },
    }

    items: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []
    global_order = 0

    for sh_idx, sh in enumerate(sheets):
        if not isinstance(sh, dict):
            continue
        sheet_name = str(sh.get("sheet") or f"sheet_{sh_idx}").strip()
        sheet_items: List[Dict[str, Any]] = []
        code_to_item: Dict[str, Dict[str, Any]] = {}

        for sec in sh.get("sections") or []:
            if not isinstance(sec, dict):
                continue
            section_label = str(sec.get("label") or "").strip()
            for row in sec.get("rows") or []:
                if not isinstance(row, dict):
                    continue
                global_order += 1
                item_code = str(row.get("item") or "").strip().upper()
                part_no_raw = str(row.get("part_no") or "").strip().upper()
                part_no_norm, rev_in_pno = extract_part_no_and_rev(part_no_raw)
                if not part_no_norm:
                    part_no_norm = part_no_raw
                rev3d = normalize_revision(str(row.get("rev3d") or ""))
                rev2d = normalize_revision(str(row.get("rev2d") or rev_in_pno or ""))
                assembly = str(row.get("assembly") or "").strip()
                name = str(row.get("name") or "").strip()
                spec = str(row.get("spec") or "").strip()
                note = str(row.get("note") or "").strip()
                supplier = str(row.get("supplier") or "").strip()
                qty_val, qty_raw, unit = parse_qty_and_unit(row.get("qty"), note=note, spec=spec)

                item_id = f"{bom_id}__S{sh_idx:02d}_R{global_order:04d}"
                rec_item: Dict[str, Any] = {
                    "item_id": item_id,
                    "bom_id": bom_id,
                    "parent_item_id": None,
                    "level": 0,
                    "row_order": global_order,
                    "sheet_name": sheet_name,
                    "section_label": section_label,
                    "item_code": item_code,
                    "assembly": assembly,
                    "part_no": part_no_raw,
                    "part_no_norm": part_no_norm,
                    "rev3d": rev3d,
                    "rev2d": rev2d,
                    "name": name,
                    "spec": spec,
                    "qty": qty_val,
                    "qty_raw": qty_raw,
                    "unit": unit,
                    "supplier": supplier,
                    "substitute_group": "",
                    "is_substitute": 0,
                    "note": note,
                }
                sheet_items.append(rec_item)
                if item_code and item_code not in code_to_item:
                    code_to_item[item_code] = rec_item

        if not sheet_items:
            continue

        # Pass 1: Detect substitutes from note column AND assembly expressions
        sub_of_map: Dict[str, str] = {}  # child_item_code -> primary_item_code
        parent_children: Dict[str, List[Tuple[str, bool, str]]] = defaultdict(list)  # parent_id -> [(child_id, is_sub, sub_of_code)]
        in_degree: Counter[str] = Counter()

        for it in sheet_items:
            sub_target = extract_substitute_target_from_note(it["note"], it["item_code"])
            if sub_target and sub_target in code_to_item and it["item_code"]:
                sub_of_map[it["item_code"]] = sub_target

            if it["assembly"]:
                primaries, sub_pairs = parse_assembly_expression(it["assembly"])
                for pcode in primaries:
                    child = code_to_item.get(pcode)
                    if child and child["item_id"] != it["item_id"]:
                        parent_children[it["item_id"]].append((child["item_id"], False, ""))
                        in_degree[child["item_id"]] += 1
                for pcode, scode in sub_pairs:
                    if scode in code_to_item and pcode in code_to_item:
                        sub_of_map.setdefault(scode, pcode)
                        sub_child = code_to_item[scode]
                        if sub_child["item_id"] != it["item_id"]:
                            parent_children[it["item_id"]].append((sub_child["item_id"], True, pcode))
                            in_degree[sub_child["item_id"]] += 1

        # Stamp substitute_group & is_substitute on both primary and substitute rows
        for scode, pcode in sub_of_map.items():
            # Follow chain if needed (avoid cycles)
            root_grp = pcode
            seen_chain = {scode}
            while root_grp in sub_of_map and root_grp not in seen_chain:
                seen_chain.add(root_grp)
                root_grp = sub_of_map[root_grp]
            if scode in code_to_item:
                code_to_item[scode]["substitute_group"] = root_grp
                code_to_item[scode]["is_substitute"] = 1
            if root_grp in code_to_item and not code_to_item[root_grp]["substitute_group"]:
                code_to_item[root_grp]["substitute_group"] = root_grp

        # Pass 2: Pick root item for this sheet
        id_to_item = {it["item_id"]: it for it in sheet_items}
        root_item: Optional[Dict[str, Any]] = None

        # Priority 1: exact match to BOM product_no (prefer row with assembly formula)
        prod_matches = [
            it for it in sheet_items
            if product_no_base and it["part_no_norm"] == product_no_base
        ]
        if prod_matches:
            prod_matches.sort(
                key=lambda x: (
                    1 if x["assembly"] else 0,
                    1 if x["item_id"] in parent_children else 0,
                    x["row_order"],
                ),
                reverse=True,
            )
            root_item = prod_matches[0]
        else:
            # Priority 2: assembly row with in_degree == 0 (prefer last D-series row)
            top_asms = [
                it for it in sheet_items
                if it["item_id"] in parent_children and in_degree[it["item_id"]] == 0
            ]
            if top_asms:
                top_asms.sort(
                    key=lambda x: (
                        1 if x["item_code"].startswith("D") else 0,
                        len(parent_children.get(x["item_id"], [])),
                        x["row_order"],
                    ),
                    reverse=True,
                )
                root_item = top_asms[0]

        # Pass 3: BFS from root (and any remaining top-level assemblies) to set level & primary parent_item_id
        assigned: Set[str] = set()
        queue: List[Tuple[str, Optional[str], int]] = []
        if root_item is not None:
            queue.append((root_item["item_id"], None, 0))
            assigned.add(root_item["item_id"])

        # Also enqueue any other disconnected root assemblies at level 0 (or level 1 under root)
        for it in sheet_items:
            if it["item_id"] in assigned:
                continue
            if it["item_id"] in parent_children and in_degree[it["item_id"]] == 0:
                if root_item is not None:
                    queue.append((it["item_id"], root_item["item_id"], 1))
                else:
                    queue.append((it["item_id"], None, 0))
                assigned.add(it["item_id"])

        head = 0
        while head < len(queue):
            cur_id, par_id, lvl = queue[head]
            head += 1
            cur_item = id_to_item[cur_id]
            cur_item["parent_item_id"] = par_id
            cur_item["level"] = lvl

            for child_id, is_sub_ref, sub_of_code in parent_children.get(cur_id, []):
                edge_id = "EDGE_" + _stable_hash(bom_id, cur_id, child_id, sub_of_code, length=16)
                edges.append(
                    {
                        "edge_id": edge_id,
                        "bom_id": bom_id,
                        "parent_item_id": cur_id,
                        "child_item_id": child_id,
                        "child_item_code": id_to_item[child_id]["item_code"],
                        "is_substitute_ref": 1 if is_sub_ref else 0,
                        "substitute_of_code": sub_of_code,
                    }
                )
                if child_id not in assigned:
                    assigned.add(child_id)
                    queue.append((child_id, cur_id, lvl + 1))

        # Pass 4: Attach substitutes that weren't explicitly named inside an assembly formula to their primary's parent
        for it in sheet_items:
            if it["item_id"] in assigned:
                continue
            if it["is_substitute"] and it["substitute_group"] in code_to_item:
                prim = code_to_item[it["substitute_group"]]
                if prim["item_id"] in assigned:
                    it["parent_item_id"] = prim["parent_item_id"]
                    it["level"] = prim["level"]
                    assigned.add(it["item_id"])

        # Pass 5: Attach remaining unreferenced items (e.g. packaging E*, consumables B*) under root at level 1
        for it in sheet_items:
            if it["item_id"] in assigned:
                continue
            if root_item is not None and it["item_id"] != root_item["item_id"]:
                it["parent_item_id"] = root_item["item_id"]
                it["level"] = 1
            else:
                it["parent_item_id"] = None
                it["level"] = 0
            assigned.add(it["item_id"])

        items.extend(sheet_items)

    # Deduplicate edges by edge_id while preserving order
    unique_edges: List[Dict[str, Any]] = []
    seen_e: Set[str] = set()
    for e in edges:
        if e["edge_id"] not in seen_e:
            seen_e.add(e["edge_id"])
            unique_edges.append(e)

    doc_meta["n_rows"] = len(items)
    return {"document": doc_meta, "items": items, "edges": unique_edges}


# =============================================================================
# Full Per-Item Engineering Notes Parser (DXF -> drawing_notes_items)
# =============================================================================

_RE_UNICODE_ESC = re.compile(r"\\U\+([0-9A-Fa-f]{4})")
_RE_NOTE_HEADER = re.compile(
    r"^\s*(?:NOTES?|PS|REMARKS?|SPEC(?:IFICATION)?S?|備\s*註|备\s*注|註\s*記|注\s*意\s*事\s*項|技\s*術\s*要\s*求|說\s*明)\s*[:：]?\s*",
    re.IGNORECASE,
)
_RE_ITEM_PREFIX = re.compile(
    r"^\s*(?:(\d{1,2})\s*[\.、\)）]|[\(（](\d{1,2})[\)）]|([A-Z])\s*[\.、\)）]|[•●▪◆◇★☆\-])\s*(.+)$"
)
_RE_BOILERPLATE_SKIP = re.compile(
    r"(?:PROPRIETARY|CONFIDENTIAL|DO\s+NOT\s+SCALE|ALL\s+RIGHTS\s+RESERVED|PROPERTY\s+OF\s+[A-Z0-9 .&-]+|"
    r"UNLESS\s+OTHERWISE\s+SPECIFIED\s+DIMENSIONS\s+ARE\s+IN\s+MILLIMETERS?\s*$|"
    r"THIRD\s+ANGLE\s+PROJECTION|DRAWN\s+BY|CHECKED\s+BY|APPROVED\s+BY|ECN\s+NO|REV\.\s*HISTORY)",
    re.IGNORECASE,
)
_RE_HAS_NUMERIC_SPEC = re.compile(
    r"(?:±|\+/-|\+\d|\-\d|\d+(?:\.\d+)?\s*(?:mm|um|μm|°|deg|HRC|HV|HB|Ra|Rz|N|kg|kgf|gf|g|MPa|kPa|psi|bar|V|mA|A|Ω|ohm|MΩ|Hz|kHz|rpm|Sec|min|hrs?|%|℃|°C)|ISO\s*\d+|G\d+(?:\.\d+)?|CPK\s*[≥>=]+\s*\d)",
    re.IGNORECASE,
)
_RE_INTERNAL_SPEC_DOC = re.compile(
    r"(?<![A-Za-z0-9])#?(?:[A-Z]{2,4}\d?-\d{2,3}-\d{2,4}|(?:FQ|QP|WI|QR|GP|SOP|SPEC)\d{0,2}-\d{2,4})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RE_PART_NO_IN_NOTE = re.compile(
    r"(?<![A-Za-z0-9])[0-9][A-Z][A-Z0-9]{7,12}(?:-[A-Z]\d{2})?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RE_EN_COMPANY_CORP = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9.&-]{2,20}\s+(?:TECH\.?\s*)?(?:CO\.?,?\s*LTD\.?|CORP\.?|INC\.?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RE_EN_COMPANY_BEFORE_SPEC = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z]{2,18}(?=\s+<COMPANY_SPEC>)"
)
_RE_EN_COMPANY_AFTER_ZH = re.compile(
    r"(?:(?<=符合)|(?<=依)|(?<=及)|(?<=照)|(?<=按))\s*[A-Za-z][A-Za-z]{3,18}(?=\s*(?:之|規範|標準|規定|公司))"
)
_RE_ZH_COMPANY_NAME = re.compile(
    r"(?:(?<=符合)|(?<=依)|(?<=及)|(?<=照)|(?<=按)|(?<=由)|(?<=經))[\u4e00-\u9fff]{2,4}(?:科技)?(?:股份)?(?:有限)?公司"
)
_RE_ZH_TECH_CORP = re.compile(r"[\u4e00-\u9fff]{2,4}科技(?:股份)?(?:有限)?公司")

# Ordered note taxonomy rules (first strong match wins; multi-keyword precision)
_NOTE_CATEGORY_RULES: List[Tuple[str, Tuple[str, ...]]] = [
    (
        "ROHS_COMPLIANCE",
        (
            "rohs", "無鹵", "无卤", "halogen", "reach", "hf", "環保", "环保",
            "禁用物質", "有害物質", "環境管理物質", "gp規範", "綠色產品", "環保規範",
        ),
    ),
    (
        "BALANCING_DYNAMIC",
        (
            "動平衡", "动平衡", "iso 1940", "iso1940", "g6.3", "g2.5", "平衡質量", "不平衡量",
            "平衡轉速", "補土", "平衡膠", "偏心量",
        ),
    ),
    (
        "INSULATION_HIPOT_ELECTRICAL",
        (
            "絕緣", "绝缘", "耐壓測試", "耐压测试", "hipot", "dc 500v", "ac 500v", "ac600v",
            "mω", "歐姆", "欧姆", "阻抗", "耐電壓", "電氣", "导通", "導通", "馬達極性", "pwm",
        ),
    ),
    (
        "THERMAL_SOLDER_BRAZING",
        (
            "錫焊", "錫銲", "锡焊", "釺焊", "钎焊", "焊接", "回流焊", "reflow", "solder",
            "氣密", "气密", "測漏", "测漏", "檢漏", "检漏", "氦檢", "漏率", "保壓", "水壓",
            "壓力測試", "耐壓", "熱阻", "導熱", "真空", "充液", "燒結", "烧结", "熱管", "均溫",
            "冷板", "水冷", "leak", "helium", "pressure test", "brazing",
        ),
    ),
    (
        "PRESS_FIT_STRENGTH",
        (
            "拔出強度", "拔出力", "推力", "拉力", "扭力", "扭矩", "壓合", "压合", "鉚合", "铆合",
            "結合力", "破壞力", "緊配", "過盈", "pull", "push force", "torque", "press fit", "rivet",
        ),
    ),
    (
        "CPK_FAI_CRITICAL",
        (
            "cpk", "fai", "主要尺寸", "關鍵尺寸", "关键尺寸", "重點尺寸", "重点尺寸",
            "管制尺寸", "檢驗尺寸", "重要尺寸", "spc", "ctq", "critical dimension", "key dimension",
        ),
    ),
    (
        "GENERAL_TOLERANCE",
        (
            "未註明公差", "未注明公差", "未標示公差", "未标示公差", "一般公差", "未註公差",
            "未注公差", "未標公差", "未註明倒角", "未注明倒角", "未註明r角", "未註明圓角",
            "iso 2768", "iso2768", "din 7168", "jis b 0405", "general tolerance", "unspecified tolerance",
            "unless otherwise specified", "角度公差",
        ),
    ),
    (
        "DRAFT_MOLD_INJECTION",
        (
            "拔模", "脫模", "脱模", "縮水", "缩水", "頂針", "顶针", "澆口", "浇口", "分模線", "分模线",
            "熔接線", "结合线", "披鋒", "披锋", "流痕", "氣泡", "射出", "注塑", "模號", "穴號", "模穴",
            "draft angle", "ejector", "gate", "parting line", "flash", "sink mark", "mold",
        ),
    ),
    (
        "FLATNESS_WARPAGE_GDNT",
        (
            "平面度", "翹曲", "翘曲", "變形", "变形", "同軸度", "同轴度", "同心度", "垂直度",
            "平行度", "真圓度", "圓柱度", "跳動", "偏擺", "偏摆", "輪廓度", "位置度",
            "flatness", "warpage", "concentricity", "perpendicularity", "parallelism", "runout",
            "基準面", "基準軸", "datum",
        ),
    ),
    (
        "DEBURR_SHARP_EDGE",
        (
            "毛邊", "毛边", "毛刺", "銳角", "锐角", "去毛", "除毛", "倒鈍", "倒钝", "刮傷", "刮伤",
            "壓傷", "压伤", "碰傷", "碰伤", "劃傷", "划伤", "毛頭", "利邊", "不可有裂紋", "外觀",
            "deburr", "burr", "sharp edge", "scratch", "dent", "cosmetic",
        ),
    ),
    (
        "SURFACE_FINISH_TREATMENT",
        (
            "表面處理", "表面处理", "電鍍", "电镀", "鍍鎳", "镀镍", "鍍鋅", "镀锌", "鍍錫", "鍍金",
            "陽極", "阳极", "噴漆", "喷漆", "烤漆", "鈍化", "钝化", "染黑", "發黑", "防鏽", "防锈",
            "防氧化", "抗氧化", "咬花", "噴砂", "喷砂", "拋光", "拉絲", "粗糙度", "表面粗度",
            "plating", "nickel", "anodiz", "passivat", "coating", "painting", "finish", "ra ", "ra=", "ra≤",
            "鹽霧", "盐雾", "salt spray", "附著力", "百格",
        ),
    ),
    (
        "HEAT_TREATMENT_HARDNESS",
        (
            "熱處理", "热处理", "調質", "淬火", "回火", "滲碳", "氮化", "硬度", "hrc", "hv", "hb",
            "heat treatment", "hardness", "quench", "temper", "anneal",
        ),
    ),
    (
        "MATERIAL_SPEC",
        (
            "材質", "材质", "材料", "料厚", "板厚", "material", "steel", "aluminum", "copper",
            "brass", "sus", "secc", "spcc", "adc12", "pbt", "pa66", "lcp", "c1100", "c1020", "al6061", "al5052",
        ),
    ),
    (
        "MARKING_LOT_LABEL",
        (
            "刻字", "雷雕", "雷射", "激光", "打標", "印字", "絲印", "網印", "印刷", "批號", "日期碼",
            "date code", "lot", "marking", "laser", "logo", "商標", "條碼", "barcode", "qr code",
            "ul", "防火等級", "94v-0", "v-0",
        ),
    ),
    (
        "CLEANLINESS_PACKAGING",
        (
            "清潔", "清洁", "清洗", "無油", "无油", "油污", "油漬", "異物", "灰塵", "防靜電", "esd",
            "包裝", "包装", "防潮", "乾燥", "clean", "oil free", "degrease", "packing", "package",
        ),
    ),
]


def _decode_dxf_mtext_preserve_newlines(raw: str) -> str:
    """Clean AutoCAD/Creo MTEXT escape codes while preserving paragraph breaks as newlines."""
    if not raw:
        return ""
    s = str(raw)
    # Decode \U+XXXX unicode escapes
    s = _RE_UNICODE_ESC.sub(lambda m: chr(int(m.group(1), 16)), s)
    # Strip AutoCAD paragraph formatting (\pxt...;, \pxq...;, \pt...;, \pi...;) BEFORE newline expansion
    s = re.sub(r"\\p[^;]*;", "\n", s)
    # Preserve explicit paragraph breaks (\P) and linebreaks
    s = s.replace("\\P", "\n").replace("\r\n", "\n").replace("\r", "\n")
    # Convert AutoCAD %% symbols
    s = re.sub(r"%%[cC]", "Ø", s)
    s = re.sub(r"%%[dD]", "°", s)
    s = re.sub(r"%%[pP]", "±", s)
    # Strip formatting codes
    s = re.sub(r"\\[fF][^;]*;", "", s)
    s = re.sub(r"\\[HhWwQqTtAaCc][^;]*;", "", s)
    s = re.sub(r"\\S([^;]*);", lambda m: m.group(1).replace("^", "/").strip(), s)
    s = re.sub(r"\\[LlOoKk]", "", s)
    s = s.replace("\\~", " ").replace("{", "").replace("}", "")
    # Normalize spaces per line without destroying line breaks
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def classify_note_category(text: str) -> str:
    """Classify an engineering note item into canonical engineering note taxonomy."""
    low = (text or "").lower()
    if not low.strip():
        return "OTHER_ENGINEERING_NOTE"
    for cat, keywords in _NOTE_CATEGORY_RULES:
        if any(k in low for k in keywords):
            return cat
    return "OTHER_ENGINEERING_NOTE"


def _collect_redact_terms(extra_redact_terms: Optional[Sequence[str]] = None) -> List[str]:
    """Collect optional runtime redaction terms from argument + `V4_REDACT_TERMS` env var."""
    terms: List[str] = []
    env_val = os.environ.get("V4_REDACT_TERMS", "").strip()
    if env_val:
        terms.extend(t.strip() for t in re.split(r"[,;\n]+", env_val) if t.strip())
    if extra_redact_terms:
        terms.extend(str(t).strip() for t in extra_redact_terms if str(t).strip())
    # Deduplicate longest-first so longer phrases redact before substrings
    seen: Set[str] = set()
    ordered: List[str] = []
    for t in sorted(terms, key=lambda x: (-len(x), x.lower())):
        k = t.lower()
        if k not in seen:
            seen.add(k)
            ordered.append(t)
    return ordered


def redact_sensitive_note_text(
    text: str,
    *,
    extra_redact_terms: Optional[Sequence[str]] = None,
) -> str:
    """Redact company names, internal spec document IDs, part numbers, file paths, and emails."""
    s = str(text or "")
    if not s:
        return ""
    s = re.sub(r"[A-Za-z]:\\[^\s]+", "<PATH>", s)
    s = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "<EMAIL>", s)
    # Redact 10-12 char alphanumeric part numbers (works even when adjacent to CJK characters)
    s = _RE_PART_NO_IN_NOTE.sub("<PART_NO>", s)
    # Redact internal quality/engineering spec IDs (e.g. #XX-00-000, FQ0-000)
    s = _RE_INTERNAL_SPEC_DOC.sub("<COMPANY_SPEC>", s)
    # Redact English/Chinese company names via structural patterns
    s = _RE_EN_COMPANY_CORP.sub("<COMPANY>", s)
    s = _RE_EN_COMPANY_BEFORE_SPEC.sub("<COMPANY>", s)
    s = _RE_EN_COMPANY_AFTER_ZH.sub("<COMPANY>", s)
    s = _RE_ZH_TECH_CORP.sub("<COMPANY>", s)
    s = _RE_ZH_COMPANY_NAME.sub("<COMPANY>", s)
    # Apply optional runtime redaction terms (e.g. local customer/company/vendor list via env var)
    for term in _collect_redact_terms(extra_redact_terms):
        if re.fullmatch(r"[A-Za-z0-9_]+", term):
            s = re.sub(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", "<COMPANY>", s, flags=re.IGNORECASE)
        else:
            s = re.sub(re.escape(term), "<COMPANY>", s, flags=re.IGNORECASE)
    # Collapse repeated adjacent <COMPANY> tags
    s = re.sub(r"(?:<COMPANY>\s*){2,}", "<COMPANY> ", s)
    return re.sub(r"\s+", " ", s).strip()


def canonicalize_note_text(
    text: str,
    *,
    extra_redact_terms: Optional[Sequence[str]] = None,
) -> str:
    """Normalize and redact a cleaned note text into a canonical template for frequency counting."""
    s = (text or "").strip()
    if not s:
        return ""
    # Strip leading numbering if any remains
    s = re.sub(r"^\s*(?:\d{1,2}\s*[\.、\)）]|[\(（]\d{1,2}[\)）])\s*", "", s)
    # Normalize punctuation & whitespace
    s = s.replace("：", ":").replace("，", ",").replace("。", ".").replace("；", ";")
    s = s.replace("（", "(").replace("）", ")").replace("≧", "≥").replace("≦", "≤")
    s = re.sub(r"\s+", " ", s).strip()
    # Redact company names, internal spec IDs, and part numbers
    s = redact_sensitive_note_text(s, extra_redact_terms=extra_redact_terms)
    # Keep public international standards (RoHS2.0, ISO 1940, ISO 2768, G6.3, 94V-0, Ra0.8) intact;
    # normalize standalone physical dimensions/tolerances for cross-drawing grouping
    s = re.sub(r"(?<![A-Za-z0-9#\-])\d+(?:\.\d+)?(?=\s*(?:mm|um|μm|°|℃|°C|kg|kgf|gf|g|N|MPa|kPa|psi|bar|Sec|min|hr|hrs)\b)", "<N>", s, flags=re.IGNORECASE)
    s = re.sub(r"(?:±|\+/-)\s*\d+(?:\.\d+)?", "±<TOL>", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:240]


def sanitize_note_example(
    text: str,
    *,
    extra_redact_terms: Optional[Sequence[str]] = None,
) -> str:
    """Sanitize a note string before exporting to stats JSON (redact company/spec/part/paths/emails)."""
    return redact_sensitive_note_text(text, extra_redact_terms=extra_redact_terms)[:220]


def _split_note_block_into_items(block_text: str) -> List[Tuple[str, str]]:
    """Split a cleaned multi-line note block into [(item_label, item_text), ...]."""
    if not block_text or not block_text.strip():
        return []

    lines = [ln.strip() for ln in block_text.split("\n") if ln.strip()]
    if not lines:
        return []

    # Strip header line if it is ONLY 'NOTES:' / 'PS:' / '備註:'
    cleaned_lines: List[str] = []
    for idx, ln in enumerate(lines):
        if idx == 0:
            rem = _RE_NOTE_HEADER.sub("", ln).strip()
            if not rem:
                continue
            cleaned_lines.append(rem)
        else:
            cleaned_lines.append(ln)

    if not cleaned_lines:
        return []

    items: List[Tuple[str, str]] = []
    cur_label = ""
    cur_parts: List[str] = []

    for ln in cleaned_lines:
        # Handle inline numbered items like "1. foo  2. bar" on one line if separated clearly
        sub_segments = re.split(r"(?<=\s)(?=\d{1,2}\.\s*[^\d\s])", ln)
        for seg in sub_segments:
            seg = seg.strip()
            if not seg:
                continue
            m = _RE_ITEM_PREFIX.match(seg)
            if m:
                if cur_parts:
                    items.append((cur_label, " ".join(cur_parts).strip()))
                lbl = m.group(1) or m.group(2) or m.group(3) or "•"
                body = m.group(4).strip()
                cur_label = lbl
                cur_parts = [body] if body else []
            elif cur_label.isdigit():
                expected_next = str(int(cur_label) + 1)
                m_seq = re.match(
                    rf"^{re.escape(expected_next)}"
                    r"(?!\s*(?:mm|cm|um|µm|μm|kg|kgf|gf|g\b|w\b|v\b|a\b|hz|pcs|sec|min|hr|°|℃|%|/|x|×|\*|\.\d|\d))"
                    r"(?:\s+|(?=[\u4e00-\u9fff]))(.+)$",
                    seg,
                    re.IGNORECASE,
                )
                if m_seq:
                    if cur_parts:
                        items.append((cur_label, " ".join(cur_parts).strip()))
                    cur_label = expected_next
                    cur_parts = [m_seq.group(1).strip()]
                elif cur_parts:
                    cur_parts.append(seg)
                else:
                    cur_label = "1"
                    cur_parts = [seg]
            else:
                if cur_parts:
                    cur_parts.append(seg)
                else:
                    cur_label = "1"
                    cur_parts = [seg]

    if cur_parts:
        items.append((cur_label, " ".join(cur_parts).strip()))

    # Filter junk / pure numbers / boilerplate
    out: List[Tuple[str, str]] = []
    for lbl, txt in items:
        t = txt.strip()
        if len(t) < 3:
            continue
        if re.match(r"^[\d.\s:/+\-*×xΦØ±°()%]+$", t):
            continue
        if _RE_BOILERPLATE_SKIP.search(t):
            continue
        out.append((lbl, t))
    return out


def _looks_like_note_block(clean_text: str) -> bool:
    """Determine whether a modelspace MTEXT/TEXT block represents engineering Notes."""
    if not clean_text or len(clean_text.strip()) < 4:
        return False
    if _RE_BOILERPLATE_SKIP.search(clean_text):
        return False
    if _RE_NOTE_HEADER.match(clean_text):
        return True
    # Multi-line numbered block (e.g. "1. ...\n2. ...")
    if "\n" in clean_text and re.search(r"(?:^|\n)\s*1\s*[\.、\)）]", clean_text) and re.search(
        r"(?:^|\n)\s*2\s*[\.、\)）]", clean_text
    ):
        return True
    # Single-line explicit engineering note keyword (avoid short dimension callouts like "Ø3.0")
    low = clean_text.lower()
    strong_cues = (
        "rohs", "無鹵", "无卤", "未註明公差", "未注明公差", "一般公差", "iso 2768",
        "iso 1940", "動平衡", "动平衡", "毛邊", "毛刺", "拔模", "表面處理", "熱處理", "絕緣",
        "耐壓測試", "氣密", "測漏", "拔出強度", "關鍵尺寸", "主要尺寸", "cpk", "fai", "鹽霧",
    )
    if len(clean_text) >= 8 and (any(c in low for c in strong_cues) or _RE_INTERNAL_SPEC_DOC.search(clean_text)):
        return True
    return False


def extract_dxf_notes_items(
    dxf_path: Optional[str | Path] = None,
    *,
    doc: Any = None,
) -> List[Dict[str, Any]]:
    """Extract all structured per-item engineering Notes from a DXF file or open ezdxf document."""
    if doc is None:
        if not dxf_path:
            return []
        import ezdxf

        doc = ezdxf.readfile(str(dxf_path))

    msp = doc.modelspace()
    mtext_blocks: List[Dict[str, Any]] = []
    text_entities: List[Dict[str, Any]] = []

    for e in msp:
        etype = e.dxftype()
        if etype == "MTEXT":
            raw = str(e.text if hasattr(e, "text") else getattr(e.dxf, "text", "") or "")
            if not raw.strip():
                continue
            clean = _decode_dxf_mtext_preserve_newlines(raw)
            if not _looks_like_note_block(clean):
                continue
            pt = getattr(e.dxf, "insert", None)
            x = float(pt.x) if pt is not None else 0.0
            y = float(pt.y) if pt is not None else 0.0
            mtext_blocks.append({"raw": raw, "clean": clean, "x": x, "y": y, "etype": "MTEXT"})
        elif etype == "TEXT":
            raw = str(getattr(e.dxf, "text", "") or "")
            if not raw.strip():
                continue
            clean = _decode_dxf_mtext_preserve_newlines(raw)
            pt = getattr(e.dxf, "insert", None)
            x = float(pt.x) if pt is not None else 0.0
            y = float(pt.y) if pt is not None else 0.0
            h = float(getattr(e.dxf, "height", 2.5) or 2.5)
            text_entities.append({"raw": raw, "clean": clean, "x": x, "y": y, "h": h, "etype": "TEXT"})

    # Cluster single-line TEXT entities starting from NOTE:/NOTES:/PS:/備註: headers
    clustered_text_blocks: List[Dict[str, Any]] = []
    used_text_idx: Set[int] = set()

    # Sort top-to-bottom (-y), left-to-right (x)
    indexed_texts = sorted(enumerate(text_entities), key=lambda kv: (-kv[1]["y"], kv[1]["x"]))
    for orig_i, te in indexed_texts:
        if orig_i in used_text_idx:
            continue
        if _RE_NOTE_HEADER.match(te["clean"]):
            used_text_idx.add(orig_i)
            cluster = [te]
            anchor_x = te["x"]
            cur_y = te["y"]
            line_h = max(2.0, te["h"])
            max_dx = max(40.0, line_h * 18.0)
            max_dy_step = max(12.0, line_h * 4.5)

            for cand_i, cand in indexed_texts:
                if cand_i in used_text_idx:
                    continue
                if cand["y"] > cur_y + line_h * 0.6:
                    continue
                dy = cur_y - cand["y"]
                if dy > max_dy_step:
                    continue
                if abs(cand["x"] - anchor_x) <= max_dx:
                    # Avoid grabbing dimension numbers or title block labels
                    if re.match(r"^[\d.\s:/+\-*×xΦØ±°()%]+$", cand["clean"]):
                        continue
                    if _RE_BOILERPLATE_SKIP.search(cand["clean"]):
                        continue
                    cluster.append(cand)
                    used_text_idx.add(cand_i)
                    cur_y = min(cur_y, cand["y"])

            raw_joined = "\n".join(c["raw"] for c in cluster)
            clean_joined = "\n".join(c["clean"] for c in cluster)
            clustered_text_blocks.append(
                {
                    "raw": raw_joined,
                    "clean": clean_joined,
                    "x": te["x"],
                    "y": te["y"],
                    "etype": "TEXT_CLUSTER",
                }
            )

    # Also capture standalone TEXT entities with strong engineering note cues not in a cluster
    for orig_i, te in indexed_texts:
        if orig_i in used_text_idx:
            continue
        if _looks_like_note_block(te["clean"]):
            clustered_text_blocks.append(
                {
                    "raw": te["raw"],
                    "clean": te["clean"],
                    "x": te["x"],
                    "y": te["y"],
                    "etype": "TEXT",
                }
            )

    all_blocks = mtext_blocks + clustered_text_blocks
    # Deterministic spatial order: top-to-bottom, left-to-right
    all_blocks.sort(key=lambda b: (-round(b["y"], 1), round(b["x"], 1)))

    results: List[Dict[str, Any]] = []
    seen_clean: Set[str] = set()
    item_counter = 0

    for blk in all_blocks:
        split_items = _split_note_block_into_items(blk["clean"])
        for lbl, item_text in split_items:
            dedup_key = re.sub(r"\s+", " ", item_text.lower()).strip()
            if dedup_key in seen_clean:
                continue
            seen_clean.add(dedup_key)
            item_counter += 1
            cat = classify_note_category(item_text)
            canon = canonicalize_note_text(item_text)
            has_num = 1 if _RE_HAS_NUMERIC_SPEC.search(item_text) else 0
            results.append(
                {
                    "item_index": item_counter,
                    "item_label": str(lbl),
                    "raw_text": blk["raw"][:2000],
                    "clean_text": item_text[:1000],
                    "canonical_text": canon,
                    "note_category": cat,
                    "has_numeric_spec": has_num,
                    "source_entity_type": blk["etype"],
                    "pos_x": round(float(blk["x"]), 3),
                    "pos_y": round(float(blk["y"]), 3),
                }
            )

    return results


# =============================================================================
# SQLite Store for BOMs + Full Notes + Atomic Batch Rollback
# =============================================================================

class BomAndNotesStoreV4:
    """SQLite extension over HistoricalToleranceStoreV3 for structured BOMs & full per-item Notes."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.hist_store = HistoricalToleranceStoreV3(self.db_path)
        self._init_v4_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _is_v4_schema_ready_readonly(self) -> bool:
        try:
            if not self.db_path.is_file() or self.db_path.stat().st_size == 0:
                return False
            uri = f"file:{self.db_path.resolve().as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
            try:
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                return {
                    "bom_documents",
                    "bom_items",
                    "bom_assembly_edges",
                    "bom_drawing_links",
                    "drawing_notes_items",
                }.issubset(tables)
            finally:
                conn.close()
        except Exception:
            return False

    def _init_v4_schema(self) -> None:
        if self._is_v4_schema_ready_readonly():
            return
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS bom_documents (
                    bom_id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL DEFAULT '',
                    product_no TEXT NOT NULL DEFAULT '',
                    product_code TEXT NOT NULL DEFAULT '',
                    revision TEXT NOT NULL DEFAULT '',
                    family TEXT NOT NULL DEFAULT 'UNKNOWN',
                    case_name TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    customer TEXT NOT NULL DEFAULT '',
                    machine TEXT NOT NULL DEFAULT '',
                    doc_no TEXT NOT NULL DEFAULT '',
                    n_rows INTEGER NOT NULL DEFAULT 0,
                    is_old INTEGER NOT NULL DEFAULT 0,
                    is_dup INTEGER NOT NULL DEFAULT 0,
                    is_blind_holdout INTEGER NOT NULL DEFAULT 0,
                    file_sha256 TEXT NOT NULL DEFAULT '',
                    batch_id TEXT NOT NULL,
                    imported_at TEXT NOT NULL,
                    raw_meta_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS bom_items (
                    item_id TEXT PRIMARY KEY,
                    bom_id TEXT NOT NULL,
                    parent_item_id TEXT,
                    level INTEGER NOT NULL DEFAULT 0,
                    row_order INTEGER NOT NULL DEFAULT 0,
                    sheet_name TEXT NOT NULL DEFAULT '',
                    section_label TEXT NOT NULL DEFAULT '',
                    item_code TEXT NOT NULL DEFAULT '',
                    assembly TEXT NOT NULL DEFAULT '',
                    part_no TEXT NOT NULL DEFAULT '',
                    part_no_norm TEXT NOT NULL DEFAULT '',
                    rev3d TEXT NOT NULL DEFAULT '',
                    rev2d TEXT NOT NULL DEFAULT '',
                    name TEXT NOT NULL DEFAULT '',
                    spec TEXT NOT NULL DEFAULT '',
                    qty REAL,
                    qty_raw TEXT NOT NULL DEFAULT '',
                    unit TEXT NOT NULL DEFAULT 'pcs',
                    supplier TEXT NOT NULL DEFAULT '',
                    substitute_group TEXT NOT NULL DEFAULT '',
                    is_substitute INTEGER NOT NULL DEFAULT 0,
                    note TEXT NOT NULL DEFAULT '',
                    is_blind_holdout INTEGER NOT NULL DEFAULT 0,
                    batch_id TEXT NOT NULL,
                    FOREIGN KEY (bom_id) REFERENCES bom_documents(bom_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS bom_assembly_edges (
                    edge_id TEXT PRIMARY KEY,
                    bom_id TEXT NOT NULL,
                    parent_item_id TEXT NOT NULL,
                    child_item_id TEXT NOT NULL,
                    child_item_code TEXT NOT NULL DEFAULT '',
                    is_substitute_ref INTEGER NOT NULL DEFAULT 0,
                    substitute_of_code TEXT NOT NULL DEFAULT '',
                    batch_id TEXT NOT NULL,
                    FOREIGN KEY (bom_id) REFERENCES bom_documents(bom_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS bom_drawing_links (
                    link_id TEXT PRIMARY KEY,
                    bom_id TEXT NOT NULL,
                    item_id TEXT,
                    drawing_file TEXT NOT NULL,
                    part_no TEXT NOT NULL DEFAULT '',
                    match_basis TEXT NOT NULL DEFAULT 'PART_NO_ANY_REV',
                    rev_match INTEGER NOT NULL DEFAULT 0,
                    is_blind_holdout INTEGER NOT NULL DEFAULT 0,
                    batch_id TEXT NOT NULL,
                    FOREIGN KEY (bom_id) REFERENCES bom_documents(bom_id) ON DELETE CASCADE,
                    FOREIGN KEY (drawing_file) REFERENCES drawings(drawing_file) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS drawing_notes_items (
                    note_item_id TEXT PRIMARY KEY,
                    drawing_file TEXT NOT NULL,
                    item_index INTEGER NOT NULL,
                    item_label TEXT NOT NULL DEFAULT '',
                    raw_text TEXT NOT NULL DEFAULT '',
                    clean_text TEXT NOT NULL DEFAULT '',
                    canonical_text TEXT NOT NULL DEFAULT '',
                    note_category TEXT NOT NULL DEFAULT 'OTHER_ENGINEERING_NOTE',
                    has_numeric_spec INTEGER NOT NULL DEFAULT 0,
                    source_entity_type TEXT NOT NULL DEFAULT '',
                    pos_x REAL DEFAULT 0.0,
                    pos_y REAL DEFAULT 0.0,
                    batch_id TEXT NOT NULL,
                    FOREIGN KEY (drawing_file) REFERENCES drawings(drawing_file) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_bom_docs_prod ON bom_documents(product_code, is_blind_holdout);
                CREATE INDEX IF NOT EXISTS idx_bom_docs_batch ON bom_documents(batch_id);
                CREATE INDEX IF NOT EXISTS idx_bom_items_bom ON bom_items(bom_id, level, row_order);
                CREATE INDEX IF NOT EXISTS idx_bom_items_part ON bom_items(part_no_norm, is_blind_holdout);
                CREATE INDEX IF NOT EXISTS idx_bom_items_parent ON bom_items(parent_item_id);
                CREATE INDEX IF NOT EXISTS idx_bom_items_batch ON bom_items(batch_id);
                CREATE INDEX IF NOT EXISTS idx_bom_edges_bom ON bom_assembly_edges(bom_id);
                CREATE INDEX IF NOT EXISTS idx_bom_edges_batch ON bom_assembly_edges(batch_id);
                CREATE INDEX IF NOT EXISTS idx_bom_links_dwg ON bom_drawing_links(drawing_file, is_blind_holdout);
                CREATE INDEX IF NOT EXISTS idx_bom_links_bom ON bom_drawing_links(bom_id);
                CREATE INDEX IF NOT EXISTS idx_bom_links_batch ON bom_drawing_links(batch_id);
                CREATE INDEX IF NOT EXISTS idx_notes_dwg ON drawing_notes_items(drawing_file, item_index);
                CREATE INDEX IF NOT EXISTS idx_notes_cat ON drawing_notes_items(note_category);
                CREATE INDEX IF NOT EXISTS idx_notes_batch ON drawing_notes_items(batch_id);
                """
            )

    def ensure_batch_record(
        self,
        batch_id: str,
        *,
        batch_name: str,
        scheme_id: str = "COMPANY_MAIN",
        source_folder: str = "",
        imported_by: str = "V4_PIPELINE",
        notes: str = "",
    ) -> str:
        """Idempotently create or reactivate an `import_batches` audit record with explicit `batch_id`."""
        now = _utc_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT batch_id FROM import_batches WHERE batch_id = ?", (batch_id,)).fetchone()
            if row:
                conn.execute(
                    """
                    UPDATE import_batches
                    SET batch_name = ?, scheme_id = ?, source_folder = ?, imported_by = ?,
                        imported_at = ?, status = 'RUNNING', notes = ?
                    WHERE batch_id = ?
                    """,
                    (batch_name, scheme_id, source_folder, imported_by, now, notes, batch_id),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO import_batches (
                        batch_id, batch_name, scheme_id, source_folder, imported_by,
                        imported_at, status, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, 'RUNNING', ?)
                    """,
                    (batch_id, batch_name, scheme_id, source_folder, imported_by, now, notes),
                )
        return batch_id

    def ingest_bom_records(
        self,
        records: Sequence[Dict[str, Any]],
        *,
        batch_id: str,
        batch_name: str = "V4 Structured BOM Ingestion",
        source_folder: str = "",
        blind_product_codes: Optional[Set[str]] = None,
        blind_part_nos: Optional[Set[str]] = None,
        link_to_drawings: bool = True,
    ) -> Dict[str, Any]:
        """Idempotently ingest structured BOM documents + parent-child items + edges + drawing links."""
        blind_pcs = {c.strip().upper() for c in (blind_product_codes or set()) if c}
        blind_pnos = {p.strip().upper() for p in (blind_part_nos or set()) if p}

        self.ensure_batch_record(
            batch_id,
            batch_name=batch_name,
            source_folder=source_folder,
            notes=f"Structured BOM corpus ({len(records)} docs)",
        )

        now = _utc_iso()
        doc_rows: List[Tuple[Any, ...]] = []
        item_rows: List[Tuple[Any, ...]] = []
        edge_rows: List[Tuple[Any, ...]] = []
        blind_doc_cnt = 0
        non_blind_doc_cnt = 0
        substitute_item_cnt = 0

        for rec in records:
            parsed = parse_bom_document_hierarchy(rec)
            d = parsed["document"]
            items = parsed["items"]
            edges = parsed["edges"]

            # Tag blind holdout if document product_code or product_no or any core item matches blind set
            doc_is_blind = (
                (d["product_code"] and d["product_code"].upper() in blind_pcs)
                or (d["product_no"] and d["product_no"].upper() in blind_pnos)
                or any(
                    (it["part_no_norm"] and it["part_no_norm"].upper() in blind_pnos)
                    for it in items
                )
            )
            blind_flag = 1 if doc_is_blind else 0
            if doc_is_blind:
                blind_doc_cnt += 1
            else:
                non_blind_doc_cnt += 1

            doc_rows.append(
                (
                    d["bom_id"],
                    d["filename"],
                    d["product_no"],
                    d["product_code"],
                    d["revision"],
                    d["family"],
                    d["case_name"],
                    d["source"],
                    d["title"],
                    d["customer"],
                    d["machine"],
                    d["doc_no"],
                    d["n_rows"],
                    d["is_old"],
                    d["is_dup"],
                    blind_flag,
                    str(rec.get("file_sha256") or ""),
                    batch_id,
                    now,
                    json.dumps(d["raw_meta"], ensure_ascii=False),
                )
            )

            for it in items:
                if it["is_substitute"]:
                    substitute_item_cnt += 1
                item_rows.append(
                    (
                        it["item_id"],
                        it["bom_id"],
                        it["parent_item_id"],
                        int(it["level"]),
                        int(it["row_order"]),
                        it["sheet_name"],
                        it["section_label"],
                        it["item_code"],
                        it["assembly"],
                        it["part_no"],
                        it["part_no_norm"],
                        it["rev3d"],
                        it["rev2d"],
                        it["name"],
                        it["spec"],
                        it["qty"],
                        it["qty_raw"],
                        it["unit"],
                        it["supplier"],
                        it["substitute_group"],
                        int(it["is_substitute"]),
                        it["note"],
                        blind_flag,
                        batch_id,
                    )
                )

            for e in edges:
                edge_rows.append(
                    (
                        e["edge_id"],
                        e["bom_id"],
                        e["parent_item_id"],
                        e["child_item_id"],
                        e["child_item_code"],
                        int(e["is_substitute_ref"]),
                        e["substitute_of_code"],
                        batch_id,
                    )
                )

        # Idempotent write: clear prior rows of this exact batch_id first, then insert cleanly
        with self._connect() as conn:
            conn.execute("DELETE FROM bom_drawing_links WHERE batch_id = ?", (batch_id,))
            conn.execute("DELETE FROM bom_assembly_edges WHERE batch_id = ?", (batch_id,))
            conn.execute("DELETE FROM bom_items WHERE batch_id = ?", (batch_id,))
            conn.execute("DELETE FROM bom_documents WHERE batch_id = ?", (batch_id,))

            conn.executemany(
                """
                INSERT OR REPLACE INTO bom_documents (
                    bom_id, filename, product_no, product_code, revision, family, case_name,
                    source, title, customer, machine, doc_no, n_rows, is_old, is_dup,
                    is_blind_holdout, file_sha256, batch_id, imported_at, raw_meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                doc_rows,
            )
            conn.executemany(
                """
                INSERT OR REPLACE INTO bom_items (
                    item_id, bom_id, parent_item_id, level, row_order, sheet_name, section_label,
                    item_code, assembly, part_no, part_no_norm, rev3d, rev2d, name, spec,
                    qty, qty_raw, unit, supplier, substitute_group, is_substitute, note,
                    is_blind_holdout, batch_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                item_rows,
            )
            conn.executemany(
                """
                INSERT OR REPLACE INTO bom_assembly_edges (
                    edge_id, bom_id, parent_item_id, child_item_id, child_item_code,
                    is_substitute_ref, substitute_of_code, batch_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                edge_rows,
            )

        link_cnt = 0
        if link_to_drawings:
            link_cnt = self.rebuild_bom_drawing_links(batch_id=batch_id)

        summary = {
            "batch_id": batch_id,
            "bom_documents": len(doc_rows),
            "bom_documents_non_blind": non_blind_doc_cnt,
            "bom_documents_blind_tagged": blind_doc_cnt,
            "bom_items": len(item_rows),
            "bom_assembly_edges": len(edge_rows),
            "substitute_items": substitute_item_cnt,
            "bom_drawing_links": link_cnt,
        }
        self.hist_store.update_batch(
            batch_id,
            status="COMPLETED",
            total_files=len(doc_rows),
            summary_json=summary,
        )
        return summary

    def rebuild_bom_drawing_links(self, *, batch_id: str) -> int:
        """Link BOM documents & items (for `batch_id`) to `drawings` table by part_no & revision."""
        with self._connect() as conn:
            dwg_rows = conn.execute(
                "SELECT drawing_file, part_number FROM drawings WHERE COALESCE(admin_disabled, 0) = 0"
            ).fetchall()

            # Build lookup: part_no_base -> list of (drawing_file, rev)
            dwg_by_part: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
            for r in dwg_rows:
                df = str(r["drawing_file"])
                p_from_file, rev_from_file = extract_part_no_and_rev(df)
                p_from_col, rev_from_col = extract_part_no_and_rev(str(r["part_number"] or ""))
                pno = p_from_file or p_from_col
                rev = rev_from_file or rev_from_col
                if pno:
                    dwg_by_part[pno.upper()].append((df, rev.upper()))

            conn.execute("DELETE FROM bom_drawing_links WHERE batch_id = ?", (batch_id,))

            item_rows = conn.execute(
                """
                SELECT item_id, bom_id, part_no_norm, rev2d, rev3d, is_blind_holdout
                FROM bom_items
                WHERE batch_id = ? AND part_no_norm != ''
                """,
                (batch_id,),
            ).fetchall()

            doc_rows = conn.execute(
                """
                SELECT bom_id, product_no, revision, is_blind_holdout
                FROM bom_documents
                WHERE batch_id = ? AND product_no != ''
                """,
                (batch_id,),
            ).fetchall()

            link_rows: List[Tuple[Any, ...]] = []
            seen_links: Set[str] = set()

            for it in item_rows:
                pno = str(it["part_no_norm"]).upper()
                matches = dwg_by_part.get(pno)
                if not matches:
                    continue
                target_rev = (str(it["rev2d"] or "") or str(it["rev3d"] or "")).upper()
                for df, drev in matches:
                    rev_match = 1 if (target_rev and drev and target_rev == drev) else 0
                    basis = "EXACT_PART_REV" if rev_match else "PART_NO_ANY_REV"
                    link_id = "BLINK_" + _stable_hash(it["bom_id"], it["item_id"], df, length=16)
                    if link_id in seen_links:
                        continue
                    seen_links.add(link_id)
                    link_rows.append(
                        (
                            link_id,
                            it["bom_id"],
                            it["item_id"],
                            df,
                            pno,
                            basis,
                            rev_match,
                            int(it["is_blind_holdout"]),
                            batch_id,
                        )
                    )

            for doc in doc_rows:
                pno = str(doc["product_no"]).upper()
                matches = dwg_by_part.get(pno)
                if not matches:
                    continue
                target_rev = str(doc["revision"] or "").upper()
                for df, drev in matches:
                    rev_match = 1 if (target_rev and drev and target_rev == drev) else 0
                    basis = "BOM_ROOT_EXACT_REV" if rev_match else "BOM_ROOT_PRODUCT"
                    link_id = "BLINK_" + _stable_hash(doc["bom_id"], "ROOT", df, length=16)
                    if link_id in seen_links:
                        continue
                    seen_links.add(link_id)
                    link_rows.append(
                        (
                            link_id,
                            doc["bom_id"],
                            None,
                            df,
                            pno,
                            basis,
                            rev_match,
                            int(doc["is_blind_holdout"]),
                            batch_id,
                        )
                    )

            if link_rows:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO bom_drawing_links (
                        link_id, bom_id, item_id, drawing_file, part_no,
                        match_basis, rev_match, is_blind_holdout, batch_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    link_rows,
                )
        return len(link_rows)

    def upsert_drawing_notes(
        self,
        drawing_file: str,
        notes_items: Sequence[Dict[str, Any]],
        *,
        batch_id: str,
        conn: Optional[sqlite3.Connection] = None,
    ) -> int:
        """Idempotently replace `drawing_notes_items` for a single drawing."""
        rows: List[Tuple[Any, ...]] = []
        for idx, it in enumerate(notes_items, start=1):
            item_index = int(it.get("item_index") or idx)
            clean_text = str(it.get("clean_text") or "").strip()
            if not clean_text:
                continue
            note_item_id = "NOTE_" + _stable_hash(drawing_file, str(item_index), clean_text, length=16)
            rows.append(
                (
                    note_item_id,
                    drawing_file,
                    item_index,
                    str(it.get("item_label") or str(item_index)),
                    str(it.get("raw_text") or clean_text),
                    clean_text,
                    str(it.get("canonical_text") or canonicalize_note_text(clean_text)),
                    str(it.get("note_category") or classify_note_category(clean_text)),
                    1 if it.get("has_numeric_spec") else 0,
                    str(it.get("source_entity_type") or ""),
                    float(it.get("pos_x") or 0.0),
                    float(it.get("pos_y") or 0.0),
                    batch_id,
                )
            )

        def _exec(c: sqlite3.Connection) -> None:
            c.execute("DELETE FROM drawing_notes_items WHERE drawing_file = ?", (drawing_file,))
            if rows:
                c.executemany(
                    """
                    INSERT OR REPLACE INTO drawing_notes_items (
                        note_item_id, drawing_file, item_index, item_label, raw_text,
                        clean_text, canonical_text, note_category, has_numeric_spec,
                        source_entity_type, pos_x, pos_y, batch_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )

        if conn is not None:
            _exec(conn)
        else:
            with self._connect() as c:
                _exec(c)
        return len(rows)

    def rollback_batch(self, batch_id: str) -> Dict[str, int | str]:
        """Atomically delete ALL rows created by `batch_id` across drawings, tolerances, BOMs, and Notes.

        Guarantees zero orphaned rows in child/link tables.
        """
        if not batch_id or batch_id == "INITIAL_CORPUS":
            raise ValueError("Cannot rollback INITIAL_CORPUS")

        with self._connect() as conn:
            counts = {
                "deleted_bom_links": int(
                    conn.execute("SELECT COUNT(*) FROM bom_drawing_links WHERE batch_id = ?", (batch_id,)).fetchone()[0]
                ),
                "deleted_bom_edges": int(
                    conn.execute("SELECT COUNT(*) FROM bom_assembly_edges WHERE batch_id = ?", (batch_id,)).fetchone()[0]
                ),
                "deleted_bom_items": int(
                    conn.execute("SELECT COUNT(*) FROM bom_items WHERE batch_id = ?", (batch_id,)).fetchone()[0]
                ),
                "deleted_bom_documents": int(
                    conn.execute("SELECT COUNT(*) FROM bom_documents WHERE batch_id = ?", (batch_id,)).fetchone()[0]
                ),
                "deleted_notes_items": int(
                    conn.execute("SELECT COUNT(*) FROM drawing_notes_items WHERE batch_id = ?", (batch_id,)).fetchone()[0]
                ),
                "deleted_cases": int(
                    conn.execute("SELECT COUNT(*) FROM tolerance_cases WHERE batch_id = ?", (batch_id,)).fetchone()[0]
                ),
                "deleted_drawings": int(
                    conn.execute("SELECT COUNT(*) FROM drawings WHERE batch_id = ?", (batch_id,)).fetchone()[0]
                ),
            }

            # Also delete any child rows attached to drawings being rolled back (even if linked under another batch)
            conn.execute(
                "DELETE FROM bom_drawing_links WHERE batch_id = ? OR drawing_file IN (SELECT drawing_file FROM drawings WHERE batch_id = ?)",
                (batch_id, batch_id),
            )
            conn.execute("DELETE FROM bom_assembly_edges WHERE batch_id = ?", (batch_id,))
            conn.execute("DELETE FROM bom_items WHERE batch_id = ?", (batch_id,))
            conn.execute("DELETE FROM bom_documents WHERE batch_id = ?", (batch_id,))
            conn.execute(
                "DELETE FROM drawing_notes_items WHERE batch_id = ? OR drawing_file IN (SELECT drawing_file FROM drawings WHERE batch_id = ?)",
                (batch_id, batch_id),
            )
            conn.execute("DELETE FROM tolerance_cases WHERE batch_id = ?", (batch_id,))
            conn.execute("DELETE FROM drawings WHERE batch_id = ?", (batch_id,))
            conn.execute(
                "UPDATE import_batches SET status = 'ROLLED_BACK', notes = COALESCE(notes, '') || ' [ROLLED_BACK]' WHERE batch_id = ?",
                (batch_id,),
            )

        return {"batch_id": batch_id, **counts}

    # -------------------------------------------------------------------------
    # Query Helpers (Strict Blind Hold-Out Guard by default: include_blind=False)
    # -------------------------------------------------------------------------

    def get_bom_tree(self, bom_id: str, *, include_blind: bool = False) -> Optional[Dict[str, Any]]:
        """Retrieve a BOM document and its ordered parent-child item list + edges."""
        blind_clause = "" if include_blind else "AND is_blind_holdout = 0"
        with self._connect() as conn:
            doc = conn.execute(
                f"SELECT * FROM bom_documents WHERE bom_id = ? {blind_clause}", (bom_id,)
            ).fetchone()
            if not doc:
                return None
            items = conn.execute(
                "SELECT * FROM bom_items WHERE bom_id = ? ORDER BY level ASC, row_order ASC",
                (bom_id,),
            ).fetchall()
            edges = conn.execute(
                "SELECT * FROM bom_assembly_edges WHERE bom_id = ?",
                (bom_id,),
            ).fetchall()
            links = conn.execute(
                "SELECT * FROM bom_drawing_links WHERE bom_id = ?",
                (bom_id,),
            ).fetchall()
        return {
            "document": dict(doc),
            "items": [dict(r) for r in items],
            "edges": [dict(r) for r in edges],
            "drawing_links": [dict(r) for r in links],
        }

    def find_boms_by_part_no(self, part_no: str, *, include_blind: bool = False) -> List[Dict[str, Any]]:
        """Find non-blind BOM items matching a part number (normalized)."""
        pno, _ = extract_part_no_and_rev(part_no)
        target = (pno or part_no).strip().upper()
        blind_clause = "" if include_blind else "AND bi.is_blind_holdout = 0 AND bd.is_blind_holdout = 0"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    bi.*, bd.product_no AS bom_product_no, bd.product_code AS bom_product_code,
                    bd.family AS bom_family, bd.revision AS bom_revision, bd.filename AS bom_filename
                FROM bom_items bi
                JOIN bom_documents bd ON bd.bom_id = bi.bom_id
                WHERE bi.part_no_norm = ? {blind_clause}
                ORDER BY bd.is_old ASC, bd.revision DESC
                """,
                (target,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_drawing_notes(self, drawing_file: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM drawing_notes_items WHERE drawing_file = ? ORDER BY item_index ASC",
                (drawing_file,),
            ).fetchall()
        return [dict(r) for r in rows]

    def compute_notes_corpus_stats(
        self,
        *,
        output_json_path: Optional[str | Path] = None,
        top_k_templates: int = 12,
        extra_redact_terms: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Compute sanitized empirical Notes frequency statistics across (part_family x material_process)
        and global cross-family coverage for downstream Notes-Derived generation.
        """
        with self._connect() as conn:
            drawings = conn.execute(
                """
                SELECT drawing_file, drawing_domain, part_family, material_process, has_cpk_notes
                FROM drawings
                WHERE COALESCE(admin_disabled, 0) = 0
                """
            ).fetchall()
            notes_rows = conn.execute(
                """
                SELECT
                    n.drawing_file, n.note_category, n.canonical_text, n.clean_text,
                    n.has_numeric_spec, d.drawing_domain, d.part_family, d.material_process
                FROM drawing_notes_items n
                JOIN drawings d ON d.drawing_file = n.drawing_file
                WHERE COALESCE(d.admin_disabled, 0) = 0
                """
            ).fetchall()

        dwg_meta = {str(r["drawing_file"]): dict(r) for r in drawings}
        total_drawings = len(dwg_meta)

        # Group drawings and notes along multiple slices
        slice_specs = {
            "by_part_family_x_material_process": lambda r: f"{r['part_family'] or 'GENERAL'}|{r['material_process'] or 'UNKNOWN'}",
            "by_part_family": lambda r: str(r["part_family"] or "GENERAL"),
            "by_material_process": lambda r: str(r["material_process"] or "UNKNOWN"),
            "by_drawing_domain": lambda r: str(r["drawing_domain"] or "UNKNOWN"),
        }

        dwg_counts_by_slice: Dict[str, Counter[str]] = {k: Counter() for k in slice_specs}
        for d in dwg_meta.values():
            for sname, key_fn in slice_specs.items():
                dwg_counts_by_slice[sname][key_fn(d)] += 1

        # Track per-drawing sets for document-frequency (coverage) & item counts
        global_dwgs_with_notes: Set[str] = set()
        global_cat_dwgs: Dict[str, Set[str]] = defaultdict(set)
        global_cat_items: Counter[str] = Counter()
        global_cat_num_items: Counter[str] = Counter()
        global_tpl_dwgs: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
        global_tpl_example: Dict[Tuple[str, str], str] = {}

        slice_dwgs_with_notes: Dict[str, Dict[str, Set[str]]] = {k: defaultdict(set) for k in slice_specs}
        slice_cat_dwgs: Dict[str, Dict[str, Dict[str, Set[str]]]] = {
            k: defaultdict(lambda: defaultdict(set)) for k in slice_specs
        }
        slice_cat_items: Dict[str, Dict[str, Counter[str]]] = {
            k: defaultdict(Counter) for k in slice_specs
        }
        slice_tpl_dwgs: Dict[str, Dict[str, Dict[Tuple[str, str], Set[str]]]] = {
            k: defaultdict(lambda: defaultdict(set)) for k in slice_specs
        }
        slice_tpl_example: Dict[str, Dict[str, Dict[Tuple[str, str], str]]] = {
            k: defaultdict(dict) for k in slice_specs
        }

        for r in notes_rows:
            df = str(r["drawing_file"])
            cat = str(r["note_category"] or "OTHER_ENGINEERING_NOTE")
            raw_clean = str(r["clean_text"] or "").strip()
            canon = canonicalize_note_text(
                raw_clean or str(r["canonical_text"] or ""),
                extra_redact_terms=extra_redact_terms,
            )
            clean_ex = sanitize_note_example(raw_clean, extra_redact_terms=extra_redact_terms)
            has_num = int(r["has_numeric_spec"] or 0)

            global_dwgs_with_notes.add(df)
            global_cat_dwgs[cat].add(df)
            global_cat_items[cat] += 1
            global_cat_num_items[cat] += has_num
            if canon:
                global_tpl_dwgs[(cat, canon)].add(df)
                global_tpl_example.setdefault((cat, canon), clean_ex)

            for sname, key_fn in slice_specs.items():
                skey = key_fn(r)
                slice_dwgs_with_notes[sname][skey].add(df)
                slice_cat_dwgs[sname][skey][cat].add(df)
                slice_cat_items[sname][skey][cat] += 1
                if canon:
                    slice_tpl_dwgs[sname][skey][(cat, canon)].add(df)
                    slice_tpl_example[sname][skey].setdefault((cat, canon), clean_ex)

        def _build_group_stats(
            group_total_dwgs: int,
            dwgs_with_notes_set: Set[str],
            cat_dwgs_map: Dict[str, Set[str]],
            cat_items_ctr: Counter[str],
            tpl_dwgs_map: Dict[Tuple[str, str], Set[str]],
            tpl_ex_map: Dict[Tuple[str, str], str],
            *,
            max_templates: int,
        ) -> Dict[str, Any]:
            n_with_notes = len(dwgs_with_notes_set)
            cats_out: Dict[str, Any] = {}
            for cat, dset in sorted(cat_dwgs_map.items(), key=lambda kv: (-len(kv[1]), kv[0])):
                n_cat = len(dset)
                cats_out[cat] = {
                    "drawing_count": n_cat,
                    "item_count": int(cat_items_ctr[cat]),
                    "coverage_over_all_drawings": round(n_cat / max(1, group_total_dwgs), 4),
                    "coverage_over_noted_drawings": round(n_cat / max(1, n_with_notes), 4),
                }

            top_tpls = sorted(
                tpl_dwgs_map.items(),
                key=lambda kv: (-len(kv[1]), kv[0][0], kv[0][1]),
            )[:max_templates]
            templates_out = [
                {
                    "note_category": cat,
                    "canonical_text": canon,
                    "drawing_count": len(dset),
                    "coverage_over_noted_drawings": round(len(dset) / max(1, n_with_notes), 4),
                    "coverage_over_all_drawings": round(len(dset) / max(1, group_total_dwgs), 4),
                    "sanitized_example": tpl_ex_map.get((cat, canon), ""),
                }
                for (cat, canon), dset in top_tpls
            ]
            return {
                "total_drawings": group_total_dwgs,
                "drawings_with_notes": n_with_notes,
                "notes_presence_rate": round(n_with_notes / max(1, group_total_dwgs), 4),
                "total_note_items": int(sum(cat_items_ctr.values())),
                "avg_notes_per_noted_drawing": round(sum(cat_items_ctr.values()) / max(1, n_with_notes), 2),
                "categories": cats_out,
                "top_templates": templates_out,
            }

        global_section = _build_group_stats(
            total_drawings,
            global_dwgs_with_notes,
            global_cat_dwgs,
            global_cat_items,
            global_tpl_dwgs,
            global_tpl_example,
            max_templates=max(25, top_k_templates),
        )
        # Add numeric spec ratio per global category
        for cat, info in global_section["categories"].items():
            info["numeric_spec_rate"] = round(
                global_cat_num_items[cat] / max(1, global_cat_items[cat]), 4
            )

        stats: Dict[str, Any] = {
            "schema_version": "v4.notes_corpus_stats.1.0",
            "generated_at": _utc_iso(),
            "sanitized": True,
            "blind_holdout_excluded": True,
            "global": global_section,
        }

        for sname in slice_specs:
            group_dict: Dict[str, Any] = {}
            for skey, g_total in sorted(
                dwg_counts_by_slice[sname].items(),
                key=lambda kv: (-kv[1], kv[0]),
            ):
                group_dict[skey] = _build_group_stats(
                    int(g_total),
                    slice_dwgs_with_notes[sname].get(skey, set()),
                    slice_cat_dwgs[sname].get(skey, {}),
                    slice_cat_items[sname].get(skey, Counter()),
                    slice_tpl_dwgs[sname].get(skey, {}),
                    slice_tpl_example[sname].get(skey, {}),
                    max_templates=top_k_templates,
                )
            stats[sname] = group_dict

        if output_json_path is not None:
            out_p = Path(output_json_path)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")

        return stats
