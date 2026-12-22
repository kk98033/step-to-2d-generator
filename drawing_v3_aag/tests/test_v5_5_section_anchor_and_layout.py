"""Unit tests for V5.5 universal section-anchor, comb-layout, inline CPK, centerline & auto-scale upgrades."""
from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace

import ezdxf
import pytest

from drawing_v3_aag.engine.datum_coordinate_extractor import _extract_z_steps
from drawing_v3_aag.engine.quality_audit import format_standard_scale, is_standard_scale
from drawing_v3_aag.engine.v3_renderer import (
    _draw_cpk_symbol_badge,
    _snap_linear_pair_to_silhouette,
    extract_reference_dxf_alignment_hints,
)


def _mk_plane_face(
    fid: str,
    center: tuple[float, float, float],
    area: float,
    normal: tuple[float, float, float] = (0.0, 0.0, 1.0),
    half_xy: tuple[float, float] = (5.0, 5.0),
    solid_index: int = 0,
) -> SimpleNamespace:
    cx, cy, cz = center
    hx, hy = half_xy
    return SimpleNamespace(
        face_id=fid,
        surface_type="PLANE",
        outward_normal=normal,
        center=center,
        area=area,
        bbox_min=(cx - hx, cy - hy, cz),
        bbox_max=(cx + hx, cy + hy, cz),
        solid_index=solid_index,
    )


def _mk_mock_aag(faces: list[SimpleNamespace], bbox_min: tuple[float, float, float], bbox_max: tuple[float, float, float]) -> SimpleNamespace:
    size = (bbox_max[0] - bbox_min[0], bbox_max[1] - bbox_min[1], bbox_max[2] - bbox_min[2])
    return SimpleNamespace(
        faces={f.face_id: f for f in faces},
        faces_by_type=lambda st: [f for f in faces if f.surface_type == st],
        bbox_min=bbox_min,
        bbox_max=bbox_max,
        size=size,
        center=(
            0.5 * (bbox_min[0] + bbox_max[0]),
            0.5 * (bbox_min[1] + bbox_max[1]),
            0.5 * (bbox_min[2] + bbox_max[2]),
        ),
        diagonal=math.sqrt(size[0] ** 2 + size[1] ** 2 + size[2] ** 2),
    )


def test_v55_secondary_inner_datum_symmetric_step_and_end_zone_preservation() -> None:
    """5th/6th area Z-level acts as secondary datum with symmetric pattern_count=2 & middle z_rel_mid;
    elongated thin parts preserve left-end bracket steps separately from larger mid-body steps."""
    faces = [
        # L0: Primary flat cover datum z = -0.40 (huge area)
        _mk_plane_face("f_top", (0.0, 0.0, -0.40), 3400.0, half_xy=(75.0, 25.0)),
        # L1: Bottom outer datum z = -8.60 (#2)
        _mk_plane_face("f_bot", (0.0, 0.0, -8.60), 280.0, half_xy=(40.0, 15.0)),
        # L2: Outer side ear z = +1.80 (#3)
        _mk_plane_face("f_ear", (-68.0, 0.0, 1.80), 210.0, half_xy=(5.0, 5.0)),
        # L3: Secondary flange z = -0.70 (#4, single-sided n=1 -> creates misleading 2.50 from +1.80!)
        _mk_plane_face("f_lug", (-68.0, 0.0, -0.70), 190.0, half_xy=(4.0, 4.0)),
        # L4: Middle recessed datum z = -3.20 (#5 in area! symmetric n=2)
        _mk_plane_face("f_mid_a", (0.0, 18.0, -3.20), 46.0, half_xy=(8.0, 3.0)),
        _mk_plane_face("f_mid_b", (0.0, -18.0, -3.20), 46.0, half_xy=(8.0, 3.0)),
        # L5: Middle pocket floor z = -5.70 (symmetric n=2 -> true 2-2.50 from L4!)
        _mk_plane_face("f_pok_a", (0.0, 18.0, -5.70), 18.0, half_xy=(5.0, 2.5)),
        _mk_plane_face("f_pok_b", (0.0, -18.0, -5.70), 18.0, half_xy=(5.0, 2.5)),
        # L6: Mid-body boss + separate left-end bracket at z = -3.40 (3.00 mm below -0.40)
        _mk_plane_face("f_mid_boss", (0.0, 0.0, -3.40), 42.0, half_xy=(6.0, 4.0)),
        _mk_plane_face("f_left_bkt", (-68.0, 0.0, -3.40), 9.0, half_xy=(3.0, 3.0)),
    ]
    aag = _mk_mock_aag(faces, (-75.0, -25.0, -8.60), (75.0, 25.0, 1.80))
    _, z_steps = _extract_z_steps(aag, thin_ax_i=2, thin_ax_vec=(0.0, 0.0, 1.0))

    # 1. Symmetric middle 2.50 mm step (z=-3.20 <-> -5.70) MUST be extracted with pattern_count=2 & middle z_rel_mid
    mid_250 = [
        s for s in z_steps
        if abs(float(s["distance"]) - 2.50) < 0.02
        and int(s.get("pattern_count", 1)) == 2
        and 0.28 <= float(s.get("z_rel_mid", 0.0)) <= 0.72
    ]
    assert mid_250, "Expected symmetric middle 2.50 mm step from 5th-area secondary datum level"

    # 2. Elongated thin part (150 / 10.4 = 14.4 >= 6.0) MUST preserve BOTH mid-body (end_zone=1) AND left-end (end_zone=0) 3.00 mm steps
    steps_300 = [s for s in z_steps if abs(float(s["distance"]) - 3.00) < 0.02]
    ez_set = {int(s.get("end_zone_bkt", -1)) for s in steps_300}
    assert 0 in ez_set and 1 in ez_set, f"Expected both left-end (0) and mid (1) 3.00 mm steps, got zones={ez_set}"


def test_v55_continuous_auto_scale_standard_check_and_format() -> None:
    """is_standard_scale accepts clean 0.05-step auto-scales while rejecting ugly arbitrary floats."""
    for s_ok, expected_lbl in (
        (1.0 / 1.5, "1:1.5"),
        (1.0 / 1.6, "1:1.6"),
        (1.0 / 1.55, "1:1.55"),
        (1.0 / 1.35, "1:1.35"),
        (1.0 / 1.15, "1:1.15"),
        (1.2, "1.2:1"),
        (1.35, "1.35:1"),
    ):
        assert is_standard_scale(s_ok), f"Expected clean ratio {expected_lbl} ({s_ok}) to pass is_standard_scale"
        assert format_standard_scale(s_ok) == expected_lbl

    for s_bad in (0.6317, 0.7123, 1.2345, 0.01, 35.0):
        assert not is_standard_scale(s_bad), f"Expected raw/out-of-range float {s_bad} to fail is_standard_scale"


def test_v55_cpk_balloon_aligns_inline_with_text_orientation() -> None:
    """Vertical dim text places CPK balloon inline top/bottom first; horizontal text places left/right first."""
    doc = ezdxf.new("R2010")
    doc.layers.add("CPK_SYMBOL")
    msp = doc.modelspace()

    # Vertical text box (width=4, height=18) -> balloon center X should align with text center X!
    occ_v: list[tuple[float, float, float, float]] = []
    v_ents = _draw_cpk_symbol_badge(
        msp,
        (100.0, 20.0, 104.0, 38.0),
        "(08)",
        paper_scale=1.0,
        occupied_text_boxes=occ_v,
        part_bbox=(0.0, 0.0, 80.0, 60.0),
    )
    v_circ = [e for e in v_ents if e.dxftype() == "CIRCLE"][0]
    assert abs(float(v_circ.dxf.center.x) - 102.0) < 0.05
    assert float(v_circ.dxf.center.y) > 38.0 or float(v_circ.dxf.center.y) < 20.0

    # Horizontal text box (width=18, height=4) -> balloon center Y should align with text center Y!
    occ_h: list[tuple[float, float, float, float]] = []
    h_ents = _draw_cpk_symbol_badge(
        msp,
        (20.0, 100.0, 38.0, 104.0),
        "(09)",
        paper_scale=1.0,
        occupied_text_boxes=occ_h,
        part_bbox=(0.0, 0.0, 80.0, 60.0),
    )
    h_circ = [e for e in h_ents if e.dxftype() == "CIRCLE"][0]
    assert abs(float(h_circ.dxf.center.y) - 102.0) < 0.05
    assert float(h_circ.dxf.center.x) > 38.0 or float(h_circ.dxf.center.x) < 20.0


def test_v55_same_side_planar_pair_snap_prevents_cross_body_slashing() -> None:
    """When one endpoint lies on a narrow left lug and the other on a full-width cover,
    both snapped endpoints stay on the lug's side instead of splitting left vs right."""
    part_bbox = (0.0, 0.0, 80.0, 10.0)
    sil = {
        "points": [(2.0, 5.3), (78.0, 10.0), (2.0, 10.0)],
        "segments": [
            ((0.0, 10.0), (80.0, 10.0)),
            ((0.0, 5.3), (6.0, 5.3)),
            ((0.0, 0.0), (80.0, 0.0)),
        ],
        "circles": [],
    }
    meta = {
        "anchor_scope": "LOCAL_FEATURE",
        "measurement_role": "DATUM_Z_STEP",
        "p1_span_2d": [0.0, 5.3, 6.0, 5.3],
        "p2_span_2d": [0.0, 10.0, 80.0, 10.0],
    }
    sp1, sp2 = _snap_linear_pair_to_silhouette(
        (2.0, 5.3),
        (2.0, 10.0),
        "RIGHT",
        sil,
        part_bbox,
        anchor_meta=meta,
    )
    assert abs(sp1[0] - sp2[0]) <= 6.0, f"Endpoints split across body: sp1={sp1}, sp2={sp2}"
    assert abs((sp2[1] - sp1[1]) - 4.7) < 1e-4


def test_v55_reference_dxf_centerline_counts_per_view(tmp_path: Path) -> None:
    """extract_reference_dxf_alignment_hints accurately counts CENTER lines per reference view."""
    dxf_p = tmp_path / "ref_centerlines.dxf"
    doc = ezdxf.new("R2010")
    doc.layers.add("CENTER")
    msp = doc.modelspace()
    # Front view (0..100, 0..100) has 2 centerlines
    msp.add_line((10.0, 50.0), (90.0, 50.0), dxfattribs={"layer": "CENTER"})
    msp.add_line((50.0, 10.0), (50.0, 90.0), dxfattribs={"layer": "CENTER"})
    # Top view (0..100, 130..145) has visible geometry ONLY, 0 centerlines
    msp.add_line((0.0, 130.0), (100.0, 130.0), dxfattribs={"layer": "0"})
    msp.add_line((0.0, 145.0), (100.0, 145.0), dxfattribs={"layer": "0"})
    doc.saveas(str(dxf_p))

    ref_topo = {
        "views": [
            {"view_type": "front", "bbox": [0.0, 0.0, 100.0, 100.0]},
            {"view_type": "top", "bbox": [0.0, 130.0, 100.0, 145.0]},
        ]
    }
    hints = extract_reference_dxf_alignment_hints(dxf_p, ref_topo)
    cl_counts = hints.get("centerline_counts_by_view") or {}
    assert cl_counts.get("front", 0) == 2
    assert cl_counts.get("top", -1) == 0
