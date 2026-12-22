"""Comprehensive unit & concurrency tests for V5.6 M1/M2/M3 backend features:
- Default COMPANY_ONLY reference source mode & 3-way preference switching
- Explicit Save-to-Reference-DB with Latest-Only Upsert (no infinite stacking)
- Role guard (only ADMIN can save directly to company DB; ENGINEER gets 403)
- 80+ user async render queue, strict per-account 1-job concurrency lock (409),
  instant render cache hit (0 queue slot), and non-recommending auto render history
- Archive/Lab route admin-only guards (/tolerance-audit-v2, /tolerance-inspector, /convergence)
"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi import HTTPException

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _make_user(uid: str, *, is_admin: bool = False):
    return SimpleNamespace(
        id=uid,
        display_name=f"User {uid}",
        email=f"{uid}@forcecon.com.tw",
        role="ADMIN" if is_admin else "ENGINEER",
        is_admin=is_admin,
    )


def test_m1_profile_defaults_and_latest_only_upsert(tmp_path):
    from drawing_v3_aag.engine.personalization_store import V3PersonalizationStore

    store = V3PersonalizationStore(tmp_path / "personal.db")

    # 1. Default reference_source_mode MUST be COMPANY_ONLY
    prof = store.get_profile("eng_1")
    assert prof["reference_source_mode"] == "COMPANY_ONLY"
    assert prof["default_render_theme"] == "dark"
    assert prof["auto_load_render_history"] is True

    # Switch preference to BOTH & verify persistence
    prof2 = store.update_profile("eng_1", reference_source_mode="BOTH", default_render_theme="light")
    assert prof2["reference_source_mode"] == "BOTH"
    assert prof2["default_render_theme"] == "light"

    # 2. Latest-Only Upsert: saving the same part 3 times leaves ONLY 1 active snapshot!
    sig = {
        "part_family": "IMPELLER_BLADE",
        "sorted_bbox_mm": [18.0, 111.0, 111.0],
        "role_histogram": {"REVOLVED_ENVELOPE_OD": 1, "ANNULAR_INNER_DIAMETER": 2},
        "diameters_mm": [111.4, 38.6, 24.0],
    }
    s1 = store.save_drawing_snapshot(
        profile_id="eng_1",
        part_name="BLADE-AC08_1",
        part_family="IMPELLER_BLADE",
        material_process="PBT+30%GF",
        structural_signature=sig,
        selections=[{"intent_id": "i1", "nominal_value": 111.4}],
        model_id="1AC085000H_batch",
        part_id="BLADE-AC08_1",
        target_db="personal",
    )
    assert s1["superseded_count"] == 0

    s2 = store.save_drawing_snapshot(
        profile_id="eng_1",
        part_name="BLADE-AC08_1",
        part_family="IMPELLER_BLADE",
        material_process="PBT+30%GF",
        structural_signature=sig,
        selections=[{"intent_id": "i1", "nominal_value": 111.4}, {"intent_id": "i2", "nominal_value": 24.0}],
        model_id="1AC085000H_batch",
        part_id="BLADE-AC08_1",
        target_db="personal",
    )
    assert s2["superseded_count"] == 1

    s3 = store.save_drawing_snapshot(
        profile_id="eng_1",
        part_name="BLADE-AC08-R02",
        part_family="IMPELLER_BLADE",
        material_process="PBT+30%GF",
        structural_signature=sig,
        selections=[{"intent_id": "i1", "nominal_value": 111.4}, {"intent_id": "i2", "nominal_value": 24.0}, {"intent_id": "i3", "nominal_value": 38.6}],
        model_id="1AC085000H_batch",
        part_id="BLADE-AC08-R02",
        target_db="personal",
    )
    assert s3["superseded_count"] == 1

    active = store.list_active_snapshots(profile_id="eng_1", target_db="personal")
    assert len(active) == 1
    assert active[0]["snapshot_id"] == s3["snapshot_id"]
    assert active[0]["dimension_count"] == 3

    # Similar drawing lookup returns ONLY the latest active snapshot
    sim_matches = store.find_similar_drawings(sig, profile_id="eng_1", min_similarity=0.7)
    assert len(sim_matches) == 1
    assert sim_matches[0]["snapshot_id"] == s3["snapshot_id"]

    # Deleting snapshot deactivates it cleanly
    assert store.delete_snapshot(s3["snapshot_id"], "eng_1") is True
    assert store.list_active_snapshots(profile_id="eng_1", target_db="personal") == []


def test_m2_render_history_non_recommending_and_auto_prune(tmp_path):
    from drawing_v3_aag.engine.personalization_store import V3PersonalizationStore

    store = V3PersonalizationStore(tmp_path / "personal.db")

    # Save 12 unpinned renders -> max_unpinned_per_part=10 prunes oldest 2
    pruned_all = []
    last_hid = ""
    for idx in range(12):
        item, pruned = store.save_render_history(
            profile_id="eng_2",
            model_id="m_01",
            part_id="p_01",
            part_name="PART_01",
            render_id=f"r_{idx:02d}",
            render_cache_key=f"ckey_{idx:02d}",
            engine_version="5.5.0",
            render_theme="dark",
            paper_scale_label="1:1",
            dimension_count=10 + idx,
            gates_passed_count=14,
            gates_total=14,
            material_process="SGCC",
            reference_drawing_file="",
            output_dir_rel=f"m_01/_users/eng_2/_v3_renders/r_{idx:02d}",
            result_payload={"success": True, "render_id": f"r_{idx:02d}"},
            request_payload={"selections": [{"intent_id": "x"}]},
            max_unpinned_per_part=10,
        )
        pruned_all.extend(pruned)
        last_hid = item["history_id"]

    assert len(pruned_all) == 2
    hist = store.list_render_history(profile_id="eng_2", model_id="m_01", part_id="p_01")
    assert len(hist) == 10

    # Render history MUST NOT appear in reference snapshots
    assert store.list_active_snapshots(profile_id="eng_2") == []

    # Cache hit lookup
    hit = store.find_cached_render(profile_id="eng_2", model_id="m_01", part_id="p_01", render_cache_key="ckey_11")
    assert hit is not None and hit["history_id"] == last_hid

    # Batch delete works
    cnt, dirs = store.batch_delete_render_history([hist[0]["history_id"], hist[1]["history_id"]], "eng_2")
    assert cnt == 2 and len(dirs) == 2


def test_m2_async_queue_per_account_lock_and_cache_hit(tmp_path):
    from drawing_v3_aag.engine.personalization_store import V3PersonalizationStore
    from web_app.backend import v3_aag_api

    class _FakeLimiter:
        def __init__(self, cap: int = 1):
            self._sem = threading.Semaphore(cap)

        def acquire(self, _cap_fn, blocking: bool = True):
            self._sem.acquire(blocking=blocking)

        def release(self):
            self._sem.release()

    stp = tmp_path / "dummy.stp"
    stp.write_text("ISO-10303-21;", encoding="utf-8")
    out_root = tmp_path / "output"
    out_root.mkdir()
    store = V3PersonalizationStore(tmp_path / "personal.db")

    gate_event = threading.Event()
    render_calls = []

    class _FakeSvc:
        def __init__(self):
            self.store = store

        def render_and_optionally_archive(self, stp_path, selections, out_dir, **kwargs):
            render_calls.append(kwargs.get("profile_id"))
            gate_event.wait(timeout=5.0)
            (Path(out_dir) / "v3_multiview.dxf").write_text("0\nEOF\n", encoding="utf-8")
            (Path(out_dir) / "v3_multiview.svg").write_text("<svg/>", encoding="utf-8")
            return {
                "success": True,
                "render_theme": "dark",
                "rendered_views": ["front"],
                "paper_scale": 1.0,
                "paper_scale_label": "1:1",
                "layout_strategy": "ISO_3RD_ANGLE_CROSS",
                "audit": {"passed": True, "gates_passed_count": 14, "gates_total": 14, "dimension_count": 1},
            }

    bridge = v3_aag_api.V3RuntimeBridge(
        output_root=out_root,
        models_root=tmp_path,
        analysis_slots=_FakeLimiter(2),
        annotation_slots=_FakeLimiter(1),  # 1 worker slot so user B queues behind user A!
        analysis_capacity_fn=lambda: 2,
        annotation_capacity_fn=lambda: 1,
        reject_heavy_fn=lambda: None,
        assert_model_access_fn=lambda _u, _m: None,
        resolve_step_fn=lambda _m, _p: stp,
    )

    u_a = _make_user("u_a")
    u_b = _make_user("u_b")
    u_c = _make_user("u_c")
    body = {
        "model_id": "m1",
        "part_id": "p1",
        "part_name": "P1",
        "selections": [{"intent_id": "i1", "view": "front", "side": "top"}],
    }

    with mock.patch.object(v3_aag_api, "_bridge", bridge), mock.patch.object(
        v3_aag_api, "get_v3_service", return_value=_FakeSvc()
    ):
        v3_aag_api._v3_render_jobs.clear()
        v3_aag_api._v3_active_jobs.clear()

        # User A submits Job 1 -> starts processing
        r1 = v3_aag_api.submit_v3_render_job(body, current_user=u_a)
        assert r1["status"] in ("queued", "processing")
        assert r1["cache_hit"] is False

        # Give worker thread a moment to enter processing
        time.sleep(0.15)
        st1 = asyncio.run(v3_aag_api.get_v3_render_job_status(r1["job_id"], current_user=u_a))
        assert st1["status"] in ("queued", "processing"), f"Unexpected job1 state: {st1}"

        # User A tries a 2nd concurrent render -> MUST be rejected with 409!
        with pytest.raises(HTTPException) as exc_info:
            v3_aag_api.submit_v3_render_job(body, current_user=u_a)
        assert exc_info.value.status_code == 409
        assert exc_info.value.detail["code"] == "ACTIVE_RENDER_EXISTS"

        # User B and User C submit while slot=1 is occupied -> MUST queue with positions 1 and 2!
        r_b = v3_aag_api.submit_v3_render_job(body, current_user=u_b)
        r_c = v3_aag_api.submit_v3_render_job(body, current_user=u_c)
        assert r_b["status"] == "queued" and r_b["queue_position"] == 1
        assert r_c["status"] == "queued" and r_c["queue_position"] == 2 and r_c["queue_length"] == 2

        # Release gate -> all 3 finish cleanly
        gate_event.set()
        for jid, usr in ((r1["job_id"], u_a), (r_b["job_id"], u_b), (r_c["job_id"], u_c)):
            for _ in range(80):
                st = asyncio.run(v3_aag_api.get_v3_render_job_status(jid, current_user=usr))
                if st["status"] == "completed":
                    break
                time.sleep(0.05)
            assert st["status"] == "completed"
        assert len(render_calls) == 3

        # User A submits identical request again -> MUST hit cache instantly (0 new render_calls!)
        r_cached = v3_aag_api.submit_v3_render_job(body, current_user=u_a)
        assert r_cached["status"] == "completed"
        assert r_cached["cache_hit"] is True
        assert r_cached["queue_position"] == 0
        assert len(render_calls) == 3


def test_m3_admin_only_guards_and_company_save_rbac():
    from web_app.backend.account_api import is_admin_only_path
    from web_app.backend import v3_aag_api

    # Archive & convergence paths MUST be strictly ADMIN-only
    for path in (
        "/tolerance-audit-v2.html",
        "/tolerance-inspector.html",
        "/convergence",
        "/convergence/",
        "/v5-convergence-monitor.html",
        "/api/v4/convergence/state",
    ):
        assert is_admin_only_path(path) is True, f"Path must be admin-only: {path}"

    # Regular ENGINEER trying to save to target_db='company' MUST get 403
    eng = _make_user("eng_x", is_admin=False)
    with pytest.raises(HTTPException) as exc:
        v3_aag_api.save_to_reference_db(
            {"model_id": "m1", "part_id": "p1", "target_db": "company", "selections": [{"intent_id": "i1"}]},
            current_user=eng,
        )
    assert exc.value.status_code == 403
