"""Multi-source ballpark valuation (offline, no network).

Owner rules under test: every price carries a source; historical pricing is
one source among several; estimated quantities are labeled, never treated as
guaranteed; value stays unknown only when all sources were checked.
"""

from __future__ import annotations

from types import SimpleNamespace

from m3.research.valuation import (
    build_value_result,
    classify_quantity_basis,
    extract_published_estimates,
    parse_title_quantity,
)


def _opp(**kwargs):
    raw = kwargs.pop("raw_evidence", {})
    return SimpleNamespace(
        id="00000000-0000-0000-0000-000000000002",
        title=kwargs.get("title", "Test widgets"),
        display_title=kwargs.get("display_title", kwargs.get("title", "Test widgets")),
        quantity=kwargs.get("quantity"),
        committed_award_value=kwargs.get("committed_award_value"),
        deadline_at=None,
        procurement_type=None,
        raw_evidence=raw,
        estimated_value_min=kwargs.get("estimated_value_min"),
        estimated_value_max=kwargs.get("estimated_value_max"),
        estimated_value_unknown=True,
        value_estimate_method=kwargs.get("value_estimate_method"),
        value_evidence=kwargs.get("value_evidence"),
    )


# --- extraction ---------------------------------------------------------------

def test_extract_published_estimate_single_and_range():
    text = (
        "The estimated contract value is $85,000 for the base year. "
        "Total estimated value: $250,000 - $300,000 including options."
    )
    out = extract_published_estimates(text)
    amounts = sorted((e["amount_min"], e["amount_max"]) for e in out)
    assert (85000.0, 85000.0) in amounts
    assert (250000.0, 300000.0) in amounts
    assert all(e["evidence"] for e in out)


def test_extract_ceiling_labeled_and_suffixes():
    out = extract_published_estimates("Not to exceed $1.2M over the period of performance.")
    assert out and out[0]["kind"] == "contract_ceiling"
    assert out[0]["amount_min"] == 1_200_000.0
    out2 = extract_published_estimates("The budget is 45k for this purchase.")
    assert out2 and out2[0]["amount_min"] == 45_000.0


def test_extract_requires_estimate_context():
    # Bare money with no estimate/budget context is not a published estimate.
    assert extract_published_estimates("Unit price $500 each, delivery in 30 days.") == []
    assert extract_published_estimates("") == []


def test_extract_rejects_page_numbers_and_binary_garbage():
    # "maximum" next to a small bare number (page/section refs) is not a value.
    assert extract_published_estimates("maximum 5. THE COUNTY RESERVES THE RIGHT") == []
    assert extract_published_estimates("Section 1.16 TABLE OF CONTENTS maximum 1") == []
    garbage = "\x06\x00=>;;o$2K}A \x181$^^TE F6d\x18s}l=Npr\x1bi\x07HR pb\x1a maximum 6"
    assert extract_published_estimates(garbage) == []
    # A real budget without a $ sign still needs scale to be believed.
    assert extract_published_estimates("estimated value 85 for the lot") == []
    out = extract_published_estimates("estimated contract value 250000 over five years")
    assert out and out[0]["amount_min"] == 250000.0


def test_extract_rejects_solicitation_numbers_and_fsc_codes():
    # FSC prefixes ("59--ANTENNA"), solicitation numbers ("T0438"), NSNs and
    # product numbers near value words are identifiers, not published values.
    assert extract_published_estimates("59--ANTENNA maximum frequency range") == []
    assert extract_published_estimates("T0438 - Battery Chargers, not to exceed") == []
    assert extract_published_estimates("Antenna, NSN #: 5985014552544, estimated value") == []
    assert extract_published_estimates("PVS-14 tubes, maximum 14 per system") == []


def test_extract_rejects_nte_inside_brand_and_product_numbers():
    # Bare NTE previously matched inside "Interacoustics" and treated the
    # Product Number as an $8.6M contract ceiling.
    brand = (
        "Brand Name: Interacoustics Equinox EVO o Product Number: 8604244 "
        "Quantity: 1 For additional systems"
    )
    assert extract_published_estimates(brand) == []
    assert extract_published_estimates(
        "estimated contract value Product Number: 8604244 for the system"
    ) == []
    # Real NTE with a dollar amount still counts.
    out = extract_published_estimates("NTE $250,000 for the base period.")
    assert out and out[0]["amount_min"] == 250_000.0
    assert out[0]["kind"] == "contract_ceiling"


def test_extract_rejects_naics_size_standard_as_contract_value():
    # FA462527Q1006: "$12.5 million" was the NAICS size standard, not the buy.
    text = (
        "This acquisition is set aside for small business. The NAICS code is 333517 "
        "and the small business size standard is $12.5 million. "
        "Offerors shall provide a complete installation."
    )
    assert extract_published_estimates(text) == []
    text2 = "SBA size standard of $40.5 million under NAICS 541511."
    assert extract_published_estimates(text2) == []
    # Real estimate still works.
    ok = extract_published_estimates("The estimated contract value is $185,000.")
    assert ok and ok[0]["amount_min"] == 185_000.0


def test_quantity_basis_distinguishes_estimated_volumes():
    assert classify_quantity_basis("100 EA") == "firm"
    assert classify_quantity_basis("Estimated quantity: 100 EA (IDIQ)") == "estimated"
    assert classify_quantity_basis("up to 500 units") == "estimated"
    assert classify_quantity_basis("") == "unknown"


def test_title_quantity():
    assert parse_title_quantity("10 EA — Motor, Alternating Current") == 10.0
    assert parse_title_quantity("Motor, Alternating Current") is None


# --- assembly -------------------------------------------------------------------

def test_unknown_only_after_all_sources_checked():
    checked = [{"source": s, "found": False} for s in (
        "committed_award_value", "buyer_published_estimate",
        "historical_awarded_unit_price", "catalog_published_price",
        "commercial_or_manufacturer_price", "line_item_quantities",
        "solicitation_quantities",
    )]
    r = build_value_result(signals=[], sources_checked=checked)
    assert r["class"] == "value_unknown"
    assert r["sources_exhausted"] is True
    r2 = build_value_result(signals=[], sources_checked=checked[:2])
    assert r2["sources_exhausted"] is False


# --- funnel integration ---------------------------------------------------------

def test_ballpark_from_buyer_published_without_any_history():
    from m3.research.auto_pipeline import _value_class_from_evidence

    opp = _opp(
        estimated_value_min=40_000.0,
        estimated_value_max=60_000.0,
        value_estimate_method="published_estimate",
        value_evidence="estimated contract value $40,000 - $60,000",
    )
    v = _value_class_from_evidence(opp, None)
    assert v["class"] == "supported_preliminary_estimate"
    assert v["amount"] == 40_000.0  # conservative low end
    assert v["ballpark"]["kind"] == "buyer_published"


def test_ballpark_from_catalog_price_and_quantity():
    from m3.research.auto_pipeline import _value_class_from_evidence

    opp = _opp(
        quantity="100",
        raw_evidence={
            "supplier_research": {
                "catalog_matches": [
                    {"mpn": "ABC-1", "description": "Widget", "published_price": 250.0,
                     "price_basis": "distributor_list"}
                ]
            }
        },
    )
    v = _value_class_from_evidence(opp, {"usable_unit_prices": 0, "awards": [], "pricing_profile": {}})
    assert v["amount"] == 25_000.0
    assert v["ballpark"]["quantity_basis"] == "firm"


def test_line_items_priced_from_catalog_when_no_history():
    from m3.research.auto_pipeline import _value_class_from_evidence

    opp = _opp(
        raw_evidence={
            "dual_pass": {
                "line_items": [
                    {"description": "Chromebook laptops", "quantity": "30", "uom": "EA", "mpn": "CB-14"}
                ]
            },
            "supplier_research": {
                "catalog_matches": [
                    {"mpn": "CB-14", "description": "Chromebook 14", "published_price": 400.0,
                     "price_basis": "catalog_list_price"}
                ]
            },
        }
    )
    v = _value_class_from_evidence(opp, {"usable_unit_prices": 0, "awards": [], "pricing_profile": {}})
    assert v["amount"] == 12_000.0
    line = v["line_item_estimates"][0]
    assert line["price_source"].startswith("catalog_published_price")
    # Catalog price is acquisition-side evidence; no max-buy target implied.
    assert line["max_buy_unit_price"] is None


def test_estimated_quantity_ballpark_is_labeled_estimated():
    from m3.research.auto_pipeline import _value_class_from_evidence

    opp = _opp(
        quantity="Estimated quantity 200 EA",
        raw_evidence={
            "supplier_research": {
                "catalog_matches": [
                    {"mpn": "X", "description": "Gadget", "published_price": 100.0, "price_basis": "list"}
                ]
            }
        },
    )
    v = _value_class_from_evidence(opp, {"usable_unit_prices": 0, "awards": [], "pricing_profile": {}})
    assert v["amount"] == 20_000.0
    assert v["ballpark"]["quantity_basis"] == "estimated"


def test_no_sources_no_fabricated_value():
    from m3.research.auto_pipeline import _value_class_from_evidence

    opp = _opp(quantity="50")
    v = _value_class_from_evidence(opp, None)
    assert v["class"] == "value_unknown"
    assert v["amount"] is None
    assert v["sources_exhausted"] is False  # research steps have not all run
    names = {c["source"] for c in v["sources_checked"]}
    assert "historical_awarded_unit_price" in names
    assert "buyer_published_estimate" in names


def test_purchasing_type_classification():
    from m3.research.valuation import classify_purchasing_type

    assert classify_purchasing_type("Purchase of 30 laptops, firm fixed price")["type"] == "firm_purchase"
    est = classify_purchasing_type("Estimated annual quantity 5,000 units for planning")
    assert est["type"] == "estimated_demand"
    oo = classify_purchasing_type(
        "IDIQ blanket purchase agreement, ceiling $2,000,000, guaranteed minimum of $25,000"
    )
    assert oo["type"] == "open_ended_agreement"
    assert oo["guaranteed_minimum"] == 25_000.0
    assert classify_purchasing_type("")["type"] == "unknown"


def test_pursuit_threshold_is_10k_and_up_no_top_limit():
    from m3.research.auto_pipeline import _value_class_from_evidence

    opp = _opp(
        estimated_value_min=50_000.0,
        estimated_value_max=50_000.0,
        value_estimate_method="published_estimate",
        value_evidence="estimated contract value $50,000",
    )
    v = _value_class_from_evidence(opp, None)
    # Owner (2026-12-03): the threshold is $10k and up, no top limit, and no
    # separate $100k pursuit target — $50k clears the one threshold.
    assert v["class"] == "supported_preliminary_estimate"
    assert v["pursuit_target"]["meets"] is True
    assert v["pursuit_target"]["target_usd"] == 10_000.0
    assert v["pursuit_target"]["retention_threshold_usd"] == 10_000.0


def test_doc_capture_precedes_package_and_value_gate():
    from m3.research.auto_pipeline import ACTION_DOC_CAPTURE, decide_next_action, pipeline_state

    opp = _opp(raw_evidence={"openai_kept": True})
    # Simulate all pre-gate steps complete; doc capture must come before
    # the commercial-promise package gate so value cannot starve documents.
    state = pipeline_state(opp)
    state["completed"] = [
        "value_research", "historical_pricing", "competitive_intel",
        "supplier_research", "prelim_financial", "worth_reviewing_gate",
    ]
    opp.raw_evidence = {**(opp.raw_evidence or {}), "auto_pipeline": state}
    assert decide_next_action(opp) == ACTION_DOC_CAPTURE


def test_doc_capture_skips_out_of_scope_without_spend():
    from m3.research.auto_pipeline import _step_doc_capture

    opp = _opp(title="Janitorial cleaning services contract")
    opp.requirement_class = "services"
    opp.status = "saved"
    opp.readiness_stage = None
    result = _step_doc_capture(None, opp)
    assert result["skipped"] is True
    assert opp.raw_evidence["doc_capture"]["status"] == "skipped_not_product_or_out_of_scope"


def test_published_estimate_in_documents_beats_quantity_math():
    from m3.research.auto_pipeline import _value_class_from_evidence

    opp = _opp(
        quantity="10",
        raw_evidence={
            "dual_pass": {
                "line_items": [],
                "published_estimates": [
                    {"amount_min": 90_000.0, "amount_max": 90_000.0,
                     "kind": "buyer_published_estimate", "source": "solicitation_documents",
                     "evidence": "estimated contract value $90,000"}
                ],
            },
            "supplier_research": {
                "catalog_matches": [
                    {"mpn": "X", "description": "Gadget", "published_price": 100.0, "price_basis": "list"}
                ]
            },
        },
    )
    v = _value_class_from_evidence(opp, {"usable_unit_prices": 0, "awards": [], "pricing_profile": {}})
    # Line items outrank published estimates, but there are none here, and a
    # published estimate outranks whole-quantity x unit math ($1,000).
    assert v["amount"] == 90_000.0
    assert v["ballpark"]["kind"] == "buyer_published"
    assert len(v["signals"]) >= 2


# --- 2026-12-10 Worth audit regressions ---------------------------------------


def test_omb_circular_and_far_thresholds_are_not_budgets():
    # Coast Guard rows were valued at $130M from "OMB Circular A-130".
    assert extract_published_estimates(
        "Office of Management and Budget (OMB) Circular A-130, Managing Federal Information"
    ) == []
    # Airlock $700K came from the FAR subcontracting-plan threshold.
    assert extract_published_estimates("has an estimated value that exceeds $700,000") == []
    assert extract_published_estimates("if the estimated value is $750,000 or more") == []
    ok = extract_published_estimates("The estimated contract value is $90,000.")
    assert ok and ok[0]["amount_min"] == 90_000.0


def test_committed_award_value_is_not_reused_as_buyer_fact():
    from m3.research.auto_pipeline import _value_class_from_evidence

    opp = _opp(
        quantity="10",
        estimated_value_min=130_000_000.0,
        estimated_value_max=130_000_000.0,
        value_estimate_method="buyer_published_budget",
        value_evidence="e of Management and Budget (OMB) Circular A-130",
    )
    v = _value_class_from_evidence(opp, None)
    assert v["amount"] is None
    assert v["class"] == "value_unknown"


def test_award_total_with_assumed_single_unit_is_not_a_unit_price():
    from m3.research.auto_pipeline import _award_verified_unit_source

    award = {
        "source": "usaspending",
        "source_url": "https://www.usaspending.gov/award/X",
        "unit_price": 43_900.0,
        "total_obligation": 43_900.0,
        "quantity": 1.0,
        "quantity_source": "award_obligation_single_unit",
    }
    assert _award_verified_unit_source(award) is False
    award["quantity_source"] = "fpds_line_quantity"
    award["total_obligation"] = 509_460.0
    award["unit_price"] = 24_260.0
    assert _award_verified_unit_source(award) is True


def test_debris_option_and_duplicate_lines_are_not_valued():
    from m3.research.auto_pipeline import _value_class_from_evidence

    opp = _opp(
        raw_evidence={
            "dual_pass": {
                "line_items": [
                    {"description": "each", "quantity": "6400000"},
                    {"description": "1 x 10 Big Pig Traps (BPT)", "quantity": "30"},
                    {"description": "Big Pig Traps (BPT)", "quantity": "30"},
                    {"description": "Option Quantity Big Pig Traps", "quantity": "30"},
                    {"description": "Shipping and Handling", "quantity": "1"},
                ]
            },
            "supplier_research": {
                "catalog_matches": [
                    {"description": "Big Pig Traps", "published_price": 5_695.0, "price_basis": "list"}
                ]
            },
        }
    )
    v = _value_class_from_evidence(opp, {"usable_unit_prices": 0, "awards": [], "pricing_profile": {}})
    assert v["amount"] == 170_850.0
    by_desc = {e["description"]: e for e in v["line_item_estimates"]}
    assert by_desc["each"]["excluded"] == "extraction_debris"
    assert by_desc["Option Quantity Big Pig Traps"]["excluded"] == "option_quantity_not_guaranteed"
    assert by_desc["Shipping and Handling"]["excluded"] == "non_product_line"
    assert by_desc["Big Pig Traps (BPT)"]["duplicate_of"]
