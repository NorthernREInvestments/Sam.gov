"""On-demand historical pricing / competition intelligence for an opportunity.

Does NOT create a historical warehouse. Free sources only on live path.
OpenAI web_search is never invoked here — caller must use openai tools with owner auth.
"""

from __future__ import annotations

from typing import Any

from m3.research.historical_match import normalize_award_record
from m3.research.historical_pricing_profile import (
    build_historical_pricing_profile,
    max_supplier_merchandise_cost,
)
from m3.research.historical_usaspending import search_awards_by_keyword


RESEARCH_ANGLES = (
    "A_same_buyer_exact",
    "B_other_federal_agencies",
    "C_manufacturer_part_number",
    "D_state_local",
    "E_comparable_products",
    "F_different_quantities",
    "G_competing_bids",
    "H_current_commercial",
)


def empty_research_plan(*, keywords: list[str] | None = None) -> dict[str, Any]:
    return {
        "angles": {
            a: {"status": "not_searched", "observations": 0, "notes": None} for a in RESEARCH_ANGLES
        },
        "keywords": list(keywords or []),
        "sources_searched": [],
        "sources_failed": [],
        "stopping_conditions": {
            "max_keywords": 5,
            "max_awards_per_angle": 10,
            "stop_when_exact_and_multi_buyer": True,
        },
    }


def build_keywords_from_opportunity(item: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    for field in ("nsn", "mpn", "product_category", "title", "solicitation_number"):
        val = item.get(field)
        if val and str(val).strip():
            keys.append(str(val).strip()[:80])
    body = str(item.get("body_text") or "")
    if body and len(keys) < 3:
        for line in body.splitlines():
            line = line.strip()
            if len(line) >= 8 and not line.lower().startswith("dla rfq"):
                keys.append(line[:80])
                break
    seen: set[str] = set()
    out: list[str] = []
    for k in keys:
        lk = k.lower()
        if lk not in seen:
            seen.add(lk)
            out.append(k)
    return out[:5]


def _mark_angle(plan: dict[str, Any], angle: str, *, status: str, observations: int = 0, notes: str | None = None) -> None:
    angles = plan.setdefault("angles", {})
    angles[angle] = {"status": status, "observations": observations, "notes": notes}


def research_historical_for_item(
    item: dict[str, Any],
    *,
    live_usaspending: bool = False,
    fixture_awards: list[dict[str, Any]] | None = None,
    commercial_prices: list[dict[str, Any]] | None = None,
    limit: int = 10,
    proposed_bid_value: float | None = None,
    quantity_lookups: list | None = None,
) -> dict[str, Any]:
    """Return normalized historical evidence + multi-angle pricing profile.

    ``live_usaspending`` hits the free USAspending API (no paid credits).
    Offline tests pass ``fixture_awards``.
    """
    keywords = build_keywords_from_opportunity(item)
    plan = empty_research_plan(keywords=keywords)
    raw_items: list[dict[str, Any]] = []
    errors: list[str] = []
    source = "fixture"

    if fixture_awards is not None:
        raw_items = list(fixture_awards)
        plan["sources_searched"].append("fixture")
        _mark_angle(plan, "A_same_buyer_exact", status="searched", observations=len(raw_items))
        _mark_angle(plan, "B_other_federal_agencies", status="searched", observations=len(raw_items))
        if item.get("mpn"):
            _mark_angle(plan, "C_manufacturer_part_number", status="searched", observations=len(raw_items))
        else:
            _mark_angle(plan, "C_manufacturer_part_number", status="no_identifier", notes="mpn_missing")
        _mark_angle(plan, "D_state_local", status="not_available_in_fixture_path", notes="fixture_scope")
        _mark_angle(plan, "E_comparable_products", status="evaluated_from_match_class")
        _mark_angle(plan, "F_different_quantities", status="evaluated_from_records")
        _mark_angle(plan, "G_competing_bids", status="evaluated_from_records")
        _mark_angle(
            plan,
            "H_current_commercial",
            status="searched" if commercial_prices else "not_searched",
            observations=len(commercial_prices or []),
        )
    elif live_usaspending:
        source = "usaspending"
        result = search_awards_by_keyword(keywords, limit=limit)
        plan["sources_searched"].append("usaspending")
        if not result.get("ok"):
            errors.extend(result.get("errors") or ["usaspending_failed"])
            plan["sources_failed"].append("usaspending")
            _mark_angle(plan, "B_other_federal_agencies", status="source_failed", notes="usaspending_failed")
        else:
            _mark_angle(
                plan,
                "B_other_federal_agencies",
                status="searched",
                observations=len(result.get("items") or []),
            )
        raw_items = list(result.get("items") or [])
        pricing_note = result.get("pricing_note")
        if item.get("nsn") or item.get("mpn"):
            _mark_angle(plan, "A_same_buyer_exact", status="partial", notes="buyer_filter_applied_in_profile")
            _mark_angle(plan, "C_manufacturer_part_number", status="partial", notes="identifier_matched_in_normalize")
        _mark_angle(plan, "D_state_local", status="not_searched", notes="federal_usaspending_only_this_pass")
        _mark_angle(plan, "E_comparable_products", status="evaluated_from_match_class")
        _mark_angle(plan, "F_different_quantities", status="evaluated_from_records")
        _mark_angle(plan, "G_competing_bids", status="evaluated_from_records")
        _mark_angle(
            plan,
            "H_current_commercial",
            status="searched" if commercial_prices else "not_searched",
            observations=len(commercial_prices or []),
        )
    else:
        pricing_note = "offline_mode_no_live_call"
        return {
            "ok": True,
            "mode": "offline_skipped",
            "keywords": keywords,
            "awards": [],
            "usable_unit_prices": 0,
            "market_context_only": 0,
            "errors": [],
            "note": "Pass live_usaspending=True or fixture_awards for evidence.",
            "pricing_note": pricing_note,
            "research_plan": plan,
            "pricing_profile": None,
        }

    pricing_note = locals().get("pricing_note") or (
        "Award totals become per-unit prices only as total ÷ quantity verified "
        "from the original solicitation (single-product awards, labeled derived)."
    )

    current = {
        "nsn": item.get("nsn"),
        "mpn": item.get("mpn"),
        "title": item.get("title"),
        "buyer": item.get("buyer") or item.get("buyer_name") or item.get("agency"),
        "quantity": item.get("quantity") or item.get("firm_quantity"),
    }
    # Locate the original contract behind each promising award and pull its
    # verified quantity — normalize then derives unit = total ÷ quantity.
    quantity_resolution: dict[str, Any] = {"resolved": 0, "external_lookups": 0, "by_source": {}}
    try:
        from m3.research.historical_quantity import attach_verified_quantities

        quantity_resolution = attach_verified_quantities(
            raw_items, lookups=quantity_lookups
        )
    except Exception:
        pass
    awards: list[dict[str, Any]] = []
    for row in raw_items:
        awards.append(
            normalize_award_record(
                row,
                current_nsn=current.get("nsn"),
                current_mpn=current.get("mpn"),
            )
        )

    usable = sum(
        1
        for a in awards
        if a.get("unit_price") is not None
        and str(a.get("relevance") or "").upper() not in {"MARKET_CONTEXT_ONLY", "IRRELEVANT"}
    )
    context_only = sum(
        1 for a in awards if str(a.get("relevance") or "").upper() == "MARKET_CONTEXT_ONLY"
    )

    qty = None
    try:
        if current.get("quantity") is not None:
            qty = float(current["quantity"])
    except (TypeError, ValueError):
        qty = None

    profile = build_historical_pricing_profile(
        current_quantity=qty,
        current_buyer=str(current.get("buyer") or "") or None,
        current_nsn=current.get("nsn"),
        current_mpn=current.get("mpn"),
        awards=awards,
        commercial_prices=commercial_prices,
        proposed_bid_value=proposed_bid_value,
    )

    sourcing = None
    bid = proposed_bid_value
    if bid is None and profile.get("recommended_preliminary_bid_range"):
        rng = profile["recommended_preliminary_bid_range"]
        bid = (float(rng["low"]) + float(rng["high"])) / 2.0
    if bid is not None:
        sourcing = max_supplier_merchandise_cost(proposed_bid_value=float(bid))

    derived = sum(1 for a in awards if a.get("unit_price_derived"))
    return {
        "ok": True,
        "mode": source,
        "keywords": keywords,
        "awards": awards,
        "usable_unit_prices": usable,
        "derived_unit_prices": derived,
        "quantity_resolution": quantity_resolution,
        "market_context_only": context_only,
        "errors": errors,
        "pricing_note": pricing_note,
        "research_plan": plan,
        "pricing_profile": profile,
        "sourcing_targets": sourcing,
        "supports_quote_worthy_outreach": bool(
            usable > 0 or context_only > 0 or (profile or {}).get("value_research_priority")
        ),
        "supports_bid_ready_pricing": False,  # never — firm supplier quote still required
        "value_research_priority": bool((profile or {}).get("value_research_priority")),
        "supported_contract_value_range": (profile or {}).get("supported_contract_value_range"),
        "financing_gate_uses_confirmed_committed_value_only": True,
        "missing_historical_observation_is_not_solicitation_noncompliance": True,
    }
