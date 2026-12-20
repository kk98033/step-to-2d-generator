"""V5-M1B Smart Domain-Separated Corpus Rebuild Tool.

Performs:
1. Strict Blind Holdout Isolation:
   - Converts ONLY the latest-revision DWG of specified holdout part codes into an
     isolated GT directory (`--holdout-gt-dir`) via ODAFileConverter.
   - Guarantees ZERO holdout files enter `_dxf_converted/` or `v5_historical_tolerances.db`.
2. Smart ODA Conversion of Missing Unique DWGs:
   - Discovers unique non-holdout DWGs under `--new-data-root` not yet present in any
     configured DXF cache directory (skipping obvious packaging/barcode/carton/label DWGs).
   - Converts via ODAFileConverter using safe ASCII staging in chunks.
3. Parallel Full V5-M1 Corpus Rebuild:
   - Parses all unique non-holdout DXFs across configured DXF directories using the
     upgraded V5-M1 `DxfParserV3` + `Geometry2DInferV3` across `ProcessPoolExecutor`.
   - Persists `dim_orientation`, `decimal_places`, `spec_tables_json`,
     `stepped_section_spec`, `auxiliary_views`, clean `material_raw`, full
     `drawing_notes_items`, and 4-tier `drawing_domain` + fine-grained `part_family`.
   - Copies existing BOM tables (`bom_documents`, `bom_items`, `bom_assembly_edges`,
     `bom_drawing_links`) from `--v4-db` into the brand-new V5 DB (leaving V4 DB untouched).
   - Verifies holdout count == 0 via SQL before atomic rename.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

# Ensure repository root is importable when invoked as a standalone script
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from drawing_v3_aag.historical_v3.bom_store import (
    BomAndNotesStoreV4,
    extract_part_no_and_rev,
)
from drawing_v3_aag.historical_v3.dxf_parser_v3 import DxfParserV3
from drawing_v3_aag.historical_v3.geometry_2d_infer_v3 import Geometry2DInferV3
from drawing_v3_aag.historical_v3.schema_store import HistoricalToleranceStoreV3

_RE_SKIP_PACKAGING_DWG = re.compile(
    r"(?:外箱條碼|外箱条码|標籤|标签|紙箱|纸箱|托盤|托盘|CARTON|BARCODE|SHIPPING|LABEL|LABLE)",
    re.IGNORECASE,
)
_RE_FALLBACK_PART_CODE = re.compile(
    r"([0-9][A-Z][A-Z0-9]{7,11})(?:[-_]([A-Z]\d{2}))?",
    re.IGNORECASE,
)
_RE_SHEET_SUFFIX = re.compile(r"_(\d)(?:[-_]|$)")

_BOM_TABLES_TO_COPY: Tuple[str, ...] = (
    "bom_documents",
    "bom_items",
    "bom_assembly_edges",
    "bom_drawing_links",
)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _make_case_id(drawing_file: str, handle: str, idx: int, nominal: float) -> str:
    raw = f"{drawing_file}|{handle}|{idx}|{nominal:.4f}"
    return "V5C_" + hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:14].upper()


def _is_holdout_path(path_or_name: str, holdout_codes: Sequence[str]) -> bool:
    up = str(path_or_name or "").upper()
    return any(code.upper() in up for code in holdout_codes if code)


def _derive_clean_dxf_name(filename: str) -> Tuple[str, str, str]:
    """Derive canonical ASCII-safe DXF filename, part_no, and revision from a DWG/DXF name."""
    stem = Path(filename).stem
    pno, rev = extract_part_no_and_rev(stem)
    if not pno:
        m = _RE_FALLBACK_PART_CODE.search(stem)
        if m:
            pno = m.group(1).upper()
            rev = (m.group(2) or "").upper()
    if pno:
        m_sh = _RE_SHEET_SUFFIX.search(stem)
        sh_tag = f"_S{m_sh.group(1)}" if m_sh else ""
        bn = f"{pno}-{rev}{sh_tag}.dxf" if rev else f"{pno}{sh_tag}.dxf"
        return bn, pno, rev
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_") or "UNNAMED"
    return f"{safe}.dxf", safe.upper(), ""


def _rev_sort_key(rev: str) -> Tuple[int, int, str]:
    """Order CAD revisions so R-series (production) > A/B/C-series (prototype) and higher index wins."""
    r = (rev or "").strip().upper()
    if not r:
        return (0, 0, "")
    letter = r[0]
    digits = re.sub(r"\D+", "", r[1:])
    num = int(digits) if digits else 0
    if letter == "R":
        tier = 3
    elif letter in ("P", "M"):
        tier = 2
    else:
        tier = 1
    return (tier, num, r)


def _run_oda_batch(
    jobs: List[Tuple[str, Path]],
    oda_exe: str,
    *,
    chunk_size: int = 80,
    label: str = "ODA",
) -> Dict[str, Any]:
    """Convert [(src_dwg_path, dst_dxf_path), ...] using ODAFileConverter with ASCII staging."""
    if not jobs:
        return {"requested": 0, "converted": 0, "failed": 0}
    if not os.path.isfile(oda_exe):
        raise FileNotFoundError(f"ODAFileConverter not found: {oda_exe}")

    converted = 0
    failed = 0
    with tempfile.TemporaryDirectory(prefix="v5_oda_stage_", ignore_cleanup_errors=True) as tmp_s:
        tmp_root = Path(tmp_s)
        for start in range(0, len(jobs), chunk_size):
            chunk = jobs[start : start + chunk_size]
            in_dir = tmp_root / f"in_{start}"
            out_dir = tmp_root / f"out_{start}"
            in_dir.mkdir(parents=True, exist_ok=True)
            out_dir.mkdir(parents=True, exist_ok=True)

            key_map: Dict[str, Path] = {}
            for i, (src_dwg, dst_dxf) in enumerate(chunk):
                safe_stem = f"F{i:04d}"
                try:
                    shutil.copy2(src_dwg, in_dir / f"{safe_stem}.dwg")
                    key_map[safe_stem] = dst_dxf
                except Exception:
                    failed += 1

            cmd = [oda_exe, str(in_dir), str(out_dir), "ACAD2018", "DXF", "0", "1", "*.dwg"]
            print(
                f"[{label}] batch {start + 1}-{start + len(chunk)} / {len(jobs)} ...",
                flush=True,
            )
            subprocess.run(cmd, check=False, timeout=900, capture_output=True)

            for safe_stem, dst_dxf in key_map.items():
                produced = out_dir / f"{safe_stem}.dxf"
                if produced.is_file() and produced.stat().st_size > 100:
                    dst_dxf.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(produced, dst_dxf)
                    converted += 1
                else:
                    failed += 1

    return {"requested": len(jobs), "converted": converted, "failed": failed}


def convert_holdout_gt_dwgs(
    new_data_root: Path,
    holdout_gt_dir: Path,
    v5_holdout_codes: Sequence[str],
    oda_exe: str,
) -> Dict[str, Any]:
    """Convert ONLY the latest-revision DWG of each V5 blind holdout code into holdout_gt_dir."""
    holdout_gt_dir.mkdir(parents=True, exist_ok=True)
    cands_by_code: Dict[str, List[Tuple[Tuple[int, int, str], int, str, str]]] = {
        c.upper(): [] for c in v5_holdout_codes
    }

    if new_data_root.is_dir():
        for dp, _, fns in os.walk(new_data_root):
            for fn in fns:
                if not fn.lower().endswith(".dwg"):
                    continue
                up = fn.upper()
                fp = os.path.join(dp, fn)
                for code in cands_by_code:
                    if code in up:
                        clean_bn, _pno, rev = _derive_clean_dxf_name(fn)
                        try:
                            sz = os.path.getsize(fp)
                        except OSError:
                            sz = 0
                        cands_by_code[code].append((_rev_sort_key(rev), sz, clean_bn, fp))

    oda_jobs: List[Tuple[str, Path]] = []
    selected: Dict[str, str] = {}
    cached = 0
    for code, cands in cands_by_code.items():
        if not cands:
            continue
        cands.sort(key=lambda it: (it[0], it[1]), reverse=True)
        _, _, clean_bn, src_fp = cands[0]
        dst_p = holdout_gt_dir / clean_bn
        selected[code] = str(dst_p)
        if dst_p.is_file() and dst_p.stat().st_size > 100:
            cached += 1
        else:
            oda_jobs.append((src_fp, dst_p))

    res = _run_oda_batch(oda_jobs, oda_exe, chunk_size=10, label="ODA-HOLDOUT-GT") if oda_jobs else {
        "requested": 0, "converted": 0, "failed": 0
    }
    return {"selected": selected, "cached": cached, **res}


def convert_missing_non_holdout_dwgs(
    new_data_root: Path,
    converted_out_dir: Path,
    existing_dxf_dirs: Sequence[Path],
    all_holdout_codes: Sequence[str],
    oda_exe: str,
) -> Dict[str, Any]:
    """Convert missing unique non-holdout non-packaging DWGs into converted_out_dir."""
    converted_out_dir.mkdir(parents=True, exist_ok=True)
    existing_bns: Set[str] = set()
    for d in existing_dxf_dirs:
        if d.is_dir():
            for p in d.glob("*.dxf"):
                if p.stat().st_size > 100:
                    existing_bns.add(p.name.upper())

    best_by_bn: Dict[str, Tuple[int, str, str]] = {}
    skipped_holdout = 0
    skipped_pkg = 0
    skipped_existing = 0

    if new_data_root.is_dir():
        for dp, _, fns in os.walk(new_data_root):
            for fn in fns:
                if not fn.lower().endswith(".dwg"):
                    continue
                fp = os.path.join(dp, fn)
                if _is_holdout_path(fp, all_holdout_codes):
                    skipped_holdout += 1
                    continue
                if _RE_SKIP_PACKAGING_DWG.search(fn):
                    skipped_pkg += 1
                    continue
                clean_bn, _pno, _rev = _derive_clean_dxf_name(fn)
                key = clean_bn.upper()
                if key in existing_bns:
                    skipped_existing += 1
                    continue
                try:
                    sz = os.path.getsize(fp)
                except OSError:
                    sz = 0
                prev = best_by_bn.get(key)
                if prev is None or sz > prev[0]:
                    best_by_bn[key] = (sz, clean_bn, fp)

    oda_jobs = [(fp, converted_out_dir / clean_bn) for _sz, clean_bn, fp in best_by_bn.values()]
    oda_jobs.sort(key=lambda it: it[1].name)
    res = _run_oda_batch(oda_jobs, oda_exe, chunk_size=80, label="ODA-MISSING") if oda_jobs else {
        "requested": 0, "converted": 0, "failed": 0
    }
    return {
        "skipped_holdout_dwgs": skipped_holdout,
        "skipped_packaging_dwgs": skipped_pkg,
        "skipped_existing_dwgs": skipped_existing,
        "unique_missing_dwgs": len(oda_jobs),
        **res,
    }


def _worker_parse_v5_dxf(job: Dict[str, Any]) -> Dict[str, Any]:
    """ProcessPool worker: parse a single DXF with V5-M1 DxfParserV3 + Geometry2DInferV3."""
    dxf_path = job["dxf_path"]
    clean_bn = job["clean_bn"]
    step_path = job.get("step_path") or ""
    batch_id = job.get("batch_id") or "V5_M1B_REBUILD"
    try:
        parser = DxfParserV3()
        doc, ctx, dims = parser.parse_file(dxf_path, step_path=step_path)
        msp = doc.modelspace()
        infer2d = Geometry2DInferV3(msp, ctx, dims=dims)
        vt = infer2d.get_view_topology()

        is_retrievable_domain = ctx.drawing_domain in ("CORE_MECHANICAL", "ASSEMBLY_MODULE")
        cases: List[Dict[str, Any]] = []
        elig_cnt = 0
        for d_idx, dim in enumerate(dims):
            inf = infer2d.infer_dimension(dim, dims)
            has_tol = bool(dim.is_explicit_tol and dim.tol_mode != "NONE")
            conf = float(inf.get("confidence", 0.5))
            if not is_retrievable_domain:
                tier = f"EXCLUDED_{ctx.drawing_domain}"
                elig = False
            else:
                if conf >= 0.72:
                    tier = "AUTO_2D_HIGH"
                elif conf >= 0.50:
                    tier = "AUTO_2D_MEDIUM"
                else:
                    tier = "UNRESOLVED_LOW"
                elig = bool(
                    has_tol
                    and not dim.is_reference
                    and tier in ("AUTO_2D_HIGH", "AUTO_2D_MEDIUM")
                )
            if elig:
                elig_cnt += 1
            cases.append(
                {
                    "case_id": _make_case_id(clean_bn, dim.entity_handle, d_idx, dim.nominal_value),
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
                    "cpk_symbol": getattr(dim, "cpk_symbol", ""),
                    "tol_mode": dim.tol_mode,
                    "fit_class": dim.fit_class,
                    "upper_dev": dim.upper_dev,
                    "lower_dev": dim.lower_dev,
                    "tol_span": dim.tol_span,
                    "tol_source": dim.tol_source,
                    "is_explicit_tol": has_tol,
                    "drawing_domain": ctx.drawing_domain,
                    "part_family": ctx.part_family,
                    "material_process": ctx.material_process,
                    "feature_role": inf["feature_role"],
                    "feature_subtype": inf["feature_subtype"],
                    "view_type": inf.get("view_type", "front"),
                    "placement_side": inf.get("placement_side"),
                    "clock_angle_deg": inf.get("clock_angle_deg"),
                    "dim_orientation": getattr(dim, "dim_orientation", ""),
                    "decimal_places": getattr(dim, "decimal_places", 2),
                    "evidence_tier": tier,
                    "confidence": conf,
                    "retrieval_eligible": elig,
                    "evidence": list(inf.get("evidence") or []),
                    "aag_match": {},
                    "geometry_2d": inf.get("geometry_2d") or {},
                    "batch_id": batch_id,
                    "scheme_id": "COMPANY_MAIN",
                }
            )

        drawing_dict = {
            "drawing_file": clean_bn,
            "dxf_path": str(Path(dxf_path).resolve()),
            "step_path": step_path,
            "svg_path": "",
            "part_number": ctx.part_number or Path(clean_bn).stem,
            "title_raw": ctx.title_raw,
            "drawing_domain": ctx.drawing_domain,
            "drawing_domain_reason": ctx.drawing_domain_reason,
            "part_family": ctx.part_family,
            "part_family_confidence": ctx.part_family_confidence,
            "material_raw": ctx.material_raw,
            "material_process": ctx.material_process,
            "drawn_by": ctx.drawn_by,
            "has_cpk_notes": ctx.has_cpk_notes,
            "view_count": len(getattr(infer2d, "views", []) or []),
            "dim_count": len(dims),
            "notes_excerpt": ctx.notes_excerpt,
            "process_callouts": list(ctx.process_callouts or []),
            "view_topology": vt,
            "spec_tables": list(vt.get("spec_tables") or []),
            "general_tolerance_table": list(ctx.general_tolerance_table or []),
            "batch_id": batch_id,
            "scheme_id": "COMPANY_MAIN",
            "file_sha256": _file_sha256(dxf_path),
        }
        return {
            "ok": True,
            "clean_bn": clean_bn,
            "drawing": drawing_dict,
            "cases": cases,
            "notes_items": list(ctx.notes_items or []),
            "eligible_cases": elig_cnt,
            "has_spec_tables": bool(vt.get("spec_tables")),
            "has_stepped_section": bool(vt.get("stepped_section_spec")),
            "has_auxiliary": bool(vt.get("auxiliary_views")),
        }
    except Exception as exc:
        return {"ok": False, "clean_bn": clean_bn, "dxf_path": dxf_path, "error": f"{type(exc).__name__}: {exc}"}


def _copy_bom_tables_from_v4(v4_db_path: Path, dst_db_path: Path, holdout_codes: Sequence[str]) -> Dict[str, int]:
    """Copy BOM hierarchy tables from v4 DB into v5 DB cleanly (read-only on v4 DB)."""
    copied: Dict[str, int] = {}
    if not v4_db_path.is_file():
        return copied

    src = sqlite3.connect(f"file:{v4_db_path}?mode=ro", uri=True)
    dst = sqlite3.connect(str(dst_db_path))
    try:
        src_tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        dst_tables = {r[0] for r in dst.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for tbl in _BOM_TABLES_TO_COPY:
            if tbl not in src_tables or tbl not in dst_tables:
                continue
            src_cols = [r[1] for r in src.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
            dst_cols = {r[1] for r in dst.execute(f'PRAGMA table_info("{tbl}")').fetchall()}
            common_cols = [c for c in src_cols if c in dst_cols]
            if not common_cols:
                continue
            col_sql = ", ".join(f'"{c}"' for c in common_cols)
            q_sql = ", ".join("?" for _ in common_cols)
            rows = src.execute(f'SELECT {col_sql} FROM "{tbl}"').fetchall()
            # Filter out any link referencing a holdout drawing_file
            if tbl == "bom_drawing_links" and "drawing_file" in common_cols:
                df_idx = common_cols.index("drawing_file")
                rows = [r for r in rows if not _is_holdout_path(str(r[df_idx] or ""), holdout_codes)]
            if rows:
                dst.executemany(f'INSERT OR REPLACE INTO "{tbl}" ({col_sql}) VALUES ({q_sql})', rows)
            copied[tbl] = len(rows)
        dst.commit()
    finally:
        src.close()
        dst.close()
    return copied


def _load_step_path_map_from_v4(v4_db_path: Path) -> Dict[str, str]:
    """Load existing drawing_file -> step_path mappings from V4 DB (read-only)."""
    if not v4_db_path.is_file():
        return {}
    out: Dict[str, str] = {}
    conn = sqlite3.connect(f"file:{v4_db_path}?mode=ro", uri=True)
    try:
        for df, sp in conn.execute("SELECT drawing_file, step_path FROM drawings WHERE COALESCE(step_path, '') != ''"):
            if df and sp:
                out[str(df).upper()] = str(sp)
    except Exception:
        pass
    finally:
        conn.close()
    return out


def rebuild_v5_corpus(
    *,
    oda_exe: str,
    new_data_root: Path,
    dxf_dirs: Sequence[Path],
    converted_out_dir: Path,
    v4_db_path: Path,
    target_db_path: Path,
    holdout_gt_dir: Path,
    v5_holdout_codes: Sequence[str],
    extra_holdout_codes: Sequence[str] = (),
    workers: int = 8,
    skip_oda: bool = False,
    report_json_path: Optional[Path] = None,
) -> Dict[str, Any]:
    t0 = time.time()
    all_holdouts = list(dict.fromkeys([c.upper() for c in list(v5_holdout_codes) + list(extra_holdout_codes) if c]))

    # Safety guard: never overwrite v4 DB
    if target_db_path.resolve() == v4_db_path.resolve():
        raise ValueError("Refusing to overwrite v4_db_path; target_db_path must be distinct!")

    holdout_gt_summary: Dict[str, Any] = {}
    oda_missing_summary: Dict[str, Any] = {}
    if not skip_oda:
        holdout_gt_summary = convert_holdout_gt_dwgs(
            new_data_root=new_data_root,
            holdout_gt_dir=holdout_gt_dir,
            v5_holdout_codes=v5_holdout_codes,
            oda_exe=oda_exe,
        )
        print(f"[Step 1] Holdout GT conversion: {holdout_gt_summary}", flush=True)

        oda_missing_summary = convert_missing_non_holdout_dwgs(
            new_data_root=new_data_root,
            converted_out_dir=converted_out_dir,
            existing_dxf_dirs=dxf_dirs,
            all_holdout_codes=all_holdouts,
            oda_exe=oda_exe,
        )
        print(f"[Step 2] Missing non-holdout ODA conversion: {oda_missing_summary}", flush=True)

    # Collect unique non-holdout DXFs across all configured directories (priority order)
    step_map = _load_step_path_map_from_v4(v4_db_path)
    ordered_dirs = [converted_out_dir] + [d for d in dxf_dirs if d.resolve() != converted_out_dir.resolve()]
    jobs_by_key: Dict[str, Dict[str, Any]] = {}
    blocked_holdout_dxfs = 0

    for d in ordered_dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.dxf")):
            if not p.is_file() or p.stat().st_size <= 100:
                continue
            if _is_holdout_path(p.name, all_holdouts):
                blocked_holdout_dxfs += 1
                continue
            key = p.name.upper()
            if key not in jobs_by_key:
                jobs_by_key[key] = {
                    "clean_bn": p.name,
                    "dxf_path": str(p.resolve()),
                    "step_path": step_map.get(key, ""),
                    "batch_id": "V5_M1B_REBUILD",
                }

    jobs = sorted(jobs_by_key.values(), key=lambda j: j["clean_bn"])
    print(
        f"[Step 3] Parsing {len(jobs)} unique non-holdout DXFs across {workers} workers "
        f"(blocked_holdout_dxfs={blocked_holdout_dxfs}) ...",
        flush=True,
    )

    target_db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db_path = target_db_path.with_suffix(".db.tmp")
    if tmp_db_path.exists():
        tmp_db_path.unlink()

    hist_store = HistoricalToleranceStoreV3(tmp_db_path)
    bom_store = BomAndNotesStoreV4(tmp_db_path)
    # Use WAL during offline bulk build into temp file for fast single-SSD writes
    with sqlite3.connect(str(tmp_db_path)) as c_wal:
        c_wal.execute("PRAGMA journal_mode=WAL")
        c_wal.execute("PRAGMA synchronous=NORMAL")
    bom_store.ensure_batch_record(
        "V5_M1B_REBUILD",
        batch_name="V5-M1B Domain-Separated Corpus Rebuild",
        source_folder=str(converted_out_dir),
        imported_by="rebuild_v5_corpus.py",
    )

    parsed_ok = 0
    parsed_fail = 0
    total_cases = 0
    eligible_cases = 0
    total_notes_items = 0
    spec_table_dwgs = 0
    stepped_sec_dwgs = 0
    aux_view_dwgs = 0
    errors_sample: List[Dict[str, str]] = []

    domain_counts: Counter[str] = Counter()
    family_counts: Counter[str] = Counter()
    core_family_counts: Counter[str] = Counter()
    orient_counts: Counter[str] = Counter()
    dec_counts: Counter[int] = Counter()

    with ProcessPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = [ex.submit(_worker_parse_v5_dxf, job) for job in jobs]
        for idx_done, fut in enumerate(as_completed(futs), start=1):
            res = fut.result()
            if not res.get("ok"):
                parsed_fail += 1
                if len(errors_sample) < 20:
                    errors_sample.append(
                        {"file": str(res.get("clean_bn")), "error": str(res.get("error"))}
                    )
            else:
                dwg = res["drawing"]
                cases = res["cases"]
                notes_items = res["notes_items"]

                # Final belt-and-suspenders holdout guard before DB write
                if _is_holdout_path(dwg["drawing_file"], all_holdouts) or _is_holdout_path(dwg["part_number"], all_holdouts):
                    blocked_holdout_dxfs += 1
                    continue

                hist_store.upsert_drawing(dwg)
                if cases:
                    hist_store.upsert_cases_batch(cases)
                if notes_items:
                    total_notes_items += bom_store.upsert_drawing_notes(
                        dwg["drawing_file"],
                        notes_items,
                        batch_id="V5_M1B_REBUILD",
                    )

                parsed_ok += 1
                total_cases += len(cases)
                eligible_cases += int(res["eligible_cases"])
                dom = str(dwg["drawing_domain"])
                fam = str(dwg["part_family"])
                domain_counts[dom] += 1
                family_counts[fam] += 1
                if dom == "CORE_MECHANICAL":
                    core_family_counts[fam] += 1
                if res["has_spec_tables"]:
                    spec_table_dwgs += 1
                if res["has_stepped_section"]:
                    stepped_sec_dwgs += 1
                if res["has_auxiliary"]:
                    aux_view_dwgs += 1
                for c in cases:
                    orient_counts[str(c.get("dim_orientation") or "")] += 1
                    dec_counts[int(c.get("decimal_places", 2))] += 1

            if idx_done % 250 == 0 or idx_done == len(jobs):
                elapsed = time.time() - t0
                print(
                    f"  [Progress {idx_done}/{len(jobs)}] ok={parsed_ok} fail={parsed_fail} "
                    f"cases={total_cases} elig={eligible_cases} notes={total_notes_items} ({elapsed:.1f}s)",
                    flush=True,
                )

    # Copy BOM tables from V4 DB (read-only) so BOM & derived-materials features remain intact
    bom_copied = _copy_bom_tables_from_v4(v4_db_path, tmp_db_path, all_holdouts)
    print(f"[Step 4] Copied BOM tables from V4 DB: {bom_copied}", flush=True)

    # Record build run & run strict SQL verification that all holdout codes have 0 rows
    with sqlite3.connect(str(tmp_db_path)) as conn:
        holdout_sql_audit: Dict[str, Dict[str, int]] = {}
        for code in v5_holdout_codes:
            pat = f"%{code.upper()}%"
            d_cnt = conn.execute(
                "SELECT COUNT(*) FROM drawings WHERE UPPER(drawing_file) LIKE ? OR UPPER(part_number) LIKE ? OR UPPER(dxf_path) LIKE ?",
                (pat, pat, pat),
            ).fetchone()[0]
            tc_cnt = conn.execute(
                "SELECT COUNT(*) FROM tolerance_cases WHERE UPPER(drawing_file) LIKE ?",
                (pat,),
            ).fetchone()[0]
            n_cnt = conn.execute(
                "SELECT COUNT(*) FROM drawing_notes_items WHERE UPPER(drawing_file) LIKE ?",
                (pat,),
            ).fetchone()[0]
            holdout_sql_audit[code.upper()] = {
                "drawings": int(d_cnt),
                "tolerance_cases": int(tc_cnt),
                "drawing_notes_items": int(n_cnt),
            }
            if d_cnt != 0 or tc_cnt != 0 or n_cnt != 0:
                raise RuntimeError(f"BLIND HOLDOUT LEAK DETECTED for {code}: {holdout_sql_audit[code.upper()]}")

        auto_high = conn.execute("SELECT COUNT(*) FROM tolerance_cases WHERE evidence_tier = 'AUTO_2D_HIGH'").fetchone()[0]
        auto_med = conn.execute("SELECT COUNT(*) FROM tolerance_cases WHERE evidence_tier = 'AUTO_2D_MEDIUM'").fetchone()[0]
        ver_3d = conn.execute("SELECT COUNT(*) FROM tolerance_cases WHERE evidence_tier = 'VERIFIED_3D_AAG'").fetchone()[0]

    summary = {
        "built_at": _utc_iso(),
        "elapsed_sec": round(time.time() - t0, 2),
        "target_db": str(target_db_path),
        "total_drawings": parsed_ok,
        "failed_drawings": parsed_fail,
        "total_cases": total_cases,
        "eligible_cases": eligible_cases,
        "verified_3d_cases": int(ver_3d),
        "auto_2d_high_cases": int(auto_high),
        "auto_2d_medium_cases": int(auto_med),
        "total_notes_items": total_notes_items,
        "spec_table_drawings": spec_table_dwgs,
        "stepped_section_drawings": stepped_sec_dwgs,
        "auxiliary_view_drawings": aux_view_dwgs,
        "domain_breakdown": dict(domain_counts.most_common()),
        "part_family_breakdown": dict(family_counts.most_common()),
        "core_part_family_breakdown": dict(core_family_counts.most_common()),
        "dim_orientation_breakdown": dict(orient_counts.most_common()),
        "decimal_places_breakdown": {str(k): v for k, v in sorted(dec_counts.items())},
        "bom_tables_copied": bom_copied,
        "holdout_gt_conversion": holdout_gt_summary,
        "oda_missing_conversion": oda_missing_summary,
        "holdout_sql_audit": holdout_sql_audit,
        "errors_sample": errors_sample,
    }
    hist_store.record_build_run(summary)

    # Checkpoint WAL and revert to clean single-file DELETE journal mode before atomic swap
    import gc

    gc.collect()
    c_fin = sqlite3.connect(str(tmp_db_path), timeout=30.0, isolation_level=None)
    try:
        c_fin.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c_fin.execute("PRAGMA journal_mode=DELETE")
    finally:
        c_fin.close()

    # Clean up any residual WAL/SHM sidecar files before atomic swap
    for side in (Path(f"{tmp_db_path}-wal"), Path(f"{tmp_db_path}-shm")):
        if side.exists():
            side.unlink()
    if target_db_path.exists():
        target_db_path.unlink()
    shutil.move(str(tmp_db_path), str(target_db_path))

    if report_json_path is not None:
        report_json_path.parent.mkdir(parents=True, exist_ok=True)
        report_json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== V5 CORPUS REBUILD SUMMARY ===", flush=True)
    print(f"Target DB: {target_db_path}", flush=True)
    print(f"Drawings: {parsed_ok} ok / {parsed_fail} failed | Cases: {total_cases} (eligible: {eligible_cases}) | Notes: {total_notes_items}", flush=True)
    print(f"Special Views: spec_tables={spec_table_dwgs}, stepped_sections={stepped_sec_dwgs}, auxiliary_views={aux_view_dwgs}", flush=True)
    print(f"Domains: {summary['domain_breakdown']}", flush=True)
    print(f"Core Part Families: {summary['core_part_family_breakdown']}", flush=True)
    print(f"Holdout SQL Audit (MUST BE ALL 0): {holdout_sql_audit}", flush=True)
    return summary


def main() -> int:
    repo_root = Path(__file__).resolve().parents[2]
    sandbox_dir = repo_root / "web_app" / "backend" / "data" / "exp_v4_sandbox"
    env_dxf_dirs = [
        d.strip()
        for d in os.environ.get("CAD_REFERENCE_DXF_DIRS", "").split(";")
        if d.strip()
    ]
    ap = argparse.ArgumentParser(description="Rebuild V5 domain-separated historical tolerances SQLite corpus.")
    ap.add_argument(
        "--oda-path",
        default=os.environ.get(
            "CAD_ODA_EXE",
            r"C:\Program Files\ODA\ODAFileConverter 27.11.0\ODAFileConverter.exe",
        ),
    )
    ap.add_argument("--new-data-root", default=os.environ.get("CAD_V5_NEW_DATA_ROOT", ""))
    ap.add_argument(
        "--converted-out",
        default=os.environ.get("CAD_V5_CONVERTED_DXF_DIR", ""),
    )
    ap.add_argument(
        "--dxf-dirs",
        nargs="+",
        default=env_dxf_dirs,
    )
    ap.add_argument(
        "--v4-db",
        default=str(sandbox_dir / "v4_historical_tolerances.db"),
    )
    ap.add_argument(
        "--target-db",
        default=str(sandbox_dir / "v5_historical_tolerances.db"),
    )
    ap.add_argument(
        "--holdout-gt-dir",
        default=str(sandbox_dir / "v5_blind_holdout_gt"),
    )
    ap.add_argument(
        "--holdout-codes",
        nargs="+",
        default=[
            c.strip()
            for c in os.environ.get("CAD_V5_HOLDOUT_CODES", "").split(",")
            if c.strip()
        ],
    )
    ap.add_argument(
        "--extra-holdout-codes",
        nargs="*",
        default=[
            c.strip()
            for c in os.environ.get("CAD_V5_EXTRA_HOLDOUT_CODES", "").split(",")
            if c.strip()
        ],
    )
    ap.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 4))
    ap.add_argument("--skip-oda", action="store_true")
    ap.add_argument(
        "--report-json",
        default=str(sandbox_dir / "v5_corpus_rebuild_report.json"),
    )
    args = ap.parse_args()

    rebuild_v5_corpus(
        oda_exe=args.oda_path,
        new_data_root=Path(args.new_data_root),
        dxf_dirs=[Path(d) for d in args.dxf_dirs],
        converted_out_dir=Path(args.converted_out),
        v4_db_path=Path(args.v4_db),
        target_db_path=Path(args.target_db),
        holdout_gt_dir=Path(args.holdout_gt_dir),
        v5_holdout_codes=args.holdout_codes,
        extra_holdout_codes=args.extra_holdout_codes,
        workers=args.workers,
        skip_oda=args.skip_oda,
        report_json_path=Path(args.report_json) if args.report_json else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
