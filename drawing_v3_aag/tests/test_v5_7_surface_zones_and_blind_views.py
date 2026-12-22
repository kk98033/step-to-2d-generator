"""V5.7 Universal Surface Zones, Bilingual Heatpipe Thermal Zones & 6-Axis Blind View Unit Tests.

100% synthetic & universal — zero hardcoded part codes or developer-specific absolute paths.
"""

from __future__ import annotations

import os

import ezdxf
import pytest

from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.heatpipe_thermal_zones import _parse_reference_thermal_specs
from drawing_v3_aag.engine.special_views_v5 import detect_cold_start_extra_views
from drawing_v3_aag.engine.surface_zones_v5 import (
    build_stamped_planar_paint_zone,
    detect_3d_contact_pedestal_zone,
    extract_reference_dxf_surface_zones,
    extract_surface_zones,
)
from drawing_v3_aag.engine.view_alignment import DEFAULT_CANONICAL_FRAME


def _make_stepped_vc_shape():
    """Synthetic stepped vapor-chamber solid: 120x90x2mm outer flange + 70x50x5mm central raised contact island."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCC.Core.gp import gp_Pnt

    base = BRepPrimAPI_MakeBox(gp_Pnt(-60.0, -45.0, 0.0), 120.0, 90.0, 2.0).Shape()
    pedestal = BRepPrimAPI_MakeBox(gp_Pnt(-35.0, -25.0, 2.0), 70.0, 50.0, 3.5).Shape()
    # Add an asymmetric bottom tab along -Y to verify 6-axis bottom-view detection
    bot_tab = BRepPrimAPI_MakeBox(gp_Pnt(-15.0, -52.0, 0.0), 30.0, 7.0, 4.0).Shape()
    fused = BRepAlgoAPI_Fuse(base, pedestal).Shape()
    fused = BRepAlgoAPI_Fuse(fused, bot_tab).Shape()
    return fused


def _make_flat_plate_shape():
    """Synthetic uniform 120x90x1.0mm flat copper plate (must NOT trigger heat-source pedestal!)."""
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCC.Core.gp import gp_Pnt

    return BRepPrimAPI_MakeBox(gp_Pnt(-60.0, -45.0, 0.0), 120.0, 90.0, 1.0).Shape()


def _make_stamped_cover_with_hole_shape():
    """Synthetic 80x70x1.2mm stamped cover with central Ø30mm cutout hole."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    plate = BRepPrimAPI_MakeBox(gp_Pnt(-40.0, -35.0, 0.0), 80.0, 70.0, 1.2).Shape()
    hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 15.0, 4.0).Shape()
    return BRepAlgoAPI_Cut(plate, hole).Shape()


def test_3d_contact_pedestal_detects_stepped_vc_and_skips_flat_plate():
    vc_aag = BRepAAG(_make_stepped_vc_shape())
    vc_zones = detect_3d_contact_pedestal_zone(
        vc_aag, DEFAULT_CANONICAL_FRAME, part_family="PLATE_HOUSING_BRACKET", is_blind=True
    )
    assert len(vc_zones) == 1
    z = vc_zones[0]
    assert z["zone_type"] == "HEAT_SOURCE_CONTACT"
    assert z["view_type"] == "front"
    assert z["hatch_pattern"] == "ANSI31"
    assert z["confirmation_status"] == "GEOMETRY_DETECTED_UNCONFIRMED"
    assert len(z["face_ids"]) == 1
    assert len(z["loops_2d"]) >= 1

    # Flat uniform plate must NOT trigger a fake heat-source contact island!
    plate_aag = BRepAAG(_make_flat_plate_shape())
    plate_zones = detect_3d_contact_pedestal_zone(
        plate_aag, DEFAULT_CANONICAL_FRAME, part_family="PLATE_HOUSING_BRACKET", is_blind=True
    )
    assert plate_zones == []


def test_stamped_planar_paint_zone_punches_inner_hole_wire():
    cover_aag = BRepAAG(_make_stamped_cover_with_hole_shape())
    zone = build_stamped_planar_paint_zone(
        cover_aag,
        DEFAULT_CANONICAL_FRAME,
        view_name="front",
        exclude_ears=True,
        label="單面黑色烤漆(無鹵)",
    )
    assert zone is not None
    assert zone["zone_type"] == "PAINT_COATING"
    assert zone["hatch_pattern"] == "ANSI31"
    assert len(zone["face_ids"]) >= 1
    # Outer rectangle + inner Ø30mm hole -> at least 2 closed loops!
    assert len(zone["loops_2d"]) >= 2


def test_reference_dxf_hatch_extraction_and_user_face_override(tmp_path):
    dxf_path = tmp_path / "ref_paint_sample.dxf"
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    h = msp.add_hatch(dxfattribs={"layer": "DIM"})
    h.set_pattern_fill("ANSI31", scale=1.5, angle=0.0)
    h.paths.add_polyline_path([(0.0, 0.0), (80.0, 0.0), (80.0, 60.0), (0.0, 60.0)], is_closed=True)
    msp.add_text("單面黑色烤漆(無鹵)", dxfattribs={"insert": (85.0, 30.0), "height": 3.0, "layer": "DIM"})
    doc.saveas(str(dxf_path))

    vt = {"views": [{"view_type": "front", "bbox": [0.0, 0.0, 80.0, 60.0]}]}
    ref_zones = extract_reference_dxf_surface_zones(dxf_path, view_topology=vt)
    assert len(ref_zones) == 1
    assert ref_zones[0]["zone_type"] == "PAINT_COATING"
    assert ref_zones[0]["view_type"] == "front"
    assert ref_zones[0]["coverage_ratio"] >= 0.9

    # Test Tier-4 interactive user override on a flat plate
    plate_aag = BRepAAG(_make_flat_plate_shape())
    top_fid = next(
        f.face_id
        for f in plate_aag.faces.values()
        if f.surface_type == "PLANE" and f.outward_normal and f.outward_normal[2] > 0.9
    )
    zones = extract_surface_zones(
        plate_aag,
        DEFAULT_CANONICAL_FRAME,
        part_family="COVER",
        is_blind=True,
        user_overrides=[{
            "zone_type": "PAINT_COATING",
            "label": "自訂局部烤漆",
            "view_type": "front",
            "face_ids": [top_fid],
            "enabled": True,
        }],
    )
    assert any(z["source_tier"] == "TIER_4_USER_3D_PICK" and z["label"] == "自訂局部烤漆" for z in zones)


def test_bilingual_heatpipe_thermal_specs_en_hatch_and_back_ends():
    ref = {
        "process_callouts": [
            {"text": "Heat dissipation", "view_type": "front"},
            {"text": "Heating Area\nPower : 56W", "view_type": "front"},
            {"text": "有效端(圓頭打扁)", "view_type": "back"},
            {"text": "無效端", "view_type": "back"},
        ]
    }
    specs = _parse_reference_thermal_specs(ref)
    assert specs["zone_style"] == "EN_HATCH"
    assert specs["heating_has_hint"] is True
    assert specs["cooling_has_hint"] is True
    assert specs["cooling_label_override"] == "Heat dissipation"
    assert specs["qin_text"] == "Power : 56W"
    assert specs["end_roles_view"] == "back"
    assert specs["datum_end_label"] == "有效端(圓頭打扁)"
    assert specs["dead_end_label_override"] == "無效端"


def test_6axis_cold_start_extra_views_detects_bottom_and_back_on_asymmetric_part():
    vc_aag = BRepAAG(_make_stepped_vc_shape())
    extras = detect_cold_start_extra_views(vc_aag, [], DEFAULT_CANONICAL_FRAME)
    assert "back" in extras
    assert "iso" in extras

    # Thin symmetric flat plate must NOT request unnecessary back or bottom views
    plate_aag = BRepAAG(_make_flat_plate_shape())
    plate_extras = detect_cold_start_extra_views(plate_aag, [], DEFAULT_CANONICAL_FRAME)
    assert "back" not in plate_extras
    assert "bottom" not in plate_extras


def test_cross_platform_ref_dxf_resolver_handles_windows_paths_via_env_dirs(tmp_path, monkeypatch):
    from drawing_v3_aag.engine.ref_dxf_resolver import (
        clear_reference_dxf_cache,
        resolve_reference_dxf_path,
    )

    dir_a = tmp_path / "dxf_reference"
    dir_b = tmp_path / "new_dxf_converted"
    dir_a.mkdir()
    dir_b.mkdir()
    target = dir_b / "2FQ6V1060H-R00.dxf"
    target.write_text("0\nEOF\n", encoding="utf-8")

    sep = ";" if os.name == "nt" else ":"
    monkeypatch.setenv("CAD_REFERENCE_DXF_DIRS", f"{dir_a}{sep}{dir_b}")
    clear_reference_dxf_cache()

    # Simulate a Windows DB path that does not exist directly on the deployment host
    win_db_path = r"Z:\NonExistent\BuildMachine\dxf_converted\2FQ6V1060H-R00.dxf"
    resolved = resolve_reference_dxf_path(win_db_path)
    assert resolved is not None
    assert resolved.resolve() == target.resolve()

    # Also verify case-insensitive fallback via drawing_file when dxf_path is blank
    resolved_by_ref = resolve_reference_dxf_path("", drawing_file="2fq6v1060h-r00")
    assert resolved_by_ref is not None
    assert resolved_by_ref.resolve() == target.resolve()


def test_hollow_rim_and_low_similarity_never_paint_empty_air(tmp_path):
    """V5.7.2: A hollow U-shaped rim without a flat sheet face must NEVER fall through to
    painting an outer_rect over empty air, and low-similarity (< 0.55) references must never
    inject reference paint hatches."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCC.Core.gp import gp_Pnt

    # Build a thin hollow rectangular rim (100x80x8mm with 94x74mm open center -> planar face < 14% of footprint)
    outer = BRepPrimAPI_MakeBox(gp_Pnt(-50.0, -40.0, 0.0), 100.0, 80.0, 8.0).Shape()
    cavity = BRepPrimAPI_MakeBox(gp_Pnt(-47.0, -37.0, -1.0), 94.0, 74.0, 10.0).Shape()
    hollow_rim = BRepAlgoAPI_Cut(outer, cavity).Shape()
    rim_aag = BRepAAG(hollow_rim)

    # Synthetic reference DXF containing a broad front ANSI31 paint hatch + callout
    ref_dxf = tmp_path / "ref_paint_housing.dxf"
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    hatch = msp.add_hatch(dxfattribs={"layer": "HATCH"})
    hatch.set_pattern_fill("ANSI31", scale=1.0)
    hatch.paths.add_polyline_path([(0, 0), (100, 0), (100, 80), (0, 80)], is_closed=True)
    msp.add_text("單面黑色烤漆(無鹵)", dxfattribs={"height": 3.0}).set_placement((50, 90))
    doc.saveas(str(ref_dxf))
    ref_meta = {"view_topology": {"views": [{"view_type": "front", "bbox": [0.0, 0.0, 100.0, 80.0]}]}}

    # 1. Hollow rim with high similarity must NOT paint empty air
    zones_rim = extract_surface_zones(
        rim_aag,
        DEFAULT_CANONICAL_FRAME,
        part_family="PLATE_HOUSING_BRACKET",
        reference_drawing=ref_meta,
        ref_dxf_path=ref_dxf,
        is_blind=False,
        ref_similarity=0.75,
    )
    assert [z for z in zones_rim if z["zone_type"] == "PAINT_COATING"] == []

    # 2. Solid flat plate with low similarity (0.30 < 0.55) must NOT inherit reference paint
    plate_aag = BRepAAG(_make_flat_plate_shape())
    zones_low_sim = extract_surface_zones(
        plate_aag,
        DEFAULT_CANONICAL_FRAME,
        part_family="PLATE_HOUSING_BRACKET",
        reference_drawing=ref_meta,
        ref_dxf_path=ref_dxf,
        is_blind=False,
        ref_similarity=0.30,
    )
    assert [z for z in zones_low_sim if z["zone_type"] == "PAINT_COATING"] == []


