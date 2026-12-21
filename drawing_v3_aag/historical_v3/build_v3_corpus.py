"""Batch Builder & Before/After Auditor for V3 Intelligent Historical Tolerance Corpus.

Runs on the real Forcecon DXF corpus (default: the exact 300 drawings from legacy
feature_case_base.json for apples-to-apples Before/After comparison, or --all-cached
for the full 1,744 DXF archive).

Writes ONLY to DRAWING_V3_AAG/runs/historical_v3/ (SQLite DB + audit_report.json).
Never modifies legacy feature_case_base.json or any production database.
"""

from __future__ import annotations

import argparse
import collections
import glob
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[4]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from drawing_v3_aag.historical_v3.aag_3d_linker_v3 import (
    Aag3DLinkerV3,
)
from drawing_v3_aag.historical_v3.dxf_parser_v3 import (
    DxfParserV3,
)
from drawing_v3_aag.historical_v3.geometry_2d_infer_v3 import (
    Geometry2DInferV3,
)
from drawing_v3_aag.historical_v3.schema_store import (
    DEFAULT_V3_HIST_DB,
    DEFAULT_V3_HIST_DIR,
    HistoricalToleranceStoreV3,
)

LEGACY_CASE_BASE_PATH = _REPO_ROOT / "auto_2d_drawing" / "tolerance" / "data" / "feature_case_base.json"
LEGACY_MANIFEST_PATH = _REPO_ROOT / "auto_2d_drawing" / "tolerance" / "data" / "historical_pair_manifest.json"
SVG_CACHE_DIR = _REPO_ROOT / "auto_2d_drawing" / "tolerance" / "data" / "svg_cache"
DEFAULT_DXF_CACHE_DIR = Path(
    os.environ.get("CAD_REFERENCE_DIR")
    or str(_REPO_ROOT / "auto_2d_drawing" / "tolerance" / "data" / "dxf_cache")
)


def _stem_base(name: str) -> str:
    stem = Path(name).stem.upper()
    # Strip revision suffixes like -R01, _R02, _A01
    import re
    stem = re.sub(r"[-_](?:R|A)\d{1,2}.*$", "", stem)
    return stem


def _load_step_pair_map() -> Dict[str, str]:
    """Build strictly trusted drawing_basename_lower -> existing step_path map.

    Only accepts exact/component part-number matches (never cross-model global guesses).
    """
    pair_map: Dict[str, str] = {}

    if LEGACY_MANIFEST_PATH.exists():
        try:
            with open(LEGACY_MANIFEST_PATH, "r", encoding="utf-8") as f:
                man = json.load(f)
            for item in man.get("verification_pairs") or []:
                source = str(item.get("pair_source") or item.get("source") or "").upper()
                if "GLOBAL" in source:
                    continue
                dxf_p = item.get("dxf_path") or ""
                step_p = item.get("step_path") or ""
                if not (dxf_p and step_p and os.path.exists(step_p)):
                    continue
                # Verify part-number stem overlap so unrelated STEPs are never linked
                d_base = _stem_base(dxf_p)
                s_upper = Path(step_p).stem.upper()
                if len(d_base) >= 5 and (d_base in s_upper or d_base[:6] in s_upper):
                    pair_map[os.path.basename(dxf_p).lower()] = step_p
        except Exception:
            pass

    if LEGACY_CASE_BASE_PATH.exists():
        try:
            with open(LEGACY_CASE_BASE_PATH, "r", encoding="utf-8") as f:
                cb = json.load(f)
            cases = cb if isinstance(cb, list) else cb.get("cases", [])
            for c in cases:
                meta = c.get("source_metadata") or {}
                df = meta.get("drawing_file") or ""
                sp = meta.get("step_path") or ""
                if not (df and sp and os.path.exists(sp)):
                    continue
                d_base = _stem_base(df)
                s_upper = Path(sp).stem.upper()
                if len(d_base) >= 5 and (d_base in s_upper or d_base[:6] in s_upper):
                    pair_map.setdefault(os.path.basename(df).lower(), sp)
        except Exception:
            pass

    return pair_map


def _collect_target_drawings(all_cached: bool = False, limit: int = 0) -> Tuple[List[Dict[str, str]], Dict[str, Any]]:
    """Collect target DXFs and compute legacy baseline stats."""
    dxf_index: Dict[str, str] = {}
    if DEFAULT_DXF_CACHE_DIR.exists():
        for p in glob.glob(str(DEFAULT_DXF_CACHE_DIR / "*.dxf")):
            dxf_index[os.path.basename(p).lower()] = p

    svg_index: Dict[str, str] = {}
    if SVG_CACHE_DIR.exists():
        for p in glob.glob(str(SVG_CACHE_DIR / "*.svg")):
            svg_index[Path(p).stem.lower()] = p

    step_pair_map = _load_step_pair_map()

    # Read legacy baseline metrics
    legacy_stats: Dict[str, Any] = {}
    legacy_drawings: Dict[str, str] = {}
    if LEGACY_CASE_BASE_PATH.exists():
        with open(LEGACY_CASE_BASE_PATH, "r", encoding="utf-8") as f:
            cb = json.load(f)
        cases = cb if isinstance(cb, list) else cb.get("cases", [])
        status_cnt = collections.Counter(c.get("verification_status") for c in cases)
        legacy_stats = {
            "total_cases": len(cases),
            "auto_verified": status_cnt.get("AUTO_VERIFIED", 0),
            "review_candidate": status_cnt.get("REVIEW_CANDIDATE", 0),
            "auto_extracted_unresolved": status_cnt.get("AUTO_EXTRACTED", 0),
            "verified_rate_pct": round(100.0 * status_cnt.get("AUTO_VERIFIED", 0) / max(1, len(cases)), 2),
        }
        for c in cases:
            meta = c.get("source_metadata") or {}
            df = meta.get("drawing_file") or ""
            bn = os.path.basename(df)
            if not bn:
                continue
            key = bn.lower()
            if key not in legacy_drawings:
                actual = df if os.path.exists(df) else dxf_index.get(key, "")
                if actual:
                    legacy_drawings[key] = actual
        legacy_stats["unique_drawings"] = len(legacy_drawings)

    targets: List[Dict[str, str]] = []
    if all_cached:
        source_map = dict(dxf_index)
        source_map.update(legacy_drawings)
    else:
        source_map = legacy_drawings

    for key in sorted(source_map.keys()):
        dxf_p = source_map[key]
        bn = os.path.basename(dxf_p)
        stem_l = Path(bn).stem.lower()
        targets.append(
            {
                "drawing_file": bn,
                "dxf_path": dxf_p,
                "step_path": step_pair_map.get(key, ""),
                "svg_path": svg_index.get(stem_l, ""),
            }
        )
    if limit > 0:
        targets = targets[:limit]
    return targets, legacy_stats


def _make_case_id(drawing_file: str, handle: str, idx: int, nominal: float) -> str:
    raw = f"{drawing_file}|{handle}|{idx}|{nominal:.4f}"
    h = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
    stem = Path(drawing_file).stem
    return f"v3h_{stem}_{h}"


def build_v3_historical_corpus(
    db_path: Optional[str | Path] = None,
    all_cached: bool = False,
    limit: int = 0,
    enable_3d_aag: bool = True,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    store = HistoricalToleranceStoreV3(db_path or DEFAULT_V3_HIST_DB)
    store.clear_all()

    targets, legacy_stats = _collect_target_drawings(all_cached=all_cached, limit=limit)
    parser = DxfParserV3()
    linker = Aag3DLinkerV3() if enable_3d_aag else None

    tier_cnt = collections.Counter()
    domain_drawings_cnt = collections.Counter()
    domain_cases_cnt = collections.Counter()
    role_cnt = collections.Counter()
    fam_cnt = collections.Counter()
    mat_cnt = collections.Counter()
    tol_shape_cnt = collections.Counter()
    cpk_eligible = 0
    errors: List[str] = []
    sample_records: List[Dict[str, Any]] = []
    sampled_fams = collections.Counter()
    total_cases = 0
    eligible_cases = 0
    step_linked_drawings = 0

    for item in targets:
        bn = item["drawing_file"]
        dxf_p = item["dxf_path"]
        step_p = item["step_path"]
        svg_p = item["svg_path"]

        try:
            doc, ctx, dims = parser.parse_file(dxf_p, step_path=step_p)
            msp = doc.modelspace()
            infer2d = Geometry2DInferV3(msp, ctx, dims=dims)
        except Exception as exc:
            errors.append(f"{bn}: {type(exc).__name__}: {exc}")
            continue

        # Refine drawing part_family with 3D AAG if title block was empty and STEP exists
        drawing_cases: List[Dict[str, Any]] = []
        any_3d_hit = False

        is_core_mech = ctx.drawing_domain == "CORE_MECHANICAL"
        for idx, dim in enumerate(dims):
            # For non-core drawings skip non-toleranced & reference dims to stay fast;
            # For CORE_MECHANICAL drawings preserve ALL dims (explicit-tol, general-tol, AND reference dims "( )")
            # with strict retrieval_eligible gating so tolerance recommendation stays 100% pure!
            has_tol = (dim.tol_mode != "NONE") and (not dim.is_reference)
            if (not has_tol) and (not is_core_mech):
                continue

            inf = infer2d.infer_dimension(dim, all_dims=dims)
            role = inf["feature_role"]
            subtype = inf["feature_subtype"]
            conf = float(inf["confidence"])
            evidence = list(inf["evidence"])
            aag_match: Optional[Dict[str, Any]] = None

            if linker is not None and step_p and is_core_mech:
                aag_match = linker.link_dimension(step_p, dim, role, conf)
                if aag_match and aag_match.get("verified"):
                    any_3d_hit = True
                    role = str(aag_match["feature_role"])
                    conf = max(conf, float(aag_match["confidence"]))
                    evidence.append(str(aag_match["reason"]))
                    # If drawing title block didn't reveal part family, borrow from 3D AAG!
                    if ctx.part_family == "GENERAL" and aag_match.get("aag_part_family") not in (None, "GENERAL"):
                        ctx.part_family = str(aag_match["aag_part_family"])
                        ctx.part_family_confidence = 0.88

            # Determine evidence tier & automatic eligibility:
            # - retrieval_eligible=True ONLY for CORE_MECHANICAL + explicit tolerance (keeps tolerance engine 100% pure!)
            # - general-tolerance CORE_MECHANICAL dims (has_tol=False) keep their tier for full-drawing similarity & 1-click apply!
            if not is_core_mech:
                tier = f"EXCLUDED_{ctx.drawing_domain}"
                eligible = False
                evidence.append(f"自動排除非核心機構圖面: {ctx.drawing_domain_reason}")
            elif aag_match and aag_match.get("verified"):
                tier = "VERIFIED_3D_AAG"
                eligible = has_tol
            elif conf >= 0.80:
                tier = "AUTO_2D_HIGH"
                eligible = has_tol
            elif conf >= 0.65:
                tier = "AUTO_2D_MEDIUM"
                eligible = has_tol
            else:
                tier = "UNRESOLVED_LOW"
                eligible = False
            if is_core_mech and not has_tol:
                evidence.append("一般公差標註（供全圖相似度與原圖套用規則使用）")

            cid = _make_case_id(bn, dim.entity_handle, idx, dim.nominal_value)
            rec = {
                "case_id": cid,
                "drawing_file": bn,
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
                "is_explicit_tol": bool(has_tol),
                "drawing_domain": ctx.drawing_domain,
                "part_family": ctx.part_family,
                "material_process": ctx.material_process,
                "feature_role": role,
                "feature_subtype": subtype,
                "view_type": inf["view_type"],
                "placement_side": inf.get("placement_side"),
                "clock_angle_deg": inf.get("clock_angle_deg"),
                "evidence_tier": tier,
                "confidence": round(conf, 3),
                "retrieval_eligible": eligible,
                "evidence": evidence,
                "aag_match": aag_match or {},
                "geometry_2d": inf["geometry_2d"],
            }
            drawing_cases.append(rec)

            total_cases += 1
            tier_cnt[tier] += 1
            domain_cases_cnt[ctx.drawing_domain] += 1
            if eligible:
                eligible_cases += 1
                role_cnt[role] += 1
                if dim.is_critical_cpk:
                    cpk_eligible += 1
                # Tolerance sign shape stats
                u, l = dim.upper_dev, dim.lower_dev
                if dim.tol_mode == "FIT":
                    tol_shape_cnt["ISO_FIT"] += 1
                elif u is not None and l is not None:
                    if u < 0 and l < 0:
                        tol_shape_cnt["DUAL_NEGATIVE"] += 1
                    elif u > 0 and l > 0:
                        tol_shape_cnt["DUAL_POSITIVE"] += 1
                    elif abs(u + l) < 1e-6:
                        tol_shape_cnt["SYMMETRIC"] += 1
                    else:
                        tol_shape_cnt["ASYMMETRIC_ZERO"] += 1

                # Collect diverse human-auditable samples
                if len(sample_records) < 24 and sampled_fams[(ctx.part_family, role)] < 2:
                    sampled_fams[(ctx.part_family, role)] += 1
                    sample_records.append(
                        {
                            "drawing_file": bn,
                            "title_raw": ctx.title_raw,
                            "part_family": ctx.part_family,
                            "material_process": ctx.material_process,
                            "nominal": dim.nominal_value,
                            "prefix": dim.prefix,
                            "upper_dev": dim.upper_dev,
                            "lower_dev": dim.lower_dev,
                            "fit_class": dim.fit_class,
                            "cpk": dim.cpk_marker or ("" if not dim.is_critical_cpk else "CPK"),
                            "feature_role": role,
                            "tier": tier,
                            "confidence": round(conf, 3),
                            "evidence": evidence[:4],
                        }
                    )

        if any_3d_hit:
            step_linked_drawings += 1
        domain_drawings_cnt[ctx.drawing_domain] += 1
        fam_cnt[ctx.part_family] += 1
        mat_cnt[ctx.material_process] += 1

        store.upsert_drawing(
            {
                "drawing_file": bn,
                "dxf_path": dxf_p,
                "step_path": step_p,
                "svg_path": svg_p,
                "part_number": ctx.part_number,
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
                "view_topology": infer2d.get_view_topology(),
                "general_tolerance_table": list(ctx.general_tolerance_table or []),
            }
        )
        store.upsert_cases_batch(drawing_cases)

    elapsed = round(time.perf_counter() - t0, 2)
    high_plus_3d = tier_cnt["VERIFIED_3D_AAG"] + tier_cnt["AUTO_2D_HIGH"]
    core_total_cases = domain_cases_cnt["CORE_MECHANICAL"]
    summary = {
        "db_path": str(store.db_path),
        "elapsed_seconds": elapsed,
        "scope": "ALL_CACHED_DXFS" if all_cached else "LEGACY_300_BENCHMARK",
        "total_drawings": len(targets),
        "core_mechanical_drawings": domain_drawings_cnt["CORE_MECHANICAL"],
        "drawing_domains": dict(domain_drawings_cnt.most_common()),
        "domain_case_counts": dict(domain_cases_cnt.most_common()),
        "step_linked_drawings": step_linked_drawings,
        "parse_errors": len(errors),
        "total_cases": total_cases,
        "core_mechanical_cases": core_total_cases,
        "eligible_cases": eligible_cases,
        "eligible_rate_of_core_pct": round(100.0 * eligible_cases / max(1, core_total_cases), 2),
        "eligible_rate_pct": round(100.0 * eligible_cases / max(1, total_cases), 2),
        "high_confidence_cases": high_plus_3d,
        "high_confidence_rate_of_core_pct": round(100.0 * high_plus_3d / max(1, core_total_cases), 2),
        "verified_3d_cases": tier_cnt["VERIFIED_3D_AAG"],
        "auto_2d_high_cases": tier_cnt["AUTO_2D_HIGH"],
        "auto_2d_medium_cases": tier_cnt["AUTO_2D_MEDIUM"],
        "unresolved_low_cases": tier_cnt["UNRESOLVED_LOW"],
        "cpk_critical_eligible": cpk_eligible,
        "tier_counts": dict(tier_cnt),
        "tolerance_sign_shapes": dict(tol_shape_cnt),
        "drawing_part_families": dict(fam_cnt.most_common()),
        "drawing_material_processes": dict(mat_cnt.most_common()),
        "eligible_feature_roles": dict(role_cnt.most_common()),
        "legacy_baseline": legacy_stats,
        "sample_records": sample_records,
        "error_samples": errors[:10],
    }

    store.record_build_run(summary)
    report_path = Path(store.db_path).parent / "audit_report.json"
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description="Build V3 Intelligent Historical Tolerance DB")
    ap.add_argument("--all-cached", action="store_true", help="Ingest all cached DXFs (1,744+)")
    ap.add_argument("--limit", type=int, default=0, help="Optional max drawings to process")
    ap.add_argument("--no-3d", action="store_true", help="Skip 3D BRepAAG linking")
    args = ap.parse_args()

    res = build_v3_historical_corpus(
        all_cached=args.all_cached,
        limit=args.limit,
        enable_3d_aag=not args.no_3d,
    )
    print("=== V3 HISTORICAL INTELLIGENCE BUILD COMPLETE (DOMAIN-FILTERED) ===")
    print(f"DB Path      : {res['db_path']}")
    print(f"Elapsed      : {res['elapsed_seconds']}s | Total Drawings: {res['total_drawings']} | CORE_MECH: {res['core_mechanical_drawings']} | 3D-Linked: {res['step_linked_drawings']} | Errors: {res['parse_errors']}")
    print(f"Domains (dwg): {res['drawing_domains']}")
    print(f"Domains (dim): {res['domain_case_counts']}")
    lb = res.get("legacy_baseline") or {}
    if lb:
        print(f"BEFORE Legacy: {lb.get('auto_verified')}/{lb.get('total_cases')} ({lb.get('verified_rate_pct')}%) AUTO_VERIFIED (unfiltered)")
    print(f"AFTER V3 Core: {res['eligible_cases']}/{res['core_mechanical_cases']} ({res['eligible_rate_of_core_pct']}%) CORE_MECHANICAL ELIGIBLE")
    print(f"AFTER V3 Hi  : {res['high_confidence_cases']}/{res['core_mechanical_cases']} ({res['high_confidence_rate_of_core_pct']}%) [3D_AAG={res['verified_3d_cases']}, 2D_HIGH={res['auto_2d_high_cases']}, 2D_MED={res['auto_2d_medium_cases']}, LOW={res['unresolved_low_cases']}]")
    print(f"Tol Shapes   : {res['tolerance_sign_shapes']} | CPK Critical: {res['cpk_critical_eligible']}")
    print(f"Top Roles    : {dict(list(res['eligible_feature_roles'].items())[:12])}")


if __name__ == "__main__":
    main()
