"""Phase 1 Verification: Top-level production `drawing_v3_aag` package, DB mount, multi-user isolation, and real model E2E."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from drawing_v3_aag import (
    DEFAULT_V3_HIST_DB,
    ENGINE_ID,
    ENGINE_VERSION,
    V3EngineService,
)


class TestProductionDrawingV3Package(unittest.TestCase):
    def test_zero_experimental_lab_dependency_and_prod_db_mount(self):
        self.assertEqual(ENGINE_ID, "v3_aag")
        self.assertEqual(ENGINE_VERSION, "5.7.2")
        leaked = [m for m in sys.modules if "experimental_lab" in m]
        self.assertEqual(leaked, [], f"Production package must never import experimental_lab: {leaked}")
        self.assertTrue(DEFAULT_V3_HIST_DB.is_file(), f"Mounted historical DB missing: {DEFAULT_V3_HIST_DB}")
        self.assertIn("web_app", str(DEFAULT_V3_HIST_DB))

        with tempfile.TemporaryDirectory(prefix="v3_prod_p1_") as td:
            svc = V3EngineService(
                Path(td) / "runs",
                personal_db_path=Path(td) / "v3_personal_memory.db",
                historical_db_path=DEFAULT_V3_HIST_DB,
            )
            stats = svc.tolerance.get_historical_db_stats()
            self.assertGreaterEqual(int(stats.get("total_drawings") or 0), 3000)
            self.assertGreaterEqual(int((stats.get("drawing_domains") or {}).get("CORE_MECHANICAL") or 0), 900)
            self.assertGreaterEqual(int(stats.get("eligible_cases") or 0), 10000)

    def test_multi_engineer_profile_isolation_and_real_e2e_render(self):
        shaft_stp = REPO_ROOT / "auto_2d_drawing/output/1AL0W5000H-R03_batch/_parts/2AL0W5010H-R01_1.stp"
        if not shaft_stp.is_file():
            self.skipTest("shaft_al STEP not present")

        with tempfile.TemporaryDirectory(prefix="v3_prod_iso_", ignore_cleanup_errors=True) as td:
            tdir = Path(td)
            svc = V3EngineService(
                tdir / "runs",
                personal_db_path=tdir / "v3_personal_memory.db",
                historical_db_path=DEFAULT_V3_HIST_DB,
            )
            # Alice analyses shaft and archives a very distinctive custom tolerance (-0.004/-0.008) on Ø3.00
            a_alice = svc.load_and_analyse(shaft_stp, profile_id="user_alice")
            self.assertEqual(a_alice["classification"]["part_family"], "SHAFT")
            top1 = [s for s in a_alice["similar_drawings"] if s["source_type"] == "COMPANY_HISTORICAL"][0]
            mp = svc.map_company_drawing_rules(shaft_stp, top1["drawing_file"], profile_id="user_alice")
            self.assertGreaterEqual(len(mp["matched_items"]), 8)

            sels = []
            target_d3_id = None
            for it in mp["matched_items"]:
                tc = dict(it["tolerance_config"])
                if it["dim_type"] == "DIAMETER" and abs(float(it["intent_nominal"]) - 3.0) < 0.05 and target_d3_id is None:
                    target_d3_id = it["intent_id"]
                    tc = {"mode": "CUSTOM_LIMITS", "upper_dev": -0.004, "lower_dev": -0.008}
                sels.append({
                    "intent_id": it["intent_id"],
                    "view": it["view"],
                    "side": it["side"],
                    "tolerance_config": tc,
                    "is_reference": it["is_reference"],
                    "pattern_count": it["pattern_count"],
                })
            self.assertIsNotNone(target_d3_id)

            res = svc.render_and_optionally_archive(
                shaft_stp,
                sels,
                tdir / "out_alice",
                part_name="2AL0W5010H-ALICE",
                profile_id="user_alice",
                material_process="GRINDING_SHAFT",
                simplified_views=True,
                archive_to_personal=True,
            )
            self.assertTrue(res["audit"]["passed"], f"Audit failed: {res['audit']}")
            self.assertEqual(len(res["audit"]["text_collision_pairs"]), 0)
            self.assertEqual(res["audit"]["leader_text_intersection_count"], 0)
            self.assertEqual(res["audit"]["dimensions_inside_body_count"], 0)

            # Verify Alice now receives her learned (-0.004/-0.008), while Bob has ZERO leakage from Alice!
            rec_alice = svc.recommend_tolerances(
                shaft_stp, profile_id="user_alice", material_process="GRINDING_SHAFT"
            )["recommendations"][target_d3_id]
            rec_bob = svc.recommend_tolerances(
                shaft_stp, profile_id="user_bob", material_process="GRINDING_SHAFT"
            )["recommendations"][target_d3_id]

            self.assertAlmostEqual(float(rec_alice["tolerance_config"]["upper_dev"]), -0.004, places=4)
            self.assertAlmostEqual(float(rec_alice["tolerance_config"]["lower_dev"]), -0.008, places=4)
            self.assertNotAlmostEqual(float(rec_bob["tolerance_config"].get("upper_dev") or 0.0), -0.004, places=4)
            print(
                f"[Phase1 Prod OK] DB=3090+, render=PASS ({res['audit']['paper_scale_label']}), "
                f"Alice={rec_alice['tolerance_str']} vs Bob={rec_bob['tolerance_str']}"
            )


if __name__ == "__main__":
    unittest.main()
