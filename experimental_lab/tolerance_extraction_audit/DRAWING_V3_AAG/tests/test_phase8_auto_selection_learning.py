"""Phase 8 Verification: Historical-Prior + Engineer/Customer Bayesian Auto-Selection Learning."""

from __future__ import annotations

import tempfile
from pathlib import Path

from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.engine.v3_main import (
    V3EngineService,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
SHAFT_STEP = REPO_ROOT / "auto_2d_drawing/output/1AL0W5000H-R03_batch/_parts/2AL0W5010H-R01_1.stp"
CASING_STEP = REPO_ROOT / "auto_2d_drawing/output/BLADE_ASSY-1AC085000H-R01_37f6697b_batch/_parts/MOTOR_CASING-2AC084010H_1.stp"


def test_cold_start_learns_from_historical_db_priors():
    """A brand-new engineer with 0 drawings gets auto-selections driven by Forcecon historical priors."""
    assert SHAFT_STEP.is_file(), f"Missing {SHAFT_STEP}"
    with tempfile.TemporaryDirectory() as td:
        svc = V3EngineService(Path(td))
        an = svc.load_and_analyse(SHAFT_STEP, profile_id="new_eng_0")
        assert an.get("historical_prior_roles", 0) >= 3, f"Expected real historical priors loaded, got {an.get('historical_prior_roles')}"
        auto_sel = [it for it in an["intents"] if it.get("default_selected")]
        assert len(auto_sel) >= 3, f"Expected >=3 historical auto-selected features, got {len(auto_sel)}"
        hist_backed = [
            it for it in auto_sel
            if (it.get("selection_reason") or {}).get("source") == "COMPANY_HISTORY"
        ]
        assert len(hist_backed) >= 2, f"Expected COMPANY_HISTORY badges on cold start, got {[it.get('selection_reason') for it in auto_sel]}"
        print(
            "[PASS] test_cold_start_learns_from_historical_db_priors:",
            [(it["measurement_role"], it["selection_reason"]["badge"]) for it in auto_sel[:5]],
        )


def test_personal_online_learning_and_shown_eq_1_bug_fixed():
    """After 1 drawing, kept items STAY auto-selected (fixing shown==1 bug); repeated uncheck teaches system to drop it."""
    assert SHAFT_STEP.is_file()
    with tempfile.TemporaryDirectory() as td:
        svc = V3EngineService(Path(td))
        pid = "eng_learn_1"
        an0 = svc.load_and_analyse(SHAFT_STEP, profile_id=pid)
        auto0 = [it for it in an0["intents"] if it.get("default_selected")]
        assert len(auto0) >= 2

        # Keep first role, explicitly drop last auto-selected role
        keep_item = auto0[0]
        drop_role = None
        for it in reversed(auto0):
            if it["measurement_role"] != keep_item["measurement_role"]:
                drop_role = it["measurement_role"]
                break
        assert drop_role is not None

        # Simulate Drawing #1: engineer keeps keep_item's role and unchecks drop_role
        sels_1 = [
            {"intent_id": it["intent_id"], "view": it["preferred_view"], "side": it["default_side"]}
            for it in auto0
            if it["measurement_role"] != drop_role
        ]
        svc.store.record_selection_habits(
            profile_id=pid,
            part_family=an0["classification"]["part_family"],
            shown_intents=an0["intents"],
            selected_items=sels_1,
        )

        # Immediately check Drawing #2 (shown == 1!): kept item MUST STILL be auto-selected!
        an1 = svc.load_and_analyse(SHAFT_STEP, profile_id=pid)
        by_id1 = {it["intent_id"]: it for it in an1["intents"]}
        kept_after_1 = by_id1[keep_item["intent_id"]]
        assert kept_after_1["default_selected"] is True, f"shown==1 bug regressed! {kept_after_1['selection_reason']}"
        assert kept_after_1["selection_reason"]["source"] == "PERSONAL_HABIT"
        assert "1/1" in kept_after_1["selection_reason"]["badge"]

        # Simulate 2 more drawings where engineer consistently unchecks drop_role (0/3)
        for _ in range(2):
            svc.store.record_selection_habits(
                profile_id=pid,
                part_family=an0["classification"]["part_family"],
                shown_intents=an0["intents"],
                selected_items=sels_1,
            )

        an3 = svc.load_and_analyse(SHAFT_STEP, profile_id=pid)
        dropped_items = [it for it in an3["intents"] if it["measurement_role"] == drop_role]
        assert all(not it["default_selected"] for it in dropped_items), (
            f"System failed to learn negative feedback for {drop_role}: {[it['selection_reason'] for it in dropped_items]}"
        )
        print(
            f"[PASS] test_personal_online_learning_and_shown_eq_1_bug_fixed "
            f"(kept={keep_item['measurement_role']} -> {kept_after_1['selection_reason']['badge']}, "
            f"unlearned={drop_role} -> auto_selected=False)"
        )


def test_customer_scoped_divergence_learning():
    """Same engineer learns different auto-selection habits for Customer A vs Customer B."""
    assert CASING_STEP.is_file(), f"Missing {CASING_STEP}"
    with tempfile.TemporaryDirectory() as td:
        svc = V3EngineService(Path(td))
        pid = "eng_cust"
        cust_a = svc.store.create_customer("Customer_Alpha", profile_id=pid)
        cust_b = svc.store.create_customer("Customer_Beta", profile_id=pid)

        an0 = svc.load_and_analyse(CASING_STEP, profile_id=pid)
        # Pick a feature NOT selected by default (or any distinct role) to diverge between A and B
        unchecked = [it for it in an0["intents"] if not it.get("default_selected")]
        target = unchecked[0] if unchecked else an0["intents"][-1]
        t_role = target["measurement_role"]
        fam = an0["classification"]["part_family"]

        # For Customer A: engineer selects target in 2 consecutive drawings
        for _ in range(2):
            svc.store.record_selection_habits(
                profile_id=pid,
                customer_id=cust_a["customer_id"],
                part_family=fam,
                shown_intents=an0["intents"],
                selected_items=[{"intent_id": target["intent_id"], "view": target["preferred_view"], "side": "BOTTOM"}],
            )
        # For Customer B: engineer NEVER selects target in 2 drawings
        other = next(it for it in an0["intents"] if it["measurement_role"] != t_role)
        for _ in range(2):
            svc.store.record_selection_habits(
                profile_id=pid,
                customer_id=cust_b["customer_id"],
                part_family=fam,
                shown_intents=an0["intents"],
                selected_items=[{"intent_id": other["intent_id"], "view": other["preferred_view"], "side": "TOP"}],
            )

        an_a = svc.load_and_analyse(CASING_STEP, profile_id=pid, customer_id=cust_a["customer_id"])
        an_b = svc.load_and_analyse(CASING_STEP, profile_id=pid, customer_id=cust_b["customer_id"])

        ta = next(it for it in an_a["intents"] if it["measurement_role"] == t_role)
        tb = next(it for it in an_b["intents"] if it["measurement_role"] == t_role)

        assert ta["default_selected"] is True, f"Customer A should auto-select {t_role}: {ta['selection_reason']}"
        assert ta["selection_reason"]["source"] == "CUSTOMER_HABIT"
        assert ta["default_side"] == "BOTTOM"
        assert tb["default_selected"] is False, f"Customer B should NOT auto-select {t_role}: {tb['selection_reason']}"
        print(
            f"[PASS] test_customer_scoped_divergence_learning "
            f"(role={t_role}: A={ta['selection_reason']['badge']} side={ta['default_side']}, "
            f"B=auto_selected:{tb['default_selected']})"
        )


if __name__ == "__main__":
    test_cold_start_learns_from_historical_db_priors()
    test_personal_online_learning_and_shown_eq_1_bug_fixed()
    test_customer_scoped_divergence_learning()
    print("ALL PHASE 8 AUTO-SELECTION LEARNING TESTS PASSED")
