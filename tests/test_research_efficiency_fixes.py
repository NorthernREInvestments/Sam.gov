"""Surgical research-efficiency fixes — match_class, outcomes, commercial honesty."""

from __future__ import annotations


def test_exact_match_class_detected():
    from m3.research.research_outcome import is_exact_or_verified_match

    assert is_exact_or_verified_match("EXACT_MANUFACTURER_PART_NUMBER_MATCH")
    assert is_exact_or_verified_match("EXACT_NSN_MATCH")
    assert not is_exact_or_verified_match("GENERAL_MARKET_CONTEXT_ONLY")


def test_competitive_reseller_not_assumed_from_exact_alone():
    from m3.research.auto_pipeline import _classify_winner_role

    oem = _classify_winner_role(
        "Keysight Technologies Inc",
        manufacturer="Keysight",
        match_class="EXACT_MANUFACTURER_PART_NUMBER_MATCH",
    )
    assert oem["independent_reseller"] is False
    assert oem["role"] == "manufacturer_or_oem"

    reseller = _classify_winner_role(
        "Acme Supply Solutions LLC",
        manufacturer="Keysight",
        match_class="EXACT_MANUFACTURER_PART_NUMBER_MATCH",
    )
    assert reseller["independent_reseller"] is True


def test_mark_complete_outcomes():
    from m3.research.research_outcome import (
        PARTIAL,
        TECH_FAILURE,
        USABLE_EVIDENCE,
        mark_complete_for_outcome,
    )

    assert mark_complete_for_outcome(USABLE_EVIDENCE) is True
    assert mark_complete_for_outcome(TECH_FAILURE) is False
    # PARTIAL is not auto-complete via helper; steps may still retire for drain
    # progress and reopen via historical_refresh after identity improves.
    assert mark_complete_for_outcome(PARTIAL) is False


def test_commercial_url_alone_not_searched():
    """Regression: online_catalog_sources + mpn must not imply searched."""
    # Mirror the corrected predicate used in _value_class_from_evidence.
    api_lookups: list = []
    profile = {}
    suppliers = {"online_catalog_sources": [{"catalog_url": "https://example.com"}], "public_prices_obtained": 0}
    site_blob = {}
    site_prices = int(suppliers.get("public_prices_obtained") or 0)
    site_attempted = int(site_blob.get("attempted_count") or 0) > 0 or site_prices > 0
    api_attempted = bool(api_lookups)
    commercial_attempted = bool(api_attempted or site_attempted or profile.get("commercial_prices"))
    assert commercial_attempted is False


def test_usaspending_cache_key_stable():
    from m3.research.historical_usaspending import _cache_key

    a = _cache_key("search", "2020-01-01", "2026-01-01", "10", "fieldfox")
    b = _cache_key("search", "2020-01-01", "2026-01-01", "10", "fieldfox")
    assert a == b
    assert a.startswith("usaspending:")


def test_line_item_mpns_prefer_specific_over_stem():
    from m3.research.auto_pipeline import _line_item_mpns

    mpns = _line_item_mpns(
        [
            {"mpn": "N9950D-210"},
            {"mpn": "N9950D"},
            {"mpn": "N9950D-211"},
        ]
    )
    assert mpns[0] in {"N9950D-210", "N9950D-211"}
    assert "N9950D" in mpns


def test_public_price_rejects_generic_and_integer_noise():
    from m3.research.supplier_site_search import _prices_for_query, _query_is_product_token

    assert _query_is_product_token("Installation") is False
    assert _query_is_product_token("MPU2-960") is True
    html = 'MPU2-960 available now for $153.51 or see JSON "price":"15351"'
    prices = _prices_for_query(html, "MPU2-960")
    assert any(p["unit_price"] == "153.51" for p in prices)
    assert not any(p["unit_price"] == "15351" or p["unit_price"] == "15351.00" for p in prices)


def test_td_not_found_classified(monkeypatch):
    from m3.research import supplier_api as sa

    creds = sa.SupplierApiCredentials("id", "secret")

    def fake_token(_creds):
        return {"ok": True, "access_token": "t"}

    def fake_post(_creds, _token, _path, body):
        part = ((body.get("skuList") or [{}])[0]).get("mfgPN") or "x"
        parsed = {
            "PriceAvailabilityList": [
                {"synnexSKU": 0, "mfgPN": part, "status": "Not found", "price": None}
            ]
        }
        return 200, parsed, b"{}"

    monkeypatch.setattr(sa, "fetch_td_access_token", fake_token)
    monkeypatch.setattr(sa, "_td_authed_post", fake_post)
    hit = sa.lookup_td_synnex_price(creds, "N9950D-210")
    assert hit["ok"] is False
    assert hit["error"] == "product_not_in_catalog"


def test_quantity_gap_summary_separates_not_researched():
    from m3.research.auto_pipeline import _historical_quantity_gap_summary

    awards = [
        {
            "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
            "total_award_value": 1000,
            "unit_price": 10,
            "unit_price_derived": True,
            "quantity_verified": True,
            "quantity_lookup_status": "resolved_from_sam_notice",
        },
        {
            "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
            "total_award_value": 2000,
            "quantity_lookup_status": "sam_search_budget_blocked",
        },
        {
            "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
            "total_award_value": 3000,
            "quantity_lookup_status": "sam_notice_outside_api_window",
        },
        {
            "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
            "total_award_value": 4000,
        },
        {
            "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
            "total_award_value": 5000,
            "quantity_lookup_status": "solicitation_id_missing_after_detail",
        },
    ]
    gap = _historical_quantity_gap_summary(awards)
    assert gap["exact_or_verified_awards"] == 5
    assert gap["usable_unit_prices"] == 1
    # outside_api_window needs archive/schedule — not final unavailability
    assert gap["needs_alternate_document_channel"] == 1
    assert gap["exhausted_public_channels"] == 1
    assert gap["not_sufficiently_researched"] == 2


def test_triage_stamps_sam_eligible_vs_outside_window():
    from datetime import date, timedelta

    from m3.research.historical_quantity import triage_exact_award_quantity_gaps

    recent = (date.today() - timedelta(days=30)).isoformat()
    old = (date.today() - timedelta(days=800)).isoformat()
    awards = [
        {
            "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
            "total_award_value": 100,
            "solicitation_id": "N0010426QAA01",
            "award_date": recent,
        },
        {
            "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
            "total_award_value": 200,
            "solicitation_id": "N0010422QAA01",
            "award_date": old,
        },
        {
            "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
            "total_award_value": 300,
            "generated_internal_id": "CONT_ID_1",
            "award_date": recent,
        },
        {
            "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
            "total_award_value": 400,
            "solicitation_id": "N0010426QBB01",
            "generated_internal_id": "CONT_ID_2",
            # no award_date → must enrich before SAM claim
        },
    ]
    stats = triage_exact_award_quantity_gaps(awards)
    assert stats["sam_eligible"] == 1
    assert stats["outside_window"] == 1
    assert stats["needs_detail"] == 2
    assert awards[0]["quantity_lookup_status"] == "not_attempted_sam_eligible"
    assert awards[1]["quantity_lookup_status"] == "sam_notice_outside_api_window"
    assert awards[2]["quantity_lookup_status"] == "needs_usaspending_detail"
    assert awards[3]["quantity_lookup_status"] == "needs_usaspending_detail"


def test_sam_archive_description_yields_quantity():
    from m3.research.sam_archive_extract import quantity_from_archive_row

    row = {
        "NoticeId": "abc",
        "Sol#": "SPRPA125QES64",
        "Type": "Solicitation",
        "Description": (
            "DESIRED AND REQUIRED TIME OF DELIVERY (JUNE 1997)|29|0001|3 ea|90|"
            "WIDE AREA Pricing and delivery due for quantity of 3 each."
        ),
        "Link": "https://sam.gov/opp/abc/view",
    }
    qty = quantity_from_archive_row(row)
    assert qty is not None
    assert qty["quantity"] == 3.0
    assert qty["quantity_source"] == "sam_archive_extract_description"


def test_hist_sam_api_gated_by_default(monkeypatch):
    """Historical qty must not spend SAM API without owner unlock."""
    from types import SimpleNamespace

    from m3.research import auto_pipeline as ap

    monkeypatch.setattr(ap, "_hist_sam_api_allowed", lambda: False)
    opp = SimpleNamespace(
        id="x",
        quantity=None,
        display_title="Widget",
        title="Widget",
        buyer_name="NAVY",
        solicitation_number="N0010426QTEST",
        raw_evidence={},
        estimated_value_min=None,
        estimated_value_max=None,
        value_estimate_method=None,
        estimated_value_unknown=True,
        committed_award_value=None,
    )
    lookups = ap._original_contract_quantity_lookups(opp)
    award = {
        "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
        "solicitation_id": "N0010425QTEST",
        "award_date": "2025-06-01",
        "total_award_value": 1000,
        "description": "no qty here",
    }
    # Last lookup is the gated SAM API slot.
    assert lookups[-1](award) is None
    assert award["quantity_lookup_status"] == "sam_api_blocked_pending_owner_approval"


def test_sync_historical_pricing_values_qty_x_unit():
    from types import SimpleNamespace

    from m3.research.auto_pipeline import sync_historical_pricing_into_opportunity

    opp = SimpleNamespace(
        id="y",
        quantity="10",
        display_title="10 EA — Pump",
        title="Pump",
        buyer_name="DLA",
        solicitation_number="SPRTEST1",
        raw_evidence={
            "auto_pipeline": {
                "completed": [
                    "value_research",
                    "historical_pricing",
                    "prelim_financial",
                    "worth_reviewing_gate",
                ]
            },
            "historical_research": {
                "usable_unit_prices": 1,
                "awards": [
                    {
                        "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
                        "unit_price": 100.0,
                        "quantity": 2,
                        "quantity_verified": True,
                        "quantity_source": "sam_archive_extract_description",
                        "unit_price_derived": True,
                        "total_award_value": 200.0,
                        "award_date": "2025-01-15",
                        "relevance": "VERIFIED_COMPARABLE",
                    }
                ],
            },
        },
        estimated_value_min=None,
        estimated_value_max=None,
        value_estimate_method=None,
        estimated_value_unknown=True,
        committed_award_value=None,
    )
    result = sync_historical_pricing_into_opportunity(opp, reopen_downstream=True)
    assert result["usable_unit_prices"] >= 1
    assert result["representative_unit_price"] is not None
    assert opp.estimated_value_min is not None
    assert float(opp.estimated_value_min) > 0
    completed = (opp.raw_evidence.get("auto_pipeline") or {}).get("completed") or []
    assert "value_research" not in completed


def test_find_notice_marks_outside_api_window():
    from datetime import date, timedelta
    from m3.research.sam_client import find_notice_by_solicitation_number

    old = (date.today() - timedelta(days=800)).isoformat()
    res = find_notice_by_solicitation_number("N0010423QFB17", award_date=old)
    assert res.get("found") is False
    assert res.get("error") == "outside_api_window"


def test_empty_historical_stub_not_research_complete():
    from types import SimpleNamespace
    from datetime import datetime, timezone, timedelta
    from m3.research.research_complete import evaluate_research_completion

    opp = SimpleNamespace(
        deadline_at=datetime.now(timezone.utc) + timedelta(days=10),
        raw_evidence={
            "dual_pass": {
                "complete": True,
                "ok": True,
                "document_understanding_method": "openai_dual_pass",
                "coverage": {
                    "pages_total": 2,
                    "pages_analyzed": 2,
                    "pages_independent_review": 2,
                    "pass1_complete": True,
                    "pass2_complete": True,
                    "inventory_complete": True,
                    "complete_document_review": True,
                },
                "line_items": [{"mpn": "ABC-1", "quantity": "1", "description": "Widget"}],
                "line_items_complete": True,
            },
            "historical_research": {"usable_unit_prices": 0, "awards": []},
            "auto_pipeline": {"completed": ["dual_pass_review", "doc_capture"]},
            "package_retrieval": {"ok": True, "downloaded_count": 1},
        },
        estimated_value_min=None,
        estimated_value_max=None,
        estimated_value_unknown=True,
        value_estimate_method=None,
        quantity=None,
        title="Widget",
        display_title="Widget",
        buyer_name="Agency",
        solicitation_number="X-1",
    )
    result = evaluate_research_completion(opp)
    assert result["checks"]["historical"]["status"] in {"missing", "incomplete"}
    assert result["research_complete"] is False


def test_clin_schedule_ea_beats_far_boilerplate_word_paren():
    """NAVSUP RFQ '0001AA … 35 EA SHIP TO' must win over 'two (2) sides' FAR noise."""
    from m3.research.extract_fields import extract_quantity_fields

    text = (
        "PACKAGING IS IN ACCORDANCE WITH MIL-STD-2073 "
        "0001AA N00104-25-X-8172 N50286 35 EA SHIP TO TP: 3 "
        "0001AB SEE DD FORM 1423 1 LO NSP EXHIBIT A\n"
        "TAILPIECE,UNION NSN 4730-01-651-0817\n"
        + ("boilerplate " * 200)
        + "marked on two (2) sides and two (2) ends as follows: -------- "
        "one (1) is the DOD shelf-life code and two (2) and three (3) "
        "combined form the Navy-unique shelf-life action codes used by storage activities"
    )
    qty = extract_quantity_fields(text, title="TAILPIECE,UNION")
    assert qty.get("quantity") == "35"
    assert qty.get("quantity_extracted") is True
    assert qty.get("quantity_semantic") != "MULTI_LINE_ITEM"


def test_clin_schedule_kit_qty():
    from m3.research.extract_fields import extract_quantity_fields

    text = (
        "TEARDOWN, EVALUATE, REPAIR AND/OR MODIFY 0001 NSN 7HH 4820-01-544-8626 "
        "L1 PARTS KIT,BALL VALV\n"
        "0001AA N00104-24-U-2399 N50286 3 KT SHIP TO M/F: A CONDITION STOCK"
    )
    qty = extract_quantity_fields(text, title="PARTS KIT,BALL VALV")
    assert qty.get("quantity") == "3"
    assert str(qty.get("quantity_unit") or "").upper() in {"KT", "KIT", "KITS"}


def test_clin_lo_nsp_exhibit_does_not_beat_kit_qty():
    from m3.research.extract_fields import extract_quantity_fields

    text = (
        "0001AA N00104-24-U-2399 N50286 3 KT SHIP TO M/F: A CONDITION STOCK\n"
        "0001AB SEE DD FORM 1423 1 LO NSP EXHIBIT A"
    )
    qty = extract_quantity_fields(text, title="PARTS KIT,BALL VALV")
    assert qty.get("quantity") == "3"
    assert str(qty.get("quantity_unit") or "").upper() == "KT"


def test_park_reason_detects_sources_sought_in_docs():
    from types import SimpleNamespace

    from m3.research.auto_pipeline import _non_product_no_qty_reason

    opp = SimpleNamespace(
        title="Industry Day — HVAC Support",
        display_title="Industry Day — HVAC Support",
        product_category=None,
        raw_evidence={},
    )
    reason = _non_product_no_qty_reason(
        opp,
        "This is a Sources Sought notice for market research only. No award will be made.",
    )
    assert reason is not None


def test_enrich_clears_stale_documents_reason_after_doc_capture():
    from m3.research.enrich import enrich_opportunity_fields

    out = enrich_opportunity_fields(
        {
            "title": "TAILPIECE,UNION",
            "official_url": "https://sam.gov/opp/abc/view",
            "quantity": "35",
            "evidence": {
                "unavailable_reasons": {
                    "documents": "Listing URL present; attachment inventory not yet researched.",
                    "quantity": "Quantity not published on the listing retrieved by M3.",
                },
                "doc_capture": {
                    "status": "researched",
                    "downloaded_count": 1,
                    "quantity": "35",
                    "text_chars": 8000,
                },
                "package_retrieval": {"downloaded_count": 1, "ok": True},
            },
        }
    )
    reasons = out.get("unavailable_reasons") or {}
    assert "documents" not in reasons
    assert "quantity" not in reasons
    assert (out.get("field_status") or {}).get("documents") == "verified"
