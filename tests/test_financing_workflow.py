"""Pre-award vs post-award financing checkpoints (offline)."""

from m3.ops.bid_packages import build_checklist
from m3.ops.readiness import evaluate_readiness
from m3.policy.financing_workflow import (
    evaluate_binding_award_exposure,
    evaluate_post_award_financing_confirmation,
    evaluate_pre_award_financing_qualification,
)
from m3.policy.qualification import policy_snapshot


def test_policy_snapshot_separates_bid_vs_fulfillment_financing():
    snap = policy_snapshot()
    assert snap["final_financing_required_for_bid_ready"] is False
    assert snap["final_financing_required_for_fulfillment"] is True
    assert "preliminary_financing_qualification" in snap["financing_workflow"]["financing_checkpoint_statuses"]


def test_pre_award_ok_is_not_guaranteed_funding():
    result = evaluate_pre_award_financing_qualification(
        committed_award_value=400_000,
        bid_revenue=500_000,
        landed_fulfillment_cost=400_000,
        estimated_financing_expenses=10_000,
        owner_cash_required=0,
        lender_eligibility_documented=True,
        financing_pathway_documented=True,
        owner_reviewed_binding_award_risk=True,
    )
    assert result["ok"] is True
    assert result["guaranteed_funding"] is False
    assert result["status_if_pass"] == "preliminary_financing_qualification"


def test_post_award_required_for_fulfillment():
    pending = evaluate_post_award_financing_confirmation(
        awarded_contract_submitted_to_lender=True,
        underwriting_complete=False,
    )
    assert pending["fulfillment_authorized"] is False
    assert pending["supplier_orders_authorized"] is False

    funded = evaluate_post_award_financing_confirmation(
        awarded_contract_submitted_to_lender=True,
        underwriting_complete=True,
        financing_costs_confirmed=True,
        funding_availability_verified=True,
        zero_owner_cash_verified=True,
        final_financing_approval=True,
        owner_cash_required=0,
    )
    assert funded["status"] == "funding_available"
    assert funded["fulfillment_authorized"] is True


def test_binding_exposure_escalates_until_owner_reviews():
    open_risk = evaluate_binding_award_exposure(
        bid_creates_binding_obligation_on_award=True,
        m3_may_decline_award_without_consequence=False,
        pre_award_qualification_ok=True,
        owner_reviewed_binding_award_risk=False,
    )
    assert open_risk["escalate_to_owner_before_submission"] is True

    reviewed = evaluate_binding_award_exposure(
        bid_creates_binding_obligation_on_award=True,
        m3_may_decline_award_without_consequence=False,
        pre_award_qualification_ok=True,
        owner_reviewed_binding_award_risk=True,
        unresolved_financing_exposure=False,
    )
    assert reviewed["escalate_to_owner_before_submission"] is False
    assert reviewed["guaranteed_funding"] is False


def test_bid_ready_without_final_financing_confirmation():
    r = evaluate_readiness(
        product_verified=True,
        solicitation_complete=True,
        eligibility_verified=True,
        open_live=True,
        committed_award_value=400_000,
        has_firm_supplier_quote=True,
        quote_expired=False,
        availability_confirmed=True,
        delivery_feasible=True,
        proposed_bid_value=500_000,
        landed_cost=400_000,
        financing_fees=10_000,
        owner_cash_required=0,
        financing_confirmed=False,  # final post-award NOT required
        compliance_complete=True,
        bid_docs_complete=True,
        owner_approved_current_version=False,
        submitted=False,
        lender_eligibility_documented=True,
        financing_pathway_documented=True,
        owner_reviewed_binding_award_risk=True,
        bid_creates_binding_obligation_on_award=True,
        m3_may_decline_award_without_consequence=False,
        unresolved_financing_exposure=False,
    )
    assert r["pre_award_financing_qualified"] is True
    assert r["bid_ready"] is True
    assert r["final_financing_required_for_bid_ready"] is False
    assert r["guaranteed_funding"] is False
    assert r["stage"] == "bid_ready"


def test_bid_checklist_post_award_not_hard_gate():
    cl = build_checklist(
        solicitation_complete=True,
        eligibility_verified=True,
        firm_quote=True,
        availability=True,
        delivery=True,
        economics_ok=True,
        financing_confirmed=False,
        pre_award_financing_qualified=True,
        owner_reviewed_binding_award_risk=True,
        compliance_complete=True,
        docs_complete=True,
        company_profile_ok=True,
        amendment_acks=True,
        signatures_required=["owner"],
        form_fill_reliable=True,
    )
    assert "financing_confirmation" not in cl["hard_missing"]
    assert "post_award_financing_confirmation" not in cl["hard_missing"]
    assert "post_award_financing_confirmation" not in cl["missing"]
    assert cl["final_financing_required_for_bid_submission"] is False
    assert cl["final_financing_required_for_fulfillment"] is True
    # signatures still block submission_ready
    assert "required_signatures" in cl["hard_missing"]
