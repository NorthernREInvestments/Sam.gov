"""Historical keyword construction + product-family award promotion."""

from __future__ import annotations

from m3.research.historical_intelligence import (
    build_keywords_from_opportunity,
    promote_award_against_current,
)
from m3.research.historical_match import (
    MATCH_BRAND_OR_EQUAL,
    MATCH_EXACT_MPN,
    normalize_award_record,
)
from m3.research.extract_fields import _clean_mpn_candidate


def test_keywords_never_use_full_title_or_solicitation():
    keys = build_keywords_from_opportunity(
        {
            "title": "2 Each — FIELDFOX 32 GHz Microwave Analyzer (part number N9950D)",
            "mpn": "N9950D",
            "solicitation_number": "FA486127Q0003",
        }
    )
    assert "N9950D" in keys
    assert any("fieldfox" in k.lower() for k in keys)
    assert not any("FA486127Q0003" == k for k in keys)
    assert not any(k.lower() == "analyzer" for k in keys)
    assert not any(len(k) > 40 for k in keys)


def test_keywords_reject_solicitation_shaped_mpn():
    keys = build_keywords_from_opportunity(
        {
            "title": "Mobile Labs for the CDC",
            "mpn": "47QMCA27Q0006",
            "solicitation_number": "47QMCA27Q0006",
        }
    )
    assert "47QMCA27Q0006" not in keys


def test_clean_mpn_rejects_gsa_style_solicitation():
    assert _clean_mpn_candidate("47QMCA27Q0006") is None
    assert _clean_mpn_candidate("W912CH-27-R-A053") is None
    assert _clean_mpn_candidate("N9950D") == "N9950D"
    assert _clean_mpn_candidate("EEHD754AISVP3") == "EEHD754AISVP3"


def test_promote_fieldfox_award_derives_unit_from_description_qty():
    award = {
        "award_id": "FA568224P0010",
        "description": "PKBX - SKINNER - 3 EA KEYSIGHT FIELDFOX ANALYZERS",
        "total_award_value": 155742.0,
        "pricing_type": "total_contract_award_amount",
        "match_class": "GENERAL_MARKET_CONTEXT_ONLY",
        "relevance": "MARKET_CONTEXT_ONLY",
    }
    promoted = promote_award_against_current(
        award, current_mpn="N9950D", title_keywords=["FieldFox", "Keysight"]
    )
    assert promoted["match_class"] == MATCH_BRAND_OR_EQUAL
    assert promoted["quantity"] == 3
    assert promoted["quantity_source"] == "usaspending_award_description"
    row = normalize_award_record(promoted, current_mpn="N9950D")
    assert row["unit_price"] == 51914.0
    assert str(row.get("relevance") or "").upper() not in {"MARKET_CONTEXT_ONLY", "IRRELEVANT"}


def test_model_comma_qty_not_parsed_as_thousands():
    from m3.research.historical_quantity import extract_single_quantity_from_text

    found = extract_single_quantity_from_text("MILLER WELDER XMT 350,2 EACH")
    assert found is not None
    assert found["quantity"] == 2.0


def test_promote_exact_mpn_in_description():
    award = {
        "award_id": "X1",
        "description": "KEYSIGHT FIELDFOX MODEL N9950D MICROWAVE ANALYZER",
        "total_award_value": 50000.0,
        "pricing_type": "total_contract_award_amount",
        "match_class": "GENERAL_MARKET_CONTEXT_ONLY",
    }
    promoted = promote_award_against_current(
        award, current_mpn="N9950D", title_keywords=["FieldFox"]
    )
    assert promoted["match_class"] == MATCH_EXACT_MPN
    assert promoted["quantity"] == 1
    row = normalize_award_record(promoted, current_mpn="N9950D")
    assert row["unit_price"] == 50000.0
