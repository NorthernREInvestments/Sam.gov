"""Open-data hist parsers + commercial default distributor targets."""

from __future__ import annotations

from m3.research.historical_opendata import _money, _qty, _keywords
from m3.research.auto_pipeline import (
    _PublicSearchTarget,
    _default_public_distributor_targets,
    _is_synth_or_invalid_supplier,
)


def test_money_and_qty_parsers():
    assert _money("$5,833.50 ") == 5833.5
    assert _money("67.15") == 67.15
    assert _money(None) is None
    assert _qty("18") == 18.0
    assert _qty("0") is None


def test_keywords_prefer_mpn():
    keys = _keywords(
        {
            "mpn": "AIR-AP2802I-B-K9",
            "title": "Wireless gear solicitation",
            "line_items": [{"mpn": "C9120AXE", "description": "Access Point"}],
        }
    )
    assert "AIR-AP2802I-B-K9" in keys
    assert any("C9120" in k for k in keys)


def test_default_distributors_require_mpn():
    class Opp:
        title = "Widgets"
        display_title = "Widgets"
        quantity = None
        raw_evidence = {}

    assert _default_public_distributor_targets(Opp(), []) == []
    targets = _default_public_distributor_targets(
        Opp(),
        [{"mpn": "ABC-123", "description": "Sensor"}],
    )
    assert len(targets) >= 2
    assert all(isinstance(t, _PublicSearchTarget) for t in targets)
    hosts = [t.catalog_url for t in targets]
    assert any("digikey.com" in h for h in hosts)


def test_synth_supplier_filtered():
    class S:
        name = "PHASE1 HTTP SYNTH 51136352"
        catalog_url = "https://http-synth-51136352.example.invalid"
        website = catalog_url

    assert _is_synth_or_invalid_supplier(S()) is True

    class Real:
        name = "Wynn Depot"
        catalog_url = "https://www.wynndepot.com/collections/all"
        website = catalog_url

    assert _is_synth_or_invalid_supplier(Real()) is False
