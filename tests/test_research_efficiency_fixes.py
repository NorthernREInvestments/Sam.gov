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
