"""V5-M4 Unit & Real-Model Integration Tests:
Strict Semantic / Axis / Tolerance / View-Ownership Rule Matching & 10-Family Retrieval Wiring.

Covers:
  - Retrieval wiring: 10-family nominal_anchors (`part_family_3d`, `part_subfamily_3d`,
    `is_assembly_3d`, `solid_count`, `fin_count`, `hole_pattern_counts`, overall L/W/H)
    and `allow_domains` routing (`CORE_MECHANICAL` vs `ASSEMBLY_MODULE`).
  - Gate 1: Strict H/V Orientation Lock in target view's aligned 2D basis.
  - Gate 2: Strict Semantic Feature-Type Lock (NO linear->chamfer, NO hole-pitch->fin-stack,
    strict Ø/R/° category lock, pattern-count preference, tube-spine priority).
  - Gate 3: Tolerance-Aware Nominal Error Cap (`max(0.12, min(0.35, 1.5*tol_band))` >=5mm,
    `<=0.08mm` <5mm, `<=1.2 deg` angular).
  - Gate 4: Strict View Ownership (no cross-view dumping), non-forced section on non-section GT
    (e.g. HEATPIPE), shared V5 renderer contract (`stepped_section_spec`, `auxiliary_views`,
    `spec_tables`, `gt_has_detail`, per-item `decimal_places`/`dim_orientation`/`from_feature`/`to_feature`),
    and uncapped `all_notes` forwarding.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import unittest
from pathlib import Path

from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCC.Core.STEPControl import STEPControl_AsIs, STEPControl_Writer
from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

from drawing_v3_aag.engine.frame_alignment_v5 import measure_frame_orthogonal_roll_error_deg
from drawing_v3_aag.engine.v3_main import (
    V3EngineService,
    _AAG_TO_HIST_FAMILIES,
    _LOW_SIM_DISCLAIMER_NOTE,
    _filter_callout_echoes_from_notes,
    _filter_process_callouts,
    _is_case_reference,
    _is_unmodeled_gt_view,
    _parse_spec_tables,
    _passes_orientation_gate,
    _passes_semantic_feature_gate,
    _project_intent_2d_dir,
    _resolve_gt_orientation,
    _strip_unrequested_section_view,
    _tolerance_aware_nominal_cap,
)
from drawing_v3_aag.historical_v3.schema_store import HistoricalToleranceStoreV3

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SANDBOX_DIR = _REPO_ROOT / "web_app" / "backend" / "data" / "exp_v4_sandbox"
_V4_DB = _SANDBOX_DIR / "v4_historical_tolerances.db"
_V5_DB = _SANDBOX_DIR / "v5_historical_tolerances.db"
_EXP_PARTS = _SANDBOX_DIR / "output"
_HEATPIPE_1010 = _EXP_PARTS / "macaw-n_95w-0dm390000h_861532b1_batch/_parts/HEATPIPE-2DM391010H_3_1_1.stp"
_FIN_1070 = _EXP_PARTS / "macaw-n_95w-0dm390000h_861532b1_batch/_parts/FIN-2DM391070H_3_1_1.stp"
_PLATE_1050 = _EXP_PARTS / "macaw-n_95w-0dm390000h_861532b1_batch/_parts/PLATE-2DM391050H_3_1_1.stp"
_FIX_1060 = _EXP_PARTS / "macaw-n_95w-0dm390000h_861532b1_batch/_parts/FIX-2DM391060H_3_1_1.stp"
_NB_MODULE = _EXP_PARTS / "macaw-n_95w-0dm390000h_861532b1_batch/_parts/_full_assembly.stp"
_HOUSING_1FP3D = Path(os.environ.get("CAD_V5_HOUSING_1FP3D_STP", "")) if os.environ.get("CAD_V5_HOUSING_1FP3D_STP") else _SANDBOX_DIR / "_missing_1fp3d.stp"
_U06_COVER = Path(os.environ.get("CAD_V5_U06_COVER_STP", "")) if os.environ.get("CAD_V5_U06_COVER_STP") else _SANDBOX_DIR / "_missing_u06.step"
_BLADE_ASSY = _EXP_PARTS / "BLADE_ASSY-1AC085000H-R01_dcd5e7e9_batch/_parts/_full_assembly.stp"
_BLADE_SUB = _EXP_PARTS / "BLADE_ASSY-1AC085000H-R01_dcd5e7e9_batch/_parts/BLADE-AC08_1.stp"
_SHAFT_AC08 = _EXP_PARTS / "BLADE_ASSY-1AC085000H-R01_dcd5e7e9_batch/_parts/SHAFT-2AC085010H_1.stp"


def _write_step(shape, path: Path) -> Path:
    writer = STEPControl_Writer()
    writer.Transfer(shape, STEPControl_AsIs)
    if writer.Write(str(path)) != 1:
        raise RuntimeError(f"Failed to write STEP: {path}")
    return path


def _make_rect_stepped_plate():
    """Synthetic 80x50x6mm stepped plate with 3xØ5.0mm holes and a 1.0mm Z-step."""
    base = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 80.0, 50.0, 6.0).Shape()
    step = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 6.0), 30.0, 50.0, 1.0).Shape()
    body = BRepAlgoAPI_Fuse(base, step).Shape()
    for hx, hy in ((15.0, 15.0), (65.0, 15.0), (65.0, 35.0)):
        h = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, -1.0), gp_Dir(0.0, 0.0, 1.0)), 2.5, 9.0).Shape()
        body = BRepAlgoAPI_Cut(body, h).Shape()
    return body


class TestV5M4HardGatesUnit(unittest.TestCase):
    """Pure unit tests for all 4 V5-M4 hard compatibility gates & contract helpers."""

    def test_gate1_orientation_lock_rejects_90deg_wrong_axis(self):
        # Standard frame: front view right=+X, up=+Y
        frame = {"ex": [1.0, 0.0, 0.0], "ey": [0.0, 1.0, 0.0], "ez": [0.0, 0.0, 1.0], "origin": [0.0, 0.0, 0.0]}
        horiz_intent = {
            "dim_type": "LINEAR",
            "p1_3d": [0.0, 10.0, 0.0],
            "p2_3d": [74.22, 10.0, 0.0],
            "axis_dir": [1.0, 0.0, 0.0],
            "preferred_view": "front",
        }
        vert_intent = {
            "dim_type": "LINEAR",
            "p1_3d": [10.0, 0.0, 0.0],
            "p2_3d": [10.0, 74.92, 0.0],
            "axis_dir": [0.0, 1.0, 0.0],
            "preferred_view": "front",
        }

        # LINEAR-V GT rule rejects horizontal candidate, accepts vertical candidate
        self.assertFalse(_passes_orientation_gate("LINEAR-V", "front", horiz_intent, horiz_intent, frame))
        self.assertTrue(_passes_orientation_gate("LINEAR-V", "front", vert_intent, vert_intent, frame))

        # LINEAR-H GT rule rejects vertical candidate, accepts horizontal candidate
        self.assertFalse(_passes_orientation_gate("LINEAR-H", "front", vert_intent, vert_intent, frame))
        self.assertTrue(_passes_orientation_gate("LINEAR-H", "front", horiz_intent, horiz_intent, frame))

        # Fallback from geometry_2d when dim_orientation is empty
        self.assertEqual(
            _resolve_gt_orientation({"dimension_category": "LINEAR", "dim_orientation": "", "geometry_2d": {"is_vertical": True, "is_horizontal": False}}),
            "LINEAR-V",
        )
        self.assertEqual(
            _resolve_gt_orientation({"dimension_category": "LINEAR", "dim_orientation": "H"}),
            "LINEAR-H",
        )

    def test_gate2_semantic_lock_kills_linear_to_chamfer_and_hole_to_fin_fakes(self):
        # 1. Non-chamfer 0.30 +0/-0.05 linear rule MUST NEVER match a 3D CHAMFER intent
        gt_lin = {"dimension_category": "LINEAR", "feature_role": "wall_thickness", "prefix": "", "raw_text": "0.30"}
        it_cham = {"dim_type": "CHAMFER", "measurement_role": "CHAMFER_WIDTH", "is_chamfer": True}
        it_zstep = {"dim_type": "LINEAR", "measurement_role": "DATUM_Z_STEP", "is_chamfer": False}
        ok_ch, _ = _passes_semantic_feature_gate(gt_lin, "LINEAR", it_cham, it_cham, "PLATE_HOUSING_BRACKET")
        ok_zs, bonus_zs = _passes_semantic_feature_gate(gt_lin, "LINEAR", it_zstep, it_zstep, "PLATE_HOUSING_BRACKET")
        self.assertFalse(ok_ch)
        self.assertTrue(ok_zs)
        self.assertLess(bonus_zs, 0.0)

        # 2. Explicit C-chamfer GT rule allows CHAMFER intent with bonus
        gt_cham = {"dimension_category": "CHAMFER", "feature_role": "chamfer", "prefix": "C", "raw_text": "2-C0.30"}
        ok_c2c, bonus_c2c = _passes_semantic_feature_gate(gt_cham, "CHAMFER", it_cham, it_cham, "PLATE_HOUSING_BRACKET")
        self.assertTrue(ok_c2c)
        self.assertLess(bonus_c2c, 0.0)

        # 3. Hole-pitch GT rule MUST NEVER match FIN_STACK / FIN_PITCH / PLANAR_WALL_THICKNESS
        gt_hp = {"dimension_category": "LINEAR", "feature_role": "hole_pitch", "prefix": ""}
        it_fin = {"dim_type": "LINEAR", "measurement_role": "FIN_PITCH", "feature_family": "FIN_STACK"}
        it_wall = {"dim_type": "LINEAR", "measurement_role": "PLANAR_SPAN_DISTANCE", "feature_family": "PLANAR_PAIR"}
        it_dhc = {"dim_type": "LINEAR", "measurement_role": "DATUM_HOLE_COORD", "feature_family": "DATUM_COORDINATE"}
        self.assertFalse(_passes_semantic_feature_gate(gt_hp, "LINEAR", it_fin, it_fin, "FIN_STACK")[0])
        self.assertFalse(_passes_semantic_feature_gate(gt_hp, "LINEAR", it_wall, it_wall, "FIN_STACK")[0])
        ok_dhc, bonus_dhc = _passes_semantic_feature_gate(gt_hp, "LINEAR", it_dhc, it_dhc, "FIN_STACK")
        self.assertTrue(ok_dhc)
        self.assertLess(bonus_dhc, 0.0)

        # 4. Strict category lock: DIAMETER != LINEAR, RADIUS != LINEAR, ANGULAR != LINEAR
        self.assertFalse(_passes_semantic_feature_gate({"feature_role": "bore_id"}, "DIAMETER", it_zstep, it_zstep, "PLATE_HOUSING_BRACKET")[0])
        self.assertFalse(_passes_semantic_feature_gate({"feature_role": "transition_fillet"}, "RADIUS", it_zstep, it_zstep, "PLATE_HOUSING_BRACKET")[0])
        self.assertFalse(_passes_semantic_feature_gate({"feature_role": "angular_feature"}, "ANGULAR", it_zstep, it_zstep, "PLATE_HOUSING_BRACKET")[0])

        # 5. Pattern count preference (3-Ø5.50 prefers count=3 over count=1)
        gt_3h = {"dimension_category": "DIAMETER", "feature_role": "mounting_hole", "pattern_count": 3}
        it_p3 = {"dim_type": "DIAMETER", "measurement_role": "PATTERN_HOLE_DIAMETER", "pattern_count": 3}
        it_p1 = {"dim_type": "DIAMETER", "measurement_role": "HOLE_DIAMETER", "pattern_count": 1}
        _, b3 = _passes_semantic_feature_gate(gt_3h, "DIAMETER", it_p3, it_p3, "PLATE_HOUSING_BRACKET")
        _, b1 = _passes_semantic_feature_gate(gt_3h, "DIAMETER", it_p1, it_p1, "PLATE_HOUSING_BRACKET")
        self.assertLess(b3, b1)

        # 6. Tube spine priority on HEATPIPE_TUBE
        gt_t = {"dimension_category": "LINEAR", "feature_role": "planar_span"}
        it_tube = {"dim_type": "LINEAR", "measurement_role": "TUBE_FLAT_LENGTH", "source_layer": "LAYER_2B_TUBE_SPINE"}
        it_gen = {"dim_type": "LINEAR", "measurement_role": "PLANAR_SPAN_DISTANCE", "source_layer": "LAYER_2A_PRIMITIVE"}
        _, bt = _passes_semantic_feature_gate(gt_t, "LINEAR", it_tube, it_tube, "HEATPIPE_TUBE")
        _, bg = _passes_semantic_feature_gate(gt_t, "LINEAR", it_gen, it_gen, "HEATPIPE_TUBE")
        self.assertLess(bt, bg)

    def test_gate3_tolerance_aware_nominal_cap_rejects_scrap_matches(self):
        # 74.22 ±0.10 -> tol_band=0.20 <= 0.25 -> tightened Round-2 cap = min(0.12, 0.75*0.20) = 0.12 mm!
        # Rejects BOTH 73.90 (err=0.32) AND 11.14 vs 10.96±0.10 (err=0.18)!
        c_74 = {"is_explicit_tol": True, "tol_mode": "SYMMETRIC", "upper_dev": 0.10, "lower_dev": -0.10}
        cap_74 = _tolerance_aware_nominal_cap(c_74, "LINEAR", 74.22, 73.90, is_high_sim_or_twin=True)
        self.assertAlmostEqual(cap_74, 0.12, delta=1e-6)
        self.assertGreater(abs(74.22 - 73.90), cap_74)
        self.assertGreater(abs(11.14 - 10.96), cap_74)

        # Tight explicit tol ±0.05 (tol_band=0.10) -> cap = 0.75 * 0.10 = 0.075 mm
        c_tight = {"is_explicit_tol": True, "tol_mode": "SYMMETRIC", "upper_dev": 0.05, "lower_dev": -0.05}
        cap_tight = _tolerance_aware_nominal_cap(c_tight, "LINEAR", 10.0, 10.05, is_high_sim_or_twin=True)
        self.assertAlmostEqual(cap_tight, 0.075, delta=1e-6)

        # 104.40 +0/-1.0 -> tol_band=1.0 > 0.25 -> cap clamped at 0.35 mm -> rejects 103.00 (err=1.40)!
        c_104 = {"is_explicit_tol": True, "tol_mode": "ASYMMETRIC", "upper_dev": 0.0, "lower_dev": -1.0}
        cap_104 = _tolerance_aware_nominal_cap(c_104, "LINEAR", 104.40, 103.00, is_high_sim_or_twin=True)
        self.assertAlmostEqual(cap_104, 0.35, delta=1e-6)
        self.assertGreater(abs(104.40 - 103.00), cap_104)

        # Small dim < 5mm with ±0.10 -> min(0.08, 0.15) = 0.08 mm
        c_sm = {"is_explicit_tol": True, "tol_mode": "SYMMETRIC", "upper_dev": 0.10, "lower_dev": -0.10}
        cap_sm = _tolerance_aware_nominal_cap(c_sm, "LINEAR", 2.90, 2.91, is_high_sim_or_twin=True)
        self.assertAlmostEqual(cap_sm, 0.08, delta=1e-6)

        # Angular -> capped at <= 1.2 deg
        cap_ang = _tolerance_aware_nominal_cap(c_sm, "ANGULAR", 153.2, 153.07, is_high_sim_or_twin=True)
        self.assertAlmostEqual(cap_ang, 1.2, delta=1e-6)

    def test_gate4_non_forced_section_and_10_family_map(self):
        # Heatpipe GT topology with front/bottom/left and NO section MUST strip 'section'
        hp_vt = {
            "views": [
                {"view_type": "front", "is_section": False},
                {"view_type": "bottom", "is_section": False},
                {"view_type": "left", "is_section": False},
            ],
            "has_front": True,
            "has_bottom": True,
            "has_left": True,
            "has_section": False,
        }
        cleaned = _strip_unrequested_section_view(["front", "bottom", "left", "section"], hp_vt)
        self.assertNotIn("section", cleaned)
        self.assertEqual(cleaned, ["front", "bottom", "left"])

        # Verify all 10 families present in _AAG_TO_HIST_FAMILIES
        for fam in (
            "HEATPIPE_TUBE", "FIN_STACK", "COLDPLATE_PLATE", "COVER_SHELL",
            "HOUSING_BLOWER", "BRACKET", "ASSEMBLY_MODULE", "IMPELLER_BLADE",
            "CASING_RING", "SHAFT",
        ):
            self.assertIn(fam, _AAG_TO_HIST_FAMILIES)
            self.assertTrue(len(_AAG_TO_HIST_FAMILIES[fam]) >= 1)

    def test_synthetic_end_to_end_v5_contract_notes_decimals_and_orientation(self):
        with tempfile.TemporaryDirectory(prefix="v5_m4_e2e_") as tmp:
            root = Path(tmp)
            db_path = root / "v5_hist.db"
            store = HistoricalToleranceStoreV3(db_path)

            vt = {
                "views": [
                    {"view_type": "front", "is_section": False, "is_detail": False},
                    {"view_type": "bottom", "is_section": False, "is_detail": False},
                    {"view_type": "detail_a", "is_section": False, "is_detail": True},
                ],
                "has_front": True,
                "has_bottom": True,
                "has_section": False,
                "has_detail": True,
                "stepped_section_spec": [{"label": "A-A", "segments": [[0, 0], [40, 0], [40, 20], [80, 20]]}],
                "auxiliary_views": [{"view_id": "aux_0", "angle_deg": 30.0}],
                "spec_tables": [{"title": "TORQUE_SPEC", "rows": [["M3", "4.5 kgf-cm"]]}],
            }
            store.upsert_drawing({
                "drawing_file": "SYNTH-V5M4-R01.dxf",
                "dxf_path": "SYNTH-V5M4-R01.dxf",
                "part_family": "COLDPLATE",
                "title_raw": "Synthetic V5 Stepped Plate",
                "material_process": "ALUMINUM_CNC",
                "drawing_domain": "CORE_MECHANICAL",
                "view_topology": vt,
                "spec_tables": vt["spec_tables"],
                "extracted_at": "2026-12-20T00:00:00Z",
            })
            store.upsert_cases_batch([
                {
                    "case_id": "V5_C1",
                    "drawing_file": "SYNTH-V5M4-R01.dxf",
                    "drawing_domain": "CORE_MECHANICAL",
                    "part_family": "COLDPLATE",
                    "material_process": "ALUMINUM_CNC",
                    "dimension_category": "DIAMETER",
                    "feature_role": "mounting_hole",
                    "nominal_value": 5.0,
                    "prefix": "Ø",
                    "pattern_count": 3,
                    "tol_mode": "SYMMETRIC",
                    "upper_dev": 0.05,
                    "lower_dev": -0.05,
                    "is_explicit_tol": 1,
                    "view_type": "front",
                    "dim_orientation": "DIAMETER",
                    "decimal_places": 3,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": 1,
                    "confidence": 0.95,
                },
                {
                    "case_id": "V5_C2_LEN_H",
                    "drawing_file": "SYNTH-V5M4-R01.dxf",
                    "drawing_domain": "CORE_MECHANICAL",
                    "part_family": "COLDPLATE",
                    "material_process": "ALUMINUM_CNC",
                    "dimension_category": "LINEAR",
                    "feature_role": "overall_length",
                    "nominal_value": 80.0,
                    "tol_mode": "SYMMETRIC",
                    "upper_dev": 0.10,
                    "lower_dev": -0.10,
                    "is_explicit_tol": 1,
                    "view_type": "front",
                    "dim_orientation": "LINEAR-H",
                    "decimal_places": 2,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": 1,
                    "confidence": 0.95,
                },
                {
                    "case_id": "V5_C3_WRONG_AXIS",
                    "drawing_file": "SYNTH-V5M4-R01.dxf",
                    "drawing_domain": "CORE_MECHANICAL",
                    "part_family": "COLDPLATE",
                    "material_process": "ALUMINUM_CNC",
                    "dimension_category": "LINEAR",
                    "feature_role": "planar_span",
                    "nominal_value": 80.0,
                    "tol_mode": "SYMMETRIC",
                    "upper_dev": 0.10,
                    "lower_dev": -0.10,
                    "is_explicit_tol": 1,
                    "view_type": "front",
                    "dim_orientation": "LINEAR-V",  # 80.0 is HORIZONTAL in front -> MUST NOT MATCH!
                    "decimal_places": 2,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": 1,
                    "confidence": 0.95,
                },
                {
                    "case_id": "V5_C4_STEP_BOT",
                    "drawing_file": "SYNTH-V5M4-R01.dxf",
                    "drawing_domain": "CORE_MECHANICAL",
                    "part_family": "COLDPLATE",
                    "material_process": "ALUMINUM_CNC",
                    "dimension_category": "LINEAR",
                    "feature_role": "step_height",
                    "nominal_value": 1.0,
                    "tol_mode": "SYMMETRIC",
                    "upper_dev": 0.05,
                    "lower_dev": -0.05,
                    "is_explicit_tol": 1,
                    "view_type": "bottom",
                    "dim_orientation": "LINEAR-V",
                    "decimal_places": 2,
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": 1,
                    "confidence": 0.95,
                },
            ])

            # Insert 9 numbered engineering notes (must NOT be capped at 6!)
            conn_n = store._connect()
            try:
                conn_n.execute(
                    """
                    CREATE TABLE IF NOT EXISTS drawing_notes_items (
                        note_item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        drawing_file TEXT,
                        item_index INTEGER,
                        item_label TEXT,
                        raw_text TEXT,
                        clean_text TEXT
                    )
                    """
                )
                for idx in range(1, 10):
                    conn_n.execute(
                        "INSERT INTO drawing_notes_items (drawing_file, item_index, item_label, raw_text, clean_text) VALUES (?, ?, ?, ?, ?)",
                        ("SYNTH-V5M4-R01.dxf", idx, f"{idx}.", f"NOTE {idx} SPEC", f"NOTE {idx} SPEC"),
                    )
                conn_n.commit()
            finally:
                conn_n.close()

            stp = _write_step(_make_rect_stepped_plate(), root / "SYNTH-V5M4-R01.stp")
            svc = V3EngineService(runs_dir=root / "runs", historical_db_path=db_path)
            res = svc.map_company_drawing_rules(stp, "SYNTH-V5M4-R01.dxf")

            # Shared V5 renderer contract forwarded cleanly
            self.assertEqual(len(res["stepped_section_spec"]), 1)
            self.assertEqual(len(res["auxiliary_views"]), 1)
            self.assertEqual(len(res["spec_tables"]), 1)
            self.assertTrue(res["gt_has_detail"])
            self.assertEqual(len(res["all_notes"]), 9)
            self.assertNotIn("section", res["recommended_views"])

            # Verify decimal_places=3 & pattern_count=3 on Ø5.000
            by_cid = {m["source_case_id"]: m for m in res["matched_items"]}
            self.assertIn("V5_C1", by_cid)
            self.assertEqual(by_cid["V5_C1"]["decimal_places"], 3)
            self.assertEqual(by_cid["V5_C1"]["pattern_count"], 3)
            self.assertEqual(by_cid["V5_C1"]["dim_orientation"], "DIAMETER")

            # Verify LINEAR-H 80.0 matched, while 90°-wrong LINEAR-V 80.0 did NOT match
            self.assertIn("V5_C2_LEN_H", by_cid)
            self.assertNotIn("V5_C3_WRONG_AXIS", by_cid)

            # Verify strict view ownership on bottom step 1.00
            self.assertIn("V5_C4_STEP_BOT", by_cid)
            self.assertEqual(by_cid["V5_C4_STEP_BOT"]["view"], "bottom")
            self.assertEqual(by_cid["V5_C4_STEP_BOT"]["source_view_type"], "bottom")


class TestV5M4RealModelsMatching(unittest.TestCase):
    """Real STEP + Real Historical DB verification across 5 audited models."""

    def _audit_real_pair(self, stp: Path, dwg: str):
        with tempfile.TemporaryDirectory(prefix="v5_m4_real_") as tmp:
            svc = V3EngineService(runs_dir=Path(tmp) / "runs", historical_db_path=_V4_DB)
            res = svc.map_company_drawing_rules(stp, dwg)
            _, _, _, raw_an = svc._ensure_shape_loaded(stp)
            raw_by_id = {str(it["intent_id"]): it for it in raw_an["intents"]}
            vap = res["view_alignment_plan"]
            aframe = vap["canonical_axes"]
            sec_or = vap.get("section_orientation", "horizontal")
            rec_views = set(res["recommended_views"])

            for m in res["matched_items"]:
                if m["match_tier"] == "TIER_S_SEMANTIC_CORE":
                    continue
                # Gate 3: Zero catastrophic nominal errors
                err = abs(m["intent_nominal"] - m["source_nominal"])
                cap = 1.2 if m["dim_type"] == "ANGULAR" else (0.08 if min(m["intent_nominal"], m["source_nominal"]) < 5.0 else 0.35)
                self.assertLessEqual(err, cap + 1e-6, f"Gate 3 violated on {dwg}: {m}")
                # Gate 2: Zero linear->chamfer leakage
                if m["dim_type"] == "CHAMFER":
                    self.assertTrue(
                        m["source_prefix"].upper() == "C" or "chamfer" in m["source_role"].lower(),
                        f"Gate 2 linear->chamfer leak on {dwg}: {m}",
                    )
                # Gate 2: Zero hole-pitch->fin/wall fakes
                if "hole_pitch" in m["source_role"].lower():
                    self.assertNotIn(
                        m["intent_role"],
                        {"FIN_PITCH", "FIN_THICKNESS", "PLANAR_WALL_THICKNESS", "PLANAR_SPAN_DISTANCE"},
                        f"Gate 2 hole->fin fake hit on {dwg}: {m}",
                    )
                # Gate 1: Zero 90°-wrong-axis hits
                gt_or = m.get("dim_orientation") or ""
                sv = m.get("source_view_type")
                if gt_or in ("LINEAR-H", "LINEAR-V") and sv and m["dim_type"] == "LINEAR":
                    rit = raw_by_id.get(m["intent_id"], {})
                    pr = _project_intent_2d_dir(rit, rit, sv, aframe, section_orientation=sec_or)
                    if pr and math.hypot(pr[0], pr[1]) >= 0.30:
                        if gt_or == "LINEAR-V":
                            self.assertLessEqual(pr[0], 2.5 * pr[1], f"Gate 1 V-axis violated on {dwg}: {m}")
                        else:
                            self.assertLessEqual(pr[1], 2.5 * pr[0], f"Gate 1 H-axis violated on {dwg}: {m}")
                # Gate 4: Strict view ownership
                if sv in ("top", "bottom", "left", "right", "section") and sv in rec_views:
                    self.assertEqual(m["view"], sv, f"Gate 4 view drop on {dwg}: {m}")
            return res

    @unittest.skipUnless(_V4_DB.exists() and _HOUSING_1FP3D.exists(), "Real 1FP3D DB/STEP not present")
    def test_real_1fp3d6000h_all_4_gates_and_3x_hole_counts(self):
        res = self._audit_real_pair(_HOUSING_1FP3D, "1FP3D6000H-R01.dxf")
        self.assertGreaterEqual(res["matched_count"], 35)
        self.assertGreater(len(res["all_notes"]), 6)
        pat_by_d = {
            round(float(m["intent_nominal"]), 2): int(m["pattern_count"])
            for m in res["matched_items"]
            if m["dim_type"] == "DIAMETER" and m["pattern_count"] >= 2
        }
        self.assertEqual(pat_by_d.get(5.50), 3, pat_by_d)
        self.assertEqual(pat_by_d.get(3.70), 3, pat_by_d)
        self.assertEqual(pat_by_d.get(2.50), 3, pat_by_d)
        # Round-2 FIX 3: Zero 49-0.48 non-pattern linear count hallucinations
        self.assertFalse(
            any(m["dim_type"] == "LINEAR" and int(m["pattern_count"]) > 10 for m in res["matched_items"]),
            "Found non-pattern linear count hallucination on 1FP3D",
        )
        # Round-2 FIX 5: Tight explicit-tol cap kills 11.14 vs 10.96±0.10 & 11.94 vs 12.14±0.10
        self.assertFalse(
            any(
                m["has_explicit_tol"] and abs(m["intent_nominal"] - m["source_nominal"]) > 0.125
                for m in res["matched_items"]
                if m["match_tier"] != "TIER_S_SEMANTIC_CORE"
            ),
            "Found explicit-tol nominal error > 0.12mm on 1FP3D",
        )
        # Round-2 FIX 6D: Short callout echo '拔出強度測試方向' filtered from all_notes
        self.assertFalse(any("拔出強度測試方向" in n for n in res["all_notes"]))

    @unittest.skipUnless(_V4_DB.exists() and _HEATPIPE_1010.exists(), "Real HEATPIPE DB/STEP not present")
    def test_real_heatpipe_2dm391010h_no_forced_section_and_clean_gates(self):
        res = self._audit_real_pair(_HEATPIPE_1010, "2DM391010H-R00.dxf")
        self.assertGreaterEqual(res["matched_count"], 10)
        self.assertNotIn("section", res["recommended_views"])
        self.assertGreater(len(res["all_notes"]), 6)
        # Round-2 FIX 6A: Auxiliary callouts filtered out when no auxiliary view exists
        callout_texts = [c["text"] for c in res["process_callouts"]]
        self.assertFalse(any("輔助視圖" in t or "外径管控" in t or "外徑管控" in t for t in callout_texts), callout_texts)
        # Round-2 FIX 6B: Zero redundant full-bbox TIER_S envelope dims appended when TUBE_* spine matched
        self.assertEqual(
            [m for m in res["matched_items"] if m["match_tier"] == "TIER_S_SEMANTIC_CORE"],
            [],
        )

    @unittest.skipUnless(_V4_DB.exists() and _FIN_1070.exists(), "Real FIN DB/STEP not present")
    def test_real_fin_2dm391070h_zero_fin_fakes_and_upright_frame(self):
        res = self._audit_real_pair(_FIN_1070, "2DM391070H-R00.dxf")
        self.assertGreaterEqual(res["matched_count"], 13)
        self.assertGreater(len(res["all_notes"]), 6)
        # Round-2 FIX 1 + Sprint C1 SO(3): V5 orthogonal datum face frame used (upright 0° roll)
        self.assertTrue(
            str(res["view_alignment_plan"].get("alignment_method_v5") or "").startswith("DOMINANT_DATUM_FACE_EDGES")
        )
        self.assertEqual(res["view_alignment_plan"].get("front_rot_deg"), 0)

    @unittest.skipUnless(_V4_DB.exists() and _U06_COVER.exists(), "Real U06 DB/STEP not present")
    def test_real_u06_cover_3x_2p80_and_clean_gates(self):
        res = self._audit_real_pair(_U06_COVER, "1FQM68000H-R00.dxf")
        self.assertGreaterEqual(res["matched_count"], 20)
        self.assertGreater(len(res["all_notes"]), 6)
        pat_by_d = {
            round(float(m["intent_nominal"]), 2): int(m["pattern_count"])
            for m in res["matched_items"]
            if m["dim_type"] == "DIAMETER" and m["pattern_count"] >= 2
        }
        self.assertEqual(pat_by_d.get(2.80), 3, pat_by_d)
        # Round-2 FIX 4: BOTH BOTTOM (30) 5-1.60 and BOTTOM (31) 1.60 preserved!
        m16 = [m for m in res["matched_items"] if abs(m["source_nominal"] - 1.6) < 0.05]
        cpks_16 = {m["cpk_symbol"] for m in m16}
        pats_16 = {int(m["pattern_count"]) for m in m16}
        self.assertEqual(cpks_16, {"(30)", "(31)"}, m16)
        self.assertIn(5, pats_16, m16)
        # Round-2 FIX 6D: Short callout echo '單面黑色烤漆' filtered from all_notes
        self.assertFalse(any("單面黑色烤漆" in n for n in res["all_notes"]))

    @unittest.skipUnless(_V4_DB.exists() and _BLADE_ASSY.exists(), "Real BLADE_AC08 DB/STEP not present")
    def test_real_blade_ac08_zero_regression_19_of_19(self):
        res = self._audit_real_pair(_BLADE_ASSY, "1AC085000H-R02.dxf")
        self.assertEqual(res["matched_count"], 19)
        self.assertEqual(res["unmatched_count"], 0)
        self.assertEqual(res["recommended_views"], ["front", "right", "back", "section"])
        self.assertGreater(len(res["all_notes"]), 6)

    @unittest.skipUnless(_V4_DB.exists() and _BLADE_SUB.exists(), "Real BLADE subpart DB/STEP not present")
    def test_real_blade_subpart_zero_unrequested_right_view_dims(self):
        # Round-2 FIX 7A: Do NOT place unrequested 18.40±0.05 onto 0-dim RIGHT view!
        res = self._audit_real_pair(_BLADE_SUB, "1AC085000H-R02.dxf")
        right_items = [m for m in res["matched_items"] if m["view"] == "right"]
        self.assertEqual(right_items, [], f"Unexpected RIGHT view dims when GT right has 0 dims: {right_items}")

    @unittest.skipUnless(_V4_DB.exists() and _PLATE_1050.exists(), "Real PLATE DB/STEP not present")
    def test_real_plate_0deg_alignment_and_true_cyl_2mm_hole(self):
        # Round-2 FIX 1 (0.0° roll, eliminating old 7.48° tilt) + FIX 7B (Ø2.00 -> true 360° hole, NOT oblong slot!)
        with tempfile.TemporaryDirectory(prefix="v5_r2_plate_") as tmp:
            svc = V3EngineService(runs_dir=Path(tmp) / "runs", historical_db_path=_V4_DB)
            res = svc.map_company_drawing_rules(_PLATE_1050, "2DM391050H-R00.dxf")
            _, shp, aag, raw = svc._ensure_shape_loaded(_PLATE_1050)
            vap = res["view_alignment_plan"]
            roll_err = measure_frame_orthogonal_roll_error_deg(
                shp, aag, vap["canonical_axes"], classification=raw["classification"]
            )
            self.assertLessEqual(roll_err, 0.05, f"Expected ~0° roll on PLATE, got {roll_err}°")
            self.assertTrue(
                str(vap.get("alignment_method_v5") or "").startswith("DOMINANT_DATUM_FACE_EDGES")
            )

            d2_items = [m for m in res["matched_items"] if m["dim_type"] == "DIAMETER" and abs(m["intent_nominal"] - 2.0) < 0.05]
            self.assertEqual(len(d2_items), 1)
            raw_by_id = {str(it["intent_id"]): it for it in raw["intents"]}
            matched_raw = raw_by_id[d2_items[0]["intent_id"]]
            cyl_span = sum(
                float(aag.faces[fid].angular_span_deg or 0.0)
                for fid in (matched_raw.get("face_ids") or [])
                if fid in aag.faces and aag.faces[fid].surface_type == "CYLINDER"
            )
            self.assertGreaterEqual(cyl_span, 300.0, f"Ø2.00 matched partial arc instead of 360° hole: {d2_items[0]}")

    @unittest.skipUnless(_V4_DB.exists() and _FIX_1060.exists(), "Real FIX DB/STEP not present")
    def test_real_fix_cross_view_dedup_restores_left_11mm(self):
        # Round-2 FIX 4: Cross-view dedup preserves BOTH FRONT <01> 11.00 and LEFT 11.00
        res = self._audit_real_pair(_FIX_1060, "2DM391060H-R00.dxf")
        m11 = [(m["view"], m["cpk_symbol"]) for m in res["matched_items"] if abs(m["intent_nominal"] - 11.0) < 0.05]
        self.assertIn(("front", "<01>"), m11)
        self.assertIn(("left", None), m11)

    @unittest.skipUnless(_V4_DB.exists() and _SHAFT_AC08.exists(), "Real SHAFT DB/STEP not present")
    def test_real_shaft_x_norm_and_callout_leader_tip_repair(self):
        # Round-2 FIX 5B: 12/12 matched AND crossed shaft callout leader tips repaired cleanly
        res = self._audit_real_pair(_SHAFT_AC08, "2AC085010H-R00.dxf")
        self.assertEqual(res["matched_count"], 12)
        self.assertEqual(res["unmatched_count"], 0)
        by_txt = {c["text"]: c for c in res["process_callouts"]}
        self.assertIn("Ra0.08S", by_txt)
        self.assertGreater(by_txt["Ra0.08S"]["rel_tip"][0], 0.35)
        self.assertLess(by_txt["Ra0.08S"]["rel_tip"][0], 0.70)
        knurl = next((c for k, c in by_txt.items() if "斜壓花" in k), None)
        self.assertIsNotNone(knurl)
        self.assertLess(knurl["rel_tip"][0], 0.30)


class TestV5Round2CircuitBreakerAndContracts(unittest.TestCase):
    """Round-2 FIX 2 (Blind-Holdout Circuit Breaker) + FIX 6 (spec_tables & notes filter)."""

    def test_low_similarity_blind_holdout_circuit_breaker(self):
        with tempfile.TemporaryDirectory(prefix="v5_r2_blind_") as tmp:
            root = Path(tmp)
            db_path = root / "blind_hist.db"
            store = HistoricalToleranceStoreV3(db_path)
            store.upsert_drawing({
                "drawing_file": "FOREIGN-2M241611060H-R01.dxf",
                "dxf_path": "FOREIGN-2M241611060H-R01.dxf",
                "part_family": "VAPOR_CHAMBER",
                "title_raw": "Foreign Vapor Chamber",
                "material_process": "C1020",
                "material_raw": "C1020",
                "drawing_domain": "CORE_MECHANICAL",
                "process_callouts": [
                    {"text": "烤漆 2M241611060H", "view_type": "front"},
                    {"text": "基準軸C", "view_type": "back"},
                ],
                "view_topology": {
                    "views": [
                        {"view_type": "front", "width": 40.0, "height": 120.0, "silhouette_profile": {"aspect": 0.33, "geom_count": 30}},
                        {"view_type": "section", "is_section": True, "width": 40.0, "height": 10.0, "silhouette_profile": {"aspect": 4.0, "geom_count": 12}},
                    ],
                    "has_front": True,
                    "has_section": True,
                },
                "extracted_at": "2026-12-20T00:00:00Z",
            })
            store.upsert_cases_batch([
                {
                    "case_id": "FOR_1",
                    "drawing_file": "FOREIGN-2M241611060H-R01.dxf",
                    "drawing_domain": "CORE_MECHANICAL",
                    "part_family": "VAPOR_CHAMBER",
                    "material_process": "C1020",
                    "dimension_category": "ANGULAR",
                    "feature_role": "radial_slot_width_angle",
                    "nominal_value": 45.0,
                    "pattern_count": 8,
                    "cpk_symbol": "<01>",
                    "is_critical_cpk": 1,
                    "tol_mode": "SYMMETRIC",
                    "upper_dev": 0.1,
                    "lower_dev": -0.1,
                    "is_explicit_tol": 1,
                    "view_type": "front",
                    "evidence_tier": "AUTO_2D_HIGH",
                    "retrieval_eligible": 1,
                    "confidence": 0.95,
                },
            ])
            # Build a blind 95x55x18 CNC block with 4xØ6.5 holes (landscape W > H!)
            box = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 95.0, 55.0, 18.0).Shape()
            for hx, hy in ((20.0, 20.0), (75.0, 20.0), (75.0, 35.0), (20.0, 35.0)):
                h = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, -1.0), gp_Dir(0.0, 0.0, 1.0)), 3.25, 20.0).Shape()
                box = BRepAlgoAPI_Cut(box, h).Shape()
            stp = _write_step(box, root / "B3_UNSEEN_BLOCK.stp")

            svc = V3EngineService(runs_dir=root / "runs", historical_db_path=db_path)
            res = svc.map_company_drawing_rules(stp, "FOREIGN-2M241611060H-R01.dxf")

            self.assertTrue(res["low_similarity_fallback"])
            self.assertEqual(res["process_callouts"], [])
            self.assertEqual(res["all_notes"], [_LOW_SIM_DISCLAIMER_NOTE])
            self.assertEqual(res["recommended_views"], ["front", "top", "right"])
            self.assertNotIn("section", res["recommended_views"])
            self.assertEqual(res["view_alignment_plan"]["front_rot_deg"], 0)
            self.assertFalse(any(m["is_critical_cpk"] or m["cpk_symbol"] for m in res["matched_items"]))
            self.assertFalse(any(m["has_explicit_tol"] for m in res["matched_items"]))
            self.assertFalse(any(m["dim_type"] == "ANGULAR" for m in res["matched_items"]))
            noms = [round(m["intent_nominal"], 1) for m in res["matched_items"]]
            self.assertIn(95.0, noms)
            self.assertIn(55.0, noms)
            self.assertIn(18.0, noms)
            self.assertIn(6.5, noms)

    def test_spec_tables_json_parsing_callout_filter_and_render_kwargs_forwarding(self):
        from unittest.mock import patch

        # Helper checks
        st = _parse_spec_tables({"spec_tables_json": json.dumps([{"title": "Q_SPEC", "rows": [["Q", "38W"]]}])})
        self.assertEqual(len(st), 1)
        self.assertEqual(st[0]["title"], "Q_SPEC")

        pcs = _filter_process_callouts(
            [
                {"text": "輔助視圖", "view_type": "front"},
                {"text": "此區域外径管控 +0.10/-0.25", "view_type": "auxiliary"},
                {"text": "缺口方向", "view_type": "back"},
            ],
            has_auxiliary_view=False,
        )
        self.assertEqual([c["text"] for c in pcs], ["缺口方向"])

        notes = _filter_callout_echoes_from_notes(
            ["1. 正常工程規範說明", "17. 1 單面黑色烤漆(無鹵)", "19. 1 拔出強度測試方向"],
            [{"text": "單面黑色烤漆(無鹵)"}, {"text": "拔出強度測試方向"}],
        )
        self.assertEqual(notes, ["1. 正常工程規範說明"])

        # Verify render_and_optionally_archive explicitly forwards V5 kwargs to render_v3_drawing
        with tempfile.TemporaryDirectory(prefix="v5_r2_fwd_") as tmp:
            root = Path(tmp)
            db_path = root / "fwd.db"
            store = HistoricalToleranceStoreV3(db_path)
            st_payload = [{"title": "THERMAL_SPEC", "headers": [], "rows": [["Q", "38W"]]}]
            stepped_payload = [{"label": "F-F", "segments": [[0, 0], [50, 0]]}]
            aux_payload = [{"view_id": "aux_0", "angle_deg": 25.0}]
            store.upsert_drawing({
                "drawing_file": "SYNTH-FWD01-R01.dxf",
                "dxf_path": "SYNTH-FWD01-R01.dxf",
                "part_family": "COLDPLATE",
                "title_raw": "Forwarding Test",
                "material_process": "ALUMINUM_CNC",
                "drawing_domain": "CORE_MECHANICAL",
                "spec_tables": st_payload,
                "view_topology": {
                    "views": [{"view_type": "front", "is_section": False, "is_detail": True}],
                    "has_front": True,
                    "has_detail": True,
                    "stepped_section_spec": stepped_payload,
                    "auxiliary_views": aux_payload,
                },
                "extracted_at": "2026-12-20T00:00:00Z",
            })
            stp = _write_step(_make_rect_stepped_plate(), root / "SYNTH-FWD01-R01.stp")
            svc = V3EngineService(runs_dir=root / "runs", historical_db_path=db_path)

            captured: dict = {}

            def _fake_render(*args, **kwargs):
                captured.update(kwargs)
                return {"success": True, "dxf_path": str(root / "out.dxf")}

            with patch("drawing_v3_aag.engine.v3_main.render_v3_drawing", side_effect=_fake_render):
                svc.render_and_optionally_archive(
                    stp,
                    [],
                    root / "out_dir",
                    reference_drawing_file="SYNTH-FWD01-R01.dxf",
                )
            self.assertEqual(captured.get("spec_tables"), st_payload)
            self.assertEqual(captured.get("stepped_section_spec"), stepped_payload)
            self.assertEqual(captured.get("auxiliary_views"), aux_payload)
            self.assertTrue(captured.get("gt_has_detail"))


class TestV5Round3SurgicalFixes(unittest.TestCase):
    """Round-3 universal convergence tests across all 6 surgical fixes."""

    def test_rotated_4_hole_rect_plate_emits_orthogonal_extents_and_pitch_not_pcd(self):
        """FIX 4 + FIX 5: 15°-rotated 100x90x4 plate with 4 corner holes (69x81) must emit
        exact 100/90/4 oriented extents, 69/81 orthogonal pitch, and ZERO spurious PCD."""
        from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Transform
        from OCC.Core.gp import gp_Ax1, gp_Trsf
        from drawing_v3_aag.engine.intent_builder import build_v3_analysis

        plate = BRepPrimAPI_MakeBox(gp_Pnt(-50.0, -45.0, 0.0), 100.0, 90.0, 4.0).Shape()
        for cx in (-40.5, 40.5):
            for cy in (-34.5, 34.5):
                cyl = BRepPrimAPI_MakeCylinder(
                    gp_Ax2(gp_Pnt(cx, cy, -1.0), gp_Dir(0.0, 0.0, 1.0)), 1.15, 6.0
                ).Shape()
                plate = BRepAlgoAPI_Cut(plate, cyl).Shape()
        tr = gp_Trsf()
        tr.SetRotation(gp_Ax1(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), math.radians(15.0))
        rot_plate = BRepBuilderAPI_Transform(plate, tr, True).Shape()

        an = build_v3_analysis(rot_plate)
        intents = an["intents"]
        pcd_intents = [i for i in intents if str(i.get("measurement_role") or "") == "HOLE_PATTERN_PCD"]
        self.assertEqual(pcd_intents, [], f"4-hole rect plate must NOT emit PCD: {pcd_intents}")
        pitches = sorted(
            round(float(i["nominal_value"]), 2)
            for i in intents
            if str(i.get("measurement_role") or "") == "HOLE_PATTERN_PITCH"
        )
        self.assertIn(69.0, pitches, pitches)
        self.assertIn(81.0, pitches, pitches)
        overalls = sorted(
            round(float(i["nominal_value"]), 2)
            for i in intents
            if str(i.get("measurement_role") or "").startswith("OVERALL_")
        )
        self.assertEqual(overalls, [4.0, 90.0, 100.0], overalls)

    def test_unmodeled_view_and_reference_helpers_and_small_step_cap(self):
        """FIX 3 + FIX 6: Unmodeled detail/auxiliary detection, parenthesized reference detection,
        and tightened non-explicit small-step matching cap."""
        self.assertTrue(_is_unmodeled_gt_view("auxiliary", ""))
        self.assertTrue(_is_unmodeled_gt_view("detail", ""))
        self.assertTrue(_is_unmodeled_gt_view("front", "測試DIE區域 30.00"))
        self.assertFalse(_is_unmodeled_gt_view("front", "187.88"))

        self.assertTrue(_is_case_reference({"is_reference": False, "raw_text": "(135.75)"}))
        self.assertTrue(_is_case_reference({"is_reference": True, "raw_text": "135.75"}))
        self.assertFalse(_is_case_reference({"is_reference": False, "raw_text": "135.75±0.20"}))

        pcs = _filter_process_callouts(
            [
                {"text": "扣点位置", "view_type": "front"},
                {"text": "此區域外径管控 +0.10/-0.25", "view_type": "front"},
                {"text": "開口方向", "view_type": "front"},
            ],
            has_auxiliary_view=False,
        )
        self.assertEqual([c["text"] for c in pcs], ["開口方向"])

        # Small linear steps (<= 10mm) without explicit tol on high-sim twin cap <= 0.04mm
        cap_55 = _tolerance_aware_nominal_cap(
            {"is_explicit_tol": False, "tol_mode": "NONE"}, "LINEAR", 5.50, 5.40, is_high_sim_or_twin=True
        )
        self.assertIsNotNone(cap_55)
        self.assertLessEqual(cap_55, 0.04 + 1e-6)
        self.assertGreater(abs(5.50 - 5.40), cap_55)

    @unittest.skipUnless(_V5_DB.exists() and _HEATPIPE_1010.exists(), "Live V5 DB or HEATPIPE STEP not present")
    def test_live_v5_heatpipe_ranks_top1_and_clean_rules(self):
        """FIX 1 + FIX 3 + FIX 6: HEATPIPE-2DM391010H breaks 3-way tie to rank #1 Top-1 on live V5 DB,
        suppresses auxiliary callouts, and rejects 7.84 oblique pinch false match."""
        with tempfile.TemporaryDirectory(prefix="v5_r3_hp_") as tmp:
            svc = V3EngineService(runs_dir=Path(tmp) / "runs", historical_db_path=_V5_DB)
            an = svc.load_and_analyse(_HEATPIPE_1010)
            sim_list = an["similar_drawings"]
            self.assertTrue(sim_list, "Expected live V5 retrieval results")
            top1_file = str(sim_list[0]["drawing_file"]).upper()
            self.assertTrue(
                top1_file.startswith("2DM391010H"),
                f"Expected 2DM391010H-* at Rank #1 Top-1, got {[(d['drawing_file'], d['similarity']) for d in sim_list[:3]]}",
            )
            res = svc.map_company_drawing_rules(_HEATPIPE_1010, sim_list[0]["drawing_file"])
            self.assertFalse(
                any(abs(m["intent_nominal"] - 7.84) < 0.05 for m in res["matched_items"]),
                "Oblique 7.84 pinch chord must NOT match 8.00 tube diameter",
            )
            pc_texts = [str(c.get("text") or "") for c in res.get("process_callouts", [])]
            self.assertFalse(any("輔助" in t or "外徑管控" in t or "外径管控" in t for t in pc_texts), pc_texts)

    @unittest.skipUnless(_V5_DB.exists() and _HOUSING_1FP3D.exists(), "Live V5 DB or 1FP3D STEP not present")
    def test_live_v5_1fp3d_zero_49_prefix_and_zero_small_step_fakes(self):
        """FIX 2 + FIX 6: Zero 49-0.48 prefix/count hallucination and zero 5.40/3.15/2.725 small-step fakes."""
        with tempfile.TemporaryDirectory(prefix="v5_r3_1fp3d_") as tmp:
            svc = V3EngineService(runs_dir=Path(tmp) / "runs", historical_db_path=_V5_DB)
            res = svc.map_company_drawing_rules(_HOUSING_1FP3D, "1FP3D6000H-R01.dxf")
            self.assertGreaterEqual(res["matched_count"], 35)
            for m in res["matched_items"]:
                if m["dim_type"] == "LINEAR":
                    self.assertLess(int(m.get("pattern_count") or 1), 10, f"Linear count hallucination: {m}")
                    self.assertFalse(str(m.get("prefix") or "").startswith("49"), f"Stale 49- prefix leaked: {m}")
            self.assertFalse(
                any(
                    m["dim_type"] == "LINEAR"
                    and abs(m["source_nominal"] - 5.50) < 0.05
                    and abs(m["intent_nominal"] - 5.40) < 0.05
                    for m in res["matched_items"]
                ),
                "Small step 5.40 must NOT false-match 5.50",
            )

    @unittest.skipUnless(
        _V5_DB.exists() and _PLATE_1050.exists() and _NB_MODULE.exists() and _FIN_1070.exists(),
        "Live V5 DB or MACAW-N STEPs not present",
    )
    def test_live_v5_plate_nb_fin_orthogonal_extents_and_unmodeled_filtering(self):
        """FIX 3 + FIX 4 + FIX 6 on live V5 DB for 08_PLATE, 10_NB_MODULE, and 07_FIN."""
        with tempfile.TemporaryDirectory(prefix="v5_r3_macaw_") as tmp:
            svc = V3EngineService(runs_dir=Path(tmp) / "runs", historical_db_path=_V5_DB)

            # 08_PLATE: exact 66.80 & 72.20, ZERO tilted 76.90 / 68.91 / 4.20
            res_pl = svc.map_company_drawing_rules(_PLATE_1050, "2DM391050H-A00.dxf")
            pl_noms = [round(float(m["intent_nominal"]), 2) for m in res_pl["matched_items"]]
            self.assertIn(66.80, pl_noms, pl_noms)
            self.assertIn(72.20, pl_noms, pl_noms)
            for bad in (76.90, 68.91, 4.20):
                self.assertFalse(any(abs(n - bad) < 0.08 for n in pl_noms), f"Tilted OBB {bad} leaked on PLATE: {pl_noms}")

            # 10_NB_MODULE: ZERO detail/auxiliary fake hits, exact 187.88/135.75/108.37 as REFERENCE (no ±0.20!)
            res_nb = svc.map_company_drawing_rules(_NB_MODULE, "0DM390000H-A00.dxf")
            nb_noms = [round(float(m["intent_nominal"]), 2) for m in res_nb["matched_items"]]
            self.assertTrue(any(abs(n - 187.88) <= 0.05 for n in nb_noms), nb_noms)
            self.assertTrue(any(abs(n - 135.75) <= 0.05 for n in nb_noms), nb_noms)
            self.assertTrue(any(abs(n - 108.37) <= 0.05 for n in nb_noms), nb_noms)
            for m in res_nb["matched_items"]:
                if any(abs(m["intent_nominal"] - t) <= 0.10 for t in (187.88, 135.75, 108.37)):
                    self.assertTrue(m["is_reference"], f"Overall ref dim must stay REFERENCE: {m}")
                    self.assertFalse(m["has_explicit_tol"], f"Overall ref dim must NOT get explicit tol: {m}")
            for bad in (29.93, 44.77, 181.48, 102.09):
                self.assertFalse(any(abs(n - bad) < 0.10 for n in nb_noms), f"Tilted/detail fake {bad} on NB: {nb_noms}")

            # 07_FIN: 13 clean matches + ZERO 扣点位置 callout
            res_fin = svc.map_company_drawing_rules(_FIN_1070, "2DM391070H-A00.dxf")
            self.assertGreaterEqual(res_fin["matched_count"], 13)
            fin_pcs = [str(c.get("text") or "") for c in res_fin.get("process_callouts", [])]
            self.assertFalse(any("扣点" in t or "扣點" in t for t in fin_pcs), fin_pcs)


if __name__ == "__main__":
    unittest.main()
