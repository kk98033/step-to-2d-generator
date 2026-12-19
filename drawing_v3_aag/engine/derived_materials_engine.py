"""V4 Parent-Child BOM + 4-Status Derived Materials & Companion Pack Engine.

Resolves missing companion mechanical/electrical parts, substitutes, consumables,
packaging, and simple 2D sheet materials using the FULL parent-child BOM
hierarchy (`bom_documents`, `bom_items`, `bom_assembly_edges`,
`bom_drawing_links`, and `drawing_notes_items`) — never relying solely on a
model-code prefix match.

Every returned item is strictly classified into one of 4 auditable statuses:
- ``CONFIRMED_APPLICABLE``: Exact parent-child BOM match with matching
  ``part_no`` + ``revision`` and verified applicability evidence (non-substitute,
  non-consumable/packaging/non-3D-prefix).
- ``HISTORICAL_REFERENCE``: Companion mechanical/electrical/assembly item from a
  similar historical BOM, mismatched revision, or reference drawing note.
  Strictly carries warning:
  ``"歷史參考，不得未經確認直接沿用舊料號/標籤/條碼/安規標誌"``.
- ``RECOMMENDED_UNCONFIRMED``: Substitutes, consumables, packaging, adhesives,
  thermal grease, labels, tapes, or non-3D prefix materials
  (``6S/7S/8S/8L/9S/0H``) requiring explicit engineer confirmation.
- ``GENERATED_VERIFIED``: Newly generated parametric 2D sheet DXFs that passed
  full automated geometry & audit verification.

Strict invariants:
- Blind hold-out BOMs (`is_blind_holdout = 1`) are ALWAYS excluded when
  ``include_blind=False`` (default).
- NEVER copies unconfirmed legacy part numbers, customer labels, barcodes, or
  safety marks into parametric 2D hints or generated outputs.
- Zero runtime imports from ``experimental_lab``.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import re
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import quote

from ..historical_v3.bom_store import (
    BomAndNotesStoreV4,
    extract_part_no_and_rev,
    normalize_revision,
)
from ..historical_v3.schema_store import DEFAULT_V3_HIST_DB

__all__ = [
    "STATUS_CONFIRMED_APPLICABLE",
    "STATUS_HISTORICAL_REFERENCE",
    "STATUS_RECOMMENDED_UNCONFIRMED",
    "STATUS_GENERATED_VERIFIED",
    "ALL_DERIVED_STATUSES",
    "HISTORICAL_REFERENCE_WARNING",
    "NON_3D_MATERIAL_PREFIXES",
    "extract_parametric_2d_hint",
    "resolve_derived_materials",
    "export_derived_bom_csv",
    "build_companion_download_zip",
]

STATUS_CONFIRMED_APPLICABLE = "CONFIRMED_APPLICABLE"
STATUS_HISTORICAL_REFERENCE = "HISTORICAL_REFERENCE"
STATUS_RECOMMENDED_UNCONFIRMED = "RECOMMENDED_UNCONFIRMED"
STATUS_GENERATED_VERIFIED = "GENERATED_VERIFIED"

ALL_DERIVED_STATUSES: Tuple[str, ...] = (
    STATUS_CONFIRMED_APPLICABLE,
    STATUS_HISTORICAL_REFERENCE,
    STATUS_RECOMMENDED_UNCONFIRMED,
    STATUS_GENERATED_VERIFIED,
)

HISTORICAL_REFERENCE_WARNING = "歷史參考，不得未經確認直接沿用舊料號/標籤/條碼/安規標誌"

NON_3D_MATERIAL_PREFIXES: Tuple[str, ...] = ("6S", "7S", "8S", "8L", "9S", "0H")

_UNCONFIRMED_SECTIONS: Set[str] = {"包裝", "耗材", "PACKAGING", "CONSUMABLE", "CONSUMABLES"}

_CONSUMABLE_OR_PACKAGING_KEYWORDS: Tuple[str, ...] = (
    "泡棉", "foam", "導熱墊", "導熱膏", "散熱膏", "thermal pad", "thermal grease", "grease",
    "麥拉", "mylar", "絕緣片", "insulator", "膠帶", "背膠", "雙面膠", "tape", "adhesive", "glue",
    "標籤", "條碼", "label", "barcode", "sticker",
    "紙箱", "內襯", "隔板", "托盤", "吸塑", "塑膠袋", "靜電袋", "乾燥劑", "tray", "carton", "bag", "packing", "package",
    "油", "潤滑", "助焊", "錫膏", "solder paste", "flux", "epoxy", "resin", "膠水", "點膠", "封箱",
)

_PARAMETRIC_2D_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "LABEL_OUTLINE": ("標籤", "label", "sticker", "條碼", "銘牌", "nameplate"),
    "ANNULAR_RING": ("墊圈", "華司", "washer", "o-ring", "ring", "環形", "圓環", "gasket ring"),
    "RECTANGLE": (
        "泡棉", "foam", "導熱墊", "thermal pad", "silicone pad", "pad",
        "麥拉", "mylar", "絕緣片", "insulator", "膠帶", "tape", "墊片", "gasket", "棉貼片", "緩衝墊",
    ),
}

_RE_PART_NO_IN_NOTE = re.compile(r"(?<![A-Za-z0-9])([0-9][A-Z][A-Z0-9]{7,12})(?:-[A-Z]\d{2})?(?![A-Za-z0-9])")

# Parametric spec dimension parsers (covers real BOM notations: 109.5Lx2.5Wx1t, 78.50L×71.38W×1.65t, 15*10mm, ψ40mm, OD40*ID20)
_RE_LWT = re.compile(
    r"(?P<l>\d+(?:\.\d+)?)\s*[Ll]?\s*[x×\*]\s*(?P<w>\d+(?:\.\d+)?)\s*[Ww]?\s*[x×\*]\s*(?P<t>\d+(?:\.\d+)?)\s*(?:[Tt]|mm)?",
    re.IGNORECASE,
)
_RE_LW = re.compile(
    r"(?P<l>\d+(?:\.\d+)?)\s*[Ll]?\s*[x×\*]\s*(?P<w>\d+(?:\.\d+)?)\s*(?:[Ww]|mm)?",
    re.IGNORECASE,
)
_RE_OD_ID = re.compile(
    r"(?:OD|外徑|[ØøψΦ])\s*(?P<od>\d+(?:\.\d+)?)\s*(?:mm)?\s*[x×\*/-]\s*(?:ID|內徑|[ØøψΦ])\s*(?P<id>\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_RE_CIRC_DIA = re.compile(r"(?:[ØøψΦ]|OD|外徑)\s*(?P<d>\d+(?:\.\d+)?)\s*(?:mm)?", re.IGNORECASE)
_RE_THICK = re.compile(r"(?:[Tt]\s*=?\s*|厚(?:度)?\s*[:：]?\s*)(?P<t>\d+(?:\.\d+)?)\s*(?:mm)?", re.IGNORECASE)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_SANDBOX_DIR = _REPO_ROOT / "web_app" / "backend" / "data" / "exp_v4_sandbox"


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_hist_db_path() -> Path:
    env_v4 = os.environ.get("CAD_V4_HISTORICAL_DB", "").strip()
    if env_v4:
        return Path(env_v4)
    sandbox_db = _DEFAULT_SANDBOX_DIR / "v4_historical_tolerances.db"
    if sandbox_db.is_file():
        return sandbox_db
    env_v3 = os.environ.get("CAD_V3_HISTORICAL_DB", "").strip()
    if env_v3:
        return Path(env_v3)
    return DEFAULT_V3_HIST_DB


def _normalize_part_token(raw: str) -> Tuple[str, str]:
    pno, rev = extract_part_no_and_rev(str(raw or ""))
    if not pno:
        pno = re.sub(r"[^A-Z0-9]", "", str(raw or "").strip().upper())
    return (pno.upper(), normalize_revision(rev))


def _is_non_3d_prefix(part_no_norm: str) -> bool:
    u = (part_no_norm or "").strip().upper()
    return any(u.startswith(pfx) for pfx in NON_3D_MATERIAL_PREFIXES)


def _is_consumable_or_packaging(name: str, spec: str, section_label: str, part_no_norm: str) -> bool:
    sec = (section_label or "").strip().upper()
    if sec in _UNCONFIRMED_SECTIONS or section_label in _UNCONFIRMED_SECTIONS:
        return True
    if _is_non_3d_prefix(part_no_norm):
        return True
    joined = f"{name} {spec}".lower()
    return any(k in joined for k in _CONSUMABLE_OR_PACKAGING_KEYWORDS)


def extract_parametric_2d_hint(
    *,
    name: str,
    spec: str,
    part_no_norm: str = "",
    part_bbox_mm: Optional[Sequence[float]] = None,
) -> Tuple[bool, Optional[Dict[str, Any]], List[str]]:
    """Detect whether a derived material item supports parametric 2D sheet generation.

    Extracts nominal geometry hints from ``spec`` (or cautiously from ``part_bbox_mm``)
    while NEVER copying legacy part numbers, barcodes, or safety marks, and explicitly
    listing all unverified parameters in ``unknown_parameters_requiring_confirmation``.
    """
    joined = f"{name} {spec}".lower()
    is_label = any(k in joined for k in _PARAMETRIC_2D_KEYWORDS["LABEL_OUTLINE"])
    is_ring = any(k in joined for k in _PARAMETRIC_2D_KEYWORDS["ANNULAR_RING"])
    is_rect_2d = any(k in joined for k in _PARAMETRIC_2D_KEYWORDS["RECTANGLE"])

    if not (is_label or is_ring or is_rect_2d):
        return (False, None, [])

    spec_s = str(spec or "")
    unknown_params: List[str] = []
    hint: Dict[str, Any] = {
        "engineer_confirmed_markings": False,  # STRICT GUARD: never pre-confirmed
        "dimension_source": "UNSPECIFIED",
    }

    # Parse dimensions from spec string
    m_od_id = _RE_OD_ID.search(spec_s)
    m_lwt = _RE_LWT.search(spec_s)
    m_lw = _RE_LW.search(spec_s) if not m_lwt else None
    m_circ = _RE_CIRC_DIA.search(spec_s) if not (m_od_id or m_lwt or m_lw) else None
    m_thick = _RE_THICK.search(spec_s)

    if is_label:
        hint["shape_type"] = "LABEL_OUTLINE"
        if m_lwt:
            hint["length_mm"] = round(float(m_lwt.group("l")), 3)
            hint["width_mm"] = round(float(m_lwt.group("w")), 3)
            hint["thickness_mm"] = round(float(m_lwt.group("t")), 3)
            hint["dimension_source"] = "BOM_SPEC_PARSED"
        elif m_lw:
            hint["length_mm"] = round(float(m_lw.group("l")), 3)
            hint["width_mm"] = round(float(m_lw.group("w")), 3)
            hint["dimension_source"] = "BOM_SPEC_PARSED"
            unknown_params.append("標籤基材與背膠總厚度(mm)")
        elif m_circ:
            hint["outer_diameter_mm"] = round(float(m_circ.group("d")), 3)
            hint["dimension_source"] = "BOM_SPEC_PARSED"
            unknown_params.append("標籤基材與背膠總厚度(mm)")
        else:
            if part_bbox_mm and len(part_bbox_mm) == 3:
                dims = sorted([float(v) for v in part_bbox_mm if float(v) > 0], reverse=True)
                if len(dims) >= 2:
                    hint["length_mm"] = round(max(10.0, min(dims[0] * 0.4, 60.0)), 2)
                    hint["width_mm"] = round(max(6.0, min(dims[1] * 0.3, 35.0)), 2)
                    hint["dimension_source"] = "BBOX_ESTIMATE_UNVERIFIED"
            unknown_params.extend(["標籤外形長寬/直徑(mm)", "標籤基材與背膠厚度(mm)"])

        # STRICT GUARD: NEVER copy legacy part numbers, barcodes, or safety marks!
        hint["corner_radius_mm"] = 1.0 if "length_mm" in hint else 0.0
        hint["label_text_fields"] = None
        unknown_params.extend(
            [
                "標籤列印料號/版本文字(禁止自動沿用舊料號)",
                "客戶條碼/QR Code 規格(禁止自動沿用舊條碼)",
                "安規標誌授權內容(禁止自動沿用舊安規標誌)",
                "印刷油墨/耐溫與耐擦拭規範",
                "背膠型號與離型紙捲向/撕手方向",
            ]
        )

    elif is_ring or m_od_id or m_circ:
        hint["shape_type"] = "ANNULAR_RING"
        if m_od_id:
            od = float(m_od_id.group("od"))
            id_v = float(m_od_id.group("id"))
            if id_v >= od:
                od, id_v = max(od, id_v), min(od, id_v)
            hint["outer_diameter_mm"] = round(od, 3)
            hint["inner_diameter_mm"] = round(id_v, 3)
            hint["dimension_source"] = "BOM_SPEC_PARSED"
        elif m_circ:
            hint["outer_diameter_mm"] = round(float(m_circ.group("d")), 3)
            hint["inner_diameter_mm"] = 0.0
            hint["dimension_source"] = "BOM_SPEC_PARSED"
            unknown_params.append("內孔直徑 ID (mm，如為實心圓墊填 0)")
        else:
            if part_bbox_mm and len(part_bbox_mm) == 3:
                dims = sorted([float(v) for v in part_bbox_mm if float(v) > 0], reverse=True)
                if dims:
                    hint["outer_diameter_mm"] = round(dims[0], 2)
                    hint["inner_diameter_mm"] = round(dims[0] * 0.5, 2)
                    hint["dimension_source"] = "BBOX_ESTIMATE_UNVERIFIED"
            unknown_params.extend(["外徑 OD 與內徑 ID (僅為推估，請確認)"])

        if m_thick:
            hint["thickness_mm"] = round(float(m_thick.group("t")), 3)
        else:
            unknown_params.append("片材厚度與厚度公差(mm)")
        unknown_params.extend(["材質硬度/壓縮率與耐溫等級", "背膠型號與剝離強度(如含背膠)", "螺絲孔/定位孔位(如有)"])

    else:
        hint["shape_type"] = "RECTANGLE"
        if m_lwt:
            hint["length_mm"] = round(float(m_lwt.group("l")), 3)
            hint["width_mm"] = round(float(m_lwt.group("w")), 3)
            hint["thickness_mm"] = round(float(m_lwt.group("t")), 3)
            hint["dimension_source"] = "BOM_SPEC_PARSED"
        elif m_lw:
            hint["length_mm"] = round(float(m_lw.group("l")), 3)
            hint["width_mm"] = round(float(m_lw.group("w")), 3)
            hint["dimension_source"] = "BOM_SPEC_PARSED"
            if m_thick:
                hint["thickness_mm"] = round(float(m_thick.group("t")), 3)
            else:
                unknown_params.append("片材厚度與厚度公差(mm)")
        else:
            if part_bbox_mm and len(part_bbox_mm) == 3:
                dims = sorted([float(v) for v in part_bbox_mm if float(v) > 0], reverse=True)
                if len(dims) >= 2:
                    hint["length_mm"] = round(dims[0], 2)
                    hint["width_mm"] = round(dims[1], 2)
                    hint["dimension_source"] = "BBOX_ESTIMATE_UNVERIFIED"
            unknown_params.extend(["長寬尺寸(BOM規格未明示，請確認)", "片材厚度與厚度公差(mm)"])

        hint["corner_radius_mm"] = 0.0
        hint["holes"] = []
        unknown_params.extend(
            [
                "圓角半徑 R 與開孔座標/孔徑(如有)",
                "厚度公差與壓縮率規範",
                "背膠型號、背膠厚度與離型紙方向(含背膠時)",
                "剝離強度與耐溫/防火等級",
            ]
        )

    # Deduplicate unknown params cleanly
    dedup_unknown = list(dict.fromkeys(unknown_params))
    return (True, hint, dedup_unknown)


def _check_dxf_exists_on_disk(dxf_path_str: str, drawing_file: str) -> Tuple[bool, str]:
    """Check whether a companion reference DXF is accessible on disk (cross-platform)."""
    if dxf_path_str:
        p = Path(dxf_path_str)
        if p.is_file():
            return (True, str(p))
    # Also check configured reference directories via env vars (never hardcoded local paths!)
    cand_names = []
    if dxf_path_str:
        wn = PureWindowsPath(dxf_path_str).name
        if wn:
            cand_names.append(wn)
    if drawing_file:
        bn = Path(drawing_file).name
        cand_names.append(bn if bn.lower().endswith(".dxf") else f"{bn}.dxf")
    for env_key in ("CAD_TOLERANCE_DXF_DIR", "CAD_NEW_EXAMPLE_DIR", "CAD_REFERENCE_DIR"):
        root_s = os.environ.get(env_key, "").strip()
        if not root_s:
            continue
        root_p = Path(root_s)
        if not root_p.is_dir():
            continue
        for cname in cand_names:
            direct = root_p / cname
            if direct.is_file():
                return (True, str(direct))
    return (False, "")


def _collect_bom_hierarchy_items(
    store: BomAndNotesStoreV4,
    bom_id: str,
    *,
    matched_item_ids: Set[str],
    match_kind: str,  # "EXACT_PART_REV" | "EXACT_PART_NO_REV_MISMATCH" | "SIMILAR_BOM" | "REFERENCE_DRAWING"
    match_evidence_prefix: str,
    include_blind: bool,
    dwg_path_map: Dict[str, Dict[str, Any]],
    present_3d_norm: Set[str],
    part_bbox_mm: Optional[Sequence[float]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """Traverse a single BOM's parent-child tree and classify every companion item."""
    tree = store.get_bom_tree(bom_id, include_blind=include_blind)
    if not tree:
        return ([], [], {})

    doc = tree["document"]
    items = tree["items"]
    edges = tree["edges"]
    links = tree["drawing_links"]

    id_to_item: Dict[str, Dict[str, Any]] = {it["item_id"]: it for it in items}
    sub_of_by_child_id: Dict[str, str] = {}
    parents_by_child_id: Dict[str, List[str]] = defaultdict(list)

    for it in items:
        if it.get("parent_item_id"):
            parents_by_child_id[it["item_id"]].append(it["parent_item_id"])
    for e in edges:
        cid = e["child_item_id"]
        pid = e["parent_item_id"]
        if pid and pid not in parents_by_child_id[cid]:
            parents_by_child_id[cid].append(pid)
        if e.get("is_substitute_ref") and e.get("substitute_of_code"):
            sub_of_by_child_id.setdefault(cid, str(e["substitute_of_code"]))

    # Map item_id -> companion linked drawings (strictly obeying include_blind)
    links_by_item: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    root_links: List[Dict[str, Any]] = []
    for lk in links:
        if not include_blind and int(lk.get("is_blind_holdout") or 0) != 0:
            continue
        df = str(lk["drawing_file"])
        if df not in dwg_path_map:
            continue
        dinfo = dwg_path_map[df]
        exists_on_disk, _resolved_path = _check_dxf_exists_on_disk(str(dinfo.get("dxf_path") or ""), df)
        entry = {
            "drawing_file": df,
            "match_basis": str(lk.get("match_basis") or ""),
            "rev_match": bool(lk.get("rev_match")),
            "part_family": str(dinfo.get("part_family") or ""),
            "drawing_domain": str(dinfo.get("drawing_domain") or ""),
            "dxf_available_on_disk": exists_on_disk,
            "preview_url": f"/api/v3/reference-drawing/{quote(df, safe='')}",
        }
        if lk.get("item_id"):
            links_by_item[str(lk["item_id"])].append(entry)
        else:
            root_links.append(entry)

    # Walk UP parent chain from matched_item_ids to record direct ancestor assembly lineage
    ancestor_ids: Set[str] = set()
    stack = list(matched_item_ids)
    while stack:
        cur = stack.pop()
        for pid in parents_by_child_id.get(cur, []):
            if pid not in ancestor_ids:
                ancestor_ids.add(pid)
                stack.append(pid)

    bom_summary = {
        "bom_id": doc["bom_id"],
        "filename": doc["filename"],
        "product_no": doc["product_no"],
        "product_code": doc["product_code"],
        "revision": doc["revision"],
        "family": doc["family"],
        "match_kind": match_kind,
        "total_items": len(items),
        "ancestor_item_codes": [
            id_to_item[aid]["item_code"] for aid in ancestor_ids if aid in id_to_item and id_to_item[aid].get("item_code")
        ],
        "root_drawing_links": root_links,
    }

    derived: List[Dict[str, Any]] = []
    skipped_present: List[Dict[str, Any]] = []

    for it in items:
        item_id = it["item_id"]
        pno_norm = str(it.get("part_no_norm") or "").strip().upper()
        is_matched_self = item_id in matched_item_ids

        # Skip items already present in the 3D assembly / currently loaded 3D part
        if is_matched_self or (pno_norm and pno_norm in present_3d_norm):
            skipped_present.append(
                {
                    "item_id": item_id,
                    "item_code": it["item_code"],
                    "part_no": it["part_no"],
                    "part_no_norm": pno_norm,
                    "name": it["name"],
                    "reason": "ALREADY_PRESENT_IN_3D",
                }
            )
            continue

        par_item = id_to_item.get(it.get("parent_item_id") or "")
        parent_item_code = str(par_item.get("item_code") or "") if par_item else ""
        parent_part_no = str(par_item.get("part_no") or "") if par_item else ""
        is_sub = bool(it.get("is_substitute"))
        sub_group = str(it.get("substitute_group") or "")
        sub_of_code = sub_of_by_child_id.get(item_id, sub_group if is_sub else "")
        sec_label = str(it.get("section_label") or "")
        name = str(it.get("name") or "")
        spec = str(it.get("spec") or "")

        is_cons_or_pack = _is_consumable_or_packaging(name, spec, sec_label, pno_norm)
        is_direct_parent_or_sibling = (
            item_id in ancestor_ids
            or (it.get("parent_item_id") in ancestor_ids)
            or (it.get("parent_item_id") in matched_item_ids)
            or (not matched_item_ids)
        )

        # Strict 4-status classification
        if is_sub or is_cons_or_pack:
            status = STATUS_RECOMMENDED_UNCONFIRMED
            if is_sub:
                ev = f"{match_evidence_prefix}；BOM 替代料 (主料項次 {sub_of_code or sub_group or '未註明'})，須工程師確認選用"
            elif _is_non_3d_prefix(pno_norm):
                ev = f"{match_evidence_prefix}；非3D標準耗材/包材/標籤前綴 ({pno_norm[:2]})，須工程師確認適用性"
            else:
                ev = f"{match_evidence_prefix}；BOM {sec_label or '耗材/包材'} 項目，須工程師確認規格與用量"
            warning = (
                HISTORICAL_REFERENCE_WARNING
                if match_kind != "EXACT_PART_REV"
                else "須工程師確認規格、背膠/耗材用量與標籤內容，不得未經確認直接套用舊條碼或安規標誌"
            )
        elif match_kind == "EXACT_PART_REV" and is_direct_parent_or_sibling:
            status = STATUS_CONFIRMED_APPLICABLE
            rel_desc = (
                "上層父階組件"
                if item_id in ancestor_ids
                else ("下階子零件" if it.get("parent_item_id") in matched_item_ids else "同父階同層子件")
            )
            ev = (
                f"精準 BOM 父子階層命中 ({doc['bom_id']} / {doc['product_no']} {doc['revision']})，"
                f"父階 {parent_item_code or 'ROOT'}({parent_part_no or doc['product_no']}) → {rel_desc}"
            )
            warning = ""
        else:
            status = STATUS_HISTORICAL_REFERENCE
            ev = (
                f"{match_evidence_prefix}；關聯 BOM {doc['bom_id']} ({doc['product_no']} {doc['revision']}) "
                f"項次 {it['item_code'] or '-'}"
            )
            warning = HISTORICAL_REFERENCE_WARNING

        supports_2d, hint_2d, unknown_params = extract_parametric_2d_hint(
            name=name,
            spec=spec,
            part_no_norm=pno_norm,
            part_bbox_mm=part_bbox_mm,
        )

        derived.append(
            {
                "item_id": item_id,
                "bom_id": doc["bom_id"],
                "bom_filename": doc["filename"],
                "bom_product_no": doc["product_no"],
                "bom_product_code": doc["product_code"],
                "bom_revision": doc["revision"],
                "level": int(it.get("level") or 0),
                "parent_item_id": it.get("parent_item_id"),
                "parent_item_code": parent_item_code,
                "parent_part_no": parent_part_no,
                "assembly": str(it.get("assembly") or ""),
                "item_code": str(it.get("item_code") or ""),
                "part_no": str(it.get("part_no") or ""),
                "part_no_norm": pno_norm,
                "rev3d": str(it.get("rev3d") or ""),
                "rev2d": str(it.get("rev2d") or ""),
                "name": name,
                "spec": spec,
                "qty": it.get("qty"),
                "qty_raw": str(it.get("qty_raw") or ""),
                "unit": str(it.get("unit") or "pcs"),
                "section_label": sec_label,
                "substitute_group": sub_group,
                "is_substitute": is_sub,
                "substitute_of_code": sub_of_code,
                "note": str(it.get("note") or ""),
                "status": status,
                "evidence_basis": ev,
                "applicability_warning": warning,
                "companion_drawings": links_by_item.get(item_id, []),
                "supports_parametric_2d": supports_2d,
                "parametric_2d_hint": hint_2d,
                "unknown_parameters_requiring_confirmation": unknown_params,
            }
        )

    return (derived, skipped_present, bom_summary)


def _is_drawing_exclusively_blind(conn: Any, drawing_file: str) -> bool:
    """Return True if `drawing_file` is linked in `bom_drawing_links` ONLY to blind hold-out BOMs."""
    row = conn.execute(
        """
        SELECT
            COUNT(*) AS total_links,
            COALESCE(
                SUM(CASE WHEN COALESCE(bl.is_blind_holdout, 0) = 0 AND COALESCE(bd.is_blind_holdout, 0) = 0 THEN 1 ELSE 0 END),
                0
            ) AS non_blind_links
        FROM bom_drawing_links bl
        JOIN bom_documents bd ON bd.bom_id = bl.bom_id
        WHERE bl.drawing_file = ?
        """,
        (str(drawing_file),),
    ).fetchone()
    if row is None:
        return False
    return int(row["total_links"] or 0) > 0 and int(row["non_blind_links"] or 0) == 0


def resolve_derived_materials(
    *,
    part_no: Optional[str] = None,
    revision: Optional[str] = None,
    reference_drawing_file: Optional[str] = None,
    similar_drawings: Sequence[Dict[str, Any]] = (),
    part_family: str = "GENERAL",
    present_3d_part_nos: Sequence[str] = (),
    part_bbox_mm: Optional[Sequence[float]] = None,
    historical_db_path: Optional[str | Path] = None,
    include_blind: bool = False,
    generated_verified_items: Sequence[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    """Resolve derived materials via full parent-child BOM hierarchy + 4-status governance."""
    db_path = Path(historical_db_path) if historical_db_path else _default_hist_db_path()

    target_part_norm, rev_in_pno = _normalize_part_token(part_no or "")
    target_rev = normalize_revision(revision or rev_in_pno or "")

    present_3d_norm: Set[str] = set()
    if target_part_norm:
        present_3d_norm.add(target_part_norm)
    for p in present_3d_part_nos or ():
        pn, _ = _normalize_part_token(str(p))
        if pn:
            present_3d_norm.add(pn)

    matched_boms: List[Dict[str, Any]] = []
    all_items: List[Dict[str, Any]] = []
    skipped_present_3d: List[Dict[str, Any]] = []
    seen_item_dedup: Dict[Tuple[str, str, str], int] = {}

    status_priority = {
        STATUS_GENERATED_VERIFIED: 4,
        STATUS_CONFIRMED_APPLICABLE: 3,
        STATUS_RECOMMENDED_UNCONFIRMED: 2,
        STATUS_HISTORICAL_REFERENCE: 1,
    }

    def _add_item(item: Dict[str, Any]) -> None:
        key = (
            str(item.get("part_no_norm") or item.get("item_code") or item.get("item_id")),
            str(item.get("name") or "").strip().lower(),
            str(item.get("item_code") or ""),
        )
        if key in seen_item_dedup:
            idx = seen_item_dedup[key]
            existing = all_items[idx]
            if status_priority.get(item["status"], 0) > status_priority.get(existing["status"], 0):
                all_items[idx] = item
            return
        seen_item_dedup[key] = len(all_items)
        all_items.append(item)

    if db_path.is_file():
        store = BomAndNotesStoreV4(db_path)
        blind_sql = "" if include_blind else "AND bd.is_blind_holdout = 0 AND bi.is_blind_holdout = 0"
        blind_doc_sql = "" if include_blind else "AND bd.is_blind_holdout = 0"
        blind_link_sql = "" if include_blind else "AND bl.is_blind_holdout = 0 AND bd.is_blind_holdout = 0"

        with contextlib.closing(store._connect()) as conn:
            dwg_rows = conn.execute(
                """
                SELECT drawing_file, dxf_path, part_family, drawing_domain
                FROM drawings
                WHERE COALESCE(admin_disabled, 0) = 0
                """
            ).fetchall()
            dwg_path_map = {str(r["drawing_file"]): dict(r) for r in dwg_rows}

            visited_boms: Set[str] = set()

            # -----------------------------------------------------------------
            # Step 1: Exact parent-child BOM resolution by part_no + revision
            # -----------------------------------------------------------------
            if target_part_norm:
                hit_rows = conn.execute(
                    f"""
                    SELECT bi.bom_id, bi.item_id, bi.rev3d, bi.rev2d,
                           bd.revision AS bom_rev, bd.is_old, bd.product_no
                    FROM bom_items bi
                    JOIN bom_documents bd ON bd.bom_id = bi.bom_id
                    WHERE bi.part_no_norm = ? {blind_sql}
                    ORDER BY bd.is_old ASC, bd.revision DESC
                    """,
                    (target_part_norm,),
                ).fetchall()

                # Also check root product_no match (if loaded 3D model is a top-level assembly)
                root_doc_rows = conn.execute(
                    f"""
                    SELECT bd.bom_id, bd.revision AS bom_rev, bd.is_old, bd.product_no
                    FROM bom_documents bd
                    WHERE bd.product_no = ? {blind_doc_sql}
                    ORDER BY bd.is_old ASC, bd.revision DESC
                    """,
                    (target_part_norm,),
                ).fetchall()

                # Group matched item_ids per bom_id and determine exact rev match
                bom_candidates: Dict[str, Dict[str, Any]] = {}
                for r in hit_rows:
                    bid = str(r["bom_id"])
                    entry = bom_candidates.setdefault(
                        bid,
                        {
                            "item_ids": set(),
                            "rev_match": False,
                            "is_old": int(r["is_old"] or 0),
                            "bom_rev": str(r["bom_rev"] or ""),
                        },
                    )
                    entry["item_ids"].add(str(r["item_id"]))
                    item_revs = {
                        normalize_revision(str(r["rev3d"] or "")),
                        normalize_revision(str(r["rev2d"] or "")),
                        normalize_revision(str(r["bom_rev"] or "")),
                    } - {""}
                    if target_rev:
                        if target_rev in item_revs:
                            entry["rev_match"] = True
                    else:
                        # No revision requested -> active non-old exact part_no match counts as rev-compatible
                        if int(r["is_old"] or 0) == 0:
                            entry["rev_match"] = True

                for r in root_doc_rows:
                    bid = str(r["bom_id"])
                    entry = bom_candidates.setdefault(
                        bid,
                        {
                            "item_ids": set(),
                            "rev_match": False,
                            "is_old": int(r["is_old"] or 0),
                            "bom_rev": str(r["bom_rev"] or ""),
                        },
                    )
                    b_rev = normalize_revision(str(r["bom_rev"] or ""))
                    if target_rev:
                        if target_rev == b_rev:
                            entry["rev_match"] = True
                    elif int(r["is_old"] or 0) == 0:
                        entry["rev_match"] = True

                # Rank best BOM first: rev_match desc, is_old asc, bom_rev desc
                ordered_boms = sorted(
                    bom_candidates.items(),
                    key=lambda kv: (1 if kv[1]["rev_match"] else 0, -kv[1]["is_old"], kv[1]["bom_rev"]),
                    reverse=True,
                )

                for bid, info in ordered_boms[:3]:
                    visited_boms.add(bid)
                    mkind = "EXACT_PART_REV" if info["rev_match"] else "EXACT_PART_NO_REV_MISMATCH"
                    ev_pfx = (
                        f"精準料號版本匹配 ({target_part_norm} {target_rev or info['bom_rev']})"
                        if info["rev_match"]
                        else f"同料號但版本不同 ({target_part_norm} 請求={target_rev} vs BOM={info['bom_rev']})"
                    )
                    items_out, skipped_out, bsum = _collect_bom_hierarchy_items(
                        store,
                        bid,
                        matched_item_ids=info["item_ids"],
                        match_kind=mkind,
                        match_evidence_prefix=ev_pfx,
                        include_blind=include_blind,
                        dwg_path_map=dwg_path_map,
                        present_3d_norm=present_3d_norm,
                        part_bbox_mm=part_bbox_mm,
                    )
                    if bsum:
                        matched_boms.append(bsum)
                    for it in items_out:
                        _add_item(it)
                    skipped_present_3d.extend(skipped_out)

            # -----------------------------------------------------------------
            # Step 2: Reference drawing & similar drawings via bom_drawing_links
            # -----------------------------------------------------------------
            ref_files_to_probe: List[Tuple[str, str]] = []
            if reference_drawing_file:
                ref_files_to_probe.append((str(reference_drawing_file), "REFERENCE_DRAWING"))
            for sd in similar_drawings or ():
                if isinstance(sd, dict) and sd.get("drawing_file"):
                    df = str(sd["drawing_file"])
                    if df != reference_drawing_file:
                        ref_files_to_probe.append((df, "SIMILAR_BOM"))

            for df, src_kind in ref_files_to_probe[:4]:
                link_rows = conn.execute(
                    f"""
                    SELECT DISTINCT bl.bom_id, bl.item_id, bl.rev_match, bd.is_old, bd.revision
                    FROM bom_drawing_links bl
                    JOIN bom_documents bd ON bd.bom_id = bl.bom_id
                    WHERE bl.drawing_file = ? {blind_link_sql}
                    ORDER BY bl.rev_match DESC, bd.is_old ASC, bd.revision DESC
                    LIMIT 2
                    """,
                    (df,),
                ).fetchall()
                for lr in link_rows:
                    bid = str(lr["bom_id"])
                    if bid in visited_boms:
                        continue
                    visited_boms.add(bid)
                    m_ids = {str(lr["item_id"])} if lr["item_id"] else set()
                    ev_pfx = (
                        f"參考圖面 ({df}) 關聯歷史 BOM"
                        if src_kind == "REFERENCE_DRAWING"
                        else f"相似歷史圖面 ({df}) 關聯歷史 BOM"
                    )
                    items_out, skipped_out, bsum = _collect_bom_hierarchy_items(
                        store,
                        bid,
                        matched_item_ids=m_ids,
                        match_kind=src_kind,
                        match_evidence_prefix=ev_pfx,
                        include_blind=include_blind,
                        dwg_path_map=dwg_path_map,
                        present_3d_norm=present_3d_norm,
                        part_bbox_mm=part_bbox_mm,
                    )
                    if bsum:
                        matched_boms.append(bsum)
                    for it in items_out:
                        _add_item(it)
                    skipped_present_3d.extend(skipped_out)

            # -----------------------------------------------------------------
            # Step 3: Embedded part numbers inside reference drawing Notes
            # -----------------------------------------------------------------
            if reference_drawing_file:
                ref_df = str(reference_drawing_file)
                ref_allowed = (
                    ref_df in dwg_path_map
                    and (include_blind or not _is_drawing_exclusively_blind(conn, ref_df))
                )
                note_rows = (
                    conn.execute(
                        """
                        SELECT clean_text, note_category
                        FROM drawing_notes_items
                        WHERE drawing_file = ?
                        ORDER BY item_index ASC
                        """,
                        (ref_df,),
                    ).fetchall()
                    if ref_allowed
                    else []
                )
                existing_pnos = {str(it.get("part_no_norm") or "").upper() for it in all_items}
                for nr in note_rows:
                    txt = str(nr["clean_text"] or "")
                    for m in _RE_PART_NO_IN_NOTE.finditer(txt):
                        pno_hit = m.group(1).upper()
                        if pno_hit in present_3d_norm or pno_hit in existing_pnos:
                            continue
                        existing_pnos.add(pno_hit)
                        # Check if a non-disabled, non-blind linked drawing exists in drawings table
                        comp_dwgs: List[Dict[str, Any]] = []
                        for df_k, dinfo in dwg_path_map.items():
                            p_df, _ = extract_part_no_and_rev(df_k)
                            if p_df == pno_hit:
                                if not include_blind and _is_drawing_exclusively_blind(conn, df_k):
                                    continue
                                ok_disk, _rpath = _check_dxf_exists_on_disk(str(dinfo.get("dxf_path") or ""), df_k)
                                comp_dwgs.append(
                                    {
                                        "drawing_file": df_k,
                                        "match_basis": "NOTE_PART_NO_REF",
                                        "rev_match": False,
                                        "part_family": str(dinfo.get("part_family") or ""),
                                        "drawing_domain": str(dinfo.get("drawing_domain") or ""),
                                        "dxf_available_on_disk": ok_disk,
                                        "preview_url": f"/api/v3/reference-drawing/{quote(df_k, safe='')}",
                                    }
                                )
                        is_non3d = _is_non_3d_prefix(pno_hit)
                        _add_item(
                            {
                                "item_id": f"NOTE_REF_{pno_hit}",
                                "bom_id": "",
                                "bom_filename": "",
                                "bom_product_no": "",
                                "bom_product_code": "",
                                "bom_revision": "",
                                "level": 1,
                                "parent_item_id": None,
                                "parent_item_code": "",
                                "parent_part_no": "",
                                "assembly": "",
                                "item_code": "NOTE_REF",
                                "part_no": pno_hit,
                                "part_no_norm": pno_hit,
                                "rev3d": "",
                                "rev2d": "",
                                "name": "參考圖面備註引用料件",
                                "spec": "",
                                "qty": None,
                                "qty_raw": "",
                                "unit": "pcs",
                                "section_label": "備註引用",
                                "substitute_group": "",
                                "is_substitute": False,
                                "substitute_of_code": "",
                                "note": f"來源參考圖面 {reference_drawing_file} 備註引用（已去敏）",
                                "status": STATUS_RECOMMENDED_UNCONFIRMED if is_non3d else STATUS_HISTORICAL_REFERENCE,
                                "evidence_basis": f"參考圖面 ({reference_drawing_file}) 備註內引用之料號，屬歷史參考，須工程師確認適用性",
                                "applicability_warning": HISTORICAL_REFERENCE_WARNING,
                                "companion_drawings": comp_dwgs,
                                "supports_parametric_2d": False,
                                "parametric_2d_hint": None,
                                "unknown_parameters_requiring_confirmation": ["是否為本新件實際沿用之埋入射出/配合件料號"],
                            }
                        )

    # Attach any newly generated and verified 2D sheets
    for gv in generated_verified_items or ():
        if not isinstance(gv, dict):
            continue
        item_copy = dict(gv)
        item_copy["status"] = STATUS_GENERATED_VERIFIED
        _add_item(item_copy)

    # Sort deterministically: status priority -> BOM level -> item_code
    all_items.sort(
        key=lambda x: (
            -status_priority.get(x["status"], 0),
            int(x.get("level") or 0),
            str(x.get("item_code") or ""),
            str(x.get("part_no") or ""),
        )
    )

    status_counts = {st: 0 for st in ALL_DERIVED_STATUSES}
    for it in all_items:
        st = it.get("status")
        if st in status_counts:
            status_counts[st] += 1

    return {
        "schema_version": "v4.derived_materials.1.0",
        "query": {
            "part_no": target_part_norm,
            "revision": target_rev,
            "reference_drawing_file": reference_drawing_file,
            "part_family": part_family,
            "present_3d_part_nos": sorted(present_3d_norm),
            "include_blind": bool(include_blind),
        },
        "matched_boms": matched_boms,
        "status_counts": status_counts,
        "parametric_2d_eligible_count": sum(1 for it in all_items if it.get("supports_parametric_2d")),
        "skipped_present_3d": skipped_present_3d,
        "items": all_items,
        "governance": {
            "blind_holdout_isolated": not bool(include_blind),
            "historical_reference_warning": HISTORICAL_REFERENCE_WARNING,
            "unconfirmed_label_barcode_copy_blocked": True,
        },
    }


def export_derived_bom_csv(derived_items: Sequence[Dict[str, Any]]) -> str:
    """Export derived materials list to clean UTF-8-SIG CSV for spreadsheet review."""
    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM for Excel CJK compatibility
    fieldnames = [
        "status",
        "bom_id",
        "level",
        "item_code",
        "parent_item_code",
        "parent_part_no",
        "part_no",
        "rev3d",
        "rev2d",
        "name",
        "spec",
        "qty",
        "unit",
        "section_label",
        "is_substitute",
        "substitute_group",
        "supports_parametric_2d",
        "evidence_basis",
        "applicability_warning",
        "unknown_parameters_requiring_confirmation",
    ]
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for it in derived_items or ():
        if not isinstance(it, dict):
            continue
        unknowns = it.get("unknown_parameters_requiring_confirmation") or []
        writer.writerow(
            {
                "status": it.get("status", ""),
                "bom_id": it.get("bom_id", ""),
                "level": it.get("level", ""),
                "item_code": it.get("item_code", ""),
                "parent_item_code": it.get("parent_item_code", ""),
                "parent_part_no": it.get("parent_part_no", ""),
                "part_no": it.get("part_no", ""),
                "rev3d": it.get("rev3d", ""),
                "rev2d": it.get("rev2d", ""),
                "name": it.get("name", ""),
                "spec": it.get("spec", ""),
                "qty": "" if it.get("qty") is None else it.get("qty"),
                "unit": it.get("unit", ""),
                "section_label": it.get("section_label", ""),
                "is_substitute": "YES" if it.get("is_substitute") else "NO",
                "substitute_group": it.get("substitute_group", ""),
                "supports_parametric_2d": "YES" if it.get("supports_parametric_2d") else "NO",
                "evidence_basis": it.get("evidence_basis", ""),
                "applicability_warning": it.get("applicability_warning", ""),
                "unknown_parameters_requiring_confirmation": "; ".join(str(u) for u in unknowns),
            }
        )
    return buf.getvalue()


def build_companion_download_zip(
    derived_items: Sequence[Dict[str, Any]],
    *,
    generated_files: Sequence[str | Path | Dict[str, Any]] = (),
    historical_reference_files: Sequence[str | Path | Dict[str, Any]] = (),
    out_zip_path: str | Path,
) -> Path:
    """Package derived BOM CSV + verified generated 2D sheets + strictly separated historical references.

    Directory separation inside ZIP:
    - ``derived_bom.csv``
    - ``manifest.json``
    - ``generated_verified/<filename>`` (ONLY verified newly generated 2D sheets)
    - ``historical_reference/<filename>`` + ``historical_reference/README_REFERENCE_ONLY.txt``
      (NEVER mixed into ``generated_verified/``!)
    """
    out_path = Path(out_zip_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    csv_text = export_derived_bom_csv(derived_items)
    gen_manifest: List[Dict[str, Any]] = []
    ref_manifest: List[Dict[str, Any]] = []

    def _unpack_file_spec(spec: str | Path | Dict[str, Any]) -> Tuple[Optional[Path], str, Dict[str, Any]]:
        if isinstance(spec, dict):
            p = Path(str(spec.get("path") or "")) if spec.get("path") else None
            arc_name = str(spec.get("arcname") or (p.name if p else "")).strip()
            return (p, arc_name, spec)
        p = Path(spec)
        return (p, p.name, {})

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("derived_bom.csv", csv_text.encode("utf-8"))

        # 1. Verified generated 2D files (strictly in generated_verified/)
        used_gen_names: Set[str] = set()
        for fspec in generated_files or ():
            fp, arc_name, meta = _unpack_file_spec(fspec)
            if fp is None or not fp.is_file():
                continue
            # Refuse to place unverified files into generated_verified/
            st = str(meta.get("status") or STATUS_GENERATED_VERIFIED)
            if st != STATUS_GENERATED_VERIFIED:
                continue
            safe_name = Path(arc_name or fp.name).name
            if safe_name in used_gen_names:
                safe_name = f"{fp.stem}_{len(used_gen_names)}{fp.suffix}"
            used_gen_names.add(safe_name)
            arc = f"generated_verified/{safe_name}"
            zf.write(fp, arcname=arc)
            gen_manifest.append({"archive_path": arc, "status": STATUS_GENERATED_VERIFIED, "source_name": fp.name})

        # 2. Historical reference files (strictly isolated in historical_reference/)
        used_ref_names: Set[str] = set()
        for fspec in historical_reference_files or ():
            fp, arc_name, meta = _unpack_file_spec(fspec)
            if fp is None or not fp.is_file():
                continue
            safe_name = Path(arc_name or fp.name).name
            if safe_name in used_ref_names:
                safe_name = f"{fp.stem}_{len(used_ref_names)}{fp.suffix}"
            used_ref_names.add(safe_name)
            arc = f"historical_reference/{safe_name}"
            zf.write(fp, arcname=arc)
            ref_manifest.append(
                {
                    "archive_path": arc,
                    "status": STATUS_HISTORICAL_REFERENCE,
                    "warning": HISTORICAL_REFERENCE_WARNING,
                }
            )

        if ref_manifest:
            zf.writestr(
                "historical_reference/README_REFERENCE_ONLY.txt",
                (
                    "=== 歷史參考圖檔隔離區 (HISTORICAL REFERENCE ONLY) ===\n"
                    f"{HISTORICAL_REFERENCE_WARNING}\n"
                    "本資料夾內所有圖檔僅供工程師比對結構與歷史沿用評估，不得未經確認直接發行或混用至新件正式圖面。\n"
                ).encode("utf-8"),
            )

        manifest = {
            "schema_version": "v4.companion_pack.1.0",
            "generated_at": _utc_iso(),
            "derived_items_count": len(derived_items or ()),
            "status_breakdown": {
                st: sum(1 for it in (derived_items or ()) if isinstance(it, dict) and it.get("status") == st)
                for st in ALL_DERIVED_STATUSES
            },
            "generated_verified_files": gen_manifest,
            "historical_reference_files": ref_manifest,
            "governance_notice": HISTORICAL_REFERENCE_WARNING,
        }
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))

    return out_path
