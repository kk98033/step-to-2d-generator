"""Phase 2 Verification: `web_app/backend/server.py` + `v3_aag_api` integration, role-based Archive gates,
maintenance/concurrency governance, and full real-model V3 API end-to-end test.
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fastapi.testclient import TestClient

from web_app.backend.account_api import require_admin, require_user
from web_app.backend.identity_store import CurrentUser
from web_app.backend.server import app, runtime_control_service


def _make_user(*, user_id: str, is_admin: bool) -> CurrentUser:
    return CurrentUser(
        id=user_id,
        username=user_id,
        display_name=f"Test {user_id}",
        email=f"{user_id}@forcecon.com",
        role="ADMIN" if is_admin else "USER",
        is_active=True,
        must_change_password=False,
    )


async def _pass_auth(self, request, call_next):
    return await call_next(request)


class TestPhase2WebAppV3Integration(unittest.TestCase):
    def setUp(self):
        self._orig_overrides = dict(app.dependency_overrides)

    def tearDown(self):
        app.dependency_overrides.clear()
        app.dependency_overrides.update(self._orig_overrides)

    def _client_as(self, user: CurrentUser) -> TestClient:
        app.dependency_overrides[require_user] = lambda: user
        if user.is_admin:
            app.dependency_overrides[require_admin] = lambda: user
        elif require_admin in app.dependency_overrides:
            del app.dependency_overrides[require_admin]
        return TestClient(app)

    def test_role_based_engine_visibility_and_archive_403_gate(self):
        eng = _make_user(user_id="eng_phase2_test", is_admin=False)
        adm = _make_user(user_id="adm_phase2_test", is_admin=True)

        # 1. Engineer sees ONLY v3_aag (V1/V2 Archive hidden)
        with patch("web_app.backend.account_api.AuthenticationMiddleware.dispatch", _pass_auth):
            c_eng = self._client_as(eng)
            r = c_eng.get("/api/v3/engines")
            self.assertEqual(r.status_code, 200, r.text)
            data = r.json()
            self.assertEqual(data["default_engine"], "v3_aag")
            self.assertEqual([e["id"] for e in data["engines"]], ["v3_aag"])

            # Engineer blocked (403) from calling archived V1 and V2 engines!
            for arch_eng in ("legacy_smart", "experimental_v026"):
                r_cand = c_eng.get(
                    f"/api/annotation/candidate-rules/1AL0W5000H-R03_batch/2AL0W5010H-R01_1?engine={arch_eng}"
                )
                self.assertEqual(r_cand.status_code, 403, f"Expected 403 for {arch_eng}: {r_cand.text}")
                r_ren = c_eng.post(
                    "/api/annotation/render",
                    json={
                        "model_id": "1AL0W5000H-R03_batch",
                        "part_id": "2AL0W5010H-R01_1",
                        "candidate_engine": arch_eng,
                        "feature_records": [],
                    },
                )
                self.assertEqual(r_ren.status_code, 403, f"Expected 403 on render for {arch_eng}: {r_ren.text}")

            # 2. Admin sees V3 (ACTIVE) + V2 [Archive] + V1 [Archive]
            c_adm = self._client_as(adm)
            r_adm = c_adm.get("/api/v3/engines")
            self.assertEqual(r_adm.status_code, 200, r_adm.text)
            ids = [e["id"] for e in r_adm.json()["engines"]]
            self.assertEqual(ids, ["v3_aag", "experimental_v026", "legacy_smart"])
            archived_flags = {e["id"]: e["archived"] for e in r_adm.json()["engines"]}
            self.assertFalse(archived_flags["v3_aag"])
            self.assertTrue(archived_flags["experimental_v026"])
            self.assertTrue(archived_flags["legacy_smart"])

    def test_v3_full_api_e2e_and_maintenance_gate(self):
        stp = REPO_ROOT / "auto_2d_drawing/output/1AL0W5000H-R03_batch/_parts/2AL0W5010H-R01_1.stp"
        if not stp.is_file():
            self.skipTest("1AL0W5000H-R03_batch shaft STEP not present")

        adm = _make_user(user_id="adm_phase2_e2e", is_admin=True)
        with patch("web_app.backend.account_api.AuthenticationMiddleware.dispatch", _pass_auth):
            c = self._client_as(adm)

            # Stats check: 3,090 drawings & 10,479 eligible cases live!
            r_st = c.get("/api/v3/stats")
            self.assertEqual(r_st.status_code, 200, r_st.text)
            hdb = r_st.json()["historical_db"]
            self.assertGreaterEqual(int(hdb["total_drawings"]), 3000)
            self.assertGreaterEqual(int(hdb["eligible_cases"]), 10000)

            # Maintenance mode blocks V3 heavy analyse with 503
            with patch.object(type(runtime_control_service), "maintenance_mode", property(lambda self: True)):
                r_maint = c.post(
                    "/api/v3/analyse",
                    json={"model_id": "1AL0W5000H-R03_batch", "part_id": "2AL0W5010H-R01_1"},
                )
                self.assertEqual(r_maint.status_code, 503, r_maint.text)

            # Real analyse -> apply-company -> recommend -> render -> reference-drawing -> admin/runtime
            r_an = c.post(
                "/api/v3/analyse",
                json={"model_id": "1AL0W5000H-R03_batch", "part_id": "2AL0W5010H-R01_1"},
            )
            self.assertEqual(r_an.status_code, 200, r_an.text)
            an = r_an.json()
            self.assertEqual(an["classification"]["part_family"], "SHAFT")
            comp_sims = [s for s in an["similar_drawings"] if s["source_type"] == "COMPANY_HISTORICAL"]
            self.assertTrue(len(comp_sims) >= 1)

            top1 = comp_sims[0]
            r_ap = c.post(
                "/api/v3/apply-company-drawing",
                json={
                    "model_id": "1AL0W5000H-R03_batch",
                    "part_id": "2AL0W5010H-R01_1",
                    "drawing_ref": top1["drawing_file"],
                },
            )
            self.assertEqual(r_ap.status_code, 200, r_ap.text)
            matched = r_ap.json()["matched_items"]
            self.assertGreaterEqual(len(matched), 8)

            r_rec = c.post(
                "/api/v3/recommend-tolerances",
                json={
                    "model_id": "1AL0W5000H-R03_batch",
                    "part_id": "2AL0W5010H-R01_1",
                    "material_process": "GRINDING_SHAFT",
                },
            )
            self.assertEqual(r_rec.status_code, 200, r_rec.text)
            self.assertGreater(len(r_rec.json().get("recommendations") or {}), 0)

            sels = [
                {
                    "intent_id": it["intent_id"],
                    "view": it["view"],
                    "side": it["side"],
                    "tolerance_config": it["tolerance_config"],
                    "is_reference": it["is_reference"],
                    "pattern_count": it["pattern_count"],
                }
                for it in matched[:10]
            ]
            r_ren = c.post(
                "/api/v3/render",
                json={
                    "model_id": "1AL0W5000H-R03_batch",
                    "part_id": "2AL0W5010H-R01_1",
                    "selections": sels,
                    "part_name": "2AL0W5010H-P2TEST",
                    "material_process": "GRINDING_SHAFT",
                    "simplified_views": True,
                    "archive_to_personal": False,
                },
            )
            self.assertEqual(r_ren.status_code, 200, r_ren.text)
            ren = r_ren.json()
            self.assertTrue(ren["audit"]["passed"], f"Render audit failed: {ren['audit']}")
            self.assertIn("dxf", ren["files"])
            self.assertIn("png", ren["files"])

            # Traceable original drawing SVG preview
            r_ref = c.get(f"/api/v3/reference-drawing/{top1['part_name']}")
            self.assertEqual(r_ref.status_code, 200, r_ref.text)
            self.assertIn("svg", r_ref.headers.get("content-type", "").lower())

            # Unified runtime telemetry works cleanly
            r_rt = c.get("/api/admin/runtime")
            self.assertEqual(r_rt.status_code, 200, r_rt.text)
            self.assertIn("active_slots", r_rt.json())
            print(
                f"[Phase2 WebApp OK] engines role-gate=OK, maintenance=503, "
                f"V3 E2E render=PASS ({ren['audit']['paper_scale_label']}), ref-svg=200"
            )


if __name__ == "__main__":
    unittest.main()
