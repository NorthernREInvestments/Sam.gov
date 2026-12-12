"""Owner historical comparison policy: preference tiers, composition, winners."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from m3.research.historical_comparison_policy import (
    PREF_EXACT_COMPARABLE_QTY,
    PREF_EXACT_DIFFERENT_QTY,
    PREF_SIMILAR_SCOPE,
    PREF_TECH_EQUIVALENT,
    build_comparison_record,
    composition_compatible_with_current,
    enrich_award_with_comparison_policy,
    filter_suppliers_excluding_prior_winners,
    historical_policy_stamp,
    preference_rank,
    sort_awards_by_preference,
)
from m3.research.historical_match import MATCH_BRAND_OR_EQUAL, MATCH_EXACT_MPN, MATCH_MARKET
from m3.research.historical_pricing_profile import build_historical_pricing_profile
from m3.research.quote_ready import build_quote_package


def test_preference_order_exact_qty_then_equivalent():
    exact_cmp = {
        "match_class": MATCH_EXACT_MPN,
        "quantity": 100,
        "unit_price": 10,
        "awardee": "Acme",
        "award_id": "A1",
        "award_date": "2024-01-01",
    }
    exact_diff = {
        "match_class": MATCH_EXACT_MPN,
        "quantity": 5000,
        "unit_price": 9,
        "awardee": "Beta",
        "award_id": "A2",
        "award_date": "2023-01-01",
    }
    equiv = {
        "match_class": MATCH_BRAND_OR_EQUAL,
        "quantity": 100,
        "unit_price": 11,
        "awardee": "Gamma",
        "award_id": "A3",
    }
    market = {"match_class": MATCH_MARKET, "quantity": 100, "award_id": "A4"}

    assert preference_rank(exact_cmp, current_quantity=120) == PREF_EXACT_COMPARABLE_QTY
    assert preference_rank(exact_diff, current_quantity=120) == PREF_EXACT_DIFFERENT_QTY
    assert preference_rank(equiv, current_quantity=120) == PREF_TECH_EQUIVALENT
    assert preference_rank(market, current_quantity=120) == PREF_SIMILAR_SCOPE

    ordered = sort_awards_by_preference(
        [
            enrich_award_with_comparison_policy(market, current_quantity=120),
            enrich_award_with_comparison_policy(equiv, current_quantity=120),
            enrich_award_with_comparison_policy(exact_diff, current_quantity=120),
            enrich_award_with_comparison_policy(exact_cmp, current_quantity=120),
        ],
        current_quantity=120,
    )
    assert [r["award_id"] for r in ordered] == ["A1", "A2", "A3", "A4"]


def test_comparison_record_fields_and_no_unit_without_qty():
    row = {
        "match_class": MATCH_EXACT_MPN,
        "match_reason": "Same MPN",
        "award_id": "X-1",
        "award_date": "2025-06-01",
        "total_award_value": 5000,
        "quantity": None,
        "awardee": "Winner Co",
        "bidder_count": 3,
        "source_url": "https://example.test/award",
        "product_similarities": ["same MPN"],
        "material_differences": [],
    }
    cmp = build_comparison_record(row, current_quantity=50)
    assert cmp["award_number"] == "X-1"
    assert cmp["award_date"] == "2025-06-01"
    assert cmp["award_amount"] == 5000
    assert cmp["winning_contractor"] == "Winner Co"
    assert cmp["competing_offers"] == 3
    assert cmp["unit_price"] is None
    assert cmp["exact_match_required_for_quote_ready"] is False
    assert cmp["source"].startswith("http") or cmp["source_url"]


def test_supply_only_vs_install_gates_unit_price():
    award = {
        "match_class": MATCH_EXACT_MPN,
        "quantity": 10,
        "unit_price": 100,
        "notes": "Includes installation and training",
        "awardee": "InstallInc",
        "award_id": "I1",
    }
    gate = composition_compatible_with_current(award, current_is_supply_only=True)
    assert gate["direct_comparison_ok"] is False
    assert gate["accounting_required"] is True

    enriched = enrich_award_with_comparison_policy(
        award, current_quantity=10, current_is_supply_only=True
    )
    assert enriched.get("unit_price") is None
    assert enriched.get("unit_price_composition_gated") is True
    assert enriched["comparison"]["composition_accounting_required"] is True


def test_profile_prefers_comparables_without_requiring_exact():
    profile = build_historical_pricing_profile(
        current_quantity=20,
        awards=[
            {
                "match_class": MATCH_BRAND_OR_EQUAL,
                "relevance": "QUALIFIED_COMPARABLE",
                "pricing_type": "awarded_unit_price",
                "unit_price": 55,
                "quantity": 20,
                "quantity_source": "award_detail",
                "quantity_verified": True,
                "single_product": True,
                "awardee": "EqCo",
                "award_date": "2024-05-01",
                "award_id": "EQ1",
                "match_reason": "Brand-or-equal equivalent",
            }
        ],
        commercial_prices=[{"unit_price": 60, "source": "catalog"}],
    )
    assert profile["exact_historical_match_not_required"] is True
    assert profile["owner_comparison_policy"]["exact_historical_award_mandatory"] is False
    assert profile["representative_unit_price"] is not None
    assert profile["preference_counts"]["tech_equivalent"] >= 1


def test_unavailable_stamp_does_not_auto_reject():
    stamp = historical_policy_stamp(
        searched=True,
        usable_unit_prices=0,
        award_count=0,
        comparable_count=0,
        research_outcome="search_complete_no_relevant_results",
    )
    assert stamp["historical_research_mandatory"] is True
    assert stamp["exact_historical_award_mandatory"] is False
    assert stamp["historical_pricing_unavailable"] is True
    assert stamp["do_not_fabricate"] is True
    assert stamp["do_not_auto_reject_when_unavailable"] is True


def test_prior_winners_excluded_from_quote_outreach():
    oid = uuid4()
    opp = SimpleNamespace(
        id=oid,
        title="Widgets",
        display_title="Widgets",
        solicitation_number="SPE1",
        deadline_at=None,
        status="saved",
        readiness_stage="quote_worthy",
        raw_evidence={
            "quote_ready": True,
            "supplier_research": {
                "candidates": [
                    {"name": "Good Distributor LLC", "email": "a@x.com"},
                    {"name": "Prior Winner Inc", "email": "b@x.com"},
                ]
            },
            "historical_research": {
                "prior_winners": ["Prior Winner Inc"],
                "awards": [{"awardee": "Prior Winner Inc"}],
            },
            "dual_pass": {"line_items": [{"description": "Widget", "quantity": 5}]},
        },
    )
    pkg = build_quote_package(opp)
    names = [s["name"] for s in pkg["suppliers_to_call"]]
    assert "Good Distributor LLC" in names
    assert "Prior Winner Inc" not in names
    assert any(e["name"] == "Prior Winner Inc" for e in pkg["prior_winners_excluded_from_outreach"])
    assert pkg["exact_historical_match_not_required"] is True


def test_filter_suppliers_helper():
    out = filter_suppliers_excluding_prior_winners(
        [{"name": "Alpha"}, {"name": "Beta Corp"}],
        ["Beta Corporation"],
    )
    assert len(out["suppliers"]) == 1
    assert out["suppliers"][0]["name"] == "Alpha"
    assert out["excluded_count"] == 1
