"""Opportunity → supplier/lender fulfillment briefs (two-way strategy helper)."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from m3.models import FinancingArrangement, FinancingProgram, Opportunity, Supplier
from m3.ops import cost_estimates as costs
from m3.ops.company_profile import m3_profile
from m3.ops.financing import (
    build_option_card,
    calculate_scenario,
    cash_flow_stages,
    evaluate_program_for_m3,
    evaluate_supplier_credit_path,
)
from m3.ops.matching import match_suppliers_for_opportunity


def opportunity_contract_value(opp: Opportunity) -> float | None:
    if opp.estimated_value_max is not None:
        return float(opp.estimated_value_max)
    if opp.estimated_value_min is not None:
        return float(opp.estimated_value_min)
    return None


def build_fulfillment_brief(db: Session, opportunity: Opportunity) -> dict[str, Any]:
    """Assemble potential suppliers + financing options for one opportunity."""
    profile = m3_profile(db)
    contract = opportunity_contract_value(opportunity)
    supplier_hits = match_suppliers_for_opportunity(db, opportunity, limit=12)
    programs = db.query(FinancingProgram).filter_by(record_status="active").limit(40).all()

    cost_row = costs.current_estimate(db, opportunity.id)
    cost = costs.serialize_estimate(cost_row)
    cost_history = [costs.serialize_estimate(r) for r in costs.estimate_history(db, opportunity.id)]

    product_cost = cost["product_cost"] if cost else None
    freight = cost["freight_cost"] if cost else None
    other = cost["other_costs"] if cost else None
    if cost and cost.get("total_fulfillment_cost") is not None and product_cost is None:
        product_cost = cost["total_fulfillment_cost"]
        freight = None
        other = None

    assumption = "illustrative"
    if cost:
        assumption = cost["assumption_label"]
    elif product_cost is None:
        assumption = "PRELIMINARY — no cost estimate yet"

    draft_only = not cost or cost["classification"] == costs.COST_DRAFT
    financially_executable_from_cost = bool(cost and cost.get("can_support_executable"))

    options: list[dict[str, Any]] = []
    for hit in supplier_hits[:5]:
        org = db.get(Supplier, uuid.UUID(hit["org_id"]))
        if not org:
            continue
        sev = evaluate_supplier_credit_path(
            {
                "personal_guarantee_required": org.personal_guarantee_required,
                "personal_credit_required": org.personal_credit_required,
                "accepts_lender_direct_pay": getattr(org, "accepts_lender_direct_pay", "unknown"),
                "net30_available": org.net30_available,
                "net45_available": org.net45_available,
                "net60_available": org.net60_available,
            }
        )
        scenario = calculate_scenario(
            contract_revenue=contract,
            product_cost=product_cost,
            freight=freight,
            other_costs=other,
            financing_cost=None,
            assumption_label=assumption,
        )
        missing = []
        if not cost:
            missing.append("Confirmed supplier quote (product + freight)")
        elif draft_only:
            missing.append("Replace draft estimate with supplier quote before treating profit as real")
        if sev["classification"] == "blocked":
            missing.append("Alternative: lender direct-pay path if supplier will accept it")
        options.append(
            build_option_card(
                title=f"Supplier credit path — {org.name}",
                structure="Supplier Net terms only (timing risk if acceptance lags)",
                scenario=scenario,
                evaluation=sev,
                missing=missing,
            )
        )
        if getattr(org, "accepts_lender_direct_pay", "unknown") == "yes" or sev["classification"] == "blocked":
            for prog in programs[:4]:
                terms = dict(prog.terms or {})
                terms["financing_type"] = prog.financing_type
                pev = evaluate_program_for_m3(
                    terms,
                    contract_amount=contract,
                    needs_pre_delivery_funding=True,
                    supplier_accepts_lender_pay=getattr(org, "accepts_lender_direct_pay", "unknown"),
                    m3_months_in_business=profile.get("months_in_business"),
                    m3_annual_revenue=profile.get("annual_revenue"),
                    gross_margin_pct=scenario.get("gross_margin_pct"),
                )
                options.append(
                    build_option_card(
                        title=f"PO financing — {prog.name} + {org.name}",
                        structure="Lender pays supplier (pre-delivery); optional factoring later",
                        scenario=calculate_scenario(
                            contract_revenue=contract,
                            product_cost=product_cost,
                            freight=freight,
                            other_costs=other,
                            assumption_label=assumption,
                        ),
                        evaluation=pev,
                        missing=[
                            "Verified lender fees for this transaction",
                            "Owner approval before bid commitment",
                        ]
                        + (["Supplier quote (not draft)"] if draft_only else []),
                    )
                )

    for prog in programs:
        if "factor" not in (prog.financing_type or "").lower():
            continue
        terms = dict(prog.terms or {})
        terms["financing_type"] = prog.financing_type
        pev = evaluate_program_for_m3(
            terms,
            contract_amount=contract,
            needs_pre_delivery_funding=True,
            m3_months_in_business=profile.get("months_in_business"),
            m3_annual_revenue=profile.get("annual_revenue"),
        )
        options.append(
            build_option_card(
                title=f"Factoring only — {prog.name}",
                structure="Invoice factoring after acceptance (does not fund pre-delivery purchase alone)",
                scenario=calculate_scenario(
                    contract_revenue=contract,
                    product_cost=product_cost,
                    freight=freight,
                    other_costs=other,
                    assumption_label=assumption,
                ),
                evaluation=pev,
                missing=["Pre-delivery funding path", "Eligible invoice timing"],
            )
        )
        break

    arrangements = (
        db.query(FinancingArrangement)
        .filter(FinancingArrangement.opportunity_id == opportunity.id)
        .order_by(FinancingArrangement.updated_at.desc())
        .limit(10)
        .all()
    )

    stages = cash_flow_stages(
        supplier_terms_days=None,
        days_to_ship=None,
        days_to_acceptance=None,
        days_to_invoice_eligible=None,
        days_to_government_pay=None,
        uses_po_financing=any("po" in (o.get("structure") or "").lower() for o in options),
        uses_factoring=any("factor" in (o.get("structure") or "").lower() for o in options),
        uses_supplier_credit=any("net" in (o.get("structure") or "").lower() for o in options),
    )

    # Never treat draft estimates as verified funding / executable
    verified = [
        o
        for o in options
        if o.get("m3_approved") and not o.get("hard_blocked") and financially_executable_from_cost
    ]
    checkpoint = getattr(opportunity, "financing_checkpoint_status", None) or "not_evaluated"
    from m3.policy.financing_workflow import checkpoint_label

    banner = (
        "Post-award funding path on file — still confirm funding_available before supplier orders."
        if verified
        else (
            "PRELIMINARY analysis only — draft/unconfirmed costs cannot make a contract financially executable. "
            "Preliminary financing qualification is not guaranteed funding."
            if draft_only
            else (
                "No post-award funding confirmation yet. Pre-award qualification may still support bidding "
                "after owner risk review; final lender approval happens only after award."
            )
        )
    )

    # Historical pricing intelligence (on-demand; offline unless live flag set elsewhere)
    historical = None
    try:
        from m3.research.historical_intelligence import research_historical_for_item
        from m3.research.document_coverage import coverage_summary, load_ledger

        identity = str(
            getattr(opportunity, "identity_key", None)
            or opportunity.solicitation_number
            or opportunity.id
        )
        raw = opportunity.raw_evidence if isinstance(opportunity.raw_evidence, dict) else {}
        hist_item = {
            "title": opportunity.display_title or opportunity.title,
            "nsn": raw.get("nsn"),
            "mpn": raw.get("mpn"),
            "buyer": opportunity.buyer_name,
            "quantity": opportunity.quantity,
            "solicitation_number": opportunity.solicitation_number,
            "product_category": opportunity.product_category,
            "body_text": (opportunity.notes or "")[:2000],
        }
        historical = research_historical_for_item(
            hist_item,
            live_usaspending=False,
            proposed_bid_value=opportunity.proposed_bid_value or contract,
        )
        coverage = coverage_summary(load_ledger(identity))
    except Exception:
        coverage = None

    return {
        "opportunity_id": str(opportunity.id),
        "title": opportunity.display_title or opportunity.title,
        "contract_value": contract,
        "contract_value_stated": contract is not None,
        "contract_value_note": (
            "Stated listing estimate — not a confirmed awarded value."
            if contract is not None
            else "Contract value unstated — use value-research / historical pricing before overlooking."
        ),
        "value_research_candidate": contract is None,
        "cost_estimate": cost,
        "cost_history": cost_history,
        "cost_classifications": costs.COST_CLASSIFICATIONS,
        "draft_only": draft_only,
        "financially_executable_from_cost": financially_executable_from_cost,
        "company_profile": {
            "months_in_business_display": profile.get("months_in_business_display"),
            "trailing_12_month_revenue_display": profile.get("trailing_12_month_revenue_display"),
            "source": profile.get("source"),
        },
        "supplier_matches": supplier_hits,
        "options": options[:12],
        "saved_arrangements": [
            {
                "id": str(a.id),
                "name": a.name,
                "classification": a.classification,
                "owner_decision": a.owner_decision,
                "assumption_label": a.assumption_label,
            }
            for a in arrangements
        ],
        "cash_flow_stages": stages,
        "has_verified_funding": bool(verified),
        "financing_checkpoint_status": checkpoint,
        "financing_checkpoint_label": checkpoint_label(checkpoint),
        "banner": banner,
        "historical_pricing": historical,
        "document_coverage": coverage,
        "strategy": (
            "Pre-award: qualify financing pathway and owner-reviewed binding-award risk before bidding. "
            "Post-award: obtain final financing approval and funding_available before supplier orders. "
            "Preliminary eligibility is never guaranteed funding."
        ),
    }


def _parse_optional_float(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def fulfillment_workspace(
    db: Session,
    *,
    q: str = "",
    filter_key: str = "",
    min_value: Any = None,
    max_value: Any = None,
    limit: int = 40,
) -> dict[str, Any]:
    """Dashboard /ops/fulfillment lists — same models as opportunity fulfillment.

    Temporary search filters (q/min/max/filter) never mutate company policy.
    """
    from sqlalchemy import or_

    from m3.policy.owner_settings import load_owner_settings

    q = (q or "").strip()
    filter_key = (filter_key or "").strip().lower()
    min_v = _parse_optional_float(min_value)
    max_v = _parse_optional_float(max_value)
    from m3.policy.qualification import INITIAL_MIN_COMMITTED_AWARD_USD

    settings = load_owner_settings()
    policy_floor = float(
        settings.get("min_committed_award_usd") or INITIAL_MIN_COMMITTED_AWARD_USD
    )

    base = db.query(Opportunity).filter(~Opportunity.status.in_(["archived", "not_interested"]))

    if q:
        like = f"%{q}%"
        base = base.filter(
            or_(
                Opportunity.title.ilike(like),
                Opportunity.display_title.ilike(like),
                Opportunity.solicitation_number.ilike(like),
                Opportunity.buyer_name.ilike(like),
            )
        )

    opps = base.order_by(Opportunity.updated_at.desc()).limit(200).all()
    rows: list[dict[str, Any]] = []
    value_research_count = 0
    for o in opps:
        cur = costs.current_estimate(db, o.id)
        arrs = (
            db.query(FinancingArrangement)
            .filter(FinancingArrangement.opportunity_id == o.id)
            .order_by(FinancingArrangement.updated_at.desc())
            .limit(3)
            .all()
        )
        outstanding = any(
            (a.outstanding_requirements or "").strip() or a.classification == "more_information_needed"
            for a in arrs
        )
        has_potential = bool(arrs) or bool(cur)
        awaiting_quote = cur is None or cur.classification == costs.COST_DRAFT
        cost_label = "No estimate"
        if cur:
            cost_label = dict(costs.COST_CLASSIFICATIONS).get(cur.classification, cur.classification)

        stated = opportunity_contract_value(o)
        value_unknown = bool(getattr(o, "estimated_value_unknown", False)) or stated is None
        # Large-contract value-research queue: firm product opp without stated value,
        # or supported estimate needed before financing gate.
        in_value_research = bool(
            value_unknown
            and (getattr(o, "product_category", None) or getattr(o, "solicitation_number", None))
            and o.status in {"saved", "pursuing", "open", "active", "researching"}
        )
        if in_value_research:
            value_research_count += 1

        if min_v is not None and (stated is None or stated < min_v):
            if not (filter_key == "value_research" and in_value_research):
                continue
        if max_v is not None and stated is not None and stated > max_v:
            continue

        from m3.research.change_watch import opportunity_has_unresolved_gov_change

        raw_ev = o.raw_evidence if isinstance(o.raw_evidence, dict) else {}
        gov_change = opportunity_has_unresolved_gov_change(o)
        stage = (o.readiness_stage or "").strip()
        advanced = stage in {
            "quote_worthy",
            "commercially_verified",
            "financeable_candidate",
            "bid_ready",
            "owner_approved",
        }
        commercial = bool(
            raw_ev.get("worth_reviewing_commercial") or raw_ev.get("owner_pursuit_review")
        )
        pursuit = bool(commercial or advanced) and not (
            raw_ev.get("pursuit_dismissed_at") and not commercial and not advanced
        )
        item = {
            "opportunity_id": str(o.id),
            "title": o.display_title or o.title,
            "status": o.status,
            "deadline_at": o.deadline_at,
            "cost_label": cost_label,
            "awaiting_quote": awaiting_quote,
            "has_potential_financing": has_potential,
            "outstanding_requirements": outstanding,
            "arrangement_count": len(arrs),
            "resume": bool(arrs or cur),
            "contract_value": stated,
            "value_unknown": value_unknown,
            "value_research": in_value_research,
            "gov_change": gov_change,
            "pursuit": pursuit,
            "confirmed_awarded_value": False,
            "supported_estimated_purchase_value": None,
            "policy_floor_usd": policy_floor,
        }
        if filter_key == "awaiting_quotes" and not awaiting_quote:
            continue
        if filter_key == "potential_financing" and not has_potential:
            continue
        if filter_key == "outstanding" and not outstanding:
            continue
        if filter_key == "resume" and not item["resume"]:
            continue
        if filter_key == "value_research" and not in_value_research:
            continue
        if filter_key == "large_contract" and (stated is None or stated <= policy_floor):
            continue
        if filter_key == "gov_changes" and not gov_change:
            continue
        if filter_key == "pursuit" and not pursuit:
            continue
        rows.append(item)
        if len(rows) >= limit:
            break

    return {
        "items": rows,
        "q": q,
        "filter_key": filter_key,
        "min_value": min_v,
        "max_value": max_v,
        "temporary_filters_only": True,
        "does_not_modify_company_policy": True,
        "awaiting_quotes": costs.opportunities_awaiting_quotes(db, limit=15),
        "counts": {
            "listed": len(rows),
            "awaiting_quotes": sum(1 for r in rows if r["awaiting_quote"]),
            "with_arrangements": sum(1 for r in rows if r["arrangement_count"]),
            "outstanding": sum(1 for r in rows if r["outstanding_requirements"]),
            "value_research": value_research_count,
            "gov_changes": sum(1 for r in rows if r.get("gov_change")),
            "pursuit": sum(1 for r in rows if r.get("pursuit")),
        },
    }
