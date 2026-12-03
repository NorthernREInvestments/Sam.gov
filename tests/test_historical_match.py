"""Historical match classes, packaging, and pricing-type guards (no live OpenAI)."""

from __future__ import annotations

from m3.research.commercial import build_commercial_evidence
from m3.research.historical_match import (
    MATCH_EXACT_MPN,
    MATCH_EXACT_NSN,
    MATCH_MARKET,
    MATCH_NONE,
    PRICING_AWARDED_UNIT,
    PRICING_CONTRACT_TOTAL,
    RELEVANCE_CONTEXT,
    RELEVANCE_UNUSABLE,
    RELEVANCE_VERIFIED,
    classify_identifier_match,
    normalize_award_record,
    normalize_awards_list,
    packaging_conversion_supported,
)


def test_exact_mpn_and_nsn_match():
    mc, reason = classify_identifier_match(current_mpn="ABC-123", historical_mpn="ABC-123")
    assert mc == MATCH_EXACT_MPN
    assert "Exact manufacturer part number" in reason
    mc, reason = classify_identifier_match(current_nsn="1234-00-567-8901", historical_nsn="1234-00-567-8901")
    assert mc == MATCH_EXACT_NSN


def test_similar_but_different_mpn_is_not_exact():
    mc, reason = classify_identifier_match(current_mpn="ABC-123", historical_mpn="ABC-123A")
    assert mc == MATCH_NONE
    assert "not identical" in reason.lower() or "differ" in reason.lower()


def test_case_vs_each_requires_pack_qty():
    ok, msg = packaging_conversion_supported(
        historical_unit="case", historical_pack_qty=None, target_unit="each"
    )
    assert ok is False
    assert "pack quantity" in msg.lower()
    ok, msg = packaging_conversion_supported(
        historical_unit="case", historical_pack_qty=100, target_unit="each"
    )
    assert ok is True


def test_contract_total_suppresses_unit_price():
    row = normalize_award_record(
        {
            "product": "Assorted supplies",
            "match_class": MATCH_MARKET,
            "match_reason": "Same agency bought supplies",
            "pricing_type": PRICING_CONTRACT_TOTAL,
            "unit_price": "5.00",
            "total_award_value": "250000",
        }
    )
    assert row["unit_price"] is None
    assert row["unit_price_suppressed"] == "5.00"
    assert row["pricing_type"] == PRICING_CONTRACT_TOTAL
    assert row["relevance"] in {RELEVANCE_CONTEXT, RELEVANCE_UNUSABLE}


def test_exact_unit_award_verified():
    row = normalize_award_record(
        {
            "part_number": "XYZ-9",
            "match_class": "exact",
            "match_reason": "Same MPN on bid tab",
            "pricing_type": "awarded_unit_price",
            "unit_price": "12.50",
        },
        current_mpn="XYZ-9",
    )
    assert row["match_class"] == MATCH_EXACT_MPN
    assert row["relevance"] == RELEVANCE_VERIFIED
    assert "match_reason" in row and row["match_reason"]


def test_missing_match_reason_filled():
    row = normalize_award_record({"match_class": MATCH_NONE, "pricing_type": PRICING_AWARDED_UNIT})
    assert row["match_reason"]


def test_market_context_does_not_drive_commercial_revenue():
    ev = build_commercial_evidence(
        quantity=10,
        historical_unit_price=100.0,
        historical_match_type=MATCH_MARKET,
        historical_match_reason="Similar category only",
        historical_relevance=RELEVANCE_CONTEXT,
        catalog_unit_price=40.0,
    )
    assert ev["historical_revenue_benchmark"] is None
    assert ev["historical_match_reason"]


def test_no_historical_is_unknown_not_zero():
    ev = build_commercial_evidence(quantity=5, catalog_unit_price=None)
    assert ev["historical_unit_price"] is None
    assert ev["profitability_status"] == "UNKNOWN"


def test_normalize_awards_list_and_schema_prompt_importable():
    from m3.research.historical_match import HISTORICAL_AWARD_JSON_SCHEMA, historical_award_prompt

    assert "match_reason" in HISTORICAL_AWARD_JSON_SCHEMA
    assert "match_class" in historical_award_prompt(query="test widget", part_number="A1")
    out = normalize_awards_list(
        [{"part_number": "A1", "match_type": "approximate", "pricing_type": "ceiling", "unit_price": "1"}]
    )
    assert out[0]["match_class"] == MATCH_MARKET
    assert out[0]["unit_price"] is None


def test_derived_unit_price_from_verified_quantity():
    """Owner model: $5,000 award for a verified quantity of 10 laptops = $500/unit."""
    row = normalize_award_record(
        {
            "product": "LAPTOP",
            "match_class": "EXACT_VERIFIED_PRODUCT_IDENTIFIER_MATCH",
            "match_reason": "Same product on award",
            "pricing_type": "awarded_extended_price",
            "total_award_value": 5000,
            "quantity": "10",
            "quantity_source": "original_solicitation_36C26126Q0651",
            "single_product": True,
        }
    )
    assert row["unit_price"] == 500.0
    assert row["unit_price_derived"] is True
    assert row["pricing_type"] == PRICING_AWARDED_UNIT
    assert row["pricing_type_original"] == "awarded_extended_price"
    assert row["unit_price_derivation"]["method"] == "award_total_divided_by_verified_quantity"
    assert row["unit_price_derivation"]["quantity"] == 10.0
    assert row["relevance"] == RELEVANCE_VERIFIED


def test_no_derivation_without_verified_quantity():
    # Quantity present but no source named — a claim, not evidence.
    row = normalize_award_record(
        {
            "match_class": "EXACT_VERIFIED_PRODUCT_IDENTIFIER_MATCH",
            "pricing_type": "total_contract_award_amount",
            "total_award_value": 5000,
            "quantity": "10",
            "single_product": True,
        }
    )
    assert row.get("unit_price") is None
    assert row["pricing_type"] == PRICING_CONTRACT_TOTAL
    assert not row.get("unit_price_derived")


def test_no_derivation_for_market_context_or_multiproduct():
    market = normalize_award_record(
        {
            "match_class": MATCH_MARKET,
            "pricing_type": "total_contract_award_amount",
            "total_award_value": 5000,
            "quantity": "10",
            "quantity_source": "bid_tab",
            "single_product": True,
        }
    )
    assert market.get("unit_price") is None
    multi = normalize_award_record(
        {
            "match_class": "EXACT_NSN_MATCH",
            "pricing_type": "awarded_extended_price",
            "total_award_value": 5000,
            "quantity": "10",
            "quantity_source": "original_solicitation",
            "single_product": False,
        }
    )
    assert multi.get("unit_price") is None


def test_derivation_converts_cases_with_verified_pack_qty():
    row = normalize_award_record(
        {
            "match_class": "EXACT_NSN_MATCH",
            "pricing_type": "awarded_extended_price",
            "total_award_value": 9000,
            "quantity": "3",
            "unit_of_measure": "case",
            "pack_quantity_if_known": "12",
            "quantity_source": "bid_tabulation",
            "single_product": True,
        }
    )
    assert row["unit_price"] == 250.0  # 9000 / (3 cases x 12)
    # Without verified pack qty, a per-case price must not pose as per-each.
    row2 = normalize_award_record(
        {
            "match_class": "EXACT_NSN_MATCH",
            "pricing_type": "awarded_extended_price",
            "total_award_value": 9000,
            "quantity": "3",
            "unit_of_measure": "case",
            "quantity_source": "bid_tabulation",
            "single_product": True,
        }
    )
    assert row2.get("unit_price") is None


def test_extract_single_quantity_from_text():
    from m3.research.historical_quantity import extract_single_quantity_from_text

    one = extract_single_quantity_from_text("The VA requires Quantity: 250 EA of widgets.")
    assert one and one["quantity"] == 250.0
    # Two distinct quantities = multi-line buy — refuse.
    assert extract_single_quantity_from_text("Buy 500 EA cables, plus 200 EA adapters") is None
    assert extract_single_quantity_from_text("No quantities mentioned here.") is None
    assert extract_single_quantity_from_text("") is None


def test_attach_verified_quantities_uses_lookup_only_for_candidates():
    from m3.research.historical_quantity import attach_verified_quantities

    calls = []

    def fake_lookup(award):
        calls.append(award.get("award_id"))
        return {
            "quantity": 10,
            "unit_of_measure": "EA",
            "quantity_source": "m3_original_solicitation_record",
            "single_product": True,
            "solicitation_id": "SOL-1",
        }

    awards = [
        {
            "award_id": "A1",
            "match_class": "EXACT_NSN_MATCH",
            "pricing_type": "awarded_extended_price",
            "total_award_value": 5000,
        },
        {
            "award_id": "A2",
            "match_class": MATCH_MARKET,
            "pricing_type": "total_contract_award_amount",
            "total_award_value": 5000,
        },
    ]
    stats = attach_verified_quantities(awards, lookups=[fake_lookup])
    assert calls == ["A1"]  # market-context row never spends a lookup
    assert stats["resolved"] == 1
    assert awards[0]["quantity"] == 10
    assert awards[0]["quantity_verified"] is True
    row = normalize_award_record(awards[0])
    assert row["unit_price"] == 500.0


def test_research_historical_derives_unit_prices_with_lookup():
    from m3.research.historical_intelligence import research_historical_for_item

    def fake_lookup(award):
        return {
            "quantity": 10,
            "quantity_source": "sam_original_notice",
            "single_product": True,
        }

    out = research_historical_for_item(
        {"title": "LAPTOP", "quantity": 30},
        fixture_awards=[
            {
                "award_id": "F1",
                "product": "LAPTOP",
                "match_class": "EXACT_VERIFIED_PRODUCT_IDENTIFIER_MATCH",
                "match_reason": "Same product",
                "pricing_type": "awarded_extended_price",
                "total_award_value": 5000,
                "single_product": True,
            }
        ],
        quantity_lookups=[fake_lookup],
    )
    assert out["derived_unit_prices"] == 1
    assert out["usable_unit_prices"] == 1
    assert out["quantity_resolution"]["resolved"] == 1
    # 30 current units x $500 age-adjusted historical unit price
    assert out["pricing_profile"]["representative_unit_price"] == 500.0


def test_usaspending_helper_shapes_context_only(monkeypatch):
    from m3.research import historical_usaspending as hus

    class _Resp:
        status = 200

        def read(self):
            # Broad narrative description — must stay market-context, not exact MPN extended price.
            return (
                b'{"results":[{"Award ID":"X1","Recipient Name":"ACME","Award Amount":1000,'
                b'"Description":"Miscellaneous industrial widgets and related support services for GSA delivery order",'
                b'"Awarding Agency":"GSA","Start Date":"2024-01-01","End Date":"2024-12-31",'
                b'"NAICS Code":null,"PSC Code":null}]}'
            )

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(hus.request, "urlopen", lambda *a, **k: _Resp())
    result = hus.search_awards_by_keyword(["widgets"], limit=1)
    assert result["ok"]
    assert result["items"][0]["pricing_type"] == "total_contract_award_amount"
    assert result["items"][0]["unit_price"] is None
    assert "not verified product unit" in result["items"][0]["match_reason"].lower()


def test_usaspending_helper_shapes_exact_short_description(monkeypatch):
    from m3.research import historical_usaspending as hus

    class _Resp:
        status = 200

        def read(self):
            return (
                b'{"results":[{"Award ID":"SPRMM116CPB37","Recipient Name":"RIX INDUSTRIES",'
                b'"Award Amount":535680.94,"Description":"COMPRESSOR,MARC350A",'
                b'"Awarding Agency":"DEPT OF DEFENSE","Start Date":"2016-01-01","End Date":"2016-12-31",'
                b'"NAICS Code":null,"PSC Code":null,"generated_internal_id":"CONT_AWD_1"}]}'
            )

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(hus.request, "urlopen", lambda *a, **k: _Resp())
    result = hus.search_awards_by_keyword(["MARC350A", "COMPRESSOR,MARC350A"], limit=1)
    assert result["ok"]
    item = result["items"][0]
    assert item["pricing_type"] == "awarded_extended_price"
    assert item["unit_price"] is None
    assert item["total_award_value"] == 535680.94
    assert "extended" in item["match_reason"].lower()
