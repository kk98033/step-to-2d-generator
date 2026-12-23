"""V5.8.4 Personal/Customer Snapshot 100% Faithful Imitation & Zero-Regression Tests."""
from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path

import pytest

from drawing_v3_aag.engine.personalization_store import V3PersonalizationStore as PersonalizationStore


def _simulate_new_compute_applied_snapshot_state(
    sd: dict,
    analysis_res: dict,
    *,
    prev_surface_zones: list[dict] | None = None,
) -> dict:
    """Exact Python mirror of frontend computeAppliedSnapshotState() in V3AagWorkbenchPanel.tsx."""
    all_intents = list(analysis_res.get("intents") or [])
    intent_map = {i["intent_id"]: i for i in all_intents}
    available_ids = set(intent_map.keys())
    used_ids: set[str] = set()
    views_to_enable: set[str] = set()
    explicit_multi_views: set[str] = set()
    mapped_sels: list[dict] = []

    def max_ext(bbox):
        return max((abs(float(v)) for v in (bbox or [])), default=0.0)

    target_max = max_ext((analysis_res.get("structural_signature") or {}).get("sorted_bbox_mm")) or max_ext(
        (analysis_res.get("aag_summary") or {}).get("size")
    )
    source_max = float(sd.get("part_max_extent_mm") or 0.0) or max_ext(
        (sd.get("structural_signature") or {}).get("sorted_bbox_mm")
    )
    sim = float(sd.get("similarity") or 0.0)
    is_exact_geom = sim >= 0.96
    saved_views = [str(v).lower() for v in (sd.get("enabled_views") or []) if str(v).strip()]
    saved_views_set = set(saved_views)

    exact_id_count = 0
    by_role_count = 0

    for sel in sd.get("selections") or []:
        target_id = None
        if sel.get("intent_id") and sel["intent_id"] in available_ids and sel["intent_id"] not in used_ids:
            target_id = sel["intent_id"]
            exact_id_count += 1
        elif sel.get("measurement_role"):
            role_pool = [
                x for x in all_intents if x["intent_id"] not in used_ids and x.get("measurement_role") == sel["measurement_role"]
            ]
            typed_pool = (
                [x for x in role_pool if x.get("dim_type") == sel.get("dim_type")]
                if sel.get("dim_type") and any(x.get("dim_type") == sel.get("dim_type") for x in role_pool)
                else role_pool
            )
            if typed_pool:
                sel_nom = float(sel["nominal_value"]) if sel.get("nominal_value") is not None else None
                sel_ratio = (
                    float(sel["nominal_ratio"])
                    if sel.get("nominal_ratio") is not None
                    else (sel_nom / source_max if (sel_nom is not None and source_max > 1e-6) else None)
                )
                sel_view = (
                    str(sel["views"][0]).lower()
                    if isinstance(sel.get("views"), list) and sel["views"]
                    else (str(sel.get("view") or "").lower())
                )
                best_cand = typed_pool[0]
                best_score = -1e9
                for cand in typed_pool:
                    score = 0.0
                    cand_nom = float(cand["nominal_value"]) if cand.get("nominal_value") is not None else None
                    if sel_ratio is not None and cand_nom is not None and target_max > 1e-6:
                        cand_ratio = cand_nom / target_max
                        ratio_err = abs(cand_ratio - sel_ratio) / max(0.12, sel_ratio)
                        score += 0.5 * (1.0 - min(1.0, ratio_err))
                    if sel_nom is not None and cand_nom is not None:
                        raw_err = abs(cand_nom - sel_nom) / max(5.0, abs(sel_nom))
                        score += 0.2 * (1.0 - min(1.0, raw_err))
                    if sel_view:
                        cand_avail = [str(v).lower() for v in (cand.get("available_views") or cand.get("supported_views") or ["front"])]
                        if sel_view in cand_avail:
                            score += 0.2
                        if str(cand.get("preferred_view") or "").lower() == sel_view:
                            score += 0.05
                    if (cand.get("verification") or {}).get("status") == "AUTO_VERIFIED":
                        score += 0.05
                    if score > best_score:
                        best_score = score
                        best_cand = cand
                target_id = best_cand["intent_id"]
                by_role_count += 1

        if target_id:
            used_ids.add(target_id)
            intent = intent_map[target_id]
            avail = list(intent.get("available_views") or intent.get("supported_views") or ["front"])
            raw_views = sel.get("views") if (isinstance(sel.get("views"), list) and sel["views"]) else ([sel["view"]] if sel.get("view") else [])
            valid_views = [v for v in raw_views if v in avail]
            is_explicit_multi = len(valid_views) >= 2
            in_saved_valid = [v for v in valid_views if v in saved_views_set] if (saved_views_set and not is_explicit_multi) else valid_views
            in_saved_avail = [v for v in avail if v in saved_views_set] if saved_views_set else []
            resolved_views = (
                in_saved_valid
                if in_saved_valid
                else ([in_saved_avail[0]] if in_saved_avail else (valid_views or [intent.get("preferred_view") or avail[0]]))
            )
            for v in resolved_views:
                views_to_enable.add(v)
                if is_explicit_multi:
                    explicit_multi_views.add(v)
            mapped_sels.append({
                "intent_id": target_id,
                "view": resolved_views[0],
                "views": resolved_views,
                "side": sel.get("side") or intent.get("default_side"),
                "fit_function": sel.get("fit_function") or "AUTO",
                "tolerance_config": sel.get("tolerance_config"),
            })

    if saved_views:
        final_views = list(dict.fromkeys([*saved_views, *sorted(explicit_multi_views)]))
    elif views_to_enable:
        final_views = list(dict.fromkeys(views_to_enable))
    else:
        final_views = ["front", "right", "top"]

    return {
        "selections": mapped_sels,
        "enabled_views": final_views,
        "drawing_notes": [str(n).strip() for n in (sd.get("drawing_notes") or []) if str(n).strip()],
        "surface_zones": list(sd.get("surface_zones") or []) if (is_exact_geom and sd.get("surface_zones")) else list(prev_surface_zones or []),
        "material_process": sd.get("material_process") or "UNSPECIFIED",
        "exact_id_count": exact_id_count,
        "by_role_count": by_role_count,
    }


def test_legacy_sqlite_migration_adds_snapshot_meta_json(tmp_path: Path):
    """Existing VM108/local DBs without snapshot_meta_json must migrate seamlessly without data loss."""
    db_path = tmp_path / "legacy_personal.db"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE v3_drawing_snapshots (
                snapshot_id TEXT PRIMARY KEY,
                profile_id TEXT NOT NULL,
                customer_id TEXT,
                part_name TEXT NOT NULL,
                part_family TEXT NOT NULL,
                material_process TEXT NOT NULL,
                structural_signature_json TEXT NOT NULL,
                selections_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO v3_drawing_snapshots VALUES (
                'snap_old_1', 'eng1', NULL, 'OLD_FAN', 'IMPELLER_BLADE', 'INJECTION_PLASTIC',
                '{"part_family":"IMPELLER_BLADE","sorted_bbox_mm":[20,80,80]}',
                '[{"intent_id":"d1","view":"front"}]',
                '2026-12-01T00:00:00Z'
            )
            """
        )
    store = PersonalizationStore(db_path)
    hits = store.find_similar_drawings(
        {"part_family": "IMPELLER_BLADE", "sorted_bbox_mm": [20, 80, 80]},
        profile_id="eng1",
        min_similarity=0.72,
    )
    assert len(hits) == 1
    assert hits[0]["snapshot_id"] == "snap_old_1"
    assert hits[0]["enabled_views"] == []
    assert hits[0]["drawing_notes"] == []


def test_snapshot_meta_roundtrip_and_cross_model_nearest_neighbor(tmp_path: Path):
    """Verify full metadata round-trip AND relative-scale nearest-neighbor role matching."""
    store = PersonalizationStore(tmp_path / "v58_snap.db")
    sig_a = {
        "part_family": "IMPELLER_BLADE",
        "sorted_bbox_mm": [21.4, 80.0, 80.0],
        "role_histogram": {"CYLINDER_DIAMETER": 2, "OVERALL_HEIGHT": 1},
        "diameters_mm": [3.0, 38.6],
    }
    sels_a = [
        {
            "intent_id": "hub_od_a",
            "measurement_role": "CYLINDER_DIAMETER",
            "dim_type": "DIAMETER",
            "nominal_value": 38.6,
            "nominal_ratio": 38.6 / 80.0,
            "view": "front",
            "views": ["front"],
            "tolerance_config": {"mode": "CUSTOM_SYMMETRIC", "dev": 0.03},
        },
        {
            "intent_id": "bore_id_a",
            "measurement_role": "CYLINDER_DIAMETER",
            "dim_type": "DIAMETER",
            "nominal_value": 3.0,
            "nominal_ratio": 3.0 / 80.0,
            "view": "section",
            "views": ["section"],
            "tolerance_config": {"mode": "CUSTOM_LIMITS", "upper_dev": 0.02, "lower_dev": 0.0},
        },
    ]
    meta_a = {
        "enabled_views": ["front", "section"],
        "include_section": True,
        "drawing_notes": ["1. [個人規範] 關鍵孔徑 ±0.03", "2. 全檢動平衡"],
        "surface_zones": [{"zone_id": "sz_1", "zone_type": "PAINT_COATING", "label": "烤漆區", "view_type": "front", "face_ids": ["F1"], "enabled": True}],
        "part_max_extent_mm": 80.0,
    }
    store.save_drawing_snapshot(
        profile_id="eng1",
        part_name="FAN_A",
        part_family="IMPELLER_BLADE",
        material_process="INJECTION_PLASTIC",
        structural_signature=sig_a,
        selections=sels_a,
        target_db="personal",
        snapshot_meta=meta_a,
    )

    # Target Model B intentionally lists small bore FIRST and large hub SECOND to prove naive .find() would swap them!
    sig_b = {
        "part_family": "IMPELLER_BLADE",
        "sorted_bbox_mm": [22.0, 72.0, 72.0],
        "role_histogram": {"CYLINDER_DIAMETER": 2, "OVERALL_HEIGHT": 1},
        "diameters_mm": [3.0, 32.0],
    }
    hits_b = store.find_similar_drawings(sig_b, profile_id="eng1", min_similarity=0.72)
    assert len(hits_b) == 1
    sd = hits_b[0]
    assert sd["enabled_views"] == ["front", "section"]
    assert sd["drawing_notes"] == ["1. [個人規範] 關鍵孔徑 ±0.03", "2. 全檢動平衡"]
    assert len(sd["surface_zones"]) == 1

    analysis_b = {
        "structural_signature": sig_b,
        "intents": [
            {
                "intent_id": "bore_id_b",
                "measurement_role": "CYLINDER_DIAMETER",
                "dim_type": "DIAMETER",
                "nominal_value": 3.0,
                "available_views": ["front", "section"],
                "preferred_view": "section",
                "verification": {"status": "AUTO_VERIFIED"},
            },
            {
                "intent_id": "hub_od_b",
                "measurement_role": "CYLINDER_DIAMETER",
                "dim_type": "DIAMETER",
                "nominal_value": 32.0,
                "available_views": ["front", "section"],
                "preferred_view": "front",
                "verification": {"status": "AUTO_VERIFIED"},
            },
        ],
    }
    applied = _simulate_new_compute_applied_snapshot_state(sd, analysis_b, prev_surface_zones=[])
    assert applied["enabled_views"] == ["front", "section"]
    assert applied["drawing_notes"] == ["1. [個人規範] 關鍵孔徑 ±0.03", "2. 全檢動平衡"]
    # Cross-model sim < 0.96 must NOT blindly transplant Model A's paint zone onto Model B!
    if sd["similarity"] < 0.96:
        assert applied["surface_zones"] == []
    # Nearest-neighbor matcher MUST map hub_od_a (Ø38.6 ±0.03) -> hub_od_b (Ø32.0) and bore_id_a (Ø3.0 +0.02/0) -> bore_id_b (Ø3.0)!
    by_id = {s["intent_id"]: s for s in applied["selections"]}
    assert by_id["hub_od_b"]["tolerance_config"] == {"mode": "CUSTOM_SYMMETRIC", "dev": 0.03}
    assert by_id["bore_id_b"]["tolerance_config"] == {"mode": "CUSTOM_LIMITS", "upper_dev": 0.02, "lower_dev": 0.0}


def test_real_step_same_model_100pct_imitation_and_company_zero_regression():
    """End-to-end real STEP verification on 1AC085000H + 1AL0W5000H + COMPANY_ONLY zero-regression check."""
    repo = Path(__file__).resolve().parents[2]
    sandbox = repo / "web_app" / "backend" / "data" / "exp_v4_sandbox"
    out_root = sandbox / "output"
    hist_db = sandbox / "v5_historical_tolerances.db"
    stp_a = out_root / "CAT01_AxialFan_Tested_1AC085000H-R01_a2171af7_batch" / "_parts" / "_full_assembly.stp"
    stp_b = out_root / "CAT01_AxialFan_Unseen_1AL0W5000H-R03_ea9ab394_batch" / "_parts" / "_full_assembly.stp"
    if not (stp_a.is_file() and stp_b.is_file() and hist_db.is_file()):
        pytest.skip("Local Forcecon sandbox STEP/DB fixtures not present")

    from drawing_v3_aag import V3EngineService

    with tempfile.TemporaryDirectory(prefix="test_v58_snap_") as tmp:
        tmp_path = Path(tmp)
        svc = V3EngineService(tmp_path / "runs", personal_db_path=tmp_path / "personal.db", historical_db_path=hist_db)

        # 0) Baseline COMPANY_ONLY retrieval BEFORE saving any personal snapshot
        base_comp = svc.load_and_analyse(stp_a, profile_id="eng_test", reference_source_mode="COMPANY_ONLY", force_refresh=True)
        base_comp_top = next((s for s in base_comp["similar_drawings"] if s.get("source_type") == "COMPANY_HISTORICAL"), None)
        assert base_comp_top is not None
        base_comp_file = base_comp_top["drawing_file"]
        base_comp_sim = base_comp_top["similarity"]

        # 1) Save distinctive personal drawing (6 dims, 2 views ['front','section'], custom tolerances & notes)
        svc.store.update_profile("eng_test", reference_source_mode="PERSONAL_ONLY")
        an_a = svc.load_and_analyse(stp_a, profile_id="eng_test", reference_source_mode="PERSONAL_ONLY", force_refresh=True)
        verified = [i for i in an_a["intents"] if (i.get("verification") or {}).get("status") == "AUTO_VERIFIED"]
        picked = []
        seen_roles = set()
        for it in verified:
            r = it.get("measurement_role") or ""
            if r in seen_roles and len(picked) < 5:
                continue
            seen_roles.add(r)
            avail = it.get("available_views") or ["front"]
            v = "section" if ("section" in avail and len(picked) % 2 == 1) else ("front" if "front" in avail else avail[0])
            tol = (
                {"mode": "CUSTOM_SYMMETRIC", "dev": 0.03, "upper_dev": 0.03, "lower_dev": -0.03}
                if len(picked) % 2 == 0
                else {"mode": "CUSTOM_LIMITS", "upper_dev": 0.02, "lower_dev": 0.0}
            )
            picked.append({
                "intent_id": it["intent_id"],
                "view": v,
                "views": [v],
                "side": it.get("default_side") or "top",
                "fit_function": "CUSTOM",
                "tolerance_config": tol,
            })
            if len(picked) >= 6:
                break

        orig_views = ["front", "section"]
        orig_notes = ["1. [個人規範] 關鍵孔徑與外徑公差 ±0.03 管控", "2. [個人規範] 出貨前全檢同軸度"]
        out_orig = tmp_path / "r_orig"
        res_orig = svc.render_and_optionally_archive(
            stp_a,
            picked,
            out_orig,
            part_name="1AC085000H_PERSONAL",
            profile_id="eng_test",
            material_process="INJECTION_PLASTIC",
            drawing_notes=orig_notes,
            include_section=True,
            enabled_views=orig_views,
            render_theme="dark",
            archive_to_personal=False,
        )
        svc.save_drawing_to_reference_db(
            stp_a,
            picked,
            part_name="1AC085000H_PERSONAL",
            model_id="M_A",
            part_id="__full__",
            profile_id="eng_test",
            target_db="personal",
            material_process="INJECTION_PLASTIC",
            render_id="r_orig",
            enabled_views=orig_views,
            include_section=True,
            drawing_notes=orig_notes,
        )

        # 2) Re-open SAME model under PERSONAL_ONLY -> MUST match 100% across dims, views, notes, scale & QA!
        an_a2 = svc.load_and_analyse(stp_a, profile_id="eng_test", reference_source_mode="PERSONAL_ONLY", force_refresh=True)
        top_p = next((s for s in an_a2["similar_drawings"] if s.get("source_type") == "PERSONAL_SNAPSHOT"), None)
        assert top_p is not None
        assert top_p["similarity"] == 1.0
        applied_a = _simulate_new_compute_applied_snapshot_state(top_p, an_a2)
        assert applied_a["exact_id_count"] == 6
        assert applied_a["enabled_views"] == ["front", "section"]
        assert applied_a["drawing_notes"] == orig_notes
        assert [s["tolerance_config"] for s in applied_a["selections"]] == [s["tolerance_config"] for s in picked]

        out_imit = tmp_path / "r_imit"
        res_imit = svc.render_and_optionally_archive(
            stp_a,
            applied_a["selections"],
            out_imit,
            part_name="1AC085000H_PERSONAL",
            profile_id="eng_test",
            material_process=applied_a["material_process"],
            drawing_notes=applied_a["drawing_notes"],
            include_section=("section" in applied_a["enabled_views"]),
            enabled_views=applied_a["enabled_views"],
            render_theme="dark",
            archive_to_personal=False,
        )
        assert res_imit["rendered_views"] == res_orig["rendered_views"]
        assert res_imit["paper_scale_label"] == res_orig["paper_scale_label"]
        assert (res_imit["audit"] or {}).get("dimension_count") == (res_orig["audit"] or {}).get("dimension_count")
        assert (res_imit["audit"] or {}).get("passed") is True

        # 3) Cross-model 1AL0W5000H under PERSONAL_ONLY -> exact 2 views + notes + 6/6 tolerances!
        an_b = svc.load_and_analyse(stp_b, profile_id="eng_test", reference_source_mode="PERSONAL_ONLY", force_refresh=True)
        top_pb = next((s for s in an_b["similar_drawings"] if s.get("source_type") == "PERSONAL_SNAPSHOT"), None)
        assert top_pb is not None and top_pb["similarity"] >= 0.85
        applied_b = _simulate_new_compute_applied_snapshot_state(top_pb, an_b)
        assert len(applied_b["selections"]) == 6
        assert applied_b["enabled_views"] == ["front", "section"]
        assert applied_b["drawing_notes"] == orig_notes

        # 4) ZERO-REGRESSION CHECK: COMPANY_ONLY MUST STILL rank identical Forcecon DXF #1 (while keeping personal inspectable in personal tab!)
        after_comp = svc.load_and_analyse(stp_a, profile_id="eng_test", reference_source_mode="COMPANY_ONLY", force_refresh=True)
        after_comp_top = next((s for s in after_comp["similar_drawings"] if s.get("source_type") == "COMPANY_HISTORICAL"), None)
        assert after_comp_top is not None
        assert after_comp["similar_drawings"][0]["source_type"] == "COMPANY_HISTORICAL"
        assert after_comp_top["drawing_file"] == base_comp_file
        assert after_comp_top["similarity"] == base_comp_sim
        assert any(s.get("source_type") == "PERSONAL_SNAPSHOT" for s in after_comp["similar_drawings"])


def test_v588_customer_classification_multiview_and_custom_name(tmp_path: Path):
    """Verify:
    1) Customer snapshot stays CUSTOMER_SNAPSHOT with '客戶：<name>' even when customer_id=None.
    2) Explicit per-feature multi-views (e.g. ['front', 'left', 'right']) survive both save & legacy apply.
    3) Custom display name round-trips while canonical_part_key stays anchored to part_id (Latest-Only Upsert).
    """
    from drawing_v3_aag import V3EngineService

    repo = Path(__file__).resolve().parents[2]
    stp_a = (
        repo
        / "web_app"
        / "backend"
        / "data"
        / "exp_v4_sandbox"
        / "output"
        / "CAT01_AxialFan_Tested_1AC085000H-R01_a2171af7_batch"
        / "_parts"
        / "_full_assembly.stp"
    )
    if not stp_a.is_file():
        pytest.skip("Local Forcecon sandbox STEP fixture unavailable")

    svc = V3EngineService(
        tmp_path / "runs",
        personal_db_path=tmp_path / "v588_cust.db",
        historical_db_path=tmp_path / "empty_hist.db",
    )
    cust = svc.store.create_customer("test_client_A", profile_id="eng_c")
    an = svc.load_and_analyse(stp_a, profile_id="eng_c", reference_source_mode="PERSONAL_ONLY", force_refresh=True)
    multi_intent = next(
        (i for i in an["intents"] if len(i.get("available_views") or i.get("supported_views") or []) >= 3),
        an["intents"][0],
    )
    avail = list(multi_intent.get("available_views") or multi_intent.get("supported_views") or ["front", "left", "right"])
    chosen_views = avail[:3]

    # Save with custom display name AND intentionally omit extra views from enabled_views to verify backend union
    saved = svc.save_drawing_to_reference_db(
        stp_a,
        [
            {
                "intent_id": multi_intent["intent_id"],
                "view": chosen_views[0],
                "views": chosen_views,
                "fit_function": "AUTO",
            }
        ],
        part_name="我的自訂軸心標準圖_v1",
        model_id="M_CUST_1",
        part_id="SHAFT-2AC085010H_1",
        profile_id="eng_c",
        target_db="customer",
        customer_id=cust["customer_id"],
        enabled_views=[chosen_views[0]],
    )
    assert saved["target_db"] == "customer"
    assert saved["customer_id"] == cust["customer_id"]
    assert saved["part_name"] == "我的自訂軸心標準圖_v1"

    # Re-analyse with customer_id=None ("通用") -> MUST still classify as CUSTOMER_SNAPSHOT (NOT PERSONAL_SNAPSHOT!)
    an_generic = svc.load_and_analyse(
        stp_a,
        profile_id="eng_c",
        customer_id=None,
        reference_source_mode="BOTH",
        force_refresh=True,
    )
    cust_hits = [s for s in an_generic["similar_drawings"] if s.get("source_type") == "CUSTOMER_SNAPSHOT"]
    pers_hits = [s for s in an_generic["similar_drawings"] if s.get("source_type") == "PERSONAL_SNAPSHOT"]
    assert len(cust_hits) == 1
    assert len(pers_hits) == 0
    c_hit = cust_hits[0]
    assert c_hit["part_name"] == "我的自訂軸心標準圖_v1"
    assert c_hit["source_label"] == "客戶：test_client_A"
    assert c_hit["customer_id"] == cust["customer_id"]
    assert c_hit["is_current_customer_match"] is False
    # Backend automatically preserved explicit multi-views in enabled_views!
    for v in chosen_views:
        assert v in c_hit["enabled_views"]

    # Also verify legacy snapshot apply (where snapshot_meta.enabled_views only had [chosen_views[0]]!)
    legacy_sd = {**c_hit, "enabled_views": [chosen_views[0]]}
    applied = _simulate_new_compute_applied_snapshot_state(legacy_sd, an_generic)
    assert applied["selections"][0]["views"] == chosen_views
    for v in chosen_views:
        assert v in applied["enabled_views"]

    # Saving again with a NEW custom name for the same part_id replaces previous (Latest-Only Upsert)
    saved2 = svc.save_drawing_to_reference_db(
        stp_a,
        [{"intent_id": multi_intent["intent_id"], "view": chosen_views[0], "views": chosen_views, "fit_function": "AUTO"}],
        part_name="我的自訂軸心標準圖_v2",
        model_id="M_CUST_1",
        part_id="SHAFT-2AC085010H_1",
        profile_id="eng_c",
        target_db="customer",
        customer_id=cust["customer_id"],
        enabled_views=chosen_views,
    )
    assert saved2["superseded_snapshots"] == 1
    assert saved2["part_name"] == "我的自訂軸心標準圖_v2"
