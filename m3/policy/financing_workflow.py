"""Pre-award vs post-award financing checkpoints.

Final transaction-specific financing approval is NOT available until M3 wins.
Do not require final financing approval for bid readiness or manual bid submission.

Preliminary qualification ≠ guaranteed funding.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from m3.policy.qualification import (
    INITIAL_FINANCING_LANE_ID,
    evaluate_lane_eligibility,
    meets_gross_margin_before_financing,
)


# Separate from opportunity readiness stages — financing lifecycle after/around award
FINANCING_CHECKPOINT_STATUSES = (
    "not_evaluated",
    "preliminary_financing_qualification",
    "financing_application_pending",
    "financing_approved",
    "funding_available",
)

PRE_AWARD_STATUSES = frozenset(
    {
        "not_evaluated",
        "preliminary_financing_qualification",
    }
)
POST_AWARD_STATUSES = frozenset(
    {
        "financing_application_pending",
        "financing_approved",
        "funding_available",
    }
)

# Statuses that authorize supplier orders / fulfillment spend
FULFILLMENT_FUNDING_OK = frozenset({"funding_available"})


def normalize_financing_checkpoint_status(raw: str | None) -> str:
    s = (raw or "not_evaluated").strip().lower()
    if s in FINANCING_CHECKPOINT_STATUSES:
        return s
    # Legacy aliases
    if s in {"financing_confirmed", "confirmed"}:
        return "financing_approved"
    if s in {"preliminary", "pre_award", "pre_award_qualified", "financeable"}:
        return "preliminary_financing_qualification"
    if s in {"pending", "application_pending"}:
        return "financing_application_pending"
    if s in {"funded", "funding"}:
        return "funding_available"
    return "not_evaluated"


def evaluate_pre_award_financing_qualification(
    *,
    lane_id: str = INITIAL_FINANCING_LANE_ID,
    committed_award_value: float | Decimal | int | None,
    bid_revenue: float | Decimal | int | None,
    landed_fulfillment_cost: float | Decimal | int | None,
    estimated_financing_expenses: float | Decimal | int | None,
    owner_cash_required: float | Decimal | int | None,
    personal_guarantee_required: bool | None = False,
    personal_credit_inquiry_required: bool | None = False,
    lender_eligibility_documented: bool = False,
    financing_pathway_documented: bool = False,
    owner_reviewed_binding_award_risk: bool = False,
) -> dict[str, Any]:
    """Pre-award checkpoint — pathway + economics, not lender final approval.

    Owner binding-risk review is tracked separately for submission readiness;
    it is not the same as post-award financing approval.
    """
    blockers: list[str] = []
    unknowns: list[str] = []
    warnings: list[str] = [
        "preliminary_qualification_is_not_guaranteed_funding",
        "final_financing_approval_only_after_award",
    ]

    lane = evaluate_lane_eligibility(
        lane_id=lane_id,
        committed_award_value=committed_award_value,
        bid_revenue=bid_revenue,
        landed_fulfillment_cost=landed_fulfillment_cost,
        owner_cash_required=owner_cash_required,
        personal_guarantee_required=personal_guarantee_required,
        personal_credit_inquiry_required=personal_credit_inquiry_required,
    )
    blockers.extend(lane.get("blockers") or [])
    unknowns.extend(lane.get("unknowns") or [])

    margin = meets_gross_margin_before_financing(
        bid_revenue=bid_revenue,
        landed_fulfillment_cost=landed_fulfillment_cost,
    )
    if margin.get("unknown"):
        unknowns.append("gross_margin_inputs")
    elif not margin.get("meets_minimum"):
        blockers.append("gross_margin_below_minimum_before_financing")

    if estimated_financing_expenses is None:
        unknowns.append("estimated_financing_expenses")
    elif Decimal(str(estimated_financing_expenses)) < 0:
        blockers.append("estimated_financing_expenses_invalid")

    if not lender_eligibility_documented:
        blockers.append("lender_eligibility_requirements_not_documented")
    if not financing_pathway_documented:
        blockers.append("financing_pathway_not_documented")

    if owner_cash_required is None:
        unknowns.append("owner_cash_required")
    elif Decimal(str(owner_cash_required)) > 0:
        blockers.append("owner_cash_required_nonzero")

    if personal_guarantee_required is True:
        blockers.append("personal_guarantee_required")
    if personal_credit_inquiry_required is True:
        blockers.append("personal_credit_inquiry_required")

    economic_ok = not blockers and not unknowns
    submission_blockers = list(blockers)
    if not owner_reviewed_binding_award_risk:
        submission_blockers.append("owner_must_review_binding_award_risk_before_submission")

    return {
        "checkpoint": "pre_award",
        "ok": economic_ok,
        "submission_ok": economic_ok and owner_reviewed_binding_award_risk,
        "status_if_pass": "preliminary_financing_qualification",
        "blockers": sorted(set(blockers)),
        "submission_blockers": sorted(set(submission_blockers)),
        "unknowns": sorted(set(unknowns)),
        "warnings": warnings,
        "lane": lane,
        "margin": margin,
        "owner_reviewed_binding_award_risk": owner_reviewed_binding_award_risk,
        "guaranteed_funding": False,
        "note": (
            "Pre-award qualification supports bid submission after owner risk review. "
            "It is not final financing approval or funding availability."
        ),
    }


def evaluate_post_award_financing_confirmation(
    *,
    awarded_contract_submitted_to_lender: bool = False,
    underwriting_complete: bool = False,
    financing_costs_confirmed: bool = False,
    funding_availability_verified: bool = False,
    zero_owner_cash_verified: bool = False,
    final_financing_approval: bool = False,
    owner_cash_required: float | Decimal | int | None = None,
) -> dict[str, Any]:
    """Post-award checkpoint — required before supplier orders / fulfillment."""
    blockers: list[str] = []
    if not awarded_contract_submitted_to_lender:
        blockers.append("awarded_contract_not_submitted_to_lender")
    if not underwriting_complete:
        blockers.append("underwriting_incomplete")
    if not financing_costs_confirmed:
        blockers.append("financing_costs_not_confirmed")
    if not funding_availability_verified:
        blockers.append("funding_availability_not_verified")
    if not zero_owner_cash_verified:
        blockers.append("zero_owner_cash_not_verified")
    if owner_cash_required is not None and Decimal(str(owner_cash_required)) > 0:
        blockers.append("owner_cash_required_nonzero")
    if not final_financing_approval:
        blockers.append("final_financing_approval_missing")

    if final_financing_approval and funding_availability_verified and not blockers:
        status = "funding_available"
    elif final_financing_approval and not blockers:
        status = "financing_approved"
    elif awarded_contract_submitted_to_lender or underwriting_complete:
        status = "financing_application_pending"
    else:
        status = "financing_application_pending"

    ok = not blockers and status in {"financing_approved", "funding_available"}
    fulfillment_ok = status == "funding_available" and not blockers
    return {
        "checkpoint": "post_award",
        "ok": ok,
        "status": status if not blockers else "financing_application_pending",
        "blockers": sorted(set(blockers)),
        "fulfillment_authorized": fulfillment_ok,
        "supplier_orders_authorized": fulfillment_ok,
        "guaranteed_funding": fulfillment_ok,
        "note": (
            "Final financing confirmation is post-award only. "
            "Do not place supplier orders until funding_available."
        ),
    }


def evaluate_binding_award_exposure(
    *,
    bid_creates_binding_obligation_on_award: bool | None,
    m3_may_decline_award_without_consequence: bool | None,
    pre_award_qualification_ok: bool,
    financing_checkpoint_status: str | None = None,
    unresolved_financing_exposure: bool | None = None,
    owner_reviewed_binding_award_risk: bool = False,
) -> dict[str, Any]:
    """Assess whether submitting a bid creates financing exposure the owner must accept.

    Do not assume M3 can decline an award without consequences.
    Owner review acknowledges residual unknowns; it does not create guaranteed funding.
    """
    status = normalize_financing_checkpoint_status(financing_checkpoint_status)
    reasons: list[str] = []
    unknowns: list[str] = []

    if bid_creates_binding_obligation_on_award is None:
        unknowns.append("binding_obligation_on_award_unknown")
        reasons.append("unresolved_whether_bid_binds_m3_upon_award")
    elif bid_creates_binding_obligation_on_award is True:
        reasons.append("bid_creates_binding_obligation_upon_award")
        if m3_may_decline_award_without_consequence is True:
            reasons.append("decline_without_consequence_claimed_but_bid_is_binding")
            unknowns.append("contradictory_decline_assumption")
        elif m3_may_decline_award_without_consequence is None:
            unknowns.append("decline_without_consequence_unknown")
        elif m3_may_decline_award_without_consequence is False:
            reasons.append("cannot_assume_award_can_be_declined_without_consequence")

    if not pre_award_qualification_ok:
        reasons.append("pre_award_financing_qualification_incomplete")

    if unresolved_financing_exposure is True:
        reasons.append("unresolved_financing_exposure")
    elif unresolved_financing_exposure is None and bid_creates_binding_obligation_on_award is not False:
        unknowns.append("financing_exposure_if_awarded")

    if status in POST_AWARD_STATUSES and status != "funding_available":
        if bid_creates_binding_obligation_on_award is not False:
            reasons.append("funding_not_yet_available_post_award_path")

    needs_owner = bool(
        reasons
        or unknowns
        or not pre_award_qualification_ok
        or unresolved_financing_exposure is True
    )
    # Owner review clears the submission escalation for acknowledged risk.
    # It never implies funding is guaranteed.
    escalate = needs_owner and not owner_reviewed_binding_award_risk

    return {
        "escalate_to_owner_before_submission": escalate,
        "owner_reviewed_binding_award_risk": owner_reviewed_binding_award_risk,
        "reasons": sorted(set(reasons)),
        "unknowns": sorted(set(unknowns)),
        "financing_checkpoint_status": status,
        "assumption_forbidden": "do_not_assume_m3_can_decline_award_without_consequences",
        "owner_action_required": escalate,
        "guaranteed_funding": False,
    }


def checkpoint_label(status: str | None) -> str:
    s = normalize_financing_checkpoint_status(status)
    return {
        "not_evaluated": "Not evaluated",
        "preliminary_financing_qualification": "Preliminary financing qualification (not guaranteed funding)",
        "financing_application_pending": "Financing application pending (post-award)",
        "financing_approved": "Financing approved (post-award)",
        "funding_available": "Funding available",
    }.get(s, s)


def financing_workflow_snapshot() -> dict[str, Any]:
    return {
        "financing_checkpoint_statuses": list(FINANCING_CHECKPOINT_STATUSES),
        "pre_award_required_for_bid_ready": True,
        "post_award_final_approval_required_for_bid_ready": False,
        "post_award_final_approval_required_for_fulfillment": True,
        "preliminary_is_guaranteed_funding": False,
        "labels": {s: checkpoint_label(s) for s in FINANCING_CHECKPOINT_STATUSES},
    }
