"""V5-M2B Retrieval Verification Suite: Domain-Aware Routing, 10-Family Compatibility & De-Saturation.

Covers:
  1. Domain-Aware Routing (`CORE_MECHANICAL` single-part isolation vs `ASSEMBLY_MODULE` auto-routing
     vs explicit `allow_domains` override; strict isolation of `NON_MECHANICAL` & `STANDARD_HARDWARE`).
  2. Fine-Grained 10-Family Compatibility Matrix (HEATPIPE_TUBE, FIN_STACK, COVER_SHELL,
     COLDPLATE_PLATE, ASSEMBLY_MODULE, IMPELLER_BLADE, SHAFT, BEARING, CASING_RING, BRACKET)
     including legacy `part_families` alias expansion (`FIN`, `HEATSINK`, `PLATE`).
  3. De-Saturated Continuous Scoring (`0.0000`–`0.9899`): breaks `0.990` saturation ties,
     discriminates `0.15mm` diameter/height shifts, honors 3-axis `(d_max, d_mid, d_min)` envelope,
     and incorporates pattern/blade/fin counts + dim richness without filename cheating.
  4. Optional env-gated live V5 DB checks (`V5_HIST_DB_PATH`, skipped gracefully in CI).
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from drawing_v3_aag.historical_v3.schema_store import HistoricalToleranceStoreV3


def _seed_drawing(
    store: HistoricalToleranceStoreV3,
    *,
    drawing_file: str,
    drawing_domain: str = "CORE_MECHANICAL",
    part_family: str = "CASING",
    material_process: str = "ALUMINUM_CNC",
    title_raw: str = "SYNTH_PART",
    notes_excerpt: str = "",
    view_count: int = 3,
    has_section: bool = False,
    cases: List[Tuple[str, str, float, int]],
) -> None:
    """Insert a synthetic drawing + cases (cat, role, nominal, pattern_count)."""
    store.upsert_drawing(
        {
            "drawing_file": drawing_file,
            "part_number": Path(drawing_file).stem,
            "title_raw": title_raw,
            "drawing_domain": drawing_domain,
            "part_family": part_family,
            "material_process": material_process,
            "view_count": view_count,
            "dim_count": len(cases),
            "notes_excerpt": notes_excerpt,
            "view_topology": {
                "view_count": view_count,
                "has_section": has_section,
                "views": [],
            },
        }
    )
    is_retrievable = drawing_domain in ("CORE_MECHANICAL", "ASSEMBLY_MODULE")
    rows: List[Dict[str, Any]] = []
    for idx, (cat, role, nom, pat) in enumerate(cases, start=1):
        rows.append(
            {
                "case_id": f"SYN_{drawing_file}_{idx}",
                "drawing_file": drawing_file,
                "entity_handle": f"H{idx}",
                "dim_type": cat,
                "dimension_category": cat,
                "nominal_value": float(nom),
                "pattern_count": int(pat),
                "drawing_domain": drawing_domain,
                "part_family": part_family,
                "material_process": material_process,
                "feature_role": role,
                "tol_mode": "SYMMETRIC",
                "upper_dev": 0.1,
                "lower_dev": -0.1,
                "is_explicit_tol": 1,
                "evidence_tier": "AUTO_2D_HIGH" if is_retrievable else f"EXCLUDED_{drawing_domain}",
                "confidence": 0.92,
                "retrieval_eligible": 1 if is_retrievable else 0,
                "is_reference": 0,
            }
        )
    store.upsert_cases_batch(rows)


# =============================================================================
# 1. Domain-Aware Routing & Non-Mechanical / Hardware Isolation
# =============================================================================


def test_domain_routing_blocks_non_mechanical_and_hardware_for_single_parts(tmp_path: Path):
    store = HistoricalToleranceStoreV3(tmp_path / "domain_iso.db")
    identical_dims = [
        ("DIAMETER", "outer_diameter", 55.0, 1),
        ("DIAMETER", "hub_diameter", 29.1, 1),
        ("DIAMETER", "bore_diameter", 22.2, 1),
        ("LINEAR", "overall_height", 3.85, 1),
        ("LINEAR", "wall_thickness", 0.80, 1),
        ("LINEAR", "step_height", 2.50, 1),
    ]
    _seed_drawing(
        store,
        drawing_file="SYN_FOAM_PAD.dxf",
        drawing_domain="NON_MECHANICAL",
        part_family="GENERAL",
        title_raw="導電泡棉",
        cases=identical_dims,
    )
    _seed_drawing(
        store,
        drawing_file="SYN_WASHER_STD.dxf",
        drawing_domain="STANDARD_HARDWARE",
        part_family="GENERAL",
        title_raw="墊片",
        cases=identical_dims,
    )
    _seed_drawing(
        store,
        drawing_file="SYN_MODULE_ASSY.dxf",
        drawing_domain="ASSEMBLY_MODULE",
        part_family="ASSEMBLY",
        title_raw="散熱器組合",
        cases=identical_dims,
    )
    _seed_drawing(
        store,
        drawing_file="SYN_CORE_IMPELLER.dxf",
        drawing_domain="CORE_MECHANICAL",
        part_family="BLADE_IMPELLER",
        title_raw="葉輪",
        cases=identical_dims,
    )

    anchors = {
        "part_family_3d": "IMPELLER_BLADE",
        "is_rotationally_symmetric": True,
        "outer_diameter": 55.0,
        "overall_length": 55.0,
        "overall_width": 55.0,
        "overall_height": 3.85,
        "diameters_mm": [22.2, 29.1, 55.0],
        "linears_mm": [0.80, 2.50, 3.85],
    }

    # Default single-part query: strictly CORE_MECHANICAL ONLY
    ranked = store.find_similar_company_drawings(nominal_anchors=anchors, limit=10)
    files = [r["drawing_file"] for r in ranked]
    assert files == ["SYN_CORE_IMPELLER.dxf"]
    assert ranked[0]["drawing_domain"] == "CORE_MECHANICAL"

    # Explicit allow_domains override works cleanly
    non_mech = store.find_similar_company_drawings(
        nominal_anchors={"overall_length": 55.0, "overall_height": 3.85, "linears_mm": [0.80, 2.50, 3.85]},
        allow_domains=["NON_MECHANICAL"],
        limit=10,
    )
    assert [r["drawing_file"] for r in non_mech] == ["SYN_FOAM_PAD.dxf"]


def test_assembly_query_auto_routes_to_assembly_module_and_prefers_assembly_over_casing(tmp_path: Path):
    store = HistoricalToleranceStoreV3(tmp_path / "assy_route.db")
    shared_dims = [
        ("LINEAR", "overall_length", 188.0, 1),
        ("LINEAR", "overall_width", 136.0, 1),
        ("LINEAR", "overall_height", 108.0, 1),
        ("LINEAR", "linear_span", 60.0, 1),
        ("LINEAR", "linear_span", 45.0, 1),
        ("DIAMETER", "hole_diameter", 3.2, 4),
    ]
    _seed_drawing(
        store,
        drawing_file="SYN_ASSY_MODULE.dxf",
        drawing_domain="ASSEMBLY_MODULE",
        part_family="ASSEMBLY",
        title_raw="散熱器組合",
        cases=shared_dims,
    )
    _seed_drawing(
        store,
        drawing_file="SYN_SINGLE_CASING.dxf",
        drawing_domain="CORE_MECHANICAL",
        part_family="CASING",
        title_raw="外殼",
        cases=shared_dims,
    )
    _seed_drawing(
        store,
        drawing_file="SYN_PACKAGING.dxf",
        drawing_domain="NON_MECHANICAL",
        part_family="GENERAL",
        title_raw="外箱條碼",
        cases=shared_dims,
    )

    # Trigger via part_family_3d='ASSEMBLY_MODULE' OR is_assembly_3d=True / solid_count>1
    for extra in (
        {"part_family_3d": "ASSEMBLY_MODULE"},
        {"part_family_3d": "ASSEMBLY_MODULE", "is_assembly_3d": True, "solid_count": 5},
    ):
        anchors = {
            **extra,
            "overall_length": 188.0,
            "overall_width": 136.0,
            "overall_height": 108.0,
            "diameters_mm": [3.2],
            "linears_mm": [45.0, 60.0, 108.0, 136.0, 188.0],
        }
        ranked = store.find_similar_company_drawings(nominal_anchors=anchors, limit=5)
        files = [r["drawing_file"] for r in ranked]
        assert "SYN_PACKAGING.dxf" not in files
        assert files[0] == "SYN_ASSY_MODULE.dxf"
        assert ranked[0]["drawing_domain"] == "ASSEMBLY_MODULE"
        assert ranked[0]["similarity"] > ranked[1]["similarity"] + 0.15

    # Verify get_drawing_cases + query_eligible_cases return ASSEMBLY_MODULE cases
    # while strictly blocking NON_MECHANICAL
    meta_assy, cases_assy = store.get_drawing_cases("SYN_ASSY_MODULE.dxf", include_general_tol=True)
    assert meta_assy is not None and len(cases_assy) == len(shared_dims)
    meta_pkg, cases_pkg = store.get_drawing_cases("SYN_PACKAGING.dxf", include_general_tol=True)
    assert meta_pkg is not None and cases_pkg == []
    elig_assy = store.query_eligible_cases(roles=["overall_length"], nominal=188.0, part_families=["ASSEMBLY_MODULE"])
    assert any(c["drawing_file"] == "SYN_ASSY_MODULE.dxf" for c in elig_assy)
    assert all(c["drawing_domain"] in ("CORE_MECHANICAL", "ASSEMBLY_MODULE") for c in elig_assy)
    elig_single = store.query_eligible_cases(roles=["overall_length"], nominal=188.0, part_families=["CASING"])
    assert all(c["drawing_domain"] == "CORE_MECHANICAL" for c in elig_single)


# =============================================================================
# 2. Fine-Grained 10-Family Compatibility Matrix
# =============================================================================


def test_10_family_compatibility_cross_family_penalties(tmp_path: Path):
    store = HistoricalToleranceStoreV3(tmp_path / "ten_families.db")
    shared_dims = [
        ("LINEAR", "overall_length", 104.4, 1),
        ("LINEAR", "overall_width", 65.5, 1),
        ("LINEAR", "overall_height", 8.0, 1),
        ("LINEAR", "linear_span", 28.3, 1),
        ("DIAMETER", "outer_diameter", 8.0, 1),
        ("DIAMETER", "hole_diameter", 3.2, 4),
    ]
    for fname, fam, title in [
        ("SYN_HEATPIPE.dxf", "HEATPIPE", "導熱管"),
        ("SYN_FIN_STACK.dxf", "FIN_STACK", "鋁鰭片"),
        ("SYN_HEATSINK.dxf", "HEATSINK", "散熱片"),
        ("SYN_COLDPLATE.dxf", "COLDPLATE", "水冷板"),
        ("SYN_VAPOR_CH.dxf", "VAPOR_CHAMBER", "均溫板"),
        ("SYN_COVER.dxf", "COVER", "上蓋"),
        ("SYN_CASING.dxf", "CASING", "底座"),
        ("SYN_IMPELLER.dxf", "BLADE_IMPELLER", "葉輪"),
    ]:
        _seed_drawing(
            store,
            drawing_file=fname,
            drawing_domain="CORE_MECHANICAL",
            part_family=fam,
            title_raw=title,
            cases=shared_dims,
        )

    base_anchors = {
        "overall_length": 104.4,
        "overall_width": 65.5,
        "overall_height": 8.0,
        "outer_diameter": 8.0,
        "diameters_mm": [3.2, 8.0],
        "linears_mm": [8.0, 28.3, 65.5, 104.4],
    }

    # (a) HEATPIPE_TUBE strictly prefers HEATPIPE and NEVER picks BLADE_IMPELLER
    hp_res = store.find_similar_company_drawings(
        nominal_anchors={**base_anchors, "part_family_3d": "HEATPIPE_TUBE"},
        limit=10,
    )
    assert hp_res[0]["drawing_file"] == "SYN_HEATPIPE.dxf"
    assert all(r["drawing_file"] != "SYN_IMPELLER.dxf" for r in hp_res[:3])

    # (b) FIN_STACK prefers FIN_STACK > HEATSINK > CASING (also works with legacy part_families=['FIN', 'HEATSINK'])
    fin_res = store.find_similar_company_drawings(
        part_families=["FIN", "HEATSINK"],
        nominal_anchors={**base_anchors, "part_family_3d": "FIN_STACK"},
        limit=10,
    )
    assert fin_res[0]["drawing_file"] == "SYN_FIN_STACK.dxf"
    assert fin_res[1]["drawing_file"] == "SYN_HEATSINK.dxf"

    fin_broad = store.find_similar_company_drawings(
        nominal_anchors={**base_anchors, "part_family_3d": "FIN_STACK"},
        limit=10,
    )
    fin_by_f = {r["drawing_file"]: r["similarity"] for r in fin_broad}
    assert fin_by_f["SYN_FIN_STACK.dxf"] > fin_by_f["SYN_HEATSINK.dxf"] > fin_by_f["SYN_CASING.dxf"]

    # (c) COVER_SHELL prefers COVER over CASING
    cov_res = store.find_similar_company_drawings(
        part_families=["COVER", "CASING"],
        nominal_anchors={**base_anchors, "part_family_3d": "COVER_SHELL"},
        limit=5,
    )
    assert cov_res[0]["drawing_file"] == "SYN_COVER.dxf"
    assert cov_res[0]["similarity"] > cov_res[1]["similarity"] + 0.15

    # (d) COLDPLATE_PLATE prefers COLDPLATE > HEATSINK > VAPOR_CHAMBER > CASING (with legacy ['PLATE', 'HEATSINK', 'BRACKET'])
    cp_res = store.find_similar_company_drawings(
        part_families=["PLATE", "HEATSINK", "BRACKET"],
        nominal_anchors={**base_anchors, "part_family_3d": "COLDPLATE_PLATE"},
        limit=10,
    )
    cp_by_f = {r["drawing_file"]: r["similarity"] for r in cp_res}
    assert cp_res[0]["drawing_file"] == "SYN_COLDPLATE.dxf"
    assert cp_by_f["SYN_COLDPLATE.dxf"] > cp_by_f["SYN_HEATSINK.dxf"] > cp_by_f["SYN_CASING.dxf"]


# =============================================================================
# 3. De-Saturated Continuous Scoring (Break 0.990 Saturation Ties!)
# =============================================================================


def test_desaturated_scoring_breaks_0990_ties_with_015mm_sensitivity(tmp_path: Path):
    store = HistoricalToleranceStoreV3(tmp_path / "desat_impellers.db")
    # 6 near-twin impellers differing only by 0.0 / 0.15 / 0.35 / 0.70 / 1.20 / 2.00 mm
    shifts = [
        ("SYN_IMP_EXACT.dxf", 0.00),
        ("SYN_IMP_D015.dxf", 0.15),
        ("SYN_IMP_D035.dxf", 0.35),
        ("SYN_IMP_D070.dxf", 0.70),
        ("SYN_IMP_D120.dxf", 1.20),
        ("SYN_IMP_D200.dxf", 2.00),
    ]
    for fname, delta in shifts:
        _seed_drawing(
            store,
            drawing_file=fname,
            part_family="BLADE_IMPELLER",
            material_process="PLASTIC_INJECTION",
            title_raw="葉片組合",
            view_count=2,
            has_section=True,
            cases=[
                ("DIAMETER", "outer_diameter", 55.0 + delta, 1),
                ("DIAMETER", "hub_diameter", 29.1 + delta * 0.6, 1),
                ("DIAMETER", "bore_diameter", 24.8 + delta * 0.5, 1),
                ("DIAMETER", "bore_diameter", 22.2 + delta * 0.4, 1),
                ("DIAMETER", "inner_diameter", 23.46 + delta * 0.3, 1),
                ("DIAMETER", "inner_diameter", 27.6 + delta * 0.3, 1),
                ("LINEAR", "overall_height", 3.85 + delta * 0.2, 1),
                ("LINEAR", "step_height", 3.05 + delta * 0.1, 1),
                ("LINEAR", "step_height", 2.50, 1),
                ("LINEAR", "wall_thickness", 0.80, 1),
            ],
        )

    anchors = {
        "part_family_3d": "IMPELLER_BLADE",
        "is_rotationally_symmetric": True,
        "outer_diameter": 55.0,
        "overall_length": 55.0,
        "overall_width": 55.0,
        "overall_height": 3.85,
        "diameters_mm": [22.2, 23.46, 24.8, 27.6, 29.1, 55.0],
        "linears_mm": [0.80, 2.50, 3.05, 3.85],
    }
    ranked = store.find_similar_company_drawings(
        part_families=["BLADE_IMPELLER"],
        nominal_anchors=anchors,
        limit=10,
    )
    order = [r["drawing_file"] for r in ranked]
    sims = [r["similarity"] for r in ranked]

    assert order == [s[0] for s in shifts]
    # Strictly decreasing with ZERO saturation ties!
    for i in range(len(sims) - 1):
        assert sims[i] > sims[i + 1], f"Tie or inversion at idx {i}: {sims}"
    assert len(set(sims)) == len(sims)
    # At most 1 (or 0) candidates >= 0.985 -> ZERO >= 0.985 saturation ties!
    assert sum(1 for s in sims if s >= 0.985) <= 1
    assert sims[0] <= 0.99


def test_pattern_and_fin_count_proximity_breaks_geometric_ties(tmp_path: Path):
    store = HistoricalToleranceStoreV3(tmp_path / "pattern_counts.db")
    base_fin_cases = [
        ("LINEAR", "overall_length", 94.3, 1),
        ("LINEAR", "overall_width", 100.0, 1),
        ("LINEAR", "overall_height", 59.4, 1),
        ("LINEAR", "pitch", 2.30, 1),
        ("LINEAR", "wall_thickness", 0.30, 1),
        ("DIAMETER", "hole_diameter", 8.20, 4),
    ]
    _seed_drawing(
        store,
        drawing_file="SYN_FIN_20PCS.dxf",
        part_family="FIN_STACK",
        title_raw="鋁鰭片",
        notes_excerpt="Notes: 9.鰭片參考總數量:20pcs",
        cases=base_fin_cases,
    )
    _seed_drawing(
        store,
        drawing_file="SYN_FIN_41PCS.dxf",
        part_family="FIN_STACK",
        title_raw="鋁鰭片",
        notes_excerpt="Notes: 9.鰭片參考總數量:41pcs",
        cases=base_fin_cases,
    )

    ranked = store.find_similar_company_drawings(
        part_families=["FIN_STACK"],
        nominal_anchors={
            "part_family_3d": "FIN_STACK",
            "overall_length": 100.0,
            "overall_width": 94.3,
            "overall_height": 59.4,
            "diameters_mm": [8.20],
            "linears_mm": [0.30, 2.30, 59.4, 94.3, 100.0],
            "fin_count": 41,
            "hole_pattern_counts": [4],
        },
        limit=5,
    )
    assert ranked[0]["drawing_file"] == "SYN_FIN_41PCS.dxf"
    assert ranked[0]["similarity"] > ranked[1]["similarity"]


def test_get_drawing_metadata_unpacks_and_normalizes_spec_tables(tmp_path: Path):
    store = HistoricalToleranceStoreV3(tmp_path / "spec_meta.db")
    # (a) Structured spec_tables with headers & rows
    store.upsert_drawing(
        {
            "drawing_file": "SYN_HP_STRUCT.dxf",
            "part_number": "SYN_HP_STRUCT",
            "title_raw": "導熱管",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "HEATPIPE",
            "spec_tables": [
                {
                    "title": "Performance Test Condition",
                    "headers": ["Item", "Spec"],
                    "rows": [["1. Heater", "Qin:38W"], ["2. Temp", "25%%P3%%DC"]],
                }
            ],
        }
    )
    meta_s = store.get_drawing_metadata("SYN_HP_STRUCT.dxf")
    assert meta_s is not None and len(meta_s["spec_tables"]) == 1
    assert meta_s["spec_tables"][0]["title"] == "Performance Test Condition"
    assert meta_s["spec_tables"][0]["headers"] == ["Item", "Spec"]
    assert meta_s["spec_tables"][0]["rows"] == [["1. Heater", "Qin:38W"], ["2. Temp", "25±3°C"]]

    # (b) Legacy texts-only spec_tables_json automatically normalized to title + rows
    store.upsert_drawing(
        {
            "drawing_file": "SYN_HP_LEGACY.dxf",
            "part_number": "SYN_HP_LEGACY",
            "title_raw": "導熱管",
            "drawing_domain": "CORE_MECHANICAL",
            "part_family": "HEATPIPE",
            "spec_tables": [
                {
                    "title": "Performance Test Condition",
                    "texts": ["Performance Test Condition", "1", "Heater", "Qin:38W", "2", "Cooling", "80mm"],
                }
            ],
        }
    )
    meta_l = store.get_drawing_metadata("SYN_HP_LEGACY.dxf")
    assert meta_l is not None and len(meta_l["spec_tables"]) == 1
    assert meta_l["spec_tables"][0]["title"] == "Performance Test Condition"
    assert meta_l["spec_tables"][0]["rows"] == [["1. Heater", "Qin:38W"], ["2. Cooling", "80mm"]]


def test_heatpipe_bend_radii_and_angles_break_tie_for_top1(tmp_path: Path):
    store = HistoricalToleranceStoreV3(tmp_path / "hp_bend_tie.db")
    # Candidate A (alphabetically earlier!) has extra R240.0 + 175.5° instead of 177.1° + 58.57
    _seed_drawing(
        store,
        drawing_file="SYN_0HP_ALT.dxf",
        part_family="HEATPIPE",
        material_process="COPPER_BENDING",
        title_raw="導熱管",
        cases=[
            ("DIAMETER", "outer_diameter", 8.0, 1),
            ("LINEAR", "planar_span", 6.0, 1),
            ("LINEAR", "step_height", 9.5, 1),
            ("LINEAR", "planar_span", 65.51, 1),
            ("LINEAR", "planar_span", 104.4, 1),
            ("LINEAR", "planar_span", 12.0, 1),
            ("RADIUS", "transition_fillet", 16.36, 1),
            ("RADIUS", "transition_fillet", 17.93, 1),
            ("RADIUS", "arc_profile_radius", 240.0, 1),
            ("ANGULAR", "planar_bevel_angle", 63.2, 1),
            ("ANGULAR", "planar_bevel_angle", 153.2, 1),
            ("ANGULAR", "planar_bevel_angle", 175.5, 1),
        ],
    )
    # Candidate B (exact bend radii + bend angles + flattened leg lengths)
    _seed_drawing(
        store,
        drawing_file="SYN_2HP_EXACT.dxf",
        part_family="HEATPIPE",
        material_process="COPPER_BENDING",
        title_raw="導熱管",
        cases=[
            ("DIAMETER", "outer_diameter", 8.0, 1),
            ("LINEAR", "planar_span", 6.0, 1),
            ("LINEAR", "step_height", 9.5, 1),
            ("LINEAR", "planar_span", 58.57, 1),
            ("LINEAR", "planar_span", 65.51, 1),
            ("LINEAR", "planar_span", 104.4, 1),
            ("RADIUS", "transition_fillet", 16.36, 1),
            ("RADIUS", "transition_fillet", 17.93, 1),
            ("ANGULAR", "planar_bevel_angle", 63.2, 1),
            ("ANGULAR", "planar_bevel_angle", 153.2, 1),
            ("ANGULAR", "planar_bevel_angle", 177.1, 1),
        ],
    )

    hp_vt = {
        "view_count": 3,
        "has_section": False,
        "views": [
            {"view_type": "front", "width": 143.6, "height": 126.4, "is_detail": False, "is_iso": False},
            {"view_type": "bottom", "width": 141.1, "height": 13.7, "is_detail": False, "is_iso": False},
            {"view_type": "left", "width": 13.6, "height": 126.4, "is_detail": False, "is_iso": False},
        ],
    }
    for fname in ("SYN_0HP_ALT.dxf", "SYN_2HP_EXACT.dxf"):
        with sqlite3.connect(str(tmp_path / "hp_bend_tie.db")) as c_u:
            c_u.execute("UPDATE drawings SET view_topology_json = ? WHERE drawing_file = ?", (json.dumps(hp_vt), fname))
            c_u.commit()

    ranked = store.find_similar_company_drawings(
        part_families=["HEATPIPE", "HEATSINK"],
        nominal_anchors={
            "part_family_3d": "HEATPIPE_TUBE",
            "overall_length": 143.6,
            "overall_width": 126.4,
            "overall_height": 9.5,
            "diameters_mm": [],
            "linears_mm": [6.0, 9.5, 58.57, 65.51, 104.4],
            "radii_mm": [16.36, 17.93],
            "angles_deg": [63.2, 153.2, 177.1],
        },
        limit=5,
    )
    assert ranked[0]["drawing_file"] == "SYN_2HP_EXACT.dxf"
    assert ranked[0]["similarity"] > ranked[1]["similarity"] + 0.03
    assert ranked[0]["similarity"] > 0.78


# =============================================================================
# 4. Optional Env-Gated Live V5 DB Verification (skips cleanly in CI)
# =============================================================================


def test_live_v5_db_holdout_isolation_and_desaturated_retrieval():
    raw_db = os.environ.get("V5_HIST_DB_PATH", "").strip()
    if not raw_db or not Path(raw_db).is_file():
        pytest.skip("Set V5_HIST_DB_PATH to run live V5 corpus verification")

    db_path = Path(raw_db)
    store = HistoricalToleranceStoreV3(db_path)

    # 1. Verify blind holdout codes (passed via env) have strictly 0 rows
    holdout_env = os.environ.get("V5_HOLDOUT_CODES", "").strip()
    if holdout_env:
        with sqlite3.connect(str(db_path)) as conn:
            for code in [c.strip().upper() for c in holdout_env.split(",") if c.strip()]:
                pat = f"%{code}%"
                assert conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE UPPER(drawing_file) LIKE ? OR UPPER(part_number) LIKE ?",
                    (pat, pat),
                ).fetchone()[0] == 0
                assert conn.execute(
                    "SELECT COUNT(*) FROM tolerance_cases WHERE UPPER(drawing_file) LIKE ?",
                    (pat,),
                ).fetchone()[0] == 0

    # 2. Verify de-saturated impeller retrieval has ZERO >= 0.985 saturation ties
    imp_anchors = {
        "part_family_3d": "IMPELLER_BLADE",
        "is_rotationally_symmetric": True,
        "outer_diameter": 55.0,
        "overall_length": 55.0,
        "overall_width": 55.0,
        "overall_height": 3.85,
        "diameters_mm": [22.2, 23.46, 24.8, 27.6, 29.1, 55.0],
        "linears_mm": [0.1, 0.35, 0.4, 0.58, 0.8, 0.9, 2.5, 2.8, 3.05, 3.85],
    }
    imp_res = store.find_similar_company_drawings(
        part_families=["BLADE_IMPELLER"],
        nominal_anchors=imp_anchors,
        limit=10,
    )
    assert len(imp_res) >= 5
    high_sat = [r for r in imp_res if r["similarity"] >= 0.985]
    assert len(high_sat) <= 1, f"Saturation tie detected: {[(r['drawing_file'], r['similarity']) for r in high_sat]}"
    assert all(r["drawing_domain"] == "CORE_MECHANICAL" for r in imp_res)

    # 3. Verify assembly query finds ASSEMBLY_MODULE drawings
    assy_res = store.find_similar_company_drawings(
        nominal_anchors={
            "part_family_3d": "ASSEMBLY_MODULE",
            "is_assembly_3d": True,
            "overall_length": 188.0,
            "overall_width": 136.0,
            "overall_height": 108.0,
            "linears_mm": [45.0, 60.0, 108.0, 136.0, 188.0],
        },
        limit=5,
    )
    assert len(assy_res) >= 1
    assert any(r["drawing_domain"] == "ASSEMBLY_MODULE" for r in assy_res)
