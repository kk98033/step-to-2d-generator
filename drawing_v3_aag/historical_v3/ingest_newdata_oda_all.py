"""Batch-convert and ingest all brand-new DWGs from D:\\School\\力致\\new_data using ODAFileConverter.

Safeguards:
1. Creates a pristine pre-ODA SQLite backup before modifying a single row.
2. Strictly excludes all 10 held-out blind-test base codes (zero data leakage).
3. Skips any drawing already present in v3_historical_tolerances.db.
4. Converts DWGs to DXF via ODAFileConverter in safe ASCII-staged batches of 200.
5. Uses original Chinese filename prefix + DXF title block to strictly quarantine
   NON_MECHANICAL (foam/label/film/tray), STANDARD_HARDWARE (screw/clip/washer),
   and ASSEMBLY_MODULE (solder/paint/final assembly) away from CORE_MECHANICAL.
"""

from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

THIS_DIR = Path(__file__).resolve().parent
V3_ROOT = THIS_DIR.parent
if str(V3_ROOT) not in sys.path:
    sys.path.insert(0, str(V3_ROOT))

from drawing_v3_aag.historical_v3.build_v3_corpus import _make_case_id
from drawing_v3_aag.historical_v3.dxf_parser_v3 import (
    DxfParserV3,
    _DOMAIN_ASSEMBLY_MODULE_TOKENS,
    _DOMAIN_NON_MECHANICAL_TOKENS,
    _DOMAIN_STANDARD_HARDWARE_TOKENS,
    _TITLE_FAMILY_RULES,
)
from drawing_v3_aag.historical_v3.geometry_2d_infer_v3 import Geometry2DInferV3
from drawing_v3_aag.historical_v3.schema_store import DEFAULT_V3_HIST_DB, HistoricalToleranceStoreV3

ODA_EXE = Path(r"C:\Program Files\ODA\ODAFileConverter 27.11.0\ODAFileConverter.exe")
NEW_DATA_ROOT = Path(
    os.environ.get("CAD_NEWDATA_ROOT")
    or str(V3_ROOT.parent / "web_app" / "backend" / "data" / "exp_v4_sandbox" / "newdata_root")
)
HIST_RUNS = V3_ROOT / "runs" / "historical_v3"
BACKUP_DB_PATH = HIST_RUNS / "v3_historical_tolerances.backup_pre_oda_1401.db"
OUT_DXF_DIR = HIST_RUNS / "ingested_oda_newdata_dxf"
SUMMARY_JSON = HIST_RUNS / "oda_ingestion_summary.json"

CODE_RE = re.compile(r"([0-9][A-Z0-9]{6,12}H(?:-[A-Z]\d{2})?)", re.I)

# Strictly excluded 10 blind holdout base codes (ZERO leakage!)
HELDOUT_BASE_CODES = {
    "1AS2F5000H",
    "1AS2F6000H",
    "1FS1Q5000H",
    "1FS795000H",
    "1FS0R6000H",
    "1FS1N6000H",
    "2FS0R3010H",
    "2FS1D3010H",
    "2FS0R1060H",
    "1FS1N8000H",
}


def _apply_filename_domain_guard(ctx: Any, orig_stem: str, base_code: str) -> None:
    """Apply original Chinese filename prefix cues when DXF title block is blank/Big5-garbled."""
    low = orig_stem.lower()
    if not ctx.title_raw or any(ch == "\ufffd" for ch in ctx.title_raw):
        # Extract readable Chinese prefix before part code
        prefix = re.sub(r"[-_]?[0-9][A-Za-z0-9]{6,12}H(?:-[A-Za-z]\d{2})?.*", "", orig_stem).strip("-_ ")
        if prefix:
            ctx.title_raw = prefix

    # Enforce 4-tier domain quarantine from original filename prefix
    if any(tok in low for tok in _DOMAIN_NON_MECHANICAL_TOKENS):
        ctx.drawing_domain = "NON_MECHANICAL"
        ctx.drawing_domain_reason = f"檔名隔離非機構件: {orig_stem[:40]}"
        return
    if any(tok in low for tok in _DOMAIN_STANDARD_HARDWARE_TOKENS):
        ctx.drawing_domain = "STANDARD_HARDWARE"
        ctx.drawing_domain_reason = f"檔名隔離標準件: {orig_stem[:40]}"
        return
    if any(tok in low for tok in _DOMAIN_ASSEMBLY_MODULE_TOKENS):
        ctx.drawing_domain = "ASSEMBLY_MODULE"
        ctx.drawing_domain_reason = f"檔名隔離模組/組合件: {orig_stem[:40]}"
        return

    # If still GENERAL/UNKNOWN family, infer from original Chinese filename tokens
    if ctx.part_family in ("GENERAL", "UNKNOWN", ""):
        for fam, toks, conf in _TITLE_FAMILY_RULES:
            if fam == "ASSEMBLY":
                continue
            if any(tok in low for tok in toks):
                ctx.part_family = fam
                ctx.part_family_confidence = round(min(0.85, conf), 2)
                break
        if ctx.part_family in ("GENERAL", "UNKNOWN", ""):
            if base_code.endswith("5000H"):
                ctx.part_family = "BLADE_IMPELLER"
                ctx.part_family_confidence = 0.85
            elif base_code.endswith("6000H") or base_code.endswith("3010H"):
                ctx.part_family = "CASING"
                ctx.part_family_confidence = 0.85
            elif base_code.endswith(("1060H", "1061H", "8000H")):
                ctx.part_family = "COVER"
                ctx.part_family_confidence = 0.85
            elif base_code.startswith("1H"):
                ctx.part_family = "HEATSINK"
                ctx.part_family_confidence = 0.85


def run_oda_ingestion(batch_size: int = 200) -> Dict[str, Any]:
    t0 = time.perf_counter()
    assert ODA_EXE.is_file(), f"ODAFileConverter not found: {ODA_EXE}"
    db_path = Path(DEFAULT_V3_HIST_DB)
    assert db_path.is_file(), f"DB not found: {db_path}"

    # 1. Pristine backup
    if not BACKUP_DB_PATH.exists():
        shutil.copy2(db_path, BACKUP_DB_PATH)
        print(f"[BACKUP] Saved pristine backup: {BACKUP_DB_PATH} ({BACKUP_DB_PATH.stat().st_size/1024/1024:.1f} MB)", flush=True)
    else:
        print(f"[BACKUP] Preserved existing backup: {BACKUP_DB_PATH}", flush=True)

    OUT_DXF_DIR.mkdir(parents=True, exist_ok=True)

    # 2. Index existing DB drawings
    conn = sqlite3.connect(str(db_path))
    existing_files = {r[0].upper() for r in conn.execute("SELECT drawing_file FROM drawings").fetchall()}
    existing_stems = {Path(x).stem.upper() for x in existing_files}
    conn.close()

    # 3. Collect all brand-new DWGs (strictly skipping heldout + existing)
    candidates: List[Dict[str, Any]] = []
    seen_codes: set[str] = set()
    skipped_heldout = 0
    skipped_existing = 0
    skipped_dup = 0

    for dwg_p in sorted(NEW_DATA_ROOT.rglob("*.dwg")):
        rel = dwg_p.relative_to(NEW_DATA_ROOT)
        area = "\\".join(rel.parts[:3]) if rel.parts[0] == "Maildir" else rel.parts[0]
        m = CODE_RE.search(dwg_p.stem.upper())
        if m:
            code = m.group(1).upper()
        else:
            h8 = hashlib.md5(str(rel).encode("utf-8", errors="ignore")).hexdigest()[:8].upper()
            code = f"DWG_{h8}"
        base = code.split("-")[0]
        if base in HELDOUT_BASE_CODES:
            skipped_heldout += 1
            continue
        clean_bn = f"{code}.dxf"
        if clean_bn.upper() in existing_files or code in existing_stems or any(s.startswith(code) for s in existing_stems):
            skipped_existing += 1
            continue
        if code in seen_codes:
            skipped_dup += 1
            continue
        seen_codes.add(code)
        candidates.append({
            "src_dwg": dwg_p,
            "code": code,
            "base": base,
            "clean_bn": clean_bn,
            "orig_stem": dwg_p.stem,
            "area": area,
        })

    print(
        f"[SCAN] Brand-new unique DWGs to convert: {len(candidates)} "
        f"(skipped_existing={skipped_existing}, skipped_heldout={skipped_heldout}, skipped_dup={skipped_dup})",
        flush=True,
    )

    # 4. Convert via ODAFileConverter in safe batches
    stage_in = HIST_RUNS / "_oda_stage_in"
    stage_out = HIST_RUNS / "_oda_stage_out"
    converted_items: List[Dict[str, Any]] = []
    oda_failed: List[str] = []

    for b_start in range(0, len(candidates), batch_size):
        batch = candidates[b_start : b_start + batch_size]
        if stage_in.exists():
            shutil.rmtree(stage_in, ignore_errors=True)
        if stage_out.exists():
            shutil.rmtree(stage_out, ignore_errors=True)
        stage_in.mkdir(parents=True, exist_ok=True)
        stage_out.mkdir(parents=True, exist_ok=True)

        batch_map: List[Tuple[Dict[str, Any], Path, Path]] = []
        for idx_in_b, item in enumerate(batch):
            dst_dxf_final = OUT_DXF_DIR / item["clean_bn"]
            if dst_dxf_final.is_file() and dst_dxf_final.stat().st_size > 1000:
                converted_items.append({**item, "dxf_path": dst_dxf_final})
                continue
            ascii_name = f"B{b_start:04d}_{idx_in_b:03d}_{item['code']}.dwg"
            stg_dwg = stage_in / ascii_name
            shutil.copy2(item["src_dwg"], stg_dwg)
            stg_dxf = stage_out / (Path(ascii_name).stem + ".dxf")
            batch_map.append((item, stg_dxf, dst_dxf_final))

        if batch_map:
            cmd = [
                str(ODA_EXE),
                str(stage_in),
                str(stage_out),
                "ACAD2018",
                "DXF",
                "0",
                "1",
                "*.dwg",
            ]
            t_b = time.perf_counter()
            subprocess.run(cmd, check=False, timeout=300)
            ok_b = 0
            for item, stg_dxf, dst_dxf_final in batch_map:
                if stg_dxf.is_file() and stg_dxf.stat().st_size > 500:
                    shutil.move(str(stg_dxf), str(dst_dxf_final))
                    converted_items.append({**item, "dxf_path": dst_dxf_final})
                    ok_b += 1
                else:
                    oda_failed.append(f"{item['code']} ({item['orig_stem']})")
            print(
                f"[ODA] Batch {b_start//batch_size + 1}/{(len(candidates)+batch_size-1)//batch_size}: "
                f"converted {ok_b}/{len(batch_map)} in {time.perf_counter()-t_b:.1f}s",
                flush=True,
            )

    shutil.rmtree(stage_in, ignore_errors=True)
    shutil.rmtree(stage_out, ignore_errors=True)

    # 5. Parse & ingest all converted DXFs into v3_historical_tolerances.db
    store = HistoricalToleranceStoreV3(db_path)
    parser = DxfParserV3()

    domain_cnt = collections.Counter()
    fam_cnt = collections.Counter()
    area_cnt = collections.Counter()
    parse_errors: List[str] = []
    ingested_ok = 0
    new_cases_total = 0
    new_core_explicit = 0

    for i, item in enumerate(converted_items, 1):
        dxf_p: Path = item["dxf_path"]
        clean_bn = item["clean_bn"]
        try:
            doc, ctx, dims = parser.parse_file(str(dxf_p), step_path="")
            _apply_filename_domain_guard(ctx, item["orig_stem"], item["base"])
            msp = doc.modelspace()
            infer2d = Geometry2DInferV3(msp, ctx)
        except Exception as exc:
            parse_errors.append(f"{clean_bn}: {type(exc).__name__}: {exc}")
            continue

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
                "measured_value": dim.measured_value,
                "prefix": dim.prefix,
                "pattern_count": dim.pattern_count,
                "raw_text": dim.raw_text,
                "clean_text": dim.clean_text,
                "layer": dim.layer,
                "is_reference": dim.is_reference,
                "is_critical_cpk": dim.is_critical_cpk,
                "cpk_marker": dim.cpk_marker,
                "tol_mode": dim.tol_mode,
                "fit_class": dim.fit_class,
                "upper_dev": dim.upper_dev,
                "lower_dev": dim.lower_dev,
                "tol_span": dim.tol_span,
                "tol_source": dim.tol_source,
                "is_explicit_tol": has_tol,
                "feature_role": role,
                "feature_subtype": subtype,
                "view_name": inf.get("view_name", ""),
                "drawing_domain": ctx.drawing_domain,
                "part_family": ctx.part_family,
                "material_process": ctx.material_process,
                "evidence_tier": tier,
                "confidence": conf,
                "retrieval_eligible": eligible,
                "geometry_evidence": evidence,
                "step_match_info": {},
            })
            if eligible:
                new_core_explicit += 1

        store.upsert_drawing({
            "drawing_file": clean_bn,
            "dxf_path": str(dxf_p.resolve()),
            "step_path": "",
            "svg_path": "",
            "part_number": ctx.part_number or item["code"],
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
            "dim_count": len(dims),
            "notes_excerpt": ctx.notes_excerpt,
            "process_callouts": ctx.process_callouts,
        })
        if drawing_cases:
            store.upsert_cases_batch(drawing_cases)

        ingested_ok += 1
        new_cases_total += len(drawing_cases)
        domain_cnt[ctx.drawing_domain] += 1
        if is_core_mech:
            fam_cnt[ctx.part_family] += 1
        area_cnt[item["area"]] += 1
        if i % 150 == 0 or i == len(converted_items):
            print(
                f"[INGEST] {i}/{len(converted_items)} | ok={ingested_ok} | CORE={domain_cnt['CORE_MECHANICAL']} "
                f"| new_cases={new_cases_total} (explicit_eligible={new_core_explicit}) | err={len(parse_errors)}",
                flush=True,
            )

    # 6. Verify ZERO leakage on all 10 held-out models + final DB totals
    conn = sqlite3.connect(str(db_path))
    leaks = []
    for bc in sorted(HELDOUT_BASE_CODES):
        n = conn.execute("SELECT COUNT(*) FROM drawings WHERE drawing_file LIKE ?", (f"%{bc}%",)).fetchone()[0]
        if n > 0:
            leaks.append((bc, n))
    db_total_dwgs = conn.execute("SELECT COUNT(*) FROM drawings").fetchone()[0]
    db_core_dwgs = conn.execute("SELECT COUNT(*) FROM drawings WHERE drawing_domain='CORE_MECHANICAL'").fetchone()[0]
    db_total_cases = conn.execute("SELECT COUNT(*) FROM tolerance_cases").fetchone()[0]
    db_core_exp = conn.execute(
        "SELECT COUNT(*) FROM tolerance_cases WHERE drawing_domain='CORE_MECHANICAL' AND is_explicit_tol=1 AND is_reference=0"
    ).fetchone()[0]
    db_fam_dist = dict(conn.execute(
        "SELECT part_family, COUNT(*) FROM drawings WHERE drawing_domain='CORE_MECHANICAL' GROUP BY part_family"
    ).fetchall())
    conn.close()

    summary = {
        "elapsed_s": round(time.perf_counter() - t0, 1),
        "backup_db": str(BACKUP_DB_PATH),
        "candidates_scanned": len(candidates),
        "oda_converted": len(converted_items),
        "oda_failed_count": len(oda_failed),
        "ingested_ok": ingested_ok,
        "parse_errors_count": len(parse_errors),
        "new_cases_total": new_cases_total,
        "new_core_explicit_eligible": new_core_explicit,
        "new_by_area": dict(area_cnt),
        "new_by_domain": dict(domain_cnt),
        "new_core_by_family": dict(fam_cnt),
        "zero_leakage_verified": len(leaks) == 0,
        "leaks": leaks,
        "db_totals_after": {
            "total_drawings": db_total_dwgs,
            "core_mechanical_drawings": db_core_dwgs,
            "total_tolerance_cases": db_total_cases,
            "core_explicit_eligible_cases": db_core_exp,
            "core_by_family": db_fam_dist,
        },
        "oda_failed_sample": oda_failed[:20],
        "parse_errors_sample": parse_errors[:20],
    }
    SUMMARY_JSON.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("=== ODA INGESTION COMPLETE ===", flush=True)
    print(json.dumps(summary["db_totals_after"], ensure_ascii=False), flush=True)
    print("new_by_domain:", summary["new_by_domain"], flush=True)
    print("new_core_by_family:", summary["new_core_by_family"], flush=True)
    print("zero_leakage_verified:", summary["zero_leakage_verified"], flush=True)
    return summary


if __name__ == "__main__":
    run_oda_ingestion()
