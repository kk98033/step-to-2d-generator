"""Universal V5.4 unit tests: ISO 128-20 lineweight hierarchy, horizontal/vertical comb placers,
filleted concave notch depth, periodic blade-tip perpendicular width, and lateral edge steps.
"""

from __future__ import annotations

import math
from types import SimpleNamespace

import ezdxf

from drawing_v3_aag.engine.datum_coordinate_extractor import _extract_lateral_edge_steps
from drawing_v3_aag.engine.primitive_extractors import (
    extract_parallel_plane_pairs,
    extract_periodic_blade_tip_width,
)
from drawing_v3_aag.engine.v3_renderer import (
    _draw_linear_dimension_outside,
    _setup_v3_document,
)


def test_v5_4_iso_lineweight_hierarchy_normal_and_fine():
    """VISIBLE outlines must stay strictly >= 2.0x thicker than DIM/CALLOUT and >= 3.0x thicker than CENTER/HIDDEN."""
    for fine in (False, True):
        doc = _setup_v3_document(0.5 if fine else 1.0, fine_lineweight=fine)
        vis_lw = doc.layers.get("VISIBLE").dxf.lineweight
        dim_lw = doc.layers.get("DIM").dxf.lineweight
        call_lw = doc.layers.get("CALLOUT").dxf.lineweight
        cen_lw = doc.layers.get("CENTER").dxf.lineweight
        hid_lw = doc.layers.get("HIDDEN").dxf.lineweight
        hatch_lw = doc.layers.get("SECTION_HATCH").dxf.lineweight
        assert vis_lw >= 2.0 * dim_lw, f"fine={fine}: VISIBLE({vis_lw}) must be >=2x DIM({dim_lw})"
        assert call_lw == dim_lw
        assert vis_lw >= 3.0 * cen_lw, f"fine={fine}: VISIBLE({vis_lw}) must be >=3x CENTER({cen_lw})"
        assert vis_lw >= 3.0 * hid_lw
        assert hatch_lw >= 9, f"fine={fine}: SECTION_HATCH({hatch_lw}) must remain legible (>=0.09mm)"


def test_v5_4_vertical_strip_horizontal_comb_no_full_height_bars():
    """Elongated vertical thin strips (LEFT/RIGHT) place horizontal thickness dims locally left/right
    at their own Y station via _use_thin_h_comb with zero vertical full-height extension bars."""
    doc = _setup_v3_document(0.5, fine_lineweight=True)
    msp = doc.modelspace()
    pbox = (0.0, 0.0, 9.2, 80.0)  # ph/pw = 8.7 >= 4.0 vertical thin strip
    sil_segs = [
        ((0.0, 0.0), (0.0, 80.0)),
        ((9.2, 0.0), (9.2, 80.0)),
        ((3.2, 10.0), (3.2, 70.0)),
        ((5.5, 10.0), (5.5, 70.0)),
        ((0.0, 0.0), (9.2, 0.0)),
        ((0.0, 80.0), (9.2, 80.0)),
    ]
    occ_boxes: list[tuple[float, float, float, float]] = []
    occ_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    occ_tracks: dict[str, list[tuple[float, float, float]]] = {}

    for y_st, x_hi, clk in ((18.0, 3.2, 195.0), (38.0, 5.5, 180.0), (58.0, 3.2, 160.0)):
        _draw_linear_dimension_outside(
            msp,
            (0.0, y_st),
            (x_hi, y_st),
            part_bbox=pbox,
            side="LEFT",
            prefix="",
            upper_dev=None,
            lower_dev=None,
            paper_scale=0.5,
            occupied_text_boxes=occ_boxes,
            rail_index=0,
            metadata={"intent_id": f"test_h_{y_st}"},
            occupied_dim_segments=occ_segs,
            silhouette_pts={"segments": sil_segs},
            occupied_dim_tracks=occ_tracks,
            thin_h_dim_count=4,
            prefer_clock_deg=clk,
        )

    assert "COMB_H" in occ_tracks, "Horizontal comb track COMB_H should be used on vertical thin strip"
    assert len(occ_tracks["COMB_H"]) == 3
    # Verify ALL placed text boxes stay within [y0 - 6, y1 + 6] (left/right side, NOT flung below y=0!)
    for tb in occ_boxes:
        assert tb[1] >= -8.0 and tb[3] <= 88.0, f"Text box {tb} escaped vertical strip local band!"
        assert tb[2] < pbox[0] or tb[0] > pbox[2], f"Text box {tb} must sit cleanly outside strip X!"


def test_v5_4_periodic_blade_tip_perpendicular_width():
    """Periodic outer cylindrical blade tips compute exact perpendicular width d_tip * cos(lean_deg)."""
    R = 27.5
    d_tip = 0.60926  # 0.6000 / cos(10 deg)
    n_blades = 24
    faces = {}
    neighbors = {}
    for i in range(n_blades):
        ang = 2.0 * math.pi * i / n_blades
        cx, cy = R * math.cos(ang), R * math.sin(ang)
        tx, ty = -math.sin(ang), math.cos(ang)
        fid = f"TIP_{i:02d}"
        m1 = (cx - 0.5 * d_tip * tx, cy - 0.5 * d_tip * ty, 1.9)
        m2 = (cx + 0.5 * d_tip * tx, cy + 0.5 * d_tip * ty, 1.9)
        faces[fid] = SimpleNamespace(
            face_id=fid,
            solid_index=0,
            surface_type="CYLINDER",
            radius=R,
            axis_dir=(0.0, 0.0, 1.0),
            axis_origin=(0.0, 0.0, 1.9),
            area=1.706,
            center=(cx, cy, 1.9),
            bbox_min=(cx - 0.4, cy - 0.4, 0.5),
            bbox_max=(cx + 0.4, cy + 0.4, 3.3),
        )
        e1 = SimpleNamespace(curve_type="LINE", length=2.8, midpoint=m1, dihedral_angle_deg=80.0)
        e2 = SimpleNamespace(curve_type="LINE", length=2.8, midpoint=m2, dihedral_angle_deg=100.0)
        neighbors[fid] = [("WALL_A", e1), ("WALL_B", e2)]

    fake_aag = SimpleNamespace(
        size=(55.0, 55.0, 4.0),
        center=(0.0, 0.0, 2.0),
        bbox_min=(-27.5, -27.5, 0.0),
        bbox_max=(27.5, 27.5, 4.0),
        faces=faces,
        neighbors=neighbors,
        faces_by_type=lambda st: [f for f in faces.values() if f.surface_type == st],
    )
    tips = extract_periodic_blade_tip_width(fake_aag)
    assert len(tips) == 1
    assert tips[0]["role"] == "BLADE_TIP_WIDTH"
    assert abs(tips[0]["distance"] - 0.600) <= 0.002, f"Expected ~0.600mm, got {tips[0]['distance']}"
    assert tips[0]["cold_start_opt_out"] is True


def test_v5_4_lateral_edge_step_extractor():
    """Short parallel lateral flange steps (0.50 mm) adjacent to a major wall are extracted cleanly."""
    f_wall = SimpleNamespace(
        face_id="WALL_1", solid_index=0, surface_type="PLANE",
        outward_normal=(-1.0, 0.0, 0.0), area=250.0,
        center=(31.62, 0.0, 0.0),
        bbox_min=(31.62, -4.0, -35.0), bbox_max=(31.62, 2.0, 35.0),
    )
    f_ledge = SimpleNamespace(
        face_id="LEDGE_1", solid_index=0, surface_type="PLANE",
        outward_normal=(1.0, 0.0, 0.0), area=12.4,
        center=(32.12, 0.0, -10.0),
        bbox_min=(32.12, -3.0, -15.0), bbox_max=(32.12, 1.0, -5.0),
    )
    fake_aag = SimpleNamespace(
        size=(150.0, 9.0, 80.0),
        faces={"WALL_1": f_wall, "LEDGE_1": f_ledge},
        faces_by_type=lambda st: [f_wall, f_ledge] if st == "PLANE" else [],
    )
    steps = _extract_lateral_edge_steps(fake_aag, (1.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, 1.0, 0.0))
    assert any(abs(s["distance"] - 0.50) <= 1e-4 and s["role"] == "LATERAL_STEP_OFFSET" for s in steps)
    assert all(s["cold_start_opt_out"] is True for s in steps)
