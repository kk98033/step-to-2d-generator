"""Phase 5A verification tests for lightweight V3 Workbench FastAPI backend."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

V3_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = V3_ROOT.parents[2]
for p in (REPO_ROOT, V3_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from workbench_api.server import app


class TestPhase5WorkbenchAPI(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_end_to_end_api_flow(self):
        h = self.client.get("/api/v3/health")
        self.assertEqual(h.status_code, 200)
        self.assertEqual(h.json()["engine"], "DRAWING_V3_AAG")

        models_res = self.client.get("/api/v3/models")
        self.assertEqual(models_res.status_code, 200)
        models = models_res.json()["models"]
        self.assertGreaterEqual(len(models), 1)

        mid = "casing_ac" if any(m["model_id"] == "casing_ac" for m in models) else models[0]["model_id"]
        an = self.client.get(f"/api/v3/models/{mid}/analyse")
        self.assertEqual(an.status_code, 200)
        data = an.json()
        self.assertGreater(len(data["intents"]), 2)

        mesh = self.client.get(f"/api/v3/models/{mid}/mesh")
        self.assertEqual(mesh.status_code, 200)
        mdata = mesh.json()
        self.assertGreater(mdata["triangle_count"], 10)
        self.assertGreater(len(mdata["face_ranges"]), 3)

        # Direct 1-face measurement via API
        cyl_face = next((f["face_id"] for f in mdata["face_ranges"] if f["surface_type"] == "CYLINDER"), None)
        if cyl_face:
            mf = self.client.post(f"/api/v3/models/{mid}/measure-faces", json={"face_ids": [cyl_face]})
            self.assertEqual(mf.status_code, 200)
            self.assertGreaterEqual(len(mf.json()["intents"]), 1)

        # Tolerance recommendation via API
        rec = self.client.post(
            f"/api/v3/models/{mid}/recommend-tolerances",
            json={"material_process": "STAMPING_METAL", "include_company_cases": True},
        )
        self.assertEqual(rec.status_code, 200)
        self.assertGreater(len(rec.json()["recommendations"]), 2)

        # Render via API (without polluting personal DB)
        picked = [
            {"intent_id": it["intent_id"], "view": it["preferred_view"], "side": it["default_side"]}
            for it in data["intents"][:2]
        ]
        ren = self.client.post(
            f"/api/v3/models/{mid}/render",
            json={
                "material_process": "STAMPING_METAL",
                "include_section": False,
                "simplified_views": False,
                "archive_to_personal": False,
                "selections": picked,
            },
        )
        self.assertEqual(ren.status_code, 200)
        rdata = ren.json()
        self.assertTrue(rdata["success"], f"Render audit failed: {rdata.get('audit')}")
        png_res = self.client.get(rdata["urls"]["png"])
        self.assertEqual(png_res.status_code, 200)
        self.assertGreater(len(png_res.content), 2000)
        print(f"[Phase5A API OK] model={mid}, scale={rdata['paper_scale_label']}, png_bytes={len(png_res.content)}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
