"""Synthetic OpenCASCADE & DXF unit tests for Sprint C1:
- Universal 24-orientation SO(3) multi-view cube solver
- Zero-shot blind deep-frame +Z/-Z polarity law
- Dynamic aligned-frame intent view visibility
- Directed DXF LEADER arrow_dir_2d parsing for directional callouts
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import ezdxf
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Fuse
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox
from OCC.Core.gp import gp_Pnt

from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.frame_alignment_v5 import (
    align_plan_frame_to_v5_ortho,
    compute_orthogonal_frame_v5,
    enumerate_24_so3_frames,
)
from drawing_v3_aag.engine.v3_main import _intent_views_in_aligned_frame
from drawing_v3_aag.engine.view_alignment import (
    align_3d_to_reference_views,
    compute_3d_view_silhouette,
)
from drawing_v3_aag.historical_v3.dxf_parser_v3 import DxfParserV3


def _det3(ex, ey, ez) -> float:
    return (
        ex[0] * (ey[1] * ez[2] - ey[2] * ez[1])
        - ex[1] * (ey[0] * ez[2] - ey[2] * ez[0])
        + ex[2] * (ey[0] * ez[1] - ey[1] * ez[0])
    )


def _make_asymmetric_stepped_block():
    """Create a synthetic 3D asymmetric block: X=90, Y=60, Z=30 with an off-center boss."""
    base = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 90.0, 60.0, 14.0).Shape()
    boss = BRepPrimAPI_MakeBox(gp_Pnt(6.0, 40.0, 14.0), 28.0, 16.0, 16.0).Shape()
    return BRepAlgoAPI_Fuse(base, boss).Shape()


def _make_deep_frame_housing():
    """Create a synthetic 120x90x15 mm flat baseplate (4mm) + tall localized boss (11mm) in XZ plane."""
    # Modeled upright in XZ plane (thickness along +Y, dominant flat base outward normal = -Y)
    base = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 120.0, 4.0, 90.0).Shape()
    boss = BRepPrimAPI_MakeBox(gp_Pnt(45.0, 4.0, 35.0), 30.0, 11.0, 20.0).Shape()
    return BRepAlgoAPI_Fuse(base, boss).Shape()


def test_enumerate_24_so3_frames_exact_group():
    base = {
        "ex": [1.0, 0.0, 0.0],
        "ey": [0.0, 1.0, 0.0],
        "ez": [0.0, 0.0, 1.0],
        "origin": [0.0, 0.0, 0.0],
        "orientation_kind": "PRISMATIC",
    }
    frames = enumerate_24_so3_frames(base)
    assert len(frames) == 24
    seen = set()
    for fr in frames:
        ex, ey, ez = fr["ex"], fr["ey"], fr["ez"]
        assert abs(_det3(ex, ey, ez) - 1.0) < 1e-6
        key = (tuple(round(v, 3) for v in ex), tuple(round(v, 3) for v in ey), tuple(round(v, 3) for v in ez))
        seen.add(key)
    assert len(seen) == 24


def test_so3_24_cube_recovers_90deg_pitch_and_yaw_reference_views():
    sh = _make_asymmetric_stepped_block()
    aag = BRepAAG(sh)

    # Construct a GT drawing whose FRONT is actually a 90° pitch away from the flat baseplate!
    # Target true frame: ex=(1,0,0), ey=(0,0,1) [height=30], ez=(0,-1,0) [depth=60] ->
    #   FRONT = 90 x 30 (asp=3.0), TOP = 90 x 60 (asp=1.5), RIGHT = 60 x 30 (asp=2.0)
    target_frame = {
        "ex": [1.0, 0.0, 0.0],
        "ey": [0.0, 0.0, 1.0],
        "ez": [0.0, -1.0, 0.0],
        "origin": list(aag.center),
    }
    ref_views = []
    for vn in ("front", "back", "top", "bottom", "left", "right"):
        sil = compute_3d_view_silhouette(sh, aag, target_frame, vn)
        asp = float(sil["aspect"])
        ref_views.append({
            "view_type": vn,
            "width": round(100.0 * asp, 2),
            "height": 100.0,
            "is_section": False,
            "silhouette_profile": sil,
        })

    plan = align_3d_to_reference_views(
        sh,
        aag,
        {"views": ref_views},
        classification={"part_family": "ASSEMBLY_MODULE", "is_rotationally_symmetric": False},
    )
    assert plan["cube_so3_solved"] is True
    ax = plan["canonical_axes"]
    # Verify solved frame matches target_frame's exact 90°-pitched FRONT/TOP/RIGHT orientations
    assert abs(ax["ez"][1] - (-1.0)) < 1e-4, f"Expected ez=(0,-1,0), got {ax['ez']}"
    assert abs(ax["ey"][2] - 1.0) < 1e-4, f"Expected ey=(0,0,1), got {ax['ey']}"
    assert abs(ax["ex"][0] - 1.0) < 1e-4, f"Expected ex=(1,0,0), got {ax['ex']}"

    # Verify align_plan_frame_to_v5_ortho preserves cube_so3_solved verbatim!
    kept = align_plan_frame_to_v5_ortho(
        sh, aag, {**ax, "orientation_kind": "PRISMATIC"}, {"part_family": "ASSEMBLY_MODULE"}, view_alignment_plan=plan
    )
    assert abs(kept["ez"][1] - (-1.0)) < 1e-4


def test_blind_deep_frame_z_polarity_aligns_flat_datum_to_front():
    sh = _make_deep_frame_housing()
    aag = BRepAAG(sh)
    fr = compute_orthogonal_frame_v5(
        sh,
        aag,
        {"part_family": "PLATE_HOUSING_BRACKET", "is_rotationally_symmetric": False},
        view_alignment_plan=None,
    )
    # Flat datum baseplate has outward normal (0, -1, 0), tall boss protrudes to +Y.
    # Blind deep-frame polarity rule must point +ez along (0, -1, 0) so tall boss projects -ez (away from FRONT)!
    assert fr.get("blind_deep_frame_z_flipped") is True
    assert fr["ez"][1] < -0.95
    assert abs(_det3(fr["ex"], fr["ey"], fr["ez"]) - 1.0) < 1e-6

    # Symmetric thin block (120x90x2 mm) must NOT be flipped
    thin = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), 120.0, 90.0, 2.0).Shape()
    aag_t = BRepAAG(thin)
    fr_t = compute_orthogonal_frame_v5(
        thin,
        aag_t,
        {"part_family": "PLATE_HOUSING_BRACKET", "is_rotationally_symmetric": False},
        view_alignment_plan=None,
    )
    assert not fr_t.get("blind_deep_frame_z_flipped")


def test_intent_views_in_aligned_frame_tracks_90deg_yaw():
    # Rotated frame where ex=(0,0,1), ey=(0,1,0), ez=(-1,0,0)
    rot_frame = {"ex": [0.0, 0.0, 1.0], "ey": [0.0, 1.0, 0.0], "ez": [-1.0, 0.0, 0.0], "origin": [0.0, 0.0, 0.0]}
    # Hole along world Z (now aligned with ex -> visible in LEFT / RIGHT!)
    hole_it = {"dim_type": "DIAMETER", "measurement_role": "MOUNTING_HOLE", "axis_dir": [0.0, 0.0, 1.0], "available_views": ["front", "back"]}
    assert set(_intent_views_in_aligned_frame(hole_it, hole_it, rot_frame)) == {"left", "right"}

    # Linear span along world Z (now aligned with ex -> visible in front/back/top/bottom!)
    lin_it = {"dim_type": "LINEAR", "measurement_role": "OVERALL_LENGTH", "anchor_points_3d": [[0, 0, 0], [0, 0, 94.3]], "available_views": ["top", "bottom"]}
    assert set(_intent_views_in_aligned_frame(lin_it, lin_it, rot_frame)) == {"front", "back", "top", "bottom"}

    # DATUM_HOLE_COORD along world Y (now aligned with ey -> visible in front/back/left/right, NEVER misclassified as DIAMETER!)
    dhc_it = {"dim_type": "LINEAR", "measurement_role": "DATUM_HOLE_COORD", "anchor_points_3d": [[0, 0, 0], [0, 48.06, 0]], "available_views": ["front", "back"]}
    assert "left" in _intent_views_in_aligned_frame(dhc_it, dhc_it, rot_frame)
    assert "right" in _intent_views_in_aligned_frame(dhc_it, dhc_it, rot_frame)


def test_dxf_parser_extracts_exact_leader_arrow_dir_2d(tmp_path: Path):
    dxf_p = tmp_path / "arrow_test.dxf"
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # Add outer frame geometry so sheet bbox is valid
    msp.add_lwpolyline([(0, 0), (200, 0), (200, 150), (0, 150), (0, 0)])
    # Right-pointing LEADER for 開口方向 (verts[0] = tip, verts[-1] = tail)
    msp.add_leader([(120.0, 40.0), (80.0, 40.0)])
    msp.add_text("開口方向", dxfattribs={"insert": (92.0, 46.0), "height": 3.5})
    # Left-pointing LEADER for 毛邊方向
    msp.add_leader([(25.0, 100.0), (55.0, 100.0)])
    msp.add_text("毛邊方向", dxfattribs={"insert": (32.0, 105.0), "height": 3.5})
    doc.saveas(str(dxf_p))

    _doc, ctx, _dims = DxfParserV3().parse_file(str(dxf_p))
    by_txt = {c["text"]: c for c in (ctx.process_callouts or [])}
    assert by_txt["開口方向"]["arrow_dir_2d"] == [1.0, 0.0]
    assert by_txt["毛邊方向"]["arrow_dir_2d"] == [-1.0, 0.0]
