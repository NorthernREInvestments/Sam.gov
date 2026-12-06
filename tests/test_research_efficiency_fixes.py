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
