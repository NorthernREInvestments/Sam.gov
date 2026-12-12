"""P2: eligibility, specialized-inspection HOLD, ranking prefs, $3k bid-ready."""

from __future__ import annotations

from types import SimpleNamespace

from m3.ops.readiness import evaluate_readiness
from m3.policy.qualification import (
    BID_READY_PRETAX_PROFIT_FLOOR_USD,
    RANK_PREFER_VALUE_HIGH_USD,
    RANK_PREFER_VALUE_USD,
)
from m3.research.disposition import RESULT_HOLD, RESULT_REJECT, RESULT_RETAIN, cheap_screen_item
from m3.research.eligibility_rank import (
    apply_stage_b,
    bid_ready_pretax_profit_ok,
    detect_ordinary_acceptance_only,
    detect_specialized_inspection,
    max_allowable_supplier_cost,
    potential_profitability,
    rank_opportunity,
    should_stop_spend,
)
from m3.research.workflow import STAGE_ON_HOLD, derive_workflow_stage


def test_profit_and_rank_thresholds_locked():
    assert float(BID_READY_PRETAX_PROFIT_FLOOR_USD) == 3000.0
    assert float(RANK_PREFER_VALUE_USD) == 20000.0
    assert float(RANK_PREFER_VALUE_HIGH_USD) == 50000.0


def test_specialized_inspection_hold_not_ordinary_acceptance():
    fat = detect_specialized_inspection("First Article Testing required before production")
    assert fat["hold"] is True
    assert fat["reason"] == "specialized_inspection_or_testing"

    ordinary = detect_specialized_inspection(
        "Inspection and acceptance at destination per FAR clause"
    )
    assert ordinary["hold"] is False
    assert detect_ordinary_acceptance_only(
        "Government acceptance and receiving inspection at destination"
    )


def test_cheap_screen_hold_for_specialized_inspection():
    row = cheap_screen_item(
        {
            "title": "Valve Assembly — Government Source Inspection Mandatory",
            "procurement_type": "Solicitation",
            "deadline_at": "2099-06-01T00:00:00+00:00",
            "set_aside": "Total Small Business Set-Aside (FAR 19.5)",
            "description_text": "GSI / government source inspection required",
        }
    )
    assert row["result"] == RESULT_HOLD
    assert row.get("stop_spend") is True

    good = cheap_screen_item(
        {
            "title": "16--PARTS KIT,GEARBOX",
            "procurement_type": "Combined Synopsis/Solicitation",
            "deadline_at": "2099-06-01T00:00:00+00:00",
            "set_aside": "Total Small Business Set-Aside (FAR 19.5)",
        }
    )
    assert good["result"] == RESULT_RETAIN


def test_ranking_prefers_50k_over_small_without_rejecting():
    low = rank_opportunity(value_amount=12_000, eligibility={"result": "retain"})
    mid = rank_opportunity(value_amount=25_000, eligibility={"result": "retain"})
    high = rank_opportunity(value_amount=60_000, eligibility={"result": "retain"})
    assert high["score"] > mid["score"] > low["score"]
    # Low value still ranks (preference only)
    assert low["score"] > 0


def test_max_allowable_supplier_cost_and_potential_profit():
    mac = max_allowable_supplier_cost(
        proposed_bid_value=50_000,
        freight=1_000,
        financing_fees=3_000,
        other_expenses=0,
    )
    assert mac["unknown"] is False
    # 50000 - 1000 - 3000 - 3000 target = 43000
    assert abs(float(mac["max_allowable_supplier_cost"]) - 43000.0) < 0.02

    pot = potential_profitability(
        proposed_or_estimated_value=50_000,
        estimated_landed_cost=40_000,
        estimated_freight=1_000,
        estimated_financing_fees=3_000,
    )
    assert pot["ok"] is True
    assert pot["go_requires_hard_3k"] is False
    assert pot["clears_bid_ready_floor_if_quoted"] is True


def test_bid_ready_shows_pretax_info_without_profit_gate():
    # Owner 2026-12-12: pretax/$3k is informational — does not block bid_ready.
    low = evaluate_readiness(
        product_verified=True,
        open_live=True,
        solicitation_complete=True,
        firm_quantities_verified=True,
        known_disqualifying_obligation=False,
        has_firm_supplier_quote=True,
        quote_expired=False,
        availability_confirmed=True,
        delivery_feasible=True,
        eligibility_verified=True,
        compliance_complete=True,
        bid_docs_complete=True,
        owner_approved_current_version=False,
        submitted=False,
        proposed_bid_value=20_000,
        landed_cost=18_500,
        financing_fees=1_000,
        owner_cash_required=0,
        committed_award_value=20_000,
        lender_eligibility_documented=True,
        financing_pathway_documented=True,
        owner_reviewed_binding_award_risk=True,
        bid_creates_binding_obligation_on_award=False,
        unresolved_financing_exposure=False,
    )
    assert low.get("profit_margin_gates_enforced") is False
    assert "pretax_profit_below_bid_ready_floor" not in (low.get("bid_readiness_gaps") or [])
    # Numbers still computed for owner review
    assert not bid_ready_pretax_profit_ok(
        low.get("economics", {}).get("projected_pre_tax_profit")
    ).get("ok")

    ok = evaluate_readiness(
        product_verified=True,
        open_live=True,
        solicitation_complete=True,
        firm_quantities_verified=True,
        known_disqualifying_obligation=False,
        has_firm_supplier_quote=True,
        quote_expired=False,
        availability_confirmed=True,
        delivery_feasible=True,
        eligibility_verified=True,
        compliance_complete=True,
        bid_docs_complete=True,
        owner_approved_current_version=False,
        submitted=False,
        proposed_bid_value=50_000,
        landed_cost=40_000,
        financing_fees=3_000,
        owner_cash_required=0,
        committed_award_value=50_000,
        lender_eligibility_documented=True,
        financing_pathway_documented=True,
        owner_reviewed_binding_award_risk=True,
        bid_creates_binding_obligation_on_award=False,
        unresolved_financing_exposure=False,
    )
    assert ok.get("bid_ready") is True
    assert (ok.get("bid_ready_pretax_profit") or {}).get("ok") is True


def test_apply_stage_b_sets_hold_and_stop_spend():
    opp = SimpleNamespace(
        title="NSN Widget with First Article Testing",
        display_title=None,
        set_aside="Total Small Business Set-Aside (FAR 19.5)",
        deadline_at="2099-06-01T00:00:00+00:00",
        readiness_stage="",
        status="saved",
        notes="",
        raw_evidence={"description_text": "First Article Test (FAT) mandatory"},
    )
    payload = apply_stage_b(opp, persist=True)
    assert payload["stop_spend"] is True
    assert (opp.raw_evidence.get("stage_b_hold") or {}).get("stop_spend") is True
    assert should_stop_spend(opp) is True
    stage, reason = derive_workflow_stage(opp)
    assert stage == STAGE_ON_HOLD
    assert "specialized" in reason or "inspection" in reason or "hold" in reason.lower()


def test_construction_still_rejected():
    bad = cheap_screen_item(
        {
            "title": "Building Roof Replacement Construction",
            "procurement_type": "Solicitation",
            "deadline_at": "2099-01-01T00:00:00+00:00",
            "set_aside": "Total Small Business Set-Aside (FAR 19.5)",
        }
    )
    assert bad["result"] == RESULT_REJECT
