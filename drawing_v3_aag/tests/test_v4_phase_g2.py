"""Unit tests for Phase G2:
  1. Universal 3D Principal Canonical Frame (Y-axis cup, Y-axis slender shaft, X-axis thin plate, Z-axis disk)
  2. Strict ISO/CNS Third-Angle Projection Basis & OpenCASCADE gp_Ax2 Agreement
  3. 3D-to-2D Silhouette Projection Matcher (front/back flip, shaft 180° flip, vertical/horizontal section, ghost-view filtering)
  4. Harmonic & Omitted-Slot 5-60.0° Radial Pattern Extraction (with cold_start_opt_out=True)
  5. UNMODELED_IN_3D Fillet Reporting, placement_side/clock_angle_deg, and view_alignment_plan Wiring
"""

from __future__ import annotations

import math
from pathlib import Path
import tempfile
import unittest

from OCC.Core.Bnd import Bnd_Box
from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepBndLib import brepbndlib
from OCC.Core.BRepFilletAPI import BRepFilletAPI_MakeFillet
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt
from OCC.Core.HLRAlgo import HLRAlgo_Projector
from OCC.Core.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
from OCC.Core.STEPControl import STEPControl_AsIs, STEPControl_Writer
from OCC.Core.TopAbs import TopAbs_EDGE
from OCC.Core.TopExp import TopExp_Explorer
from OCC.Core.TopoDS import topods

from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.intent_builder import build_v3_analysis
from drawing_v3_aag.engine.radial_band_pattern_features import (
    build_radial_band_candidate_rules,
    detect_radial_pattern_bands,
)
from drawing_v3_aag.engine.v3_main import V3EngineService
from drawing_v3_aag.engine.view_alignment import (
    CANONICAL_ORTHO_VIEWS,
    align_3d_to_reference_views,
    apply_frame_rotation,
    canonical_view_basis,
    compute_3d_view_silhouette,
    compute_canonical_frame,
    project_point_canonical,
)
from drawing_v3_aag.historical_v3.schema_store import HistoricalToleranceStoreV3


def _export_step(shape, path: Path) -> Path:
    writer = STEPControl_Writer()
    writer.Transfer(shape, STEPControl_AsIs)
    writer.Write(str(path))
    return path


def _make_y_axis_cup():
    """Y-axis cylindrical cup: OD 40 x H 15 along +Y, ID 34 bore from y=2..15, fillets R0.8 and R0.5."""
    ax_y = gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 1.0, 0.0))
    outer = BRepPrimAPI_MakeCylinder(ax_y, 20.0, 15.0).Shape()
    inner = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 2.0, 0.0), gp_Dir(0.0, 1.0, 0.0)), 17.0, 14.0).Shape()
    cup = BRepAlgoAPI_Cut(outer, inner).Shape()
    # Add outer bottom fillet R0.8 and outer rim fillet R0.5
    fil = BRepFilletAPI_MakeFillet(cup)
    exp = TopExp_Explorer(cup, TopAbs_EDGE)
    added = 0
    while exp.More():
        e = topods.Edge(exp.Current())
        exp.Next()
        bb = Bnd_Box()
        brepbndlib.Add(e, bb)
        xmin, ymin, zmin, xmax, ymax, zmax = bb.Get()
        span_xz = max(xmax - xmin, zmax - zmin)
        if span_xz > 38.0 and abs(ymin - 0.0) < 0.2 and abs(ymax - 0.0) < 0.2:
            fil.Add(0.8, e)
            added += 1
        elif span_xz > 38.0 and abs(ymin - 15.0) < 0.2 and abs(ymax - 15.0) < 0.2:
            fil.Add(0.5, e)
            added += 1
    if added > 0:
        try:
            return fil.Shape()
        except Exception:
            pass
    return cup


def _make_y_axis_asymmetric_shaft():
    """Slender stepped shaft along Y (L=24, OD=3.0) with dense tapered/grooved tip at -Y and simple end at +Y."""
    ax_y = lambda y0: gp_Ax2(gp_Pnt(0.0, y0, 0.0), gp_Dir(0.0, 1.0, 0.0))
    # Tapered tip at y=0..0.8 (r=0.9 -> 1.5)
    tip = BRepPrimAPI_MakeCone(ax_y(0.0), 0.9, 1.5, 0.8).Shape()
    # Short lip y=0.8..1.2 (r=1.5)
    lip1 = BRepPrimAPI_MakeCylinder(ax_y(0.8), 1.5, 0.4).Shape()
    # Narrow groove y=1.2..2.2 (r=1.2)
    grv1 = BRepPrimAPI_MakeCylinder(ax_y(1.2), 1.2, 1.0).Shape()
    # Second ring y=2.2..2.8 (r=1.5)
    lip2 = BRepPrimAPI_MakeCylinder(ax_y(2.2), 1.5, 0.6).Shape()
    # Second narrow groove y=2.8..3.6 (r=1.25)
    grv2 = BRepPrimAPI_MakeCylinder(ax_y(2.8), 1.25, 0.8).Shape()
    # Long main body y=3.6..24.0 (r=1.5)
    body = BRepPrimAPI_MakeCylinder(ax_y(3.6), 1.5, 20.4).Shape()
    s = BRepAlgoAPI_Fuse(tip, lip1).Shape()
    for part in (grv1, lip2, grv2, body):
        s = BRepAlgoAPI_Fuse(s, part).Shape()
    return s


def _make_x_axis_thin_plate():
    """Thin rectangular cover plate (thickness 3 along X, width 100 along Y, height 60 along Z) with 4 X-axis holes."""
    plate = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 3.0, 100.0, 60.0).Shape()
    for hy in (15.0, 85.0):
        for hz in (15.0, 45.0):
            h = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(-1.0, hy, hz), gp_Dir(1.0, 0.0, 0.0)), 3.0, 5.0).Shape()
            plate = BRepAlgoAPI_Cut(plate, h).Shape()
    return plate


def _make_z_axis_double_sided_impeller_hub():
    """Z-axis disk (OD 80 x H 20): smooth solid cap on -Z (z=0), open multi-ribbed cavity on +Z (z=20)."""
    ax_z = gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0))
    outer = BRepPrimAPI_MakeCylinder(ax_z, 40.0, 20.0).Shape()
    # Open cavity from z=3..22 leaving a solid closed dome on -Z (z=0..3)
    cav = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, 3.0), gp_Dir(0.0, 0.0, 1.0)), 34.0, 19.0).Shape()
    hub = BRepAlgoAPI_Cut(outer, cav).Shape()
    # Add central boss + 8 radial ribs inside the +Z cavity (100% occluded from -Z dome side!)
    boss = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, 3.0), gp_Dir(0.0, 0.0, 1.0)), 10.0, 14.0).Shape()
    hub = BRepAlgoAPI_Fuse(hub, boss).Shape()
    for k in range(8):
        ang = math.radians(k * 45.0)
        rx = 21.0 * math.cos(ang)
        ry = 21.0 * math.sin(ang)
        pin = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(rx, ry, 3.0), gp_Dir(0.0, 0.0, 1.0)), 2.2, 12.0).Shape()
        hub = BRepAlgoAPI_Fuse(hub, pin).Shape()
    return hub


def _make_radial_line(cx: float, cy: float, r_in: float, r_out: float, angle_deg: float) -> dict:
    rad = math.radians(angle_deg)
    return {
        "type": "line",
        "p1": (cx + r_in * math.cos(rad), cy + r_in * math.sin(rad)),
        "p2": (cx + r_out * math.cos(rad), cy + r_out * math.sin(rad)),
    }


def _make_synthetic_radial_view(
    band_specs: list[tuple[float, float, list[float], float]],
    span: float = 100.0,
) -> dict:
    half = span * 0.5
    visible: list[dict] = [
        {"type": "circle", "center": (0.0, 0.0), "radius": half, "is_arc": False},
        {"type": "circle", "center": (0.0, 0.0), "radius": half * 0.4, "is_arc": False},
    ]
    for r_in, r_out, centers, half_w in band_specs:
        for c_ang in centers:
            for side in (-half_w, +half_w):
                visible.append(_make_radial_line(0.0, 0.0, r_in, r_out, (c_ang + side) % 360.0))
    return {"bbox": (-half, -half, half, half), "visible": visible, "hidden": []}


class TestPhaseG2CanonicalFrameAndBasis(unittest.TestCase):
    """Task 1: Universal canonical frame classification & ISO third-angle projection bases."""

    def _assert_right_handed_orthonormal(self, frame: dict) -> None:
        ex, ey, ez = frame["ex"], frame["ey"], frame["ez"]
        for v in (ex, ey, ez):
            self.assertAlmostEqual(sum(x * x for x in v), 1.0, places=5)
        self.assertAlmostEqual(sum(ex[i] * ey[i] for i in range(3)), 0.0, places=5)
        self.assertAlmostEqual(sum(ex[i] * ez[i] for i in range(3)), 0.0, places=5)
        self.assertAlmostEqual(sum(ey[i] * ez[i] for i in range(3)), 0.0, places=5)
        # det([ex, ey, ez]) == (ex x ey) . ez == +1.0
        cx = ex[1] * ey[2] - ex[2] * ey[1]
        cy = ex[2] * ey[0] - ex[0] * ey[2]
        cz = ex[0] * ey[1] - ex[1] * ey[0]
        det = cx * ez[0] + cy * ez[1] + cz * ez[2]
        self.assertAlmostEqual(det, 1.0, places=5)

    def test_canonical_frame_on_four_orientation_archetypes(self):
        # 1. Y-axis rotational cup -> ROTATIONAL_DISK, ez = (0, 1, 0), OD preferred_view = front
        cup = _make_y_axis_cup()
        cup_aag = BRepAAG(cup)
        cup_frame = compute_canonical_frame(cup, cup_aag)
        self._assert_right_handed_orthonormal(cup_frame)
        self.assertEqual(cup_frame["orientation_kind"], "ROTATIONAL_DISK")
        self.assertAlmostEqual(abs(cup_frame["ez"][1]), 1.0, places=5)

        cup_ana = build_v3_analysis(cup, aag=cup_aag)
        self.assertIn("canonical_frame", cup_ana)
        od_40 = [i for i in cup_ana["intents"] if i["dim_type"] == "DIAMETER" and abs(i["nominal_value"] - 40.0) < 0.2]
        self.assertTrue(od_40)
        self.assertEqual(od_40[0]["preferred_view"], "front")
        self.assertEqual(od_40[0]["anchors_by_view"]["front"]["mode"], "CIRCULAR_DIAMETER")

        # 2. Y-axis slender shaft -> ROTATIONAL_SHAFT, ex = (0, 1, 0), diameters & lengths preferred_view = front
        shaft = _make_y_axis_asymmetric_shaft()
        shaft_aag = BRepAAG(shaft)
        shaft_frame = compute_canonical_frame(shaft, shaft_aag)
        self._assert_right_handed_orthonormal(shaft_frame)
        self.assertEqual(shaft_frame["orientation_kind"], "ROTATIONAL_SHAFT")
        self.assertAlmostEqual(abs(shaft_frame["ex"][1]), 1.0, places=5)

        shaft_ana = build_v3_analysis(shaft, aag=shaft_aag)
        shaft_lens = [i for i in shaft_ana["intents"] if i["measurement_role"] == "SHAFT_OVERALL_LENGTH"]
        shaft_diams = [i for i in shaft_ana["intents"] if i["measurement_role"] == "SHAFT_SEGMENT_DIAMETER"]
        self.assertTrue(shaft_lens and shaft_diams)
        self.assertEqual(shaft_lens[0]["preferred_view"], "front")
        self.assertEqual(shaft_diams[0]["preferred_view"], "front")
        self.assertEqual(shaft_diams[0]["anchors_by_view"]["front"]["mode"], "SIDE_LINEAR_DIAMETER")

        # 3. X-axis thin plate -> FLAT_SHEET_OR_HOUSING, ez = (1, 0, 0), ex = (0, 1, 0) (100mm horizontal)
        plate = _make_x_axis_thin_plate()
        plate_aag = BRepAAG(plate)
        plate_frame = compute_canonical_frame(plate, plate_aag)
        self._assert_right_handed_orthonormal(plate_frame)
        self.assertEqual(plate_frame["orientation_kind"], "FLAT_SHEET_OR_HOUSING")
        self.assertAlmostEqual(abs(plate_frame["ez"][0]), 1.0, places=5)
        self.assertAlmostEqual(abs(plate_frame["ex"][1]), 1.0, places=5)

        plate_ana = build_v3_analysis(plate, aag=plate_aag)
        hole_pat = [i for i in plate_ana["intents"] if i["measurement_role"] == "PATTERN_HOLE_DIAMETER"]
        self.assertTrue(hole_pat)
        self.assertEqual(hole_pat[0]["preferred_view"], "front")

        # 4. Z-axis impeller hub -> ROTATIONAL_DISK, ez = (0, 0, 1)
        hub = _make_z_axis_double_sided_impeller_hub()
        hub_aag = BRepAAG(hub)
        hub_frame = compute_canonical_frame(hub, hub_aag)
        self._assert_right_handed_orthonormal(hub_frame)
        self.assertEqual(hub_frame["orientation_kind"], "ROTATIONAL_DISK")
        self.assertAlmostEqual(abs(hub_frame["ez"][2]), 1.0, places=5)

    def test_iso_third_angle_orthogonality_and_gp_ax2_agreement(self):
        cup = _make_y_axis_cup()
        base_frame = compute_canonical_frame(cup, BRepAAG(cup))

        for flip_fb in (False, True):
            for rot_deg in (0, 90, 180, 270):
                fr = apply_frame_rotation(base_frame, flip_front_back=flip_fb, front_rot_deg=rot_deg)
                self._assert_right_handed_orthonormal(fr)

                f_dir, f_u, f_v = canonical_view_basis(fr, "front")
                b_dir, b_u, b_v = canonical_view_basis(fr, "back")
                t_dir, t_u, t_v = canonical_view_basis(fr, "top")
                bo_dir, bo_u, bo_v = canonical_view_basis(fr, "bottom")
                r_dir, r_u, r_v = canonical_view_basis(fr, "right")
                l_dir, l_u, l_v = canonical_view_basis(fr, "left")

                # Strict width alignment: top & bottom share exact u_right with front (NEVER rotated 90°)
                self.assertEqual(t_u, f_u)
                self.assertEqual(bo_u, f_u)
                # Strict height alignment: right, left & back share exact v_up with front
                self.assertEqual(r_v, f_v)
                self.assertEqual(l_v, f_v)
                self.assertEqual(b_v, f_v)
                # Back mirrors X & flips view direction
                self.assertEqual(b_u, (-f_u[0], -f_u[1], -f_u[2]))
                self.assertEqual(b_dir, (-f_dir[0], -f_dir[1], -f_dir[2]))

                # Verify view_dir x u_right == v_up for all 6 views
                for vn in CANONICAL_ORTHO_VIEWS:
                    vd, ur, vu = canonical_view_basis(fr, vn)
                    cx = vd[1] * ur[2] - vd[2] * ur[1]
                    cy = vd[2] * ur[0] - vd[0] * ur[2]
                    cz = vd[0] * ur[1] - vd[1] * ur[0]
                    self.assertAlmostEqual(cx, vu[0], places=6)
                    self.assertAlmostEqual(cy, vu[1], places=6)
                    self.assertAlmostEqual(cz, vu[2], places=6)

        # Verify OpenCASCADE HLRAlgo_Projector(gp_Ax2) matches project_point_canonical identically
        box = BRepPrimAPI_MakeBox(gp_Pnt(10.0, 20.0, 30.0), 40.0, 25.0, 12.0).Shape()
        box_aag = BRepAAG(box)
        fr_box = compute_canonical_frame(box, box_aag)
        for vn in ("front", "top", "right"):
            vd, ur, _vu = canonical_view_basis(fr_box, vn)
            org = fr_box["origin"]
            hlr = HLRBRep_Algo()
            hlr.Add(box)
            hlr.Projector(HLRAlgo_Projector(gp_Ax2(gp_Pnt(*org), gp_Dir(*vd), gp_Dir(*ur))))
            hlr.Update()
            hlr.Hide()
            vcomp = HLRBRep_HLRToShape(hlr).VCompound()
            bb = Bnd_Box()
            brepbndlib.Add(vcomp, bb)
            hx0, hy0, _, hx1, hy1, _ = bb.Get()

            corners = [
                project_point_canonical((x, y, z), fr_box, vn)
                for x in (10.0, 50.0)
                for y in (20.0, 45.0)
                for z in (30.0, 42.0)
            ]
            self.assertAlmostEqual(hx0, min(c[0] for c in corners), places=3)
            self.assertAlmostEqual(hx1, max(c[0] for c in corners), places=3)
            self.assertAlmostEqual(hy0, min(c[1] for c in corners), places=3)
            self.assertAlmostEqual(hy1, max(c[1] for c in corners), places=3)


class TestPhaseG2SilhouetteMatcher(unittest.TestCase):
    """Task 2: 3D-to-2D silhouette matcher (front/back flip, 180° shaft flip, vertical section)."""

    def test_front_back_flip_on_double_sided_impeller_hub(self):
        hub = _make_z_axis_double_sided_impeller_hub()
        aag = BRepAAG(hub)
        base_frame = compute_canonical_frame(hub, aag)

        # Verify Z-buffered 3D silhouette distinguishes open cavity (+Z) vs solid dome (-Z)
        sil_open = compute_3d_view_silhouette(hub, aag, base_frame, "front")
        sil_dome = compute_3d_view_silhouette(hub, aag, base_frame, "back")
        self.assertGreater(sil_open["geom_count"], sil_dome["geom_count"])
        self.assertGreater(sil_open["inner_core_density_ratio"], sil_dome["inner_core_density_ratio"])

        # Reference drawing puts smooth dome in FRONT and open ribbed cavity in BACK (opposite of base +Z)
        ref_topo = {
            "views": [
                {"view_type": "front", "width": 80.0, "height": 80.0, "silhouette_profile": sil_dome},
                {"view_type": "back", "width": 80.0, "height": 80.0, "silhouette_profile": sil_open},
                {"view_type": "section", "is_section": True, "width": 80.0, "height": 20.0, "silhouette_profile": {"aspect": 4.0}},
            ]
        }
        plan = align_3d_to_reference_views(hub, aag, ref_topo)
        self.assertTrue(plan["flip_front_back"])
        self.assertEqual(plan["section_orientation"], "horizontal")
        self.assertEqual(plan["recommended_views"], ["front", "back", "section"])

    def test_shaft_180_flip_and_ghost_view_filtering(self):
        shaft = _make_y_axis_asymmetric_shaft()
        aag = BRepAAG(shaft)
        base_frame = compute_canonical_frame(shaft, aag)

        # In base frame (ex=+Y), dense tapered/grooved tip is at -X (left).
        # Build a reference topology mirrored 180° so the dense tip is on +X (right), PLUS an empty ghost view!
        rotated_gt_frame = apply_frame_rotation(base_frame, front_rot_deg=180)
        gt_sil = compute_3d_view_silhouette(shaft, aag, rotated_gt_frame, "front")
        self.assertGreater(gt_sil["x_centroid_norm"], 0.5)
        self.assertLess(gt_sil["left_half_density_ratio"], 0.5)

        ref_topo = {
            "views": [
                {"view_type": "front", "width": 24.0, "height": 3.0, "silhouette_profile": gt_sil},
                {"view_type": "right", "width": 0.0, "height": 0.0, "silhouette_profile": {"geom_count": 0}},
            ]
        }
        plan = align_3d_to_reference_views(shaft, aag, ref_topo)
        self.assertEqual(plan["orientation_kind"], "ROTATIONAL_SHAFT")
        self.assertEqual(plan["front_rot_deg"], 180)
        self.assertEqual(plan["recommended_views"], ["front"])

    def test_vertical_section_detection_on_cup(self):
        cup = _make_y_axis_cup()
        aag = BRepAAG(cup)
        ref_topo = {
            "views": [
                {"view_type": "front", "width": 40.0, "height": 40.0, "silhouette_profile": {"aspect": 1.0, "geom_count": 4, "circle_count": 4}},
                {"view_type": "section", "is_section": True, "width": 15.0, "height": 40.0, "silhouette_profile": {"aspect": 0.375, "geom_count": 14}},
            ]
        }
        plan = align_3d_to_reference_views(cup, aag, ref_topo)
        self.assertEqual(plan["section_orientation"], "vertical")
        self.assertEqual(plan["recommended_views"], ["front", "section"])


class TestPhaseG2HarmonicAndOmittedSlotPattern(unittest.TestCase):
    """Task 3: Universal harmonic & omitted-slot 5-60.0° radial pattern extraction."""

    def test_omitted_slot_five_of_six_60deg_band(self):
        # 5 radial slots at 0, 60, 120, 180, 240 deg (1 omitted at 300 deg -> 120 deg gap!)
        # Use wide 18 deg elements (42 deg normal gaps, 102 deg omitted gap) to verify balanced split guard!
        view = _make_synthetic_radial_view([
            (18.0, 24.0, [0.0, 60.0, 120.0, 180.0, 240.0], 9.0),
        ])
        res = detect_radial_pattern_bands(view)
        self.assertTrue(res["resolved"])
        self.assertEqual(len(res["patterns"]), 1)
        pat = res["patterns"][0]
        self.assertAlmostEqual(pat["center_pitch_angle"], 60.0, places=1)
        self.assertEqual(pat["pitch_pattern_count"], 5)
        self.assertTrue(pat["is_omitted_slot"])
        self.assertLessEqual(pat["pitch_pattern_count"], round(360.0 / pat["center_pitch_angle"]))

    def test_second_harmonic_60deg_from_12x30deg_ring_opt_out(self):
        # 12 uniform slots at 30° pitch -> emits primary 12-30° AND harmonic 60° (cold_start_opt_out=True)
        centers_12 = [15.0 + 30.0 * k for k in range(12)]
        view = _make_synthetic_radial_view([
            (20.0, 24.0, centers_12, 3.0),
        ])
        res = detect_radial_pattern_bands(view)
        self.assertTrue(res["resolved"])
        harmonics = res.get("harmonic_subpatterns") or []
        self.assertTrue(any(abs(h["angle"] - 60.0) < 0.5 for h in harmonics))

        rules = build_radial_band_candidate_rules(res, "front")
        harm_rules = [r for r in rules if r["feature_type"] == "RADIAL_BAND_HARMONIC_ANGLE"]
        self.assertTrue(harm_rules)
        h60 = [r for r in harm_rules if abs(r["nominal_value"] - 60.0) < 0.5][0]
        self.assertTrue(h60["cold_start_opt_out"])
        self.assertLessEqual(h60["pattern_count"], 6)


class TestPhaseG2UnmodeledFilletAndWiring(unittest.TestCase):
    """Task 4: UNMODELED_IN_3D reporting, placement_side/clock_angle_deg, and view_alignment_plan."""

    def test_unmodeled_fillets_and_placement_metadata_in_map_company_rules(self):
        cup = _make_y_axis_cup()
        with tempfile.TemporaryDirectory(prefix="v4_g2_wiring_", ignore_cleanup_errors=True) as td:
            tdir = Path(td)
            stp = _export_step(cup, tdir / "synthetic_cup.stp")
            hist_db = tdir / "hist.db"
            store = HistoricalToleranceStoreV3(hist_db)
            store.upsert_drawing({
                "drawing_file": "SYNTH_CUP_01.dxf",
                "part_number": "SYNTH_CUP_01",
                "part_family": "CASING",
                "material_process": "STAMPING",
                "drawing_domain": "CORE_MECHANICAL",
                "view_topology": {
                    "views": [
                        {"view_type": "front", "width": 40.0, "height": 40.0, "silhouette_profile": {"aspect": 1.0, "geom_count": 4, "circle_count": 4}},
                        {"view_type": "section", "is_section": True, "width": 15.0, "height": 40.0, "silhouette_profile": {"aspect": 0.375, "geom_count": 14}},
                    ]
                },
                "process_callouts": [
                    {
                        "text": "NO BURR",
                        "view_type": "front",
                        "x": 10.0,
                        "y": 15.0,
                        "leader_tip": [5.0, 8.0],
                        "rel_pos": [0.85, 1.15],
                        "rel_tip": [0.55, 0.45],
                        "layer": "DIM",
                    }
                ],
            })
            store.upsert_cases_batch([
                {
                    "case_id": "SYNTH_CUP_01_H1",
                    "drawing_file": "SYNTH_CUP_01.dxf",
                    "entity_handle": "H1",
                    "dim_type": "DIAMETER",
                    "dimension_category": "DIAMETER",
                    "nominal_value": 40.0,
                    "feature_role": "outer_diameter",
                    "view_type": "front",
                    "placement_side": "TOP",
                    "clock_angle_deg": 125.5,
                    "tol_mode": "SYMMETRIC",
                    "upper_dev": 0.05,
                    "lower_dev": -0.05,
                    "is_explicit_tol": True,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": True,
                },
                {
                    "case_id": "SYNTH_CUP_01_H2",
                    "drawing_file": "SYNTH_CUP_01.dxf",
                    "entity_handle": "H2",
                    "dim_type": "RADIUS",
                    "dimension_category": "RADIUS",
                    "nominal_value": 0.5,
                    "feature_role": "transition_fillet",
                    "view_type": "section",
                    "placement_side": "RIGHT",
                    "clock_angle_deg": 20.0,
                    "tol_mode": "NONE",
                    "is_explicit_tol": False,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": True,
                },
                {
                    "case_id": "SYNTH_CUP_01_H3",
                    "drawing_file": "SYNTH_CUP_01.dxf",
                    "entity_handle": "H3",
                    "dim_type": "RADIUS",
                    "dimension_category": "RADIUS",
                    "nominal_value": 0.7,
                    "feature_role": "transition_fillet",
                    "view_type": "section",
                    "tol_mode": "NONE",
                    "is_explicit_tol": False,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": True,
                },
                {
                    "case_id": "SYNTH_CUP_01_H4",
                    "drawing_file": "SYNTH_CUP_01.dxf",
                    "entity_handle": "H4",
                    "dim_type": "RADIUS",
                    "dimension_category": "RADIUS",
                    "nominal_value": 0.1,
                    "feature_role": "transition_fillet",
                    "view_type": "section",
                    "tol_mode": "NONE",
                    "is_explicit_tol": False,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": True,
                },
            ])

            svc = V3EngineService(
                runs_dir=tdir / "runs",
                personal_db_path=tdir / "personal.db",
                historical_db_path=hist_db,
            )
            mapped = svc.map_company_drawing_rules(stp, "SYNTH_CUP_01.dxf")

            # Verify view_alignment_plan wired at top level
            vap = mapped.get("view_alignment_plan")
            self.assertIsInstance(vap, dict)
            self.assertEqual(vap["orientation_kind"], "ROTATIONAL_DISK")
            self.assertEqual(vap["section_orientation"], "vertical")
            self.assertEqual(mapped["recommended_views"], ["front", "section"])

            # Verify placement_side & clock_angle_deg attached on matched items
            od_m = [m for m in mapped["matched_items"] if abs(m["intent_nominal"] - 40.0) < 0.2][0]
            self.assertEqual(od_m["placement_side"], "TOP")
            self.assertAlmostEqual(od_m["clock_angle_deg"], 125.5, places=1)
            self.assertEqual(od_m["view"], "front")

            # Verify process_callouts preserves rel_pos & rel_tip
            self.assertEqual(len(mapped["process_callouts"]), 1)
            self.assertEqual(mapped["process_callouts"][0]["rel_pos"], [0.85, 1.15])
            self.assertEqual(mapped["process_callouts"][0]["rel_tip"], [0.55, 0.45])

            # Verify UNMODELED_IN_3D reporting on R0.7 and R0.1
            unm_by_nom = {round(u["source_nominal"], 2): u for u in mapped["unmatched_cases"]}
            self.assertIn(0.7, unm_by_nom)
            self.assertIn(0.1, unm_by_nom)
            self.assertEqual(unm_by_nom[0.7]["reason_code"], "UNMODELED_IN_3D")
            self.assertAlmostEqual(unm_by_nom[0.7]["nearest_3d_nominal"], 0.8, places=2)
            self.assertIn("R0.70", unm_by_nom[0.7]["hint_text"])
            self.assertIn("R0.80", unm_by_nom[0.7]["hint_text"])

            self.assertEqual(unm_by_nom[0.1]["reason_code"], "UNMODELED_IN_3D")
            self.assertIn("R0.10", unm_by_nom[0.1]["hint_text"])
            self.assertIn("微圓角", unm_by_nom[0.1]["hint_text"])


if __name__ == "__main__":
    unittest.main()
