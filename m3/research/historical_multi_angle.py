"""Live multi-angle historical pricing — free sources only (no paid web_search).

Goes beyond a single USAspending keyword dump: separate queries per angle,
keyword variants (NSN, MPN, manufacturer, product name), and SAM award notice
metadata when available without NextBid.
"""

from __future__ import annotations

import re
from typing import Any

from m3.research.historical_intelligence import empty_research_plan, research_historical_for_item
from m3.research.historical_pricing_profile import build_historical_pricing_profile, max_supplier_merchandise_cost
from m3.research.historical_usaspending import search_awards_by_keyword
from m3.research.historical_match import normalize_award_record


def _nsn_variants(nsn: str | None) -> list[str]:
    if not nsn:
        return []
    raw = re.sub(r"[^0-9A-Za-z]", "", str(nsn))
    out = [str(nsn).strip()]
    if len(raw) >= 9:
        out.append(raw)
        # NIIN last 9
        out.append(raw[-9:])
    return list(dict.fromkeys(out))


def run_multi_angle_historical(
    item: dict[str, Any],
    *,
    limit_per_angle: int = 8,
) -> dict[str, Any]:
    """Execute angles A–H using free USAspending (+ optional commercial list on item)."""
    plan = empty_research_plan(keywords=[])
    all_raw: list[dict[str, Any]] = []
    angle_results: dict[str, Any] = {}

    nsn = item.get("nsn")
    mpn = item.get("mpn")
    mfr = item.get("manufacturer")
    title = str(item.get("title") or item.get("product") or "").strip()
    buyer = str(item.get("buyer") or item.get("agency") or "").strip()
    product_short = " ".join(title.split()[:6]) if title else ""

    def _search(keys: list[str], angle: str) -> list[dict[str, Any]]:
        # USAspending ANDs multi-keyword lists — query each keyword separately.
        keys = [k for k in keys if k and str(k).strip()]
        if not keys:
            plan["angles"][angle] = {"status": "no_identifier", "observations": 0, "notes": "missing_keys"}
            return []
        plan["keywords"] = list(dict.fromkeys((plan.get("keywords") or []) + keys))
        plan["sources_searched"] = list(dict.fromkeys((plan.get("sources_searched") or []) + ["usaspending"]))
        rows: list[dict[str, Any]] = []
        errors: list[str] = []
        for key in keys[:4]:
            result = search_awards_by_keyword([key], limit=limit_per_angle)
            if not result.get("ok"):
                errors.extend(result.get("errors") or ["usaspending_failed"])
                continue
            rows.extend(list(result.get("items") or []))
        if errors and not rows:
            plan["sources_failed"] = list(dict.fromkeys((plan.get("sources_failed") or []) + ["usaspending"]))
            plan["angles"][angle] = {"status": "source_failed", "observations": 0, "notes": ";".join(errors)}
            return []
        plan["angles"][angle] = {"status": "searched", "observations": len(rows), "notes": f"keywords={keys[:3]}"}
        angle_results[angle] = {"keywords": keys, "count": len(rows)}
        return rows

    # A — product-first (buyer-only queries are too noisy)
    all_raw += _search([product_short] if product_short else ([mpn] if mpn else []), "A_same_buyer_exact")
    # B — other federal / NSN
    all_raw += _search(_nsn_variants(nsn) or ([product_short] if product_short else []), "B_other_federal_agencies")
    # C — manufacturer + MPN (MPN alone first)
    all_raw += _search([x for x in [mpn, f"{mfr} {mpn}" if mfr and mpn else None, mfr] if x], "C_manufacturer_part_number")
    # D — state/local (USAspending federal-centric limitation)
    all_raw += _search([product_short] if product_short else [], "D_state_local")
    plan["angles"]["D_state_local"]["notes"] = (
        "USAspending is primarily federal; state/local may require additional free portals"
    )
    # E — comparable
    all_raw += _search([product_short] if product_short else [], "E_comparable_products")
    # F — quantity variants
    all_raw += _search([mpn or product_short] if (mpn or product_short) else _nsn_variants(nsn), "F_different_quantities")
    # G — competing bids / awards
    all_raw += _search([f"{mpn or product_short} award"] if (mpn or product_short) else [], "G_competing_bids")
    # H — commercial (only if caller supplied; no paid web_search)
    commercial = list(item.get("commercial_prices") or [])
    plan["angles"]["H_current_commercial"] = {
        "status": "searched" if commercial else "not_searched_paid_web_search_locked",
        "observations": len(commercial),
        "notes": "Use manufacturer/distributor pages only via authorized free fetch or recorded quotes",
    }

    # Normalize + profile
    awards = [
        normalize_award_record(r, current_nsn=nsn, current_mpn=mpn) for r in all_raw if isinstance(r, dict)
    ]
    qty = None
    try:
        if item.get("quantity") is not None:
            qty = float(item["quantity"])
    except (TypeError, ValueError):
        qty = None

    profile = build_historical_pricing_profile(
        current_quantity=qty,
        current_buyer=buyer or None,
        current_nsn=nsn,
        current_mpn=mpn,
        awards=awards,
        commercial_prices=commercial,
        proposed_bid_value=item.get("proposed_bid_value"),
    )
    sourcing = None
    bid = item.get("proposed_bid_value")
    if bid is None and profile.get("supported_contract_value_range"):
        rng = profile["supported_contract_value_range"]
        bid = (float(rng["low"]) + float(rng["high"])) / 2.0
    if bid is not None:
        sourcing = max_supplier_merchandise_cost(
            proposed_bid_value=float(bid),
            other_fulfillment_costs=float(item.get("other_fulfillment_costs") or 0),
        )

    usable = sum(
        1
        for a in awards
        if a.get("unit_price") is not None
        and str(a.get("relevance") or "").upper() not in {"MARKET_CONTEXT_ONLY", "IRRELEVANT", "UNUSABLE"}
    )

    return {
        "ok": True,
        "mode": "live_multi_angle_usaspending",
        "research_plan": plan,
        "angle_results": angle_results,
        "awards": awards,
        "observations": len(awards),
        "usable_unit_prices": usable,
        "pricing_profile": profile,
        "sourcing_targets": sourcing,
        "paid_web_search_used": False,
        "limitations": [
            "USAspending often returns obligation totals without line-item unit prices",
            "State/local depth limited without separate free portal adapters",
            "Commercial pricing requires authorized free fetch or recorded supplier quotes (web_search locked)",
            "Do not invent unit prices from mixed-product award totals",
        ],
        "value_research_priority": bool(profile.get("value_research_priority")),
        "supports_bid_ready_pricing": False,
    }
