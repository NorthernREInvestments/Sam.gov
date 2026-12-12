"""Opportunity readiness stages — quote-worthy ≠ bid-ready ≠ owner-approved ≠ submitted.

Quote-worthy (Sam sourcing queue eligible when also above the committed-award threshold / financeable lane):
  open live solicitation, tangible product verified, solicitation package sufficient to source,
  firm quantities / purchase structure verified, no known disqualifying obligation.
  A firm supplier quote is NOT required for quote-worthy or Sam sourcing priority.

Bid-ready additionally requires: firm supplier quote, verified profitability, complete
compliance/docs, and preliminary (pre-award) financing qualification — not final funding.

Financing: pre-award preliminary qualification may support bid-ready.
Final post-award financing approval is NOT required for bid readiness or manual submission.
Deterministic evaluation only. OpenAI confidence never promotes a stage.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from m3.policy.financing_workflow import (
    evaluate_binding_award_exposure,
    evaluate_pre_award_financing_qualification,
    normalize_financing_checkpoint_status,
)
from m3.policy.qualification import (
    INITIAL_FINANCING_LANE_ID,
    READINESS_STAGES,
    meets_initial_committed_award_threshold,
)
from m3.ops.pricing import evaluate_bid_economics


def _utc() -> datetime:
    return datetime.now(timezone.utc)


def evaluate_readiness(
    *,
    product_verified: bool,
    solicitation_complete: bool,
    eligibility_verified: bool | None,
    open_live: bool,
    committed_award_value: float | None,
    has_firm_supplier_quote: bool,
    quote_expired: bool,
    availability_confirmed: bool,
    delivery_feasible: bool,
    firm_quantities_verified: bool = True,
    known_disqualifying_obligation: bool = False,
    proposed_bid_value: float | None,
    landed_cost: float | None,
    financing_fees: float | None,
    owner_cash_required: float | None,
    financing_confirmed: bool = False,  # legacy alias → ignored for bid_ready
    compliance_complete: bool,
    bid_docs_complete: bool,
    owner_approved_current_version: bool,
    submitted: bool,
    personal_guarantee_required: bool | None = False,
    personal_credit_inquiry_required: bool | None = False,
    financing_lane_id: str = INITIAL_FINANCING_LANE_ID,
    # Pre-award financing qualification inputs
    lender_eligibility_documented: bool = False,
    financing_pathway_documented: bool = False,
    owner_reviewed_binding_award_risk: bool = False,
    bid_creates_binding_obligation_on_award: bool | None = None,
    m3_may_decline_award_without_consequence: bool | None = None,
    unresolved_financing_exposure: bool | None = None,
    financing_checkpoint_status: str | None = None,
    awarded: bool = False,
) -> dict[str, Any]:
    """Return readiness stage + blockers. Never invents missing facts into a pass.

    ``financing_confirmed`` is retained for call-site compatibility but does NOT
    gate bid_ready. Final financing is post-award only.
    """
    _ = financing_confirmed  # explicitly unused for bid_ready
    blockers: list[str] = []
    unknowns: list[str] = []
    checkpoint = normalize_financing_checkpoint_status(financing_checkpoint_status)

    if not product_verified:
        return {
            "stage": "discovered",
            "blockers": ["product_not_verified"],
            "unknowns": [],
            "financeable_initial_lane": False,
            "actionable_for_sam_priority": False,
            "bid_ready": False,
            "pre_award_financing_qualified": False,
            "financing_checkpoint_status": checkpoint,
            "final_financing_required_for_bid_ready": False,
            "guaranteed_funding": False,
        }

    stage = "product_verified"
    bid_readiness_gaps: list[str] = []

    if not open_live:
        blockers.append("not_open_live")
    if not solicitation_complete:
        blockers.append("solicitation_incomplete")
    if not firm_quantities_verified:
        blockers.append("firm_quantities_unverified")
    if known_disqualifying_obligation:
        blockers.append("known_disqualifying_obligation")

    # Quote-worthy = worth sourcing. Firm supplier quote is NOT part of this gate.
    quote_worthy = bool(
        open_live
        and product_verified
        and solicitation_complete
        and firm_quantities_verified
        and not known_disqualifying_obligation
    )

    award_gate = meets_initial_committed_award_threshold(committed_award_value)
    financeable_initial = bool(award_gate.get("ok"))
    if award_gate.get("unknown"):
        unknowns.append("committed_base_award_value")

    if quote_worthy:
        stage = "quote_worthy"

    if has_firm_supplier_quote and not quote_expired and availability_confirmed and delivery_feasible:
        stage = "commercially_verified"
    else:
        # Gaps toward commercial / bid readiness — do not demote quote-worthy or Sam priority.
        if not has_firm_supplier_quote:
            bid_readiness_gaps.append("firm_supplier_quote_missing")
        if quote_expired:
            bid_readiness_gaps.append("supplier_quote_expired")
            if quote_worthy:
                blockers.append("supplier_quote_expired")
        if not availability_confirmed:
            unknowns.append("product_availability")
            bid_readiness_gaps.append("product_availability_unconfirmed")
        if not delivery_feasible:
            unknowns.append("delivery_feasibility")
            bid_readiness_gaps.append("delivery_feasibility_unconfirmed")

    economics = evaluate_bid_economics(
        proposed_bid_value=proposed_bid_value,
        product_cost=landed_cost,
        financing_fees=financing_fees,
        owner_cash_required=owner_cash_required if owner_cash_required is not None else 0,
    )
    # Canonical preliminary financing (6% default) fills gaps — never invents costs.
    effective_financing = financing_fees
    if effective_financing is None and economics.get("financing_fees") is not None:
        effective_financing = economics.get("financing_fees")

    pre_award = evaluate_pre_award_financing_qualification(
        lane_id=financing_lane_id,
        committed_award_value=committed_award_value,
        bid_revenue=proposed_bid_value,
        landed_fulfillment_cost=landed_cost,
        estimated_financing_expenses=effective_financing,
        owner_cash_required=owner_cash_required if owner_cash_required is not None else 0,
        personal_guarantee_required=personal_guarantee_required,
        personal_credit_inquiry_required=personal_credit_inquiry_required,
        lender_eligibility_documented=lender_eligibility_documented,
        financing_pathway_documented=financing_pathway_documented,
        owner_reviewed_binding_award_risk=owner_reviewed_binding_award_risk,
    )

    pre_award_ok = bool(pre_award.get("ok"))
    if stage == "commercially_verified" and pre_award_ok:
        stage = "financeable_candidate"
        if checkpoint == "not_evaluated":
            checkpoint = "preliminary_financing_qualification"
    elif stage == "commercially_verified":
        blockers.extend(pre_award.get("blockers") or [])
        unknowns.extend(pre_award.get("unknowns") or [])

    binding = evaluate_binding_award_exposure(
        bid_creates_binding_obligation_on_award=bid_creates_binding_obligation_on_award,
        m3_may_decline_award_without_consequence=m3_may_decline_award_without_consequence,
        pre_award_qualification_ok=pre_award_ok,
        financing_checkpoint_status=checkpoint,
        unresolved_financing_exposure=unresolved_financing_exposure,
        owner_reviewed_binding_award_risk=owner_reviewed_binding_award_risk,
    )

    if eligibility_verified is None:
        unknowns.append("eligibility")
    elif eligibility_verified is False:
        blockers.append("eligibility_failed")
    if not compliance_complete:
        blockers.append("compliance_incomplete")
    if not bid_docs_complete:
        blockers.append("bid_documentation_incomplete")

    # Bid-ready: commercial + pre-award qualification + docs — NOT final financing.
    # Owner 2026-12-12 (update): no profit/margin limits for now — show all Sam quotes;
    # pretax/$3k and margin % are informational for owner chase decisions only.
    from m3.research.eligibility_rank import bid_ready_pretax_profit_ok

    pretax_info = bid_ready_pretax_profit_ok(economics.get("projected_pre_tax_profit"))
    # Do not add pretax/margin gaps as blockers while owner-review mode is on.

    bid_ready = bool(
        stage in {"financeable_candidate", "commercially_verified"}
        and pre_award_ok
        and bool(pre_award.get("submission_ok"))
        and eligibility_verified is True
        and compliance_complete
        and bid_docs_complete
        and has_firm_supplier_quote
        and not quote_expired
        and (owner_cash_required is None or owner_cash_required == 0)
        and not binding.get("escalate_to_owner_before_submission")
    )
    # Binding / pre-award submission gaps affect bid-ready, not quote-worthy / Sam sourcing.
    if binding.get("escalate_to_owner_before_submission"):
        bid_readiness_gaps.append("binding_award_financing_exposure_escalate_to_owner")
        if stage in {"commercially_verified", "financeable_candidate"} or bid_ready:
            blockers.append("binding_award_financing_exposure_escalate_to_owner")
    for b in pre_award.get("submission_blockers") or []:
        if b not in (pre_award.get("blockers") or []):
            bid_readiness_gaps.append(str(b))
            if stage in {"commercially_verified", "financeable_candidate"} or bid_ready:
                blockers.append(str(b))

    if bid_ready:
        stage = "bid_ready"
    if owner_approved_current_version and stage == "bid_ready":
        stage = "owner_approved"
    if submitted and stage in {"owner_approved", "bid_ready"}:
        stage = "submitted"
    if awarded and stage in {"submitted", "owner_approved", "bid_ready"}:
        stage = "awarded"

    actionable = bool(
        quote_worthy
        and financeable_initial
        and open_live
        and stage
        in {
            "quote_worthy",
            "commercially_verified",
            "financeable_candidate",
            "bid_ready",
            "owner_approved",
            "submitted",
            "awarded",
        }
    )

    # Normalize legacy financing_confirmed stage tokens out of active vocabulary
    if stage not in READINESS_STAGES:
        stage = "discovered"

    return {
        "stage": stage,
        "blockers": sorted(set(blockers)),
        "unknowns": sorted(set(unknowns)),
        "bid_readiness_gaps": sorted(set(bid_readiness_gaps)),
        "financeable_initial_lane": financeable_initial,
        "actionable_for_sam_priority": actionable,
        "quote_worthy": quote_worthy,
        "firm_supplier_quote_required_for_quote_worthy": False,
        "firm_supplier_quote_required_for_bid_ready": True,
        "bid_ready": bid_ready,
        "pre_award_financing_qualified": pre_award_ok,
        "pre_award_financing": pre_award,
        "binding_award_exposure": binding,
        "financing_checkpoint_status": checkpoint,
        "lane_evaluation": pre_award.get("lane"),
        "economics": economics,
        "bid_ready_pretax_profit": pretax_info,
        "profit_margin_gates_enforced": False,
        "award_threshold": award_gate,
        "automatic_submission": False,
        "final_financing_required_for_bid_ready": False,
        "final_financing_required_for_fulfillment": True,
        "guaranteed_funding": False,
        "warnings": list(pre_award.get("warnings") or [])
        + ["do_not_represent_preliminary_eligibility_as_guaranteed_funding"],
    }


def persist_readiness(db: Session, opportunity, result: dict[str, Any]) -> None:
    """Write readiness fields onto Opportunity. Additive only."""
    from m3.models import Opportunity

    if not isinstance(opportunity, Opportunity):
        return
    opportunity.readiness_stage = result.get("stage")
    opportunity.readiness_updated_at = _utc()
    opportunity.readiness_blockers = {
        "blockers": result.get("blockers") or [],
        "unknowns": result.get("unknowns") or [],
        "financeable_initial_lane": result.get("financeable_initial_lane"),
        "actionable_for_sam_priority": result.get("actionable_for_sam_priority"),
        "bid_ready": result.get("bid_ready"),
        "pre_award_financing_qualified": result.get("pre_award_financing_qualified"),
        "financing_checkpoint_status": result.get("financing_checkpoint_status"),
        "binding_award_exposure": result.get("binding_award_exposure"),
        "guaranteed_funding": False,
    }
    if hasattr(opportunity, "financing_checkpoint_status"):
        opportunity.financing_checkpoint_status = result.get("financing_checkpoint_status")
    # committed_award_value is a buyer fact; readiness must never write an
    # estimate into it (that relabeled ballparks as "verified committed").
    db.add(opportunity)
