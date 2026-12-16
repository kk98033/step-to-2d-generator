"""Phase 4 verification tests: Native Tolerance + 5-Tier Personalization + Clone Similar Drawing."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

V3_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = V3_ROOT.parents[2]
for p in (REPO_ROOT, V3_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from engine.personalization_store import V3PersonalizationStore
from engine.tolerance_engine import V3ToleranceEngine
from engine.v3_main import V3EngineService


class TestPhase4ToleranceAndPersonalization(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v3_phase4_"))
        self.store = V3PersonalizationStore(self.tmp / "personal.db")
        self.engine = V3ToleranceEngine(self.store)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mock_shaft_diam_intent(self, iid="shaft.seg1.od", nominal=3.0):
        return {
            "intent_id": iid,
            "dim_type": "DIAMETER",
            "measurement_role": "SHAFT_SEGMENT_DIAMETER",
            "nominal_value": nominal,
            "verification": {"status": "AUTO_VERIFIED", "checks": [{"name": "ok", "passed": True}]},
        }

    def test_5_tier_customer_priority_and_conflict_alternatives(self):
        cust_a = self.store.create_customer("Customer_A_Server")
        cust_b = self.store.create_customer("Customer_B_Laptop")

        # Archive Customer A strict bearing shaft tolerance (-0.006 / -0.009) twice
        for _ in range(2):
            self.store.archive_personal_case(
                customer_id=cust_a["customer_id"],
                part_name="2AC085010H",
                part_family="SHAFT",
                material_process="GRINDING_SHAFT",
                fit_function="BEARING_SLIDING",
                measurement_role="SHAFT_SEGMENT_DIAMETER",
                dim_type="DIAMETER",
                nominal_value=3.0,
                tolerance_config={"mode": "CUSTOM_LIMITS", "upper_dev": -0.006, "lower_dev": -0.009},
            )
        # Archive Customer B different tolerance (h6: 0 / -0.006)
        self.store.archive_personal_case(
            customer_id=cust_b["customer_id"],
            part_name="2BL010010H",
            part_family="SHAFT",
            material_process="GRINDING_SHAFT",
            fit_function="LOCATING_PIN_HOLE",
            measurement_role="SHAFT_SEGMENT_DIAMETER",
            dim_type="DIAMETER",
            nominal_value=3.0,
            tolerance_config={"mode": "FIT", "fit_class": "h6", "upper_dev": 0.0, "lower_dev": -0.006},
        )

        intent = self._mock_shaft_diam_intent()
        # Querying under Customer A must rank Customer A's (-0.006/-0.009) #1 AND expose Customer B as switchable alternative!
        res_a = self.engine.recommend_for_intents(
            [intent], part_family="SHAFT", customer_id=cust_a["customer_id"],
            material_process="GRINDING_SHAFT", include_company_cases=False,
        )
        rec_a = res_a["recommendations"][intent["intent_id"]]
        self.assertEqual(rec_a["tolerance_config"]["upper_dev"], -0.006)
        self.assertEqual(rec_a["tolerance_config"]["lower_dev"], -0.009)
        self.assertEqual(rec_a["tier_level"], "TIER_1_CONFLICT_RANKED")
        self.assertEqual(len(rec_a["alternatives"]), 2)

        # Querying under Customer B must flip #1 to Customer B's h6!
        res_b = self.engine.recommend_for_intents(
            [intent], part_family="SHAFT", customer_id=cust_b["customer_id"],
            material_process="GRINDING_SHAFT", include_company_cases=False,
        )
        rec_b = res_b["recommendations"][intent["intent_id"]]
        self.assertEqual(rec_b["tolerance_config"].get("fit_class"), "h6")

    def test_iso_context_and_display_format_preference(self):
        intent = self._mock_shaft_diam_intent(nominal=3.0)
        # Default format LIMITS
        res1 = self.engine.recommend_for_intents(
            [intent], part_family="SHAFT", material_process="GRINDING_SHAFT",
            fit_functions={intent["intent_id"]: "BEARING_SLIDING"}, include_company_cases=False,
        )
        rec1 = res1["recommendations"][intent["intent_id"]]
        self.assertEqual(rec1["tier_level"], "TIER_2_ISO_CONTEXT")
        self.assertEqual(rec1["tolerance_config"]["fit_class"], "g6")
        self.assertNotIn("g6", rec1["tolerance_str"])  # LIMITS format

        # Switch profile preference to ISO_CLASS
        self.store.update_profile(tolerance_display_format="ISO_CLASS")
        res2 = self.engine.recommend_for_intents(
            [intent], part_family="SHAFT", material_process="GRINDING_SHAFT",
            fit_functions={intent["intent_id"]: "BEARING_SLIDING"}, include_company_cases=False,
        )
        rec2 = res2["recommendations"][intent["intent_id"]]
        self.assertIn("g6", rec2["tolerance_str"])

        # Same diameter under INJECTION_PLASTIC must NOT recommend tight IT6 metal fit!
        res_plastic = self.engine.recommend_for_intents(
            [intent], part_family="IMPELLER_BLADE", material_process="INJECTION_PLASTIC",
            fit_functions={intent["intent_id"]: "PRESS_FIT"}, include_company_cases=False,
        )
        rec_p = res_plastic["recommendations"][intent["intent_id"]]
        self.assertEqual(rec_p["tolerance_config"]["mode"], "CUSTOM_SYMMETRIC")
        self.assertEqual(rec_p["tolerance_config"]["dev"], 0.05)

    def test_habit_auto_precheck_and_clone_similar_real_shafts(self):
        shaft_al = REPO_ROOT / "auto_2d_drawing/output/1AL0W5000H-R03_batch/_parts/2AL0W5010H-R01_1.stp"
        shaft_ac = REPO_ROOT / "auto_2d_drawing/output/BLADE_ASSY-1AC085000H-R01_37f6697b_batch/_parts/SHAFT-2AC085010H_1.stp"
        if not (shaft_al.is_file() and shaft_ac.is_file()):
            self.skipTest("Real shaft STEP files missing")

        svc = V3EngineService(self.tmp / "svc_runs")
        cust = svc.store.create_customer("Forcecon_AC_Series")
        an_al = svc.load_and_analyse(shaft_al)
        overall = next(i for i in an_al["intents"] if i["measurement_role"] == "SHAFT_OVERALL_LENGTH")
        diam3 = next(i for i in an_al["intents"] if i["measurement_role"] == "SHAFT_SEGMENT_DIAMETER" and abs(i["nominal_value"] - 3.0) < 0.05)

        sels = [
            {
                "intent_id": overall["intent_id"], "view": "front", "side": "TOP",
                "tolerance_config": {"mode": "CUSTOM_LIMITS", "upper_dev": 0.0, "lower_dev": -0.1},
            },
            {
                "intent_id": diam3["intent_id"], "view": "front", "side": "LEFT",
                "tolerance_config": {"mode": "CUSTOM_LIMITS", "upper_dev": -0.006, "lower_dev": -0.009},
            },
        ]
        # Render & archive twice to build habit (shown_count >= 2)
        for run_i in range(2):
            res = svc.render_and_optionally_archive(
                shaft_al, sels, self.tmp / f"out_{run_i}",
                part_name="2AL0W5010H-R01", customer_id=cust["customer_id"],
                material_process="GRINDING_SHAFT", simplified_views=True, archive_to_personal=True,
            )
            self.assertTrue(res["success"])
            self.assertEqual(res["archived"]["archived_case_count"], 2)

        # Now open a DIFFERENT shaft (shaft_ac): it MUST auto-precheck learned roles AND find shaft_al for 1-click Clone!
        an_ac = svc.load_and_analyse(shaft_ac)
        self.assertGreaterEqual(len(an_ac["similar_drawings"]), 1, "Must suggest shaft_al as similar drawing for shaft_ac!")
        top_sim = an_ac["similar_drawings"][0]
        self.assertEqual(top_sim["part_name"], "2AL0W5010H-R01")
        self.assertGreaterEqual(top_sim["similarity"], 0.80)

        ac_overall = next(i for i in an_ac["intents"] if i["measurement_role"] == "SHAFT_OVERALL_LENGTH")
        self.assertTrue(ac_overall["default_selected"], "Learned habit must auto-precheck SHAFT_OVERALL_LENGTH")

        # And recommending tolerances on shaft_ac under same customer must hit personal GOLD case (-0.006/-0.009)!
        rec_ac = svc.recommend_tolerances(
            shaft_ac, customer_id=cust["customer_id"], material_process="GRINDING_SHAFT",
        )
        ac_diam3 = next(i for i in an_ac["intents"] if i["measurement_role"] == "SHAFT_SEGMENT_DIAMETER" and abs(i["nominal_value"] - 3.0) < 0.05)
        r_d3 = rec_ac["recommendations"][ac_diam3["intent_id"]]
        self.assertEqual(r_d3["tier_level"], "TIER_1_PERSONAL_EXACT")
        self.assertEqual(r_d3["tolerance_config"]["upper_dev"], -0.006)
        self.assertEqual(r_d3["tolerance_config"]["lower_dev"], -0.009)
        print(f"[Phase4 OK] Cross-model clone similarity={top_sim['similarity']:.2f}, personal hit={r_d3['tolerance_str']} ({r_d3['reasoning']})")


if __name__ == "__main__":
    unittest.main(verbosity=2)
