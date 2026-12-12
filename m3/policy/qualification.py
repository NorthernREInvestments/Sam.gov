"""Centralized M3 contract qualification and financing-lane policy.

Configurable via env/settings where noted. Defaults match owner FINAL BUILD DECISIONS.
Unknown values stay unknown — never invent thresholds from AI confidence.
"""

from __future__ import annotations

import os
from decimal import Decimal, ROUND_HALF_UP
from typing import Any


def _decimal_env(name: str, default: str) -> Decimal:
    raw = (os.getenv(name) or default).strip()
    try:
        return Decimal(raw)
    except Exception:
        return Decimal(default)


# --- Initial financing lane (TradeCap-oriented; basis subject to lender confirmation) ---
INITIAL_FINANCING_LANE_ID = "initial_trade_finance"
# At or above this amount qualifies (exactly $10,000 DOES qualify).
# Owner lowered from $350,000 on 2026-12-02, then corrected on 2026-12-03:
# "the threshold is $10k and up. No top limit" — one inclusive floor, no
# maximum, no separate higher pursuit threshold.
INITIAL_MIN_COMMITTED_AWARD_USD = _decimal_env("M3_INITIAL_MIN_COMMITTED_AWARD_USD", "10000")
# Retention floor. Contracts at or above $10,000 stay pursuit-eligible.
# Confirmed value under $10,000 is kept in history and is not Worth Reviewing.
# Unknown value is not "below $10,000" — it stays in research until a source
# establishes an amount. No upper limit.
PRELIMINARY_PURSUIT_TARGET_USD = _decimal_env("M3_PRELIMINARY_PURSUIT_TARGET_USD", "10000")
# Primary pursuit preference (owner, 2026-12-05). This ranks opportunities.
# It is not a second hard gate: a verified $10,000–$99,999 contract remains
# Worth Reviewing when the other evidence gates pass. $100,000 and up is the
# lane Sam works first.
PRIMARY_PURSUIT_PREFERENCE_USD = _decimal_env(
    "M3_PRIMARY_PURSUIT_PREFERENCE_USD", "100000"
)
GROSS_MARGIN_MIN_BEFORE_FINANCING = _decimal_env("M3_GROSS_MARGIN_MIN", "0.20")
# Ballpark aging assumption: historical unit prices are escalated to today's
# dollars at this annual rate before averaging (prices generally rise; a
# 5-year-old price must not drag down last year's). Planning assumption only —
# labeled wherever used, never a verified current price.
HISTORICAL_PRICE_ESCALATION_PCT_PER_YEAR = _decimal_env(
    "M3_HISTORICAL_PRICE_ESCALATION_PCT", "0.04"
)
# After-financing projected profit floor — used as advisory / lane check.
# Bid-ready hard floor is BID_READY_PRETAX_PROFIT_FLOOR_USD ($3k owner rule 2026-12-12).
AFTER_FINANCING_PROFIT_FLOOR_USD = _decimal_env("M3_AFTER_FINANCING_PROFIT_FLOOR_USD", "0")
# Hard pre-tax profit only at Bid Ready after written quotes + financing terms.
# Not a GO / quote-worthy gate. Not used to auto-reject Stage A/B candidates.
BID_READY_PRETAX_PROFIT_FLOOR_USD = _decimal_env(
    "M3_BID_READY_PRETAX_PROFIT_FLOOR_USD", "3000"
)
# Ranking preferences only (not hard reject floors). Prefer larger contracts.
RANK_PREFER_VALUE_USD = _decimal_env("M3_RANK_PREFER_VALUE_USD", "20000")
RANK_PREFER_VALUE_HIGH_USD = _decimal_env("M3_RANK_PREFER_VALUE_HIGH_USD", "50000")

OWNER_HARD_REQUIREMENTS: dict[str, Any] = {
    "owner_cash_required_upfront": Decimal("0"),
    "personal_guarantees": False,
    "personal_credit_inquiries": False,
    "contract_type": "tangible_product_resale",
    "funding_contingencies_acceptable": False,
    "mandatory_installation_acceptable": False,
    "unavailable_upfront_bonding_insurance_acceptable": False,
}

# Value fields are NOT interchangeable — use explicit kinds everywhere.
VALUE_FIELD_KINDS = (
    "estimated_solicitation_value",
    "historical_comparable_value",
    "proposed_bid_value",
    "guaranteed_minimum_contract_value",
    "committed_base_award_value",
    "optional_quantities_value",
    "maximum_contract_ceiling",
    "actual_awarded_value",
    "amount_eligible_for_financing",
)

# Canonical readiness stages (owner decision §5 / master prompt §5)
# Note: final post-award financing approval is NOT a bid-ready prerequisite.
# See m3.policy.financing_workflow for financing checkpoint statuses.
READINESS_STAGES = (
    "discovered",
    "product_verified",
    "quote_worthy",
    "commercially_verified",
    "financeable_candidate",  # pre-award preliminary financing qualification
    "bid_ready",
    "owner_approved",
    "submitted",
    "awarded",
)

# Legacy readiness token kept for older rows / reports — maps to post-award checkpoint
LEGACY_FINANCING_CONFIRMED_STAGE = "financing_confirmed"

# Map legacy commercial_criteria STAGE_* constants → readiness vocabulary
LEGACY_STAGE_TO_READINESS = {
    "VERIFIED_ACTIVE_SOLICITATION": "discovered",
    "VERIFIED_PRODUCT_OPPORTUNITY": "product_verified",
    "VERIFIED_M3_PROCUREMENT_FIT": "quote_worthy",  # sourcing-eligible; firm quote is bid-ready only
    "COMMERCIAL_RESEARCH_REQUIRED": "product_verified",
    "SUPPLIER_QUOTE_REQUIRED": "quote_worthy",  # Sam may source; firm quote still required before bid_ready
    "FINANCIALLY_QUALIFIED": "financeable_candidate",
    "READY_TO_BID": "bid_ready",
}


def _lane_definitions() -> list[dict[str, Any]]:
    """Financing lanes — expand without rewriting the qualification system."""
    return [
        {
            "lane_id": INITIAL_FINANCING_LANE_ID,
            "label": "Initial trade finance (TradeCap-oriented)",
            "active": True,
            "min_committed_award_usd": float(INITIAL_MIN_COMMITTED_AWARD_USD),
            "min_committed_award_exclusive": False,  # $10k and up — inclusive, no top limit
            "gross_margin_min_before_financing": float(GROSS_MARGIN_MIN_BEFORE_FINANCING),
            "after_financing_profit_floor_usd": float(AFTER_FINANCING_PROFIT_FLOOR_USD),
            "owner_cash_required_upfront_max": 0.0,
            "personal_guarantees_allowed": False,
            "personal_credit_inquiries_allowed": False,
            "buyer_types": ["federal", "state", "local"],
            "value_basis": "committed_base_award_value",
            "notes": (
                "Threshold basis subject to lender confirmation. "
                "Optional quantities and contract ceilings do not satisfy this lane."
            ),
        },
        {
            "lane_id": "supplier_terms",
            "label": "Supplier credit / extended terms",
            "active": True,
            "min_committed_award_usd": 0.0,
            "min_committed_award_exclusive": False,
            "gross_margin_min_before_financing": float(GROSS_MARGIN_MIN_BEFORE_FINANCING),
            "after_financing_profit_floor_usd": float(AFTER_FINANCING_PROFIT_FLOOR_USD),
            "owner_cash_required_upfront_max": 0.0,
            "personal_guarantees_allowed": False,
            "personal_credit_inquiries_allowed": False,
            "buyer_types": ["federal", "state", "local"],
            "value_basis": "committed_base_award_value",
            "notes": (
                "For opportunities that may not meet the initial TradeCap threshold "
                "but can still be pursued when supplier terms allow zero owner cash."
            ),
        },
        {
            "lane_id": "working_capital_future",
            "label": "Future working-capital lane (inactive)",
            "active": False,
            "min_committed_award_usd": 0.0,
            "min_committed_award_exclusive": False,
            "gross_margin_min_before_financing": float(GROSS_MARGIN_MIN_BEFORE_FINANCING),
            "after_financing_profit_floor_usd": float(AFTER_FINANCING_PROFIT_FLOOR_USD),
            "owner_cash_required_upfront_max": 0.0,
            "personal_guarantees_allowed": False,
            "personal_credit_inquiries_allowed": False,
            "buyer_types": ["federal", "state", "local"],
            "value_basis": "committed_base_award_value",
            "notes": "Activate when working capital / financing relationships expand.",
        },
    ]


def financing_lanes(*, active_only: bool = False) -> list[dict[str, Any]]:
    lanes = _lane_definitions()
    if active_only:
        return [lane for lane in lanes if lane.get("active")]
    return lanes


def financing_lane(lane_id: str) -> dict[str, Any] | None:
    for lane in _lane_definitions():
        if lane["lane_id"] == lane_id:
            return dict(lane)
    return None


def classify_value_lane(
    amount: Decimal | float | int | None,
    *,
    value_class: str = "",
) -> dict[str, Any]:
    """Separate unknown value, below-retention, retention, and primary pursuit.

    Unknown is not low. The $10,000 floor is retention. The $100,000 figure
    is the primary pursuit preference, not a rejection of smaller qualified deals.
    """
    klass = (value_class or "").strip()
    known_amount_classes = {
        "verified_current_committed",
        "supported_preliminary_estimate",
        "confirmed_below_threshold",
    }
    if klass not in known_amount_classes or amount is None:
        return {
            "lane": "unestablished",
            "known": False,
            "retention_eligible": None,
            "primary_pursuit": False,
            "retention_threshold_usd": float(INITIAL_MIN_COMMITTED_AWARD_USD),
            "primary_pursuit_preference_usd": float(PRIMARY_PURSUIT_PREFERENCE_USD),
            "reason": "value_not_yet_established",
        }
    try:
        value = Decimal(str(amount))
    except Exception:
        return {
            "lane": "unestablished",
            "known": False,
            "retention_eligible": None,
            "primary_pursuit": False,
            "retention_threshold_usd": float(INITIAL_MIN_COMMITTED_AWARD_USD),
            "primary_pursuit_preference_usd": float(PRIMARY_PURSUIT_PREFERENCE_USD),
            "reason": "value_not_yet_established",
        }
    if value < INITIAL_MIN_COMMITTED_AWARD_USD:
        lane = "below_retention"
    elif value >= PRIMARY_PURSUIT_PREFERENCE_USD:
        lane = "primary"
    else:
        lane = "retention"
    return {
        "lane": lane,
        "known": True,
        "amount": float(value),
        "retention_eligible": lane in {"retention", "primary"},
        "primary_pursuit": lane == "primary",
        "retention_threshold_usd": float(INITIAL_MIN_COMMITTED_AWARD_USD),
        "primary_pursuit_preference_usd": float(PRIMARY_PURSUIT_PREFERENCE_USD),
        "reason": None if lane != "below_retention" else "confirmed_below_retention_threshold",
    }


def meets_initial_committed_award_threshold(
    committed_award_value: Decimal | float | int | None,
) -> dict[str, Any]:
    """Hard gate for initial financing lane — $10,000 and up, no top limit."""
    if committed_award_value is None:
        return {
            "ok": False,
            "unknown": True,
            "reason": "committed_base_award_value_unknown",
            "threshold": float(INITIAL_MIN_COMMITTED_AWARD_USD),
            "exclusive": False,
        }
    try:
        value = Decimal(str(committed_award_value))
    except Exception:
        return {
            "ok": False,
            "unknown": True,
            "reason": "committed_base_award_value_unparseable",
            "threshold": float(INITIAL_MIN_COMMITTED_AWARD_USD),
            "exclusive": False,
        }
    ok = value >= INITIAL_MIN_COMMITTED_AWARD_USD
    return {
        "ok": ok,
        "unknown": False,
        "value": float(value),
        "threshold": float(INITIAL_MIN_COMMITTED_AWARD_USD),
        "exclusive": False,
        "reason": None if ok else "committed_award_below_threshold",
    }


def gross_margin_pct(
    *,
    bid_revenue: Decimal | float | int | None,
    landed_fulfillment_cost: Decimal | float | int | None,
) -> dict[str, Any]:
    """Gross margin = (Revenue − landed cost) / Revenue. Never confuse with markup."""
    if bid_revenue is None or landed_fulfillment_cost is None:
        return {"ok": False, "unknown": True, "margin": None, "reason": "inputs_unknown"}
    try:
        revenue = Decimal(str(bid_revenue))
        cost = Decimal(str(landed_fulfillment_cost))
    except Exception:
        return {"ok": False, "unknown": True, "margin": None, "reason": "inputs_unparseable"}
    if revenue <= 0:
        return {"ok": False, "unknown": False, "margin": None, "reason": "revenue_not_positive"}
    margin = (revenue - cost) / revenue
    return {
        "ok": True,
        "unknown": False,
        "margin": float(margin.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
        "revenue": float(revenue),
        "landed_cost": float(cost),
        "reason": None,
    }


def meets_gross_margin_before_financing(
    *,
    bid_revenue: Decimal | float | int | None,
    landed_fulfillment_cost: Decimal | float | int | None,
    minimum: Decimal | None = None,
) -> dict[str, Any]:
    floor = minimum if minimum is not None else GROSS_MARGIN_MIN_BEFORE_FINANCING
    result = gross_margin_pct(
        bid_revenue=bid_revenue, landed_fulfillment_cost=landed_fulfillment_cost
    )
    if not result.get("ok"):
        return {**result, "meets_minimum": False, "minimum": float(floor)}
    margin = Decimal(str(result["margin"]))
    meets = margin >= floor
    return {
        **result,
        "meets_minimum": meets,
        "minimum": float(floor),
        "reason": None if meets else "gross_margin_below_minimum_before_financing",
    }


def min_bid_for_gross_margin(
    landed_fulfillment_cost: Decimal | float | int,
    *,
    margin: Decimal | None = None,
) -> Decimal:
    """Selling price required for target gross margin (20% ⇒ 125% of landed cost)."""
    cost = Decimal(str(landed_fulfillment_cost))
    m = margin if margin is not None else GROSS_MARGIN_MIN_BEFORE_FINANCING
    if m >= 1:
        raise ValueError("margin must be < 1")
    return (cost / (Decimal("1") - m)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def evaluate_lane_eligibility(
    *,
    lane_id: str,
    committed_award_value: Decimal | float | int | None,
    bid_revenue: Decimal | float | int | None = None,
    landed_fulfillment_cost: Decimal | float | int | None = None,
    owner_cash_required: Decimal | float | int | None = None,
    personal_guarantee_required: bool | None = None,
    personal_credit_inquiry_required: bool | None = None,
) -> dict[str, Any]:
    """Evaluate one financing lane. Missing inputs → unknown, not pass."""
    lane = financing_lane(lane_id)
    if not lane:
        return {"ok": False, "lane_id": lane_id, "reason": "unknown_lane"}
    if not lane.get("active"):
        return {"ok": False, "lane_id": lane_id, "reason": "lane_inactive"}

    blockers: list[str] = []
    unknowns: list[str] = []

    # Committed award threshold
    min_award = Decimal(str(lane.get("min_committed_award_usd") or 0))
    exclusive = bool(lane.get("min_committed_award_exclusive"))
    if committed_award_value is None:
        if min_award > 0:
            unknowns.append("committed_base_award_value")
    else:
        value = Decimal(str(committed_award_value))
        if exclusive and not (value > min_award):
            blockers.append("committed_award_below_lane_threshold")
        elif not exclusive and value < min_award:
            blockers.append("committed_award_below_lane_threshold")

    # Gross margin before financing
    margin_check = meets_gross_margin_before_financing(
        bid_revenue=bid_revenue,
        landed_fulfillment_cost=landed_fulfillment_cost,
        minimum=Decimal(str(lane.get("gross_margin_min_before_financing") or GROSS_MARGIN_MIN_BEFORE_FINANCING)),
    )
    if margin_check.get("unknown"):
        if bid_revenue is not None or landed_fulfillment_cost is not None:
            unknowns.append("gross_margin_inputs")
    elif not margin_check.get("meets_minimum"):
        blockers.append(margin_check.get("reason") or "gross_margin_fail")

    # Owner hard requirements
    cash_max = Decimal(str(lane.get("owner_cash_required_upfront_max") or 0))
    if owner_cash_required is None:
        unknowns.append("owner_cash_required")
    else:
        if Decimal(str(owner_cash_required)) > cash_max:
            blockers.append("owner_cash_required_exceeds_lane_max")

    if personal_guarantee_required is True and not lane.get("personal_guarantees_allowed"):
        blockers.append("personal_guarantee_required")
    if personal_credit_inquiry_required is True and not lane.get(
        "personal_credit_inquiries_allowed"
    ):
        blockers.append("personal_credit_inquiry_required")

    ok = not blockers and not unknowns
    return {
        "ok": ok,
        "lane_id": lane_id,
        "label": lane.get("label"),
        "blockers": blockers,
        "unknowns": unknowns,
        "margin": margin_check,
        "lane": lane,
    }


def policy_snapshot() -> dict[str, Any]:
    from m3.policy.financing_workflow import financing_workflow_snapshot

    return {
        "initial_financing_lane_id": INITIAL_FINANCING_LANE_ID,
        "initial_min_committed_award_usd": float(INITIAL_MIN_COMMITTED_AWARD_USD),
        "initial_threshold_exclusive": False,
        "max_committed_award_usd": None,  # no top limit (owner, 2026-12-03)
        "preliminary_pursuit_target_usd": float(PRELIMINARY_PURSUIT_TARGET_USD),
        "primary_pursuit_preference_usd": float(PRIMARY_PURSUIT_PREFERENCE_USD),
        "value_lanes": (
            "unestablished means the amount is not known and is not treated as low; "
            "below_retention is a confirmed amount under $10,000; "
            "retention is $10,000 through $99,999.99; "
            "primary is $100,000 and up. Worth Reviewing uses the $10,000 floor "
            "plus verified commercial evidence. Primary is a ranking preference."
        ),
        "gross_margin_min_before_financing": float(GROSS_MARGIN_MIN_BEFORE_FINANCING),
        "after_financing_profit_floor_usd": float(AFTER_FINANCING_PROFIT_FLOOR_USD),
        "owner_hard_requirements": {
            k: (float(v) if isinstance(v, Decimal) else v)
            for k, v in OWNER_HARD_REQUIREMENTS.items()
        },
        "value_field_kinds": list(VALUE_FIELD_KINDS),
        "readiness_stages": list(READINESS_STAGES),
        "financing_lanes": financing_lanes(),
        "financing_workflow": financing_workflow_snapshot(),
        "automatic_bid_submission": False,
        "final_financing_required_for_bid_ready": False,
        "final_financing_required_for_fulfillment": True,
        "note": (
            "Policy is authoritative in application code; AI instructions must not override. "
            "Preliminary financing qualification is not guaranteed funding. "
            "Final financing approval is post-award only."
        ),
    }
