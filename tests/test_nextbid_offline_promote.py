"""Offline NextBid → Opportunity promote: no metered calls; free-funnel enqueue."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from m3.research.nextbid_offline_promote import (
    _assert_offline_safe,
    _merge_listing,
    _should_skip,
)


def test_assert_offline_safe_allows_when_metered_allowed():
    """Already-paid promote must run even while NextBid NEW calls are unlocked."""
    with patch(
        "m3.research.nextbid_offline_promote.emergency_stop_status",
        return_value={"metered_calls_allowed": True, "engaged": False},
    ):
        st = _assert_offline_safe()
        assert st["metered_calls_allowed"] is True


def test_assert_offline_safe_ok_when_locked():
    with patch(
        "m3.research.nextbid_offline_promote.emergency_stop_status",
        return_value={"metered_calls_allowed": False, "engaged": True},
    ):
        st = _assert_offline_safe()
        assert st["metered_calls_allowed"] is False


def test_should_skip_cancelled_and_services():
    assert _should_skip({"title": "Bid Solicitation Cancellation", "external_key": "NB1"})
    assert _should_skip(
        {
            "title": "Janitorial consulting services",
            "external_key": "NB2",
            "requirement_class": "services",
        }
    )
    assert (
        _should_skip(
            {
                "title": "Traffic control devices supply",
                "external_key": "NB3",
                "requirement_class": "product_supply",
                "official_url": "https://example.com/bid",
            }
        )
        is None
    )
    assert _should_skip({"title": "Widgets", "external_key": ""}) == "missing_external_key"


def test_merge_listing_keeps_package_external_key():
    pkg = SimpleNamespace(
        external_key="NB00269330",
        title="STC TRAFFIC CONTROL DEVICES",
        solicitation_number="STC-1",
        buyer="Agency",
        authoritative_url="https://portal.example/bid",
        source_key="nextbid",
        package_status="PARTIAL",
        downloaded_count=2,
        detail_fields={"nb_id": "NB00269330"},
        classification_hint={},
        documents=[],
    )
    with patch(
        "m3.research.nextbid_offline_promote.package_to_candidate",
        return_value={
            "external_key": "NB00269330",
            "title": pkg.title,
            "solicitation_number": "STC-1",
            "buyer_name": "Agency",
            "official_url": pkg.authoritative_url,
            "requirement_class": "product_supply",
            "verified_individual_solicitation": True,
            "solicitation_status": "open",
        },
    ), patch(
        "m3.research.nextbid_offline_promote.collect_package_text",
        return_value="line item schedule qty 10 cones",
    ), patch(
        "m3.research.nextbid_offline_promote.load_full_text",
        return_value=None,
    ):
        item = _merge_listing(
            pkg,
            {
                "nb_id": "NB00269330",
                "response_deadline": "2027-06-01T17:00:00Z",
                "title": pkg.title,
            },
        )
    assert item["external_key"] == "NB00269330"
    assert item["scheduled_no_openai"] is True
    assert item["source_key"] == "nextbid"
    assert item["deadline_at"] == "2027-06-01T17:00:00Z"
    assert item["document_text_len"] > 0
