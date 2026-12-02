"""Canonical 6% financing + owner settings + OpenAI planning estimates."""

from decimal import Decimal

from m3.ops.openai_cost_estimates import planning_snapshot
from m3.ops.pricing import evaluate_bid_economics
from m3.policy.owner_settings import (
    DEFAULT_ESTIMATED_FINANCING_PCT,
    estimated_financing_expense,
    load_owner_settings,
)
from m3.research.document_coverage import (
    assert_no_false_complete,
    empty_package_ledger,
    mark_budget_paused,
)
from m3.research.historical_intelligence import research_historical_for_item
from m3.research.historical_pricing_profile import (
    build_historical_pricing_profile,
    max_supplier_merchandise_cost,
)


def test_default_financing_pct_is_six_percent():
    assert DEFAULT_ESTIMATED_FINANCING_PCT == Decimal("0.06")
    s = load_owner_settings()
    assert float(s["estimated_financing_pct_of_revenue"]) == 0.06
    exp = estimated_financing_expense(1_000_000)
    assert exp["ok"] is True
    assert exp["expense"] == 60_000.0
    assert exp["guaranteed_lender_pricing"] is False


def test_pricing_applies_preliminary_financing_when_fees_omitted():
    # Revenue 1M, landed 800k → 20% gross; financing 60k → profit 140k
    result = evaluate_bid_economics(
        proposed_bid_value=1_000_000,
        product_cost=800_000,
        owner_cash_required=0,
    )
    assert result["financing_fees"] == 60_000.0
    assert result["gross_profit"] == 200_000.0
    assert result["projected_pre_tax_profit"] == 140_000.0
    assert result["guaranteed_lender_pricing"] is False
    assert result["commercially_viable"] is True


def test_documented_financing_fees_override_estimate():
    result = evaluate_bid_economics(
        proposed_bid_value=1_000_000,
        product_cost=800_000,
        financing_fees=40_000,
        owner_cash_required=0,
    )
    assert result["financing_fees"] == 40_000.0
    assert result["projected_pre_tax_profit"] == 160_000.0


def test_max_supplier_merchandise_cost_example():
    out = max_supplier_merchandise_cost(
        proposed_bid_value=1_000_000,
        other_fulfillment_costs=30_000,
    )
    assert out["maximum_acceptable_landed_cost"] == 800_000.0
    assert out["maximum_acceptable_supplier_merchandise_cost"] == 770_000.0
    assert out["estimated_financing"]["expense"] == 60_000.0


def test_historical_value_research_priority_without_advertised_value():
    awards = [
        {
            "award_id": "A1",
            "buyer": "Army",
            "unit_price": 9000,
            "match_class": "EXACT_NSN_MATCH",
            "relevance": "VERIFIED_COMPARABLE",
            "awardee": "Acme",
            "award_date": "2024-01-01",
            "bidder_count": 3,
        },
        {
            "award_id": "A2",
            "buyer": "Navy",
            "unit_price": 10000,
            "match_class": "EXACT_NSN_MATCH",
            "relevance": "VERIFIED_COMPARABLE",
            "awardee": "Beta",
            "award_date": "2023-06-01",
            "bidder_count": 5,
        },
        # Duplicate of A1 via another website
        {
            "award_id": "A1",
            "buyer": "Army",
            "unit_price": 9000,
            "match_class": "EXACT_NSN_MATCH",
            "source_url": "https://mirror.example/a1",
            "awardee": "Acme",
            "award_date": "2024-01-01",
        },
    ]
    profile = build_historical_pricing_profile(
        current_quantity=100,
        current_buyer="Army",
        current_nsn="1234-00-000-0001",
        awards=awards,
    )
    assert profile["observations"] == 2  # deduped
    assert profile["value_research_priority"] is True
    assert profile["supported_contract_value_range"]["low"] == 900_000.0
    assert profile["supported_contract_value_range"]["high"] == 1_000_000.0
    assert profile["supported_contract_value_range"]["confirmed_awarded_value"] is False
    assert profile["financing_gate_uses_confirmed_committed_value_only"] is True


def test_historical_intelligence_fixture_multi_angle():
    hist = research_historical_for_item(
        {"title": "Widget", "nsn": "1234-00-000-0001", "quantity": 100, "buyer": "Army"},
        fixture_awards=[
            {
                "award_id": "X1",
                "buyer": "Army",
                "unit_price": 8500,
                "match_class": "EXACT_NSN_MATCH",
                "Award Amount": 8500,
            }
        ],
    )
    assert hist["ok"] is True
    assert hist["pricing_profile"] is not None
    assert hist["research_plan"]["angles"]["A_same_buyer_exact"]["status"] == "searched"
    assert hist["supports_bid_ready_pricing"] is False
    assert hist["missing_historical_observation_is_not_solicitation_noncompliance"] is True


def test_budget_pause_never_false_completes():
    ledger = empty_package_ledger(identity_key="test-opp", solicitation_number="SOL-1")
    ledger["documents"] = [
        {
            "pages_total": 10,
            "pages_ai_analyzed": 3,
            "pages_independently_checked": 0,
            "download_status": "downloaded",
            "budget_paused": False,
            "review_status": "in_progress",
        }
    ]
    ledger["inventory_complete"] = True
    ledger["inventory_complete_unknown"] = False
    mark_budget_paused(ledger, reason="openai_daily_ceiling", estimated_remaining_usd=0.4)
    summary = assert_no_false_complete(ledger)
    assert summary["complete_document_review"] is False
    assert summary["bid_readiness_document_gate"] == "BLOCKED"
    assert summary.get("false_complete_prevented") is True


def test_openai_planning_snapshot_batches():
    snap = planning_snapshot()
    assert snap["batch_10"]["solicitations"] == 10
    assert snap["batch_20"]["solicitations"] == 20
    assert snap["batch_50"]["solicitations"] == 50
    assert snap["batch_10"]["fits_current_daily_ceiling"] is False
    assert "Never skip information because of API limits" in snap["hard_rules"]
