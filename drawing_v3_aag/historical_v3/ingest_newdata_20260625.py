"""Incremental ingestion of Forcecon 20260625 DXF drawings into V3 Historical DB
with mandatory binary backup + stratified held-out generalization test set (ZERO leakage).

Strictly isolated inside DRAWING_V3_AAG/ — legacy auto_2d_drawing/ & web_app/ are untouched.
"""

from __future__ import annotations

import collections
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

V3_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = V3_ROOT.parents[2]
for p in (REPO_ROOT, V3_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from drawing_v3_aag.historical_v3.build_v3_corpus import _make_case_id
from drawing_v3_aag.historical_v3.dxf_parser_v3 import DxfParserV3
from drawing_v3_aag.historical_v3.geometry_2d_infer_v3 import Geometry2DInferV3
from drawing_v3_aag.historical_v3.schema_store import DEFAULT_V3_HIST_DB, HistoricalToleranceStoreV3

CODE_RE = re.compile(r"([0-9][A-Z0-9]{8,11}(?:-R\d\d)?)", re.I)

REF_DXF_ROOT = REPO_ROOT / "auto_2d_drawing" / "output" / "fan_20260625_autodraw"
STEP_SRC_ROOT = Path(
    os.environ.get("CAD_NEWDATA_STEP_ROOT")
    or str(REPO_ROOT / "web_app" / "backend" / "data" / "exp_v4_sandbox" / "newdata_steps")
)

INGESTED_DXF_DIR = V3_ROOT / "runs" / "historical_v3" / "ingested_20260625_dxf"
HELDOUT_DXF_DIR = V3_ROOT / "runs" / "historical_v3" / "heldout_ground_truth_dxf"
MANIFEST_PATH = V3_ROOT / "runs" / "historical_v3" / "heldout_generalization_manifest.json"
BACKUP_DB_PATH = V3_ROOT / "runs" / "historical_v3" / "v3_historical_tolerances.backup_pre_20260625.db"

# Stratified held-out set: 1-2 paired models per category (10 total), STRICTLY EXCLUDED from DB!
HELDOUT_SPECS: Dict[str, Dict[str, str]] = {
    "1AS2F5000H": {"model_id": "holdout_axial_blade_as2f", "cat": "AXIAL_BLADE", "label": "[盲測未匯入] 軸流扇葉 AS2F (1AS2F5000H)", "mat": "INJECTION_PLASTIC"},
    "1AS2F6000H": {"model_id": "holdout_axial_housing_as2f", "cat": "AXIAL_HOUSING", "label": "[盲測未匯入] 軸流外框 AS2F (1AS2F6000H)", "mat": "INJECTION_PLASTIC"},
    "1FS1Q5000H": {"model_id": "holdout_blower_blade_fs1q", "cat": "BLOWER_BLADE", "label": "[盲測未匯入] 鼓風機葉輪 FS1Q (1FS1Q5000H)", "mat": "INJECTION_PLASTIC"},
    "1FS795000H": {"model_id": "holdout_blower_blade_fs79", "cat": "BLOWER_BLADE", "label": "[盲測未匯入] 鼓風機葉輪 FS79 (1FS795000H)", "mat": "INJECTION_PLASTIC"},
    "1FS0R6000H": {"model_id": "holdout_blower_housing_fs0r", "cat": "BLOWER_HOUSING", "label": "[盲測未匯入] 鼓風機底座 FS0R (1FS0R6000H)", "mat": "INJECTION_PLASTIC"},
    "1FS1N6000H": {"model_id": "holdout_blower_housing_fs1n", "cat": "BLOWER_HOUSING", "label": "[盲測未匯入] 鼓風機底座 FS1N (1FS1N6000H)", "mat": "INJECTION_PLASTIC"},
    "2FS0R3010H": {"model_id": "holdout_dish_fs0r", "cat": "STAMPING_DISH", "label": "[盲測未匯入] 沖壓底盤 FS0R (2FS0R3010H)", "mat": "STAMPING_METAL"},
    "2FS1D3010H": {"model_id": "holdout_dish_fs1d", "cat": "STAMPING_DISH", "label": "[盲測未匯入] 沖壓底盤 FS1D (2FS1D3010H)", "mat": "STAMPING_METAL"},
    "2FS0R1060H": {"model_id": "holdout_cover_fs0r", "cat": "STAMPING_COVER", "label": "[盲測未匯入] 沖壓上蓋 FS0R (2FS0R1060H)", "mat": "STAMPING_METAL"},
    "1FS1N8000H": {"model_id": "holdout_cover_assy_fs1n", "cat": "COVER_ASSY", "label": "[盲測未匯入] 上蓋總成 FS1N (1FS1N8000H)", "mat": "STAMPING_METAL"},
}


def run_ingestion() -> Dict[str, Any]:
    t0 = time.perf_counter()
    db_path = Path(DEFAULT_V3_HIST_DB)
    assert db_path.exists(), f"V3 historical DB not found: {db_path}"

    # 1. Mandatory pre-ingestion backup (never overwrite an existing original backup!)
    if not BACKUP_DB_PATH.exists():
        shutil.copy2(db_path, BACKUP_DB_PATH)
        print(f"[BACKUP] Created pristine backup: {BACKUP_DB_PATH} ({BACKUP_DB_PATH.stat().st_size / 1024:.1f} KB)")
    else:
        print(f"[BACKUP] Preserved existing pre-ingestion backup: {BACKUP_DB_PATH}")

    INGESTED_DXF_DIR.mkdir(parents=True, exist_ok=True)
    HELDOUT_DXF_DIR.mkdir(parents=True, exist_ok=True)

    # Index 3D STEP files in new_data/Maildir/FCN/FAN/20260625
    stp_by_base: Dict[str, Path] = {}
    for sp in STEP_SRC_ROOT.rglob("*"):
        if sp.suffix.lower() in (".stp", ".step"):
            m = CODE_RE.search(sp.stem.upper())
            if m:
                stp_by_base[m.group(1).split("-")[0].upper()] = sp

    # Scan all converted _dwg_reference DXFs
    all_ref_dxfs = sorted(p for p in REF_DXF_ROOT.rglob("*.dxf") if "_dwg_reference" in p.parts)
    store = HistoricalToleranceStoreV3(db_path)
    parser = DxfParserV3()

    ingested_list: List[str] = []
    heldout_records: List[Dict[str, Any]] = []
    errors: List[str] = []
    domain_cnt = collections.Counter()
    fam_cnt = collections.Counter()
    new_cases_total = 0
    new_eligible_total = 0

    for src_dxf in all_ref_dxfs:
        m = CODE_RE.search(src_dxf.stem.upper())
        if not m:
            errors.append(f"No part code in {src_dxf.name}")
            continue
        full_code = m.group(1).upper()
        base_code = full_code.split("-")[0]
        clean_bn = f"{full_code}.dxf"
        series = src_dxf.parts[-3]
        paired_stp = stp_by_base.get(base_code)

        # Strictly segregate held-out generalization models!
        if base_code in HELDOUT_SPECS:
            spec = HELDOUT_SPECS[base_code]
            gt_dst = HELDOUT_DXF_DIR / clean_bn
            shutil.copy2(src_dxf, gt_dst)
            heldout_records.append({
                "model_id": spec["model_id"],
                "name": spec["label"],
                "category": spec["cat"],
                "series": series,
                "part_code": full_code,
                "base_code": base_code,
                "material_process": spec["mat"],
                "step_path": str(paired_stp.resolve()) if paired_stp else "",
                "ground_truth_dxf": str(gt_dst.resolve()),
                "ground_truth_drawing_file": clean_bn,
                "excluded_from_db": True,
            })
            continue

        # Training split -> copy clean DXF + parse + upsert into V3 DB
        dst_dxf = INGESTED_DXF_DIR / clean_bn
        shutil.copy2(src_dxf, dst_dxf)
        try:
            doc, ctx, dims = parser.parse_file(str(dst_dxf), step_path=str(paired_stp) if paired_stp else "")
            msp = doc.modelspace()
            infer2d = Geometry2DInferV3(msp, ctx)
        except Exception as exc:
            errors.append(f"{clean_bn}: {type(exc).__name__}: {exc}")
            continue

        # Ensure known Forcecon mechanical part suffixes aren't misclassified due to garbled original filenames
        if ctx.part_family == "GENERAL":
            if base_code.endswith("5000H"):
                ctx.part_family = "BLADE_IMPELLER"
                ctx.part_family_confidence = 0.85
            elif base_code.endswith("6000H") or base_code.endswith("3010H"):
                ctx.part_family = "CASING"
                ctx.part_family_confidence = 0.85
            elif base_code.endswith("1060H") or base_code.endswith("1061H") or base_code.endswith("8000H"):
                ctx.part_family = "COVER"
                ctx.part_family_confidence = 0.85

        is_core_mech = ctx.drawing_domain == "CORE_MECHANICAL"
        drawing_cases: List[Dict[str, Any]] = []
        for idx, dim in enumerate(dims):
            has_tol = (dim.tol_mode != "NONE") and (not dim.is_reference)
            if (not has_tol) and (not is_core_mech):
                continue
            inf = infer2d.infer_dimension(dim, all_dims=dims)
            role = inf["feature_role"]
            subtype = inf["feature_subtype"]
            conf = float(inf["confidence"])
            evidence = list(inf["evidence"])

            if not is_core_mech:
                tier = f"EXCLUDED_{ctx.drawing_domain}"
                eligible = False
            elif conf >= 0.80:
                tier = "AUTO_2D_HIGH"
                eligible = has_tol
            elif conf >= 0.65:
                tier = "AUTO_2D_MEDIUM"
                eligible = has_tol
            else:
                tier = "UNRESOLVED_LOW"
                eligible = False

            cid = _make_case_id(clean_bn, dim.entity_handle, idx, dim.nominal_value)
            drawing_cases.append({
                "case_id": cid,
                "drawing_file": clean_bn,
                "entity_handle": dim.entity_handle,
                "dim_type": dim.dim_type,
                "dimension_category": dim.dimension_category,
                "nominal_value": dim.nominal_value,
                "prefix": dim.prefix,
                "pattern_count": dim.pattern_count,
                "raw_text": dim.raw_text,
                "is_reference": dim.is_reference,
                "is_critical_cpk": dim.is_critical_cpk,
                "cpk_marker": dim.cpk_marker,
                "tol_mode": dim.tol_mode,
                "fit_class": dim.fit_class,
                "upper_dev": dim.upper_dev,
                "lower_dev": dim.lower_dev,
                "tol_span": dim.tol_span,
                "tol_source": dim.tol_source,
                "is_explicit_tol": bool(has_tol),
                "drawing_domain": ctx.drawing_domain,
                "part_family": ctx.part_family,
                "material_process": ctx.material_process,
                "feature_role": role,
                "feature_subtype": subtype,
                "view_type": inf["view_type"],
                "evidence_tier": tier,
                "confidence": round(conf, 3),
                "retrieval_eligible": eligible,
                "evidence": evidence,
                "aag_match": {},
                "geometry_2d": inf["geometry_2d"],
            })
            new_cases_total += 1
            if eligible:
                new_eligible_total += 1

        store.upsert_drawing({
            "drawing_file": clean_bn,
            "dxf_path": str(dst_dxf.resolve()),
            "step_path": str(paired_stp.resolve()) if paired_stp else "",
            "svg_path": "",
            "part_number": ctx.part_number or full_code,
            "title_raw": ctx.title_raw,
            "drawing_domain": ctx.drawing_domain,
            "drawing_domain_reason": ctx.drawing_domain_reason,
            "part_family": ctx.part_family,
            "part_family_confidence": ctx.part_family_confidence,
            "material_raw": ctx.material_raw,
            "material_process": ctx.material_process,
            "drawn_by": ctx.drawn_by,
            "has_cpk_notes": ctx.has_cpk_notes,
            "view_count": len(infer2d.views),
            "dim_count": len(drawing_cases),
            "notes_excerpt": ctx.notes_excerpt,
            "process_callouts": ctx.process_callouts,
        })
        store.upsert_cases_batch(drawing_cases)
        ingested_list.append(clean_bn)
        domain_cnt[ctx.drawing_domain] += 1
        fam_cnt[ctx.part_family] += 1

    # Strict zero-leakage verification against SQLite!
    con = sqlite3.connect(str(db_path))
    leaks = []
    for rec in heldout_records:
        bc = rec["base_code"]
        cnt = con.execute("SELECT COUNT(*) FROM drawings WHERE UPPER(drawing_file) LIKE ?", (f"%{bc}%",)).fetchone()[0]
        if cnt > 0:
            leaks.append((bc, cnt))
    total_db_drawings = con.execute("SELECT COUNT(*) FROM drawings").fetchone()[0]
    total_db_core = con.execute("SELECT COUNT(*) FROM drawings WHERE drawing_domain='CORE_MECHANICAL'").fetchone()[0]
    total_db_cases = con.execute("SELECT COUNT(*) FROM tolerance_cases").fetchone()[0]
    con.close()
    assert not leaks, f"DATA LEAKAGE DETECTED for held-out models: {leaks}"

    manifest = {
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "backup_db_path": str(BACKUP_DB_PATH.resolve()),
        "ingested_dxf_dir": str(INGESTED_DXF_DIR.resolve()),
        "heldout_dxf_dir": str(HELDOUT_DXF_DIR.resolve()),
        "ingested_count": len(ingested_list),
        "heldout_count": len(heldout_records),
        "db_totals_after": {
            "drawings": total_db_drawings,
            "core_mechanical_drawings": total_db_core,
            "tolerance_cases": total_db_cases,
        },
        "heldout_models": heldout_records,
    }
    MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = {
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "ingested_drawings": len(ingested_list),
        "heldout_models": len(heldout_records),
        "new_cases": new_cases_total,
        "new_eligible_cases": new_eligible_total,
        "domains": dict(domain_cnt),
        "families": dict(fam_cnt),
        "errors": errors,
        "zero_leakage_verified": True,
        "db_totals_after": manifest["db_totals_after"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


if __name__ == "__main__":
    run_ingestion()
