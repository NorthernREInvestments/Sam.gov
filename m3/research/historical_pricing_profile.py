"""Multi-angle historical pricing / competition intelligence profiles.

Deterministic statistics. OpenAI may interpret; it must not invent awards.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from statistics import median
from typing import Any

from m3.policy.owner_settings import estimated_financing_expense, load_owner_settings
from m3.policy.qualification import (
    GROSS_MARGIN_MIN_BEFORE_FINANCING,
    HISTORICAL_PRICE_ESCALATION_PCT_PER_YEAR,
)
from m3.research.historical_match import normalize_award_record


EVIDENCE_TIERS = (
    "tier1_exact_same_buyer",
    "tier2_exact_other_buyer",
    "tier3_verified_equivalent",
    "tier4_closely_comparable",
    "tier5_current_commercial",
    "tier6_general_market_context",
)

# Owner preference (see historical_comparison_policy): exact+comparable qty →
# exact different qty → tech equivalent → closely comparable → similar scope.
# Exact awards are preferred but never required for research-complete / Quote Ready.


def _money(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _f(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _award_age_years(value: Any, *, today: Any = None) -> float:
    """Whole years (fractional) between an award date and today; 0 if unknown."""
    from datetime import date, datetime

    if value is None:
        return 0.0
    if isinstance(value, datetime):
        d = value.date()
    elif isinstance(value, date):
        d = value
    else:
        s = str(value).strip()
        d = None
        for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
            try:
                d = datetime.strptime(s[:10], fmt).date()
                break
            except Exception:
                continue
        if d is None:
            try:
                d = datetime.fromisoformat(s.replace("Z", "+00:00")).date()
            except Exception:
                return 0.0
    t = today or date.today()
    return max(0.0, (t - d).days / 365.25)


def age_adjusted_unit_average(
    rows: list[dict[str, Any]], *, today: Any = None
) -> dict[str, Any] | None:
    """Owner ballpark: average the historical unit prices, but first escalate
    each to today's dollars — a 5-year-old price is considerably lower than
    last year's and must not drag the average down raw.

    Escalation: HISTORICAL_PRICE_ESCALATION_PCT_PER_YEAR (default 4%/yr,
    age capped at 10 years). Labeled planning assumption, never a verified
    current price.
    """
    esc = float(HISTORICAL_PRICE_ESCALATION_PCT_PER_YEAR)
    used: list[dict[str, Any]] = []
    for r in rows or []:
        p = _f(r.get("unit_price"))
        if p is None or p <= 0:
            continue
        age = _award_age_years(r.get("award_date"), today=today)
        adjusted = p * ((1 + esc) ** min(age, 10.0))
        used.append(
            {
                "unit_price": p,
                "award_date": r.get("award_date"),
                "awardee": r.get("awardee"),
                "age_years": round(age, 2),
                "adjusted_unit_price": round(adjusted, 4),
            }
        )
    if not used:
        return None
    avg = sum(u["adjusted_unit_price"] for u in used) / len(used)
    raw_avg = sum(u["unit_price"] for u in used) / len(used)
    return {
        "method": "escalate_each_price_to_today_then_average",
        "average_unit_price": round(avg, 4),
        "raw_average_unit_price": round(raw_avg, 4),
        "count": len(used),
        "escalation_pct_per_year": esc,
        "age_cap_years": 10,
        "oldest_age_years": max(u["age_years"] for u in used),
        "newest_age_years": min(u["age_years"] for u in used),
        "prices": used,
    }


def classify_evidence_tier(row: dict[str, Any], *, current_buyer: str | None = None) -> str:
    match = str(row.get("match_class") or "").upper()
    relevance = str(row.get("relevance") or "").upper()
    buyer = str(row.get("buyer") or row.get("awarding_agency") or "").lower()
    cur = (current_buyer or "").lower()
    if "EXACT" in match and cur and cur in buyer:
        return "tier1_exact_same_buyer"
    if "EXACT" in match:
        return "tier2_exact_other_buyer"
    if relevance in {"VERIFIED_COMPARABLE", "QUALIFIED_COMPARABLE"}:
        return "tier3_verified_equivalent"
    if row.get("pricing_type") in {"retail", "msrp", "distributor_list", "catalog_list_price"}:
        return "tier5_current_commercial"
    if relevance == "MARKET_CONTEXT_ONLY":
        return "tier6_general_market_context"
    return "tier4_closely_comparable"


def dedupe_historical_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate mirrors of the same award; do not invent distinct purchases."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for r in rows:
        award_id = str(r.get("award_id") or r.get("Award ID") or "").strip().lower()
        identity = "|".join(
            [
                award_id,
                str(r.get("solicitation_id") or "").strip().lower(),
                str(r.get("buyer") or r.get("awarding_agency") or "").strip().lower(),
                str(r.get("awardee") or r.get("Recipient Name") or "").strip().lower(),
                str(r.get("award_date") or r.get("Start Date") or "").strip().lower(),
                str(r.get("unit_price") or "").strip().lower(),
                str(r.get("total_award_value") or r.get("Award Amount") or "").strip().lower(),
            ]
        )
        # Prefer stable award_id when present — mirrors with different URLs collapse.
        if award_id:
            key = f"id:{award_id}|{identity}"
        elif identity.strip("|"):
            key = f"fields:{identity}"
        else:
            key = (
                f"url:{r.get('source_url')}|{r.get('unit_price')}|{r.get('total_award_value')}"
            ).lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def build_historical_pricing_profile(
    *,
    current_quantity: float | None,
    current_buyer: str | None = None,
    current_nsn: str | None = None,
    current_mpn: str | None = None,
    awards: list[dict[str, Any]] | None = None,
    commercial_prices: list[dict[str, Any]] | None = None,
    proposed_bid_value: float | None = None,
    current_is_supply_only: bool | None = None,
) -> dict[str, Any]:
    from m3.research.historical_comparison_policy import (
        enrich_award_with_comparison_policy,
        historical_policy_stamp,
        sort_awards_by_preference,
    )

    raw = dedupe_historical_rows(list(awards or []))
    normalized = [
        normalize_award_record(r, current_nsn=current_nsn, current_mpn=current_mpn) for r in raw
    ]
    enriched: list[dict[str, Any]] = []
    for row in normalized:
        row["evidence_tier"] = classify_evidence_tier(row, current_buyer=current_buyer)
        enriched.append(
            enrich_award_with_comparison_policy(
                row,
                current_quantity=current_quantity,
                current_is_supply_only=current_is_supply_only,
            )
        )
    normalized = sort_awards_by_preference(
        enriched, current_quantity=current_quantity
    )

    exact = [
        r
        for r in normalized
        if r.get("evidence_tier") in {"tier1_exact_same_buyer", "tier2_exact_other_buyer"}
        and (r.get("unit_price") is not None or r.get("total_award_value") is not None)
    ]
    # Prefer unit prices for stats; fall back to extended totals only when qty==1 context
    exact_unit_rows = [r for r in exact if r.get("unit_price") is not None]
    exact_extended = [
        r
        for r in exact
        if r.get("unit_price") is None
        and r.get("total_award_value") is not None
        and str(r.get("pricing_type") or "") in {"awarded_extended_price", "awarded_line_item_price"}
    ]
    comparable = [
        r
        for r in normalized
        if r.get("evidence_tier") in {"tier3_verified_equivalent", "tier4_closely_comparable"}
        and r.get("unit_price") is not None
    ]
    unit_prices = [_f(r.get("unit_price")) for r in exact_unit_rows]
    unit_prices = [u for u in unit_prices if u is not None]
    extended_totals = [_f(r.get("total_award_value")) for r in exact_extended]
    extended_totals = [u for u in extended_totals if u is not None]
    comp_prices = [_f(r.get("unit_price")) for r in comparable]
    comp_prices = [u for u in comp_prices if u is not None]

    buyers = {
        str(r.get("buyer") or r.get("awarding_agency") or "").strip()
        for r in normalized
        if (r.get("buyer") or r.get("awarding_agency"))
    } - {""}

    value_range = None
    qty = _f(current_quantity)
    if qty and qty > 0 and unit_prices:
        lo, hi = min(unit_prices), max(unit_prices)
        value_range = {
            "low": float(_money(Decimal(str(lo * qty)))),
            "high": float(_money(Decimal(str(hi * qty)))),
            "basis": "exact_product_historical_unit_prices_x_current_qty",
            "supported_estimated_purchase_value": True,
            "confirmed_awarded_value": False,
        }
    elif extended_totals:
        lo, hi = min(extended_totals), max(extended_totals)
        value_range = {
            "low": float(_money(Decimal(str(lo)))),
            "high": float(_money(Decimal(str(hi)))),
            "basis": "exact_product_historical_awarded_extended_price",
            "supported_estimated_purchase_value": True,
            "confirmed_awarded_value": False,
            "limitation": (
                "Extended historical award totals for exact product descriptions; "
                "unit price pending verified historical quantity. "
                f"Current solicitation qty={qty}."
            ),
        }
    elif qty and qty > 0 and comp_prices:
        lo, hi = min(comp_prices), max(comp_prices)
        value_range = {
            "low": float(_money(Decimal(str(lo * qty)))),
            "high": float(_money(Decimal(str(hi * qty)))),
            "basis": "comparable_product_historical_unit_prices_x_current_qty",
            "supported_estimated_purchase_value": True,
            "confirmed_awarded_value": False,
            "limitation": "comparable_not_exact",
        }

    from m3.policy.qualification import INITIAL_MIN_COMMITTED_AWARD_USD

    settings = load_owner_settings()
    threshold = float(
        settings.get("min_committed_award_usd") or INITIAL_MIN_COMMITTED_AWARD_USD
    )
    exclusive = False  # owner (2026-12-03): $10k and up — inclusive, no top limit
    financing_lane_candidate = False
    value_research_priority = False
    if value_range:
        # Range crosses / exceeds threshold → prioritize research
        if value_range["high"] > threshold or (not exclusive and value_range["high"] >= threshold):
            value_research_priority = True
        if value_range["low"] > threshold or (not exclusive and value_range["low"] >= threshold):
            financing_lane_candidate = True  # supported estimate only — not final gate

    # Sourcing targets from proposed bid or mid of range
    bid = _f(proposed_bid_value)
    if bid is None and value_range:
        bid = (value_range["low"] + value_range["high"]) / 2.0
    max_landed = None
    financing = None
    projected = None
    if bid is not None:
        margin = Decimal(str(settings.get("gross_margin_min_before_financing") or GROSS_MARGIN_MIN_BEFORE_FINANCING))
        max_landed = float(_money(Decimal(str(bid)) * (Decimal("1") - margin)))
        financing = estimated_financing_expense(bid)
        if financing.get("ok") and max_landed is not None:
            projected = float(
                _money(Decimal(str(bid)) - Decimal(str(max_landed)) - Decimal(str(financing["expense"])))
            )

    bidder_counts = [
        int(r["bidder_count"])
        for r in normalized
        if r.get("bidder_count") not in (None, "", "unknown")
        and str(r.get("bidder_count")).isdigit()
    ]

    exact_adj = age_adjusted_unit_average(exact_unit_rows)
    comparable_adj = age_adjusted_unit_average(comparable)
    representative = None
    representative_basis = None
    if exact_adj:
        representative = exact_adj["average_unit_price"]
        representative_basis = {**exact_adj, "basis": "exact_product_age_adjusted_average"}
    elif comparable_adj:
        representative = comparable_adj["average_unit_price"]
        representative_basis = {
            **comparable_adj,
            "basis": "comparable_product_age_adjusted_average",
        }
    adjusted_exact_prices = [
        u["adjusted_unit_price"] for u in (exact_adj or {}).get("prices", [])
    ]

    preference_counts = {
        "exact_comparable_qty": sum(1 for r in normalized if r.get("preference_rank") == 1),
        "exact_different_qty": sum(1 for r in normalized if r.get("preference_rank") == 2),
        "tech_equivalent": sum(1 for r in normalized if r.get("preference_rank") == 3),
        "closely_comparable": sum(1 for r in normalized if r.get("preference_rank") == 4),
        "similar_scope": sum(1 for r in normalized if r.get("preference_rank") == 5),
    }
    comparisons = [
        r.get("comparison")
        for r in normalized
        if isinstance(r.get("comparison"), dict)
    ]
    policy = historical_policy_stamp(
        searched=True,
        usable_unit_prices=len(unit_prices) + len(comp_prices),
        award_count=len(normalized),
        comparable_count=len(comparable) + preference_counts["closely_comparable"]
        + preference_counts["similar_scope"]
        + preference_counts["tech_equivalent"],
        research_outcome=(
            "usable_evidence"
            if (unit_prices or comp_prices)
            else ("search_complete_no_relevant_results" if not normalized else "partial")
        ),
    )

    return {
        "ok": True,
        "observations": len(normalized),
        "distinct_buyers": len(buyers),
        "exact_product_observations": len(exact),
        "comparable_product_observations": len(comparable),
        "unit_price_stats_exact": _stats(unit_prices),
        "unit_price_stats_comparable": _stats(comp_prices),
        "unit_price_stats_exact_age_adjusted": _stats(adjusted_exact_prices),
        "median_unit_price": (
            float(median(adjusted_exact_prices)) if adjusted_exact_prices else None
        ),
        "representative_unit_price": representative,
        "representative_unit_price_basis": representative_basis,
        "supported_contract_value_range": value_range,
        "value_research_priority": value_research_priority,
        "supported_estimate_meets_initial_lane_floor": financing_lane_candidate,
        "financing_gate_uses_confirmed_committed_value_only": True,
        "recommended_preliminary_bid_range": value_range,
        "maximum_acceptable_landed_cost": max_landed,
        "estimated_financing": financing,
        "potential_pre_tax_profit_at_max_landed": projected,
        "historical_bidder_count_range": (
            {"low": min(bidder_counts), "high": max(bidder_counts), "median": float(median(bidder_counts))}
            if bidder_counts
            else None
        ),
        "bidder_count_unavailable_is_not_low_competition": True,
        "commercial_prices": commercial_prices or [],
        "awards": normalized,
        "comparisons": comparisons,
        "preference_counts": preference_counts,
        "owner_comparison_policy": policy,
        "exact_historical_match_not_required": True,
        "research_angles": {
            "same_buyer_exact": any(r.get("evidence_tier") == "tier1_exact_same_buyer" for r in normalized),
            "other_agency_exact": any(r.get("evidence_tier") == "tier2_exact_other_buyer" for r in normalized),
            "comparable": bool(comparable),
            "commercial": bool(commercial_prices),
        },
        "guaranteed_funding": False,
        "calculation_authority": "m3.research.historical_pricing_profile",
    }


def _stats(values: list[float]) -> dict[str, Any] | None:
    if not values:
        return None
    return {
        "count": len(values),
        "low": min(values),
        "high": max(values),
        "median": float(median(values)),
        "average": float(sum(values) / len(values)),
        "most_recent_proxy": values[0],  # caller should sort by date when available
    }


def max_supplier_merchandise_cost(
    *,
    proposed_bid_value: float,
    other_fulfillment_costs: float = 0.0,
    margin: float | None = None,
) -> dict[str, Any]:
    """Max merchandise cost after reserving margin and other landed costs."""
    settings = load_owner_settings()
    m = Decimal(str(margin if margin is not None else settings.get("gross_margin_min_before_financing") or 0.20))
    bid = Decimal(str(proposed_bid_value))
    max_landed = bid * (Decimal("1") - m)
    other = Decimal(str(other_fulfillment_costs or 0))
    max_merch = max_landed - other
    fin = estimated_financing_expense(float(bid))
    return {
        "proposed_bid_value": float(bid),
        "minimum_gross_margin": float(m),
        "maximum_acceptable_landed_cost": float(_money(max_landed)),
        "other_fulfillment_costs": float(_money(other)),
        "maximum_acceptable_supplier_merchandise_cost": float(_money(max_merch)),
        "estimated_financing": fin,
        "projected_profit_if_at_max_landed": float(
            _money(bid - max_landed - Decimal(str((fin or {}).get("expense") or 0)))
        )
        if fin.get("ok")
        else None,
        "note": "Do not confuse maximum landed cost with maximum supplier merchandise cost.",
    }
