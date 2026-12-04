"""Central qualification policy + pricing + readiness (offline)."""

from decimal import Decimal

from m3.ops.pricing import evaluate_bid_economics, price_floor_summary
from m3.ops.readiness import evaluate_readiness
from m3.policy.qualification import (
    INITIAL_MIN_COMMITTED_AWARD_USD,
    meets_gross_margin_before_financing,
    meets_initial_committed_award_threshold,
    min_bid_for_gross_margin as policy_min_bid,
    policy_snapshot,
)


def test_10k_threshold_is_inclusive_no_top_limit():
    # Owner (2026-12-03): "$10k and up. No top limit" — exactly $10,000 qualifies.
    assert meets_initial_committed_award_threshold(10_000)["ok"] is True
    assert meets_initial_committed_award_threshold(9_999.99)["ok"] is False
    assert meets_initial_committed_award_threshold(25_000_000)["ok"] is True
    assert meets_initial_committed_award_threshold(10_000)["exclusive"] is False
    assert meets_initial_committed_award_threshold(None)["unknown"] is True
    assert INITIAL_MIN_COMMITTED_AWARD_USD == Decimal("10000")


def test_gross_margin_20_percent_requires_125_pct_price():
    # Landed 100 → min bid 125 for 20% margin
    assert policy_min_bid(100) == Decimal("125.00")
    ok = meets_gross_margin_before_financing(bid_revenue=125, landed_fulfillment_cost=100)
    assert ok["meets_minimum"] is True
    bad = meets_gross_margin_before_financing(bid_revenue=120, landed_fulfillment_cost=100)
    assert bad["meets_minimum"] is False


def test_pricing_engine_blocks_owner_cash():
    result = evaluate_bid_economics(
        proposed_bid_value=500_000,
        product_cost=380_000,
        freight=10_000,
        financing_fees=15_000,
        owner_cash_required=1_000,
    )
    assert "owner_cash_required_nonzero" in result["blockers"]


def test_pricing_engine_viable_zero_cash():
    # Cost 400k → min bid 500k for 20%
    result = evaluate_bid_economics(
        proposed_bid_value=500_000,
        product_cost=390_000,
        freight=10_000,
        financing_fees=5_000,
        owner_cash_required=0,
    )
    assert result["gross_margin"]["meets_minimum"] is True
    assert result["after_financing_profit_ok"] is True
    assert "owner_cash_required_nonzero" not in result["blockers"]


def test_price_floor_summary():
    s = price_floor_summary(100_000)
    assert s["ok"] is True
    assert s["minimum_bid"] == 125_000.0


def test_readiness_quote_worthy_without_firm_quote():
    r = evaluate_readiness(
        product_verified=True,
        solicitation_complete=True,
        eligibility_verified=None,
        open_live=True,
        committed_award_value=400_000,
        has_firm_supplier_quote=False,
        quote_expired=False,
        availability_confirmed=False,
        delivery_feasible=False,
        proposed_bid_value=None,
        landed_cost=None,
        financing_fees=None,
        owner_cash_required=0,
        financing_confirmed=False,
        compliance_complete=False,
        bid_docs_complete=False,
        owner_approved_current_version=False,
        submitted=False,
    )
    assert r["stage"] == "quote_worthy"
    assert r["quote_worthy"] is True
    assert r["actionable_for_sam_priority"] is True
    assert r["bid_ready"] is False
    # Firm supplier quote is required for bid-ready, not for quote-worthy / Sam sourcing.
    assert "firm_supplier_quote_missing" not in r["blockers"]
    assert "firm_supplier_quote_missing" in r["bid_readiness_gaps"]
    assert r["firm_supplier_quote_required_for_quote_worthy"] is False
    assert r["firm_supplier_quote_required_for_bid_ready"] is True


def test_readiness_small_deal_not_on_sam_priority():
    r = evaluate_readiness(
        product_verified=True,
        solicitation_complete=True,
        eligibility_verified=None,
        open_live=True,
        committed_award_value=5_000,
        has_firm_supplier_quote=False,
        quote_expired=False,
        availability_confirmed=False,
        delivery_feasible=False,
        proposed_bid_value=None,
        landed_cost=None,
        financing_fees=None,
        owner_cash_required=0,
        financing_confirmed=False,
        compliance_complete=False,
        bid_docs_complete=False,
        owner_approved_current_version=False,
        submitted=False,
    )
    assert r["stage"] == "quote_worthy"
    assert r["financeable_initial_lane"] is False
    assert r["actionable_for_sam_priority"] is False


def test_no_automatic_submission_flag():
    snap = policy_snapshot()
    assert snap["initial_threshold_exclusive"] is False
    assert snap["max_committed_award_usd"] is None
    assert snap["automatic_bid_submission"] is False
    assert len(snap["financing_lanes"]) >= 2
    assert snap["final_financing_required_for_bid_ready"] is False
    assert snap["final_financing_required_for_fulfillment"] is True
    assert "financing_confirmed" not in snap["readiness_stages"]
