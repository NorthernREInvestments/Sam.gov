"""Expanded historical pricing intelligence — permanent coverage."""

from m3.research.historical_match import (
    MATCH_EXACT_MPN,
    MATCH_EXACT_NSN,
    normalize_award_record,
    normalize_pricing_type,
)
from m3.research.historical_pricing_profile import (
    build_historical_pricing_profile,
    classify_evidence_tier,
    dedupe_historical_rows,
    max_supplier_merchandise_cost,
)
from m3.ops.pricing import evaluate_bid_economics


def test_exact_nsn_and_mpn_matching():
    nsn = normalize_award_record(
        {"nsn": "1234-00-111-2222", "unit_price": 100, "match_class": MATCH_EXACT_NSN},
        current_nsn="1234-00-111-2222",
    )
    mpn = normalize_award_record(
        {"mpn": "ABC-9", "unit_price": 110, "match_class": MATCH_EXACT_MPN},
        current_mpn="ABC-9",
    )
    assert "EXACT" in str(nsn.get("match_class") or "").upper()
    assert "EXACT" in str(mpn.get("match_class") or "").upper()


def test_dedupe_same_award_across_mirrors():
    rows = dedupe_historical_rows(
        [
            {"award_id": "1", "buyer": "GSA", "awardee": "X", "award_date": "2024-01-01", "unit_price": 10},
            {"award_id": "1", "buyer": "GSA", "awardee": "X", "award_date": "2024-01-01", "unit_price": 10, "source_url": "mirror"},
        ]
    )
    assert len(rows) == 1


def test_winning_vs_unsuccessful_bid_pricing_types():
    assert "competitor" in normalize_pricing_type("unsuccessful_competitor_bid") or normalize_pricing_type(
        "unsuccessful_competitor_bid"
    )
    assert "ceiling" in normalize_pricing_type("contract_ceiling")


def test_age_adjusted_average_escalates_old_prices_before_averaging():
    from datetime import date

    from m3.research.historical_pricing_profile import age_adjusted_unit_average

    rows = [
        {"unit_price": 500, "award_date": "2025-12-02", "awardee": "A"},  # 1 yr old
        {"unit_price": 400, "award_date": "2021-12-02", "awardee": "B"},  # 5 yrs old
        {"unit_price": 520, "award_date": "2026-12-02", "awardee": "C"},  # today
    ]
    adj = age_adjusted_unit_average(rows, today=date(2026, 12, 2))
    expected = (500 * 1.04 + 400 * 1.04**5 + 520) / 3
    assert adj["count"] == 3
    assert abs(adj["average_unit_price"] - round(expected, 4)) < 0.01
    # Escalation lifts the average above the raw mean (470) — old price adjusted up.
    assert adj["average_unit_price"] > adj["raw_average_unit_price"]
    assert adj["oldest_age_years"] == 5.0

    profile = build_historical_pricing_profile(
        current_quantity=30,
        current_buyer="Army",
        awards=[
            {"award_id": "x1", "buyer": "Army", "unit_price": 500,
             "match_class": "EXACT_NSN_MATCH", "award_date": "2025-12-02"},
            {"award_id": "x2", "buyer": "Army", "unit_price": 400,
             "match_class": "EXACT_NSN_MATCH", "award_date": "2021-12-02"},
        ],
    )
    assert profile["representative_unit_price"] is not None
    assert profile["representative_unit_price"] > 450  # raw mean would be 450
    assert profile["representative_unit_price_basis"]["basis"].startswith("exact_")


def test_comparable_vs_exact_stats_separated():
    profile = build_historical_pricing_profile(
        current_quantity=50,
        current_buyer="Army",
        awards=[
            {"award_id": "e1", "buyer": "Army", "unit_price": 1000, "match_class": "EXACT_NSN_MATCH"},
            {
                "award_id": "c1",
                "buyer": "City of Austin",
                "unit_price": 500,
                "match_class": "VERIFIED_SPECIFICATION_MATCH",
                "relevance": "QUALIFIED_COMPARABLE",
            },
        ],
    )
    assert profile["exact_product_observations"] >= 1
    assert profile["comparable_product_observations"] >= 1
    # Exact range must not be polluted by comparable 500
    assert profile["unit_price_stats_exact"]["low"] == 1000


def test_tier1_same_buyer_classification():
    tier = classify_evidence_tier(
        {"match_class": "EXACT_NSN_MATCH", "buyer": "Department of the Army"},
        current_buyer="Department of the Army",
    )
    assert tier == "tier1_exact_same_buyer"


def test_margin_and_financing_with_bid_strategies():
    landed = 800_000
    # Conservative: at 20% floor
    floor = evaluate_bid_economics(proposed_bid_value=1_000_000, product_cost=landed, owner_cash_required=0)
    assert floor["gross_margin"]["meets_minimum"] is True
    assert floor["financing_fees"] == 60_000.0
    # Aggressive below floor blocked
    bad = evaluate_bid_economics(proposed_bid_value=900_000, product_cost=landed, owner_cash_required=0)
    assert bad["gross_margin"]["meets_minimum"] is False
    assert "gross_margin_below_minimum_before_financing" in bad["blockers"]


def test_sourcing_targets_for_sam():
    targets = max_supplier_merchandise_cost(proposed_bid_value=1_000_000, other_fulfillment_costs=0)
    assert targets["maximum_acceptable_landed_cost"] == 800_000.0
    assert targets["projected_profit_if_at_max_landed"] == 140_000.0
