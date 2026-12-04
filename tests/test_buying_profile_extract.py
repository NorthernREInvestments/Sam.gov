"""Deterministic buying-profile extractors taught from real solicitation PDFs."""

from m3.research.buying_profile_extract import (
    extract_award_basis,
    extract_buying_profile,
    extract_quantity_bullets,
    extract_shipping_delivery,
)

# Verbatim patterns from Tennessee Tech RFQ_Electrochemical_Teaching_Lab_Equipment.pdf
# (dual-pass had stored empty shipping/award while this text was in the package).
TNTECH = """
The total bid price shall include all equipment, accessories, shipping, handling,
delivery, and any other costs necessary to satisfy the requirements of this RFQ,
F.O.B. Cookeville, TN 38505. The total bid price shall include:
• Nine (9) Screen-Printed Electrode Stands;
• Eighty (80) Disposable Screen-Printed Electrodes;
• Eight (8) Potentiostat/Galvanostat/Zero Resistance Ammeters;
Bid Pricing and Basis of Award This solicitation is for a complete equipment package
and will not be awarded by individual item. Bidders must provide all equipment and
quantities specified in Items 1 through 3.
Quantity: 9 _____ Compatible with 4 mm banana connectors
Quantity: 80 _____ Disposable screen-printed electrodes
Quantity: 8 _____ Potentiostat/Galvanostat/Zero Resistance Ammeter
"""

SAM_ALL_OR_NONE = """
All or None Offers in response to this solicitation must be submitted for the total
quantity of the items identified in the solicitation. (1) ONLY ONE AWARD WILL BE MADE
AS A RESULT OF THIS SOLICITATION.
"""


def test_tntech_fob_and_freight_from_real_rfq_language():
    ship = extract_shipping_delivery(TNTECH)
    assert ship is not None
    assert ship["fob"] == "destination"
    assert ship["freight_paid_by"] == "contractor_prices_include_delivery"
    assert "Cookeville" in (ship.get("destination") or "")
    assert "F.O.B" in (ship.get("evidence") or "") or "shipping" in (ship.get("evidence") or "").lower()


def test_tntech_award_not_by_individual_item():
    award = extract_award_basis(TNTECH)
    assert award is not None
    assert award["type"] == "all_or_none"


def test_tntech_quantity_bullets():
    lines = extract_quantity_bullets(TNTECH)
    qtys = {ln["quantity"] for ln in lines}
    assert "9" in qtys and "80" in qtys and "8" in qtys


def test_sam_all_or_none_clause():
    award = extract_award_basis(SAM_ALL_OR_NONE)
    assert award is not None
    assert award["type"] == "all_or_none"


def test_full_profile_bundle():
    prof = extract_buying_profile(TNTECH)
    assert prof["found_shipping"] is True
    assert prof["found_award"] is True
    assert prof["found_line_items"] is True
