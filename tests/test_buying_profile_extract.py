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

# Audit samples (≥5 shipping / ≥5 award) that prior dual-pass left unknown.
FOB_FREE_ON_BOARD = "Shipping: FREE ON BOARD (FOB) DESTINATION. Title passes on receipt."
FOB_HYPHEN_WRAP = "Delivery terms: FOB DESTINA- TION unless otherwise stated in Block 15."
FOB_DELIVERED = "Prices are F.O.B. delivered to the place designated by the ordering activity."
FOB_POINT_DEST = "F.O.B. point of destination. Freight charges prepaid by the bidder."
FOB_CITY_NO_WORD = "Prices shall be FOB SWBNO Central Yard, 2900 Peoples Avenue, New Orleans, LA 70114."
FOB_ALASKA = "F.O.B. POINT: Mekoryuk, Alaska 99630. Transportation/freight charges prepaid."
FOB_TULSA = "F.O.B. Tulsa, Oklahoma. Title passing upon receipt at destination."

AWARD_ITEM_BY_ITEM = "Awards may be made on an item-by-item or lump sum basis at the State's option."
AWARD_PER_LINE = "Each item will be awarded separately. Line items are separately priced."
AWARD_LUMP = "Submit a single annual lump sum total price for all services and equipment."
AWARD_LOT = "Award will be made by lot. Each lot will be awarded independently."
AWARD_TOTAL_QTY = "Offers must be submitted for the total quantity of items identified."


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


def test_shipping_audit_samples_recover_destination():
    samples = [
        FOB_FREE_ON_BOARD,
        FOB_HYPHEN_WRAP,
        FOB_DELIVERED,
        FOB_POINT_DEST,
        FOB_CITY_NO_WORD,
        FOB_ALASKA,
        FOB_TULSA,
    ]
    assert len(samples) >= 5
    for text in samples:
        ship = extract_shipping_delivery(text)
        assert ship is not None, text
        assert ship["fob"] == "destination", text
        assert ship["freight_paid_by"] == "contractor_prices_include_delivery", text


def test_fob_regex_does_not_match_of_obtaining():
    """Regression: f\\s*o\\s*b matched 'of obtaining' and invented shipping."""
    ship = extract_shipping_delivery(
        "Negotiations may be conducted prior to award for the purpose of obtaining "
        "best and final offers from responsible offerors."
    )
    assert ship is None


def test_award_audit_samples_recover_basis():
    cases = [
        (SAM_ALL_OR_NONE, "all_or_none"),
        (TNTECH, "all_or_none"),
        (AWARD_TOTAL_QTY, "all_or_none"),
        (AWARD_ITEM_BY_ITEM, "per_line_item"),
        (AWARD_PER_LINE, "per_line_item"),
        (AWARD_LUMP, "single_total_price"),
        (AWARD_LOT, "lot_or_group"),
    ]
    assert len(cases) >= 5
    for text, expected in cases:
        award = extract_award_basis(text)
        assert award is not None, text
        assert award["type"] == expected, (text, award)


def test_comparative_best_value_and_lpta_extract():
    kubota = (
        "E.4 EVALUATION CRITERIA (Comparative Evaluation – FAR Part 12) "
        "1. Basis for Award In accordance with FAR Part 12, the Government will "
        "issue a Request for Offers (RFO) and will make award using a comparative "
        "evaluation of quotations/offers. The Government intends to make a single "
        "award to the offeror whose quotation is determined to provide the best "
        "value after a comparison of the evaluated merits of all offers."
    )
    award = extract_award_basis(kubota)
    assert award is not None
    assert award["type"] in {"comparative_best_value", "all_or_none", "single_award"}

    wapa = "BASIS FOR AWARD IS LOWEST PRICE TECHNICALLY ACCEPTABLE."
    assert extract_award_basis(wapa)["type"] == "lowest_price_technically_acceptable"
