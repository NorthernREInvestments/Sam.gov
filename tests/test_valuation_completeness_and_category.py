"""Partial valuation completeness + test-equipment category (not kitchen appliances)."""

from __future__ import annotations

from m3.research.product_category import guess_product_category
from m3.research.valuation import parse_shipping_place, valuation_line_completeness


def test_fieldfox_is_test_measurement_not_appliances():
    assert (
        guess_product_category("JCER FieldFox Microwave Analyzer", "N9950D Vector network analyzer")
        == "test_measurement"
    )


def test_microwave_oven_still_appliances():
    assert guess_product_category("Commercial Microwave Oven Replacement") == "appliances"


def test_valuation_completeness_partial_when_lines_unpriced():
    dual = {
        "line_items": [
            {"description": "A", "quantity": "2"},
            {"description": "B", "quantity": "2"},
        ]
    }
    vr = {
        "amount": 115610.12,
        "estimate_partial": True,
        "source": "buyer_published_estimate",
        "ballpark": {"amount": 115610.12, "source": "buyer_published_estimate"},
        "line_item_estimates": [
            {"description": "A", "quantity": 2, "unit_price": None, "line_total": None},
            {"description": "B", "quantity": 2, "unit_price": None, "line_total": None},
        ],
    }
    c = valuation_line_completeness(dual_pass=dual, value_research=vr)
    assert c["purchasing_lines_total"] == 2
    assert c["lines_with_verified_price"] == 0
    assert c["lines_unpriced"] == 2
    assert c["complete_contract_value_established"] is False
    assert c["estimate_partial"] is True
    assert c["ballpark_amount"] == 115610.12


def test_parse_nellis_afb_from_shipping_evidence():
    place = parse_shipping_place(
        {
            "fob": "destination",
            "freight_paid_by": "contractor",
            "evidence": "VE BLDG 10203 NELLIS AFB, NV 89191-7047 FoB Details Contractor Destination",
        }
    )
    assert (place["delivery_city"] or "").upper() == "NELLIS AFB"
    assert place["delivery_state"] == "NV"
    assert place["delivery_zip"] == "89191"
