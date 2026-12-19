"""Stage 3 P2-1 Retrieval Optimization & Renderer Thin-Side Guard Tests.

100% synthetic SQLite fixtures and synthetic geometry payloads (zero real part numbers,
zero company identifiers, zero local paths, zero experimental_lab imports).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from drawing_v3_aag.engine import v3_renderer
from drawing_v3_aag.engine.v3_renderer import _cap_and_balance_thin_view_linears
from drawing_v3_aag.historical_v3.schema_store import HistoricalToleranceStoreV3


def _insert_synthetic_drawing(
    store: HistoricalToleranceStoreV3,
    *,
    drawing_file: str,
    part_family: str,
    material_process: str,
    cases: list[tuple[str, str, float]],
    title_raw: str = "SYNTHETIC_PART",
) -> None:
    """Populate a synthetic CORE_MECHANICAL drawing and its tolerance cases."""
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO drawings (
                drawing_file, title_raw, drawing_domain, part_family,
                material_process, dim_count, extracted_at
            ) VALUES (?, ?, 'CORE_MECHANICAL', ?, ?, ?, '2026-01-01T00:00:00Z')
            """,
            (drawing_file, title_raw, part_family, material_process, len(cases)),
        )
        for idx, (cat, role, nom) in enumerate(cases, 1):
            conn.execute(
                """
                INSERT INTO tolerance_cases (
                    case_id, drawing_file, drawing_domain, part_family,
                    dimension_category, feature_role, nominal_value,
                    evidence_tier, confidence, retrieval_eligible, is_reference
                ) VALUES (?, ?, 'CORE_MECHANICAL', ?, ?, ?, ?, 'AUTO_2D_HIGH', 0.95, 1, 0)
                """,
                (f"{drawing_file}_{idx}", drawing_file, part_family, cat, role, float(nom)),
            )


def test_smooth_env_ratio_decay_monotonic_and_floored(tmp_path: Path) -> None:
    """Smooth envelope scale gate must decay monotonically for 1.0 > 1.25 > 1.50 > 2.00
    and floor cleanly at 0.20 for extreme scale ratios."""
    store = HistoricalToleranceStoreV3(tmp_path / "syn_scale.db")

    # Four synthetic impellers with identical internal hub holes but scaled outer diameters:
    # target OD = 100.0 -> candidate ODs yield env_ratio = 1.00, 1.25, 1.50, 2.00, 5.00
    for tag, od in [
        ("SYN_IMP_100.dxf", 100.0),
        ("SYN_IMP_080.dxf", 80.0),
        ("SYN_IMP_067.dxf", 66.67),
        ("SYN_IMP_050.dxf", 50.0),
        ("SYN_IMP_020.dxf", 20.0),
    ]:
        _insert_synthetic_drawing(
            store,
            drawing_file=tag,
            part_family="BLADE_IMPELLER",
            material_process="PLASTIC_INJECTION",
            cases=[
                ("DIAMETER", "outer_diameter", od),
                ("DIAMETER", "bore_diameter", 20.0),
                ("DIAMETER", "hub_diameter", 36.0),
                ("DIAMETER", "inner_diameter", 8.0),
                ("LINEAR", "overall_height", 18.0),
                ("LINEAR", "wall_thickness", 2.0),
            ],
        )

    anchors = {
        "part_family_3d": "IMPELLER_BLADE",
        "overall_length": 100.0,
        "overall_width": 100.0,
        "overall_height": 18.0,
        "outer_diameter": 100.0,
        "diameters_mm": [8.0, 20.0, 36.0, 100.0],
        "linears_mm": [2.0, 18.0, 100.0],
        "is_rotationally_symmetric": True,
    }
    ranked = store.find_similar_company_drawings(
        part_families=["BLADE_IMPELLER"],
        nominal_anchors=anchors,
        limit=10,
    )
    by_name = {r["drawing_file"]: r["similarity"] for r in ranked}
    order = [r["drawing_file"] for r in ranked]

    assert order == [
        "SYN_IMP_100.dxf",
        "SYN_IMP_080.dxf",
        "SYN_IMP_067.dxf",
        "SYN_IMP_050.dxf",
        "SYN_IMP_020.dxf",
    ]
    assert by_name["SYN_IMP_100.dxf"] > by_name["SYN_IMP_080.dxf"]
    assert by_name["SYN_IMP_080.dxf"] > by_name["SYN_IMP_067.dxf"]
    assert by_name["SYN_IMP_067.dxf"] > by_name["SYN_IMP_050.dxf"]
    assert by_name["SYN_IMP_050.dxf"] > by_name["SYN_IMP_020.dxf"]
    # Extreme 5x scale mismatch is cleanly floored (never zeroed or negative)
    assert by_name["SYN_IMP_020.dxf"] > 0.05


def test_thin_stamped_plate_prefers_thin_plate_over_deep_cavity_housing(tmp_path: Path) -> None:
    """Thin stamped plate (h=1.6mm) must strictly outrank deep-cavity housing (h=12mm)
    with otherwise identical planar footprint and hole diameters."""
    store = HistoricalToleranceStoreV3(tmp_path / "syn_thin_vs_deep.db")

    shared_plan_cases = [
        ("DIAMETER", "hole_diameter", 3.5),
        ("DIAMETER", "hole_diameter", 5.5),
        ("DIAMETER", "bore_diameter", 30.0),
        ("DIAMETER", "outer_diameter", 46.0),
        ("LINEAR", "overall_length", 90.0),
        ("LINEAR", "overall_width", 75.0),
        ("LINEAR", "linear_span", 40.0),
        ("LINEAR", "linear_span", 65.0),
        ("LINEAR", "linear_span", 22.0),
        ("LINEAR", "linear_span", 18.0),
        ("LINEAR", "linear_span", 12.0),
    ]
    _insert_synthetic_drawing(
        store,
        drawing_file="SYN_DEEP_HOUSING_12MM.dxf",
        part_family="CASING",
        material_process="SHEET_METAL",
        cases=shared_plan_cases + [
            ("LINEAR", "overall_height", 12.0),
            ("LINEAR", "wall_thickness", 0.5),
        ],
    )
    _insert_synthetic_drawing(
        store,
        drawing_file="SYN_THIN_PLATE_1P6MM.dxf",
        part_family="CASING",
        material_process="SHEET_METAL",
        cases=shared_plan_cases + [
            ("LINEAR", "wall_thickness", 1.5),
            ("LINEAR", "wall_thickness", 0.6),
        ],
    )

    anchors = {
        "part_family_3d": "PLATE_HOUSING_BRACKET",
        "overall_height": 1.6,
        "overall_width": 75.0,
        "overall_length": 90.0,
        "is_thin_sheet_3d": True,
        "is_axial_frame_3d": False,
        "is_open_inlet_cover_3d": False,
        "diameters_mm": [3.5, 5.5, 30.0, 46.0],
        "linears_mm": [0.6, 1.5, 1.6, 12.0, 18.0, 22.0, 40.0, 65.0, 75.0, 90.0],
    }
    ranked = store.find_similar_company_drawings(
        part_families=["CASING", "PLATE", "BRACKET"],
        nominal_anchors=anchors,
        limit=5,
    )
    assert len(ranked) == 2
    assert ranked[0]["drawing_file"] == "SYN_THIN_PLATE_1P6MM.dxf"
    assert ranked[0]["similarity"] > ranked[1]["similarity"]


def test_untagged_max_linear_span_and_sparse_ghost_guard(tmp_path: Path) -> None:
    """True max linear span must not be truncated by missing overall_length tag,
    and 1-dim / 0-dim sparse drawings must never outrank real dimensioned parts."""
    store = HistoricalToleranceStoreV3(tmp_path / "syn_span_ghost.db")

    # True twin has 94.0mm untagged linear_span and 76.0mm tagged overall_length
    _insert_synthetic_drawing(
        store,
        drawing_file="SYN_TRUE_TWIN.dxf",
        part_family="CASING",
        material_process="SHEET_METAL",
        cases=[
            ("DIAMETER", "hole_diameter", 3.5),
            ("DIAMETER", "hole_diameter", 5.4),
            ("DIAMETER", "bore_diameter", 30.0),
            ("DIAMETER", "outer_diameter", 47.0),
            ("LINEAR", "overall_length", 76.0),
            ("LINEAR", "linear_span", 94.0),
            ("LINEAR", "linear_span", 40.0),
            ("LINEAR", "wall_thickness", 1.4),
            ("LINEAR", "wall_thickness", 0.6),
            ("LINEAR", "linear_span", 22.0),
            ("LINEAR", "linear_span", 58.0),
            ("LINEAR", "linear_span", 70.0),
        ],
    )
    # 1-dim ghost drawing with tiny 1.5mm dim
    _insert_synthetic_drawing(
        store,
        drawing_file="SYN_GHOST_1DIM.dxf",
        part_family="CASING",
        material_process="SHEET_METAL",
        cases=[("LINEAR", "wall_thickness", 1.5)],
    )
    # 0-usable-dim drawing (only angle/sub-threshold value)
    _insert_synthetic_drawing(
        store,
        drawing_file="SYN_EMPTY_0DIM.dxf",
        part_family="CASING",
        material_process="SHEET_METAL",
        cases=[("ANGULAR", "angle", 45.0)],
    )

    anchors = {
        "part_family_3d": "PLATE_HOUSING_BRACKET",
        "overall_height": 1.6,
        "overall_width": 76.0,
        "overall_length": 100.0,
        "is_thin_sheet_3d": True,
        "diameters_mm": [3.5, 5.4, 30.0, 47.0],
        "linears_mm": [0.6, 1.4, 1.6, 22.0, 40.0, 58.0, 70.0, 76.0, 94.0, 100.0],
    }
    ranked = store.find_similar_company_drawings(
        part_families=["CASING", "PLATE", "BRACKET"],
        nominal_anchors=anchors,
        limit=10,
    )
    files = [r["drawing_file"] for r in ranked]
    assert "SYN_EMPTY_0DIM.dxf" not in files
    assert ranked[0]["drawing_file"] == "SYN_TRUE_TWIN.dxf"
    assert ranked[0]["similarity"] > ranked[-1]["similarity"] + 0.35


def test_zero_experimental_lab_imports() -> None:
    """Production retrieval and rendering modules must have zero experimental_lab runtime imports."""
    leaked = [m for m in sys.modules if "experimental_lab" in m]
    assert not leaked, f"Unexpected experimental_lab modules imported: {leaked}"


def test_thin_side_overrides_not_double_rotated_when_sec_rot90_true() -> None:
    """When sec_rot90=True, _cap_and_balance_thin_view_linears already returns post-rotation
    sides (TOP/BOTTOM), so the renderer loop must NOT rotate overridden sides a second time."""
    # Thin horizontal strip after 90° CCW rotation: pre-rot vertical line (dx=0, dy=20)
    # becomes post-rot horizontal line (dx=20, dy=0) which must map to TOP/BOTTOM, NOT LEFT/RIGHT!
    items = []
    for idx in range(4):
        sel = {"intent_id": f"lin_{idx}", "side": "RIGHT"}
        intent = {
            "intent_id": f"lin_{idx}",
            "nominal_value": 10.0 + idx * 5.0,
            "anchors_by_view": {
                "right": {
                    "mode": "TRUE_LINEAR",
                    "p1": [0.0, float(idx * 2.0)],
                    "p2": [0.0, float(idx * 2.0 + 10.0 + idx * 5.0)],
                }
            },
        }
        items.append((sel, intent))

    # Post-rotation thin horizontal strip pbox: width=100, height=10
    pbox = (0.0, 0.0, 100.0, 10.0)
    kept, overrides = _cap_and_balance_thin_view_linears(
        items, "right", pbox, max_per_side=6, rotate_90_ccw=True
    )
    assert len(kept) == 4
    assert len(overrides) == 4
    assert set(overrides.values()).issubset({"TOP", "BOTTOM"})

    # Verify the exact renderer side-selection rule preserves TOP/BOTTOM without double-rotating!
    rot_map = {"RIGHT": "TOP", "LEFT": "BOTTOM", "TOP": "LEFT", "BOTTOM": "RIGHT"}
    sec_rot90 = True
    final_sides = []
    for sel, intent in kept:
        side = overrides.get(id(sel)) or str(sel.get("side") or intent.get("default_side") or "TOP").upper()
        if sec_rot90 and id(sel) not in overrides:
            side = rot_map.get(side, side)
        final_sides.append(side)
    assert set(final_sides).issubset({"TOP", "BOTTOM"})

    # Also verify source code in v3_renderer.py actually carries the guard!
    renderer_src = Path(v3_renderer.__file__).read_text(encoding="utf-8")
    assert "if sec_rot90 and id(sel) not in thin_side_overrides:" in renderer_src


def test_unclamped_ranking_avoids_099_ceiling_alphabetical_tie(tmp_path: Path) -> None:
    """When two candidates both saturate the 0.99 display cap, the superior geometric match
    must still rank first regardless of alphabetical drawing_file order."""
    store = HistoricalToleranceStoreV3(tmp_path / "syn_unclamped.db")

    # Alphabetically earlier candidate has slight scale mismatch (env_ratio = 1.12)
    _insert_synthetic_drawing(
        store,
        drawing_file="AAA_NEAR_MATCH.dxf",
        part_family="CASING",
        material_process="SHEET_METAL",
        cases=[
            ("DIAMETER", "hole_diameter", 3.5),
            ("DIAMETER", "hole_diameter", 5.5),
            ("DIAMETER", "bore_diameter", 20.0),
            ("DIAMETER", "bore_diameter", 30.0),
            ("DIAMETER", "outer_diameter", 46.0),
            ("LINEAR", "overall_length", 84.0),
            ("LINEAR", "overall_width", 71.0),
            ("LINEAR", "wall_thickness", 0.5),
            ("LINEAR", "linear_span", 40.0),
            ("LINEAR", "linear_span", 55.0),
            ("LINEAR", "linear_span", 65.0),
            ("LINEAR", "linear_span", 22.0),
        ],
    )
    # Alphabetically later candidate is an exact geometric twin (env_ratio = 1.00 + exact wall thickness)
    _insert_synthetic_drawing(
        store,
        drawing_file="ZZZ_EXACT_TWIN.dxf",
        part_family="CASING",
        material_process="SHEET_METAL",
        cases=[
            ("DIAMETER", "hole_diameter", 3.5),
            ("DIAMETER", "hole_diameter", 5.5),
            ("DIAMETER", "bore_diameter", 20.0),
            ("DIAMETER", "bore_diameter", 30.0),
            ("DIAMETER", "outer_diameter", 47.0),
            ("LINEAR", "overall_length", 94.0),
            ("LINEAR", "overall_width", 76.0),
            ("LINEAR", "wall_thickness", 1.5),
            ("LINEAR", "linear_span", 40.0),
            ("LINEAR", "linear_span", 55.0),
            ("LINEAR", "linear_span", 65.0),
            ("LINEAR", "linear_span", 22.0),
        ],
    )

    anchors = {
        "part_family_3d": "PLATE_HOUSING_BRACKET",
        "overall_height": 1.6,
        "overall_width": 76.0,
        "overall_length": 94.0,
        "is_thin_sheet_3d": True,
        "diameters_mm": [3.5, 5.5, 20.0, 30.0, 47.0],
        "linears_mm": [1.5, 1.6, 22.0, 40.0, 55.0, 65.0, 76.0, 94.0],
    }
    ranked = store.find_similar_company_drawings(
        part_families=["CASING", "PLATE", "BRACKET"],
        nominal_anchors=anchors,
        limit=5,
    )
    assert len(ranked) == 2
    assert ranked[0]["drawing_file"] == "ZZZ_EXACT_TWIN.dxf"
    assert "_raw_score" not in ranked[0]
    assert ranked[0]["similarity"] <= 0.99
