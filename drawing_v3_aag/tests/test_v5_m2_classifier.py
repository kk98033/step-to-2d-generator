"""V5-M2A Unit & Real-STEP Integration Tests: 10-Family Universal 3D AAG Classifier.

Verifies pure topology/B-Rep 3D classification across all 10 universal categories
with ZERO filename heuristics and 100% backward compatibility on existing models.
"""

from __future__ import annotations

import math
import os
import unittest
from pathlib import Path

from OCC.Core.BRep import BRep_Builder
from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakeRevol
from OCC.Core.TopoDS import TopoDS_Compound
from OCC.Core.gp import gp_Ax1, gp_Ax2, gp_Circ, gp_Dir, gp_Pnt

from drawing_v3_aag.engine.brep_aag import BRepAAG
from drawing_v3_aag.engine.primitive_extractors import extract_all_primitives
from drawing_v3_aag.engine.semantic_extractors import extract_semantics
from drawing_v3_aag.engine.v3_main import load_step

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SANDBOX_DIR = _REPO_ROOT / "web_app" / "backend" / "data" / "exp_v4_sandbox"
_EXP_PARTS = _SANDBOX_DIR / "output"
_HEATPIPE_1010 = _EXP_PARTS / "macaw-n_95w-0dm390000h_861532b1_batch/_parts/HEATPIPE-2DM391010H_3_1_1.stp"
_FIN_1070 = _EXP_PARTS / "macaw-n_95w-0dm390000h_861532b1_batch/_parts/FIN-2DM391070H_3_1_1.stp"
_PLATE_1050 = _EXP_PARTS / "macaw-n_95w-0dm390000h_861532b1_batch/_parts/PLATE-2DM391050H_3_1_1.stp"
_FIX_1060 = _EXP_PARTS / "macaw-n_95w-0dm390000h_861532b1_batch/_parts/FIX-2DM391060H_3_1_1.stp"
_NB_MODULE = _EXP_PARTS / "macaw-n_95w-0dm390000h_861532b1_batch/_parts/_full_assembly.stp"
_HOUSING_1FP3D = Path(os.environ.get("CAD_V5_HOUSING_1FP3D_STP", "")) if os.environ.get("CAD_V5_HOUSING_1FP3D_STP") else _SANDBOX_DIR / "_missing_1fp3d.stp"
_U06_COVER = Path(os.environ.get("CAD_V5_U06_COVER_STP", "")) if os.environ.get("CAD_V5_U06_COVER_STP") else _SANDBOX_DIR / "_missing_u06.step"
_DISH_FLBN = _EXP_PARTS / "DISH-2FLBN3010H_A04_e13f43b4_batch/_parts/_full_assembly.stp"
_BLADE_ASSY = _EXP_PARTS / "BLADE_ASSY-1AC085000H-R01_dcd5e7e9_batch/_parts/_full_assembly.stp"
_BLADE_AC08 = _EXP_PARTS / "BLADE_ASSY-1AC085000H-R01_dcd5e7e9_batch/_parts/BLADE-AC08_1.stp"
_CASING_AC08 = _EXP_PARTS / "BLADE_ASSY-1AC085000H-R01_dcd5e7e9_batch/_parts/MOTOR_CASING-2AC084010H_1.stp"
_SHAFT_AC08 = _EXP_PARTS / "BLADE_ASSY-1AC085000H-R01_dcd5e7e9_batch/_parts/SHAFT-2AC085010H_1.stp"


def _classify_shape(shape):
    aag = BRepAAG(shape)
    prims = extract_all_primitives(aag, shape=shape)
    sem = extract_semantics(aag, prims)
    return aag, sem["classification"]


def _make_synthetic_bent_tube():
    """Create a manifold 1-solid L-shaped bent cylindrical copper tube (Ø8mm, R16 bend, 90x80mm)."""
    r_tube = 4.0
    r_bend = 16.0
    leg1 = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), r_tube, 90.0
    ).Shape()
    # True 90-deg swept circular elbow around Y-axis at (r_bend, 0, 90)
    circ = gp_Circ(gp_Ax2(gp_Pnt(0.0, 0.0, 90.0), gp_Dir(0.0, 0.0, 1.0)), r_tube)
    sec_face = BRepBuilderAPI_MakeFace(
        BRepBuilderAPI_MakeWire(BRepBuilderAPI_MakeEdge(circ).Edge()).Wire()
    ).Face()
    bend = BRepPrimAPI_MakeRevol(
        sec_face, gp_Ax1(gp_Pnt(r_bend, 0.0, 90.0), gp_Dir(0.0, 1.0, 0.0)), math.pi / 2.0
    ).Shape()
    leg2 = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(r_bend, 0.0, 90.0 + r_bend), gp_Dir(1.0, 0.0, 0.0)), r_tube, 80.0
    ).Shape()
    fused = BRepAlgoAPI_Fuse(leg1, bend).Shape()
    return BRepAlgoAPI_Fuse(fused, leg2).Shape()


def _make_synthetic_fin_stack(n_fins: int = 12, pitch: float = 2.3, thick: float = 0.3):
    """Create a synthetic periodic thin stamped fin stack connected by a spine bar."""
    body = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 40.0, 4.0, (n_fins - 1) * pitch + thick).Shape()
    for i in range(n_fins):
        fin = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, i * pitch), 40.0, 50.0, thick).Shape()
        body = BRepAlgoAPI_Fuse(body, fin).Shape()
    return body


def _make_synthetic_coldplate():
    """Create a flat 80x70x3mm thermal baseplate with 4 corner mounting holes."""
    plate = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 80.0, 70.0, 3.0).Shape()
    for sx in (8.0, 72.0):
        for sy in (8.0, 62.0):
            h = BRepPrimAPI_MakeCylinder(
                gp_Ax2(gp_Pnt(sx, sy, -1.0), gp_Dir(0.0, 0.0, 1.0)), 1.65, 5.0
            ).Shape()
            plate = BRepAlgoAPI_Cut(plate, h).Shape()
    return plate


def _make_synthetic_l_bracket():
    """Create a formed sheet-metal L-bracket (45x20x12mm, 1.5mm wall) with mounting holes."""
    base = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 45.0, 20.0, 1.5).Shape()
    wall = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 1.5, 20.0, 12.0).Shape()
    br = BRepAlgoAPI_Fuse(base, wall).Shape()
    for sx in (15.0, 35.0):
        h = BRepPrimAPI_MakeCylinder(
            gp_Ax2(gp_Pnt(sx, 10.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 2.0, 4.0
        ).Shape()
        br = BRepAlgoAPI_Cut(br, h).Shape()
    return br


def _make_synthetic_cover_shell():
    """Create a thin stamped cover shell with a large open central air-inlet cutout."""
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-40.0, -40.0, 0.0), 80.0, 80.0, 2.0).Shape()
    inlet = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 22.0, 4.0
    ).Shape()
    cov = BRepAlgoAPI_Cut(plate, inlet).Shape()
    for sx, sy in ((-32.0, -32.0), (32.0, -32.0), (32.0, 32.0)):
        h = BRepPrimAPI_MakeCylinder(
            gp_Ax2(gp_Pnt(sx, sy, -1.0), gp_Dir(0.0, 0.0, 1.0)), 1.4, 4.0
        ).Shape()
        cov = BRepAlgoAPI_Cut(cov, h).Shape()
    return cov


def _make_synthetic_blower_housing():
    """Create a blower housing shell with a large shroud cavity + concentric motor stator hub."""
    outer = BRepPrimAPI_MakeBox(gp_Pnt(-45.0, -45.0, 0.0), 90.0, 90.0, 12.0).Shape()
    cavity = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, 2.0), gp_Dir(0.0, 0.0, 1.0)), 32.0, 12.0
    ).Shape()
    shell = BRepAlgoAPI_Cut(outer, cavity).Shape()
    hub_boss = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 10.0, 10.0
    ).Shape()
    shell = BRepAlgoAPI_Fuse(shell, hub_boss).Shape()
    bearing_bore = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 3.5, 13.0
    ).Shape()
    shell = BRepAlgoAPI_Cut(shell, bearing_bore).Shape()
    for sx, sy in ((-38.0, -38.0), (38.0, -38.0), (38.0, 38.0), (-38.0, 38.0)):
        h = BRepPrimAPI_MakeCylinder(
            gp_Ax2(gp_Pnt(sx, sy, -1.0), gp_Dir(0.0, 0.0, 1.0)), 2.2, 14.0
        ).Shape()
        shell = BRepAlgoAPI_Cut(shell, h).Shape()
    return shell


def _make_synthetic_thermal_module_assembly():
    """Create a heterogeneous 3-part assembly (bent tube + fin stack + coldplate)."""
    builder = BRep_Builder()
    comp = TopoDS_Compound()
    builder.MakeCompound(comp)
    builder.Add(comp, _make_synthetic_bent_tube())
    # Offset fin stack & coldplate in 3D space so no single solid wraps all 3 axes
    from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCC.Core.gp import gp_Trsf, gp_Vec

    t_fin = gp_Trsf()
    t_fin.SetTranslation(gp_Vec(60.0, -25.0, 80.0))
    builder.Add(comp, BRepBuilderAPI_Transform(_make_synthetic_fin_stack(10), t_fin, True).Shape())

    t_plt = gp_Trsf()
    t_plt.SetTranslation(gp_Vec(-30.0, -35.0, -10.0))
    builder.Add(comp, BRepBuilderAPI_Transform(_make_synthetic_coldplate(), t_plt, True).Shape())
    return comp


class TestV5M2UniversalClassifierSynthetic(unittest.TestCase):
    """Self-contained synthetic B-Rep tests covering the universal 10-family taxonomy."""

    def test_synthetic_bent_tube_classifies_as_heatpipe_tube_not_impeller(self):
        aag, cls = _classify_shape(_make_synthetic_bent_tube())
        self.assertEqual(cls["part_family"], "HEATPIPE_TUBE")
        self.assertEqual(cls["part_subfamily"], "HEATPIPE_TUBE")
        self.assertGreater(aag.volume, 0.0)
        self.assertLess(aag.volume_fill_ratio, 0.16)

    def test_synthetic_fin_stack_classifies_as_fin_stack(self):
        _, cls = _classify_shape(_make_synthetic_fin_stack(12, pitch=2.3, thick=0.3))
        self.assertEqual(cls["part_family"], "FIN_STACK")
        self.assertEqual(cls["part_subfamily"], "FIN_STACK")
        self.assertGreaterEqual(cls["fin_metrics"]["fin_count"], 10)
        self.assertAlmostEqual(cls["fin_metrics"]["fin_pitch_mm"], 2.3, delta=0.1)
        self.assertAlmostEqual(cls["fin_metrics"]["fin_thickness_mm"], 0.3, delta=0.05)

    def test_synthetic_coldplate_classifies_as_coldplate_plate(self):
        _, cls = _classify_shape(_make_synthetic_coldplate())
        self.assertEqual(cls["part_family"], "PLATE_HOUSING_BRACKET")
        self.assertEqual(cls["part_subfamily"], "COLDPLATE_PLATE")

    def test_synthetic_l_bracket_classifies_as_bracket(self):
        _, cls = _classify_shape(_make_synthetic_l_bracket())
        self.assertEqual(cls["part_family"], "PLATE_HOUSING_BRACKET")
        self.assertEqual(cls["part_subfamily"], "BRACKET")

    def test_synthetic_cover_shell_classifies_as_cover_shell(self):
        _, cls = _classify_shape(_make_synthetic_cover_shell())
        self.assertEqual(cls["part_family"], "PLATE_HOUSING_BRACKET")
        self.assertEqual(cls["part_subfamily"], "COVER_SHELL")

    def test_synthetic_blower_housing_classifies_as_housing_blower(self):
        _, cls = _classify_shape(_make_synthetic_blower_housing())
        self.assertEqual(cls["part_family"], "PLATE_HOUSING_BRACKET")
        self.assertEqual(cls["part_subfamily"], "HOUSING_BLOWER")

    def test_synthetic_thermal_module_classifies_as_assembly_module(self):
        _, cls = _classify_shape(_make_synthetic_thermal_module_assembly())
        self.assertEqual(cls["part_family"], "ASSEMBLY_MODULE")
        self.assertEqual(cls["part_subfamily"], "ASSEMBLY_MODULE")
        self.assertIn("HEATPIPE_TUBE", cls.get("sub_families", []))
        self.assertIn("FIN_STACK", cls.get("sub_families", []))


class TestV5M2RealModelsClassifier(unittest.TestCase):
    """Real STEP verification across all 10 production categories."""

    @unittest.skipUnless(_HEATPIPE_1010.exists(), "Real HEATPIPE STEP not present")
    def test_real_heatpipe_2dm391010h_is_heatpipe_tube(self):
        aag, cls = _classify_shape(load_step(str(_HEATPIPE_1010)))
        self.assertEqual(cls["part_family"], "HEATPIPE_TUBE")
        self.assertEqual(cls["part_subfamily"], "HEATPIPE_TUBE")
        self.assertLess(aag.volume_fill_ratio, 0.10)

    @unittest.skipUnless(_FIN_1070.exists(), "Real FIN STEP not present")
    def test_real_fin_2dm391070h_is_fin_stack(self):
        _, cls = _classify_shape(load_step(str(_FIN_1070)))
        self.assertEqual(cls["part_family"], "FIN_STACK")
        self.assertEqual(cls["part_subfamily"], "FIN_STACK")
        self.assertEqual(cls["fin_metrics"]["fin_count"], 41)
        self.assertAlmostEqual(cls["fin_metrics"]["fin_pitch_mm"], 2.30, delta=0.05)
        self.assertAlmostEqual(cls["fin_metrics"]["fin_thickness_mm"], 0.30, delta=0.03)

    @unittest.skipUnless(_PLATE_1050.exists(), "Real PLATE STEP not present")
    def test_real_plate_2dm391050h_is_coldplate_plate(self):
        _, cls = _classify_shape(load_step(str(_PLATE_1050)))
        self.assertEqual(cls["part_family"], "PLATE_HOUSING_BRACKET")
        self.assertEqual(cls["part_subfamily"], "COLDPLATE_PLATE")

    @unittest.skipUnless(_FIX_1060.exists(), "Real FIX STEP not present")
    def test_real_fix_2dm391060h_is_bracket(self):
        _, cls = _classify_shape(load_step(str(_FIX_1060)))
        self.assertEqual(cls["part_family"], "PLATE_HOUSING_BRACKET")
        self.assertEqual(cls["part_subfamily"], "BRACKET")

    @unittest.skipUnless(_NB_MODULE.exists(), "Real NB_MODULE STEP not present")
    def test_real_nb_module_0dm39_is_assembly_module(self):
        _, cls = _classify_shape(load_step(str(_NB_MODULE)))
        self.assertEqual(cls["part_family"], "ASSEMBLY_MODULE")
        self.assertEqual(cls["part_subfamily"], "ASSEMBLY_MODULE")
        self.assertTrue({"HEATPIPE_TUBE", "FIN_STACK", "COLDPLATE_PLATE"}.issubset(set(cls.get("sub_families", []))))

    @unittest.skipUnless(_HOUSING_1FP3D.exists(), "Real 1FP3D6000H STEP not present")
    def test_real_1fp3d6000h_is_housing_blower(self):
        _, cls = _classify_shape(load_step(str(_HOUSING_1FP3D)))
        self.assertEqual(cls["part_family"], "PLATE_HOUSING_BRACKET")
        self.assertEqual(cls["part_subfamily"], "HOUSING_BLOWER")

    @unittest.skipUnless(_U06_COVER.exists(), "Real U06_COVER STEP not present")
    def test_real_u06_cover_fqm6_is_cover_shell(self):
        _, cls = _classify_shape(load_step(str(_U06_COVER)))
        self.assertEqual(cls["part_family"], "PLATE_HOUSING_BRACKET")
        self.assertEqual(cls["part_subfamily"], "COVER_SHELL")

    @unittest.skipUnless(_DISH_FLBN.exists(), "Real DISH_2FLBN STEP not present")
    def test_real_dish_2flbn3010h_is_cover_shell(self):
        _, cls = _classify_shape(load_step(str(_DISH_FLBN)))
        self.assertEqual(cls["part_family"], "PLATE_HOUSING_BRACKET")
        self.assertEqual(cls["part_subfamily"], "COVER_SHELL")

    @unittest.skipUnless(
        _BLADE_ASSY.exists() and _BLADE_AC08.exists() and _CASING_AC08.exists() and _SHAFT_AC08.exists(),
        "Real BLADE_ASSY-1AC085000H STEP parts not present",
    )
    def test_real_blade_assy_1ac085000h_zero_regressions(self):
        _, cls_assy = _classify_shape(load_step(str(_BLADE_ASSY)))
        _, cls_blade = _classify_shape(load_step(str(_BLADE_AC08)))
        _, cls_casing = _classify_shape(load_step(str(_CASING_AC08)))
        _, cls_shaft = _classify_shape(load_step(str(_SHAFT_AC08)))
        self.assertEqual(cls_assy["part_family"], "IMPELLER_BLADE")
        self.assertEqual(cls_blade["part_family"], "IMPELLER_BLADE")
        self.assertEqual(cls_casing["part_family"], "CASING_RING")
        self.assertEqual(cls_shaft["part_family"], "SHAFT")


if __name__ == "__main__":
    unittest.main()
