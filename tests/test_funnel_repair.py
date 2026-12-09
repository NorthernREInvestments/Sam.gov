"""In-app funnel self-repair: historical identity + repair lane wiring (offline)."""

import pytest

from m3.models import Opportunity
from m3.research import parallel_lanes
from m3.research.auto_pipeline import _step_historical


def test_historical_search_uses_line_item_nsn(monkeypatch):
    captured: dict = {}

    def fake_research(item, **_kw):
        captured.update(item)
        raise RuntimeError("captured")

    monkeypatch.setattr(
        "m3.research.historical_intelligence.research_historical_for_item", fake_research
    )
    opp = Opportunity(
        title="F-16 Monitor, Waveform",
        raw_evidence={
            "dual_pass": {
                "line_items": [
                    {"nsn": None, "description": "CDRL"},
                    {"nsn": "6625-01-399-6871", "quantity": "4", "manufacturer": "BAE"},
                ]
            }
        },
    )
    with pytest.raises(RuntimeError, match="captured"):
        _step_historical(opp)
    assert captured["nsn"] == "6625-01-399-6871"
    assert captured["manufacturer"] == "BAE"


def test_worth_entered_at_only_moves_on_transition(monkeypatch):
    from m3.research import auto_pipeline as ap

    verdict = {"worth_reviewing": True, "blockers": [], "value_amount": 50000, "value_class": "supported"}
    monkeypatch.setattr(ap, "evaluate_worth_reviewing", lambda _o: dict(verdict))
    monkeypatch.setattr(ap, "evaluate_commercial_promise", lambda _o: {"promising": True})
    opp = Opportunity(
        title="Widgets",
        raw_evidence={"value_research": {"amount": 50000, "class": "supported", "source": "buyer_published"}},
    )
    ap.apply_worth_reviewing_flag(opp)
    first = opp.raw_evidence["worth_entered_at"]
    ap.apply_worth_reviewing_flag(opp)
    assert opp.raw_evidence["worth_entered_at"] == first
    assert [h["event"] for h in opp.raw_evidence["worth_history"]] == ["entered"]

    verdict.update(worth_reviewing=False, blockers=["value_unproven_above_worth_floor"])
    ap.apply_worth_reviewing_flag(opp)
    assert "worth_entered_at" not in opp.raw_evidence
    assert opp.raw_evidence["worth_history"][-1]["event"] == "left"


def test_worth_entered_display_marks_recent_as_new():
    from datetime import datetime, timedelta, timezone

    from m3.web.display import worth_entered_display

    recent = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    label, is_new = worth_entered_display(recent)
    assert label and label.endswith("CT") and is_new
    _, old_new = worth_entered_display("2026-12-07T02:03:21+00:00")
    assert old_new is False
    assert worth_entered_display(None) == (None, False)


def test_overhaul_kit_is_a_product_not_a_service():
    from m3.research.auto_pipeline import _NOT_BIDDABLE_PRODUCT_RE

    assert not _NOT_BIDDABLE_PRODUCT_RE.search("Warping Capstan Overhaul KIT")
    assert _NOT_BIDDABLE_PRODUCT_RE.search("Engine overhaul and repair")


def test_web_list_price_prices_matching_line_only():
    from m3.research.auto_pipeline import _line_item_value_estimates

    opp = Opportunity(
        title="Security Equipment",
        raw_evidence={
            "dual_pass": {
                "complete": True,
                "line_items": [
                    {"description": "Evolv Express Dual Lane", "quantity": "5"},
                    {"description": "Handheld Metal Detectors", "quantity": "10"},
                    {"description": "Metal Detectors Training", "quantity": "1"},
                ],
            },
            "web_list_prices": {
                "matches": [
                    {
                        "description": "Handheld Metal Detectors",
                        "published_price": 250.0,
                        "source_url": "https://example.com/wand",
                        "price_basis": "web_list_price_equivalent",
                    }
                ]
            },
        },
    )
    est = {e["description"]: e for e in _line_item_value_estimates(opp, None)}
    assert est["Handheld Metal Detectors"]["line_total"] == 2500.0
    assert est["Handheld Metal Detectors"]["price_source"].startswith("catalog_published_price")
    assert est["Evolv Express Dual Lane"]["line_total"] is None
    assert est["Metal Detectors Training"]["line_total"] is None


def test_web_price_acceptance_rejects_mirrors_and_mismatched_quotes():
    from m3.research.auto_pipeline import _accept_web_price_items

    lines = [{"description": "Big Pig Traps", "quantity": "30"}, {"description": "Valve stem fastener", "quantity": "2"},
             {"description": "Tire machine", "quantity": "1"}]
    parsed = {"items": [
        {"line": 0, "unit_price": 5695.0, "source_url": "https://bigpigtrap.com/collections/big-pig-traps",
         "product_match": "exact", "evidence": "Panel Trap w/HogEye Camera From $5,695.00 USD"},
        {"line": 1, "unit_price": 8600.0, "source_url": "https://sam.directory/opportunities/48-retainer",
         "product_match": "exact", "evidence": "Last paid $8,600.00 Jun 17, 2021"},
        {"line": 2, "unit_price": 9535.0, "source_url": "https://www.autozonepro.com/catalog.pdf#page=3",
         "product_match": "exact", "evidence": "HOFEEWB765AP $6,539.99"},
    ]}
    got = _accept_web_price_items(parsed, lines, None)
    assert [m["description"] for m in got] == ["Big Pig Traps"]
    guess = {"items": [{"line": 0, "unit_price": 5000.0, "source_url": "https://shop.example/m",
                        "product_match": "exact", "evidence": "Based on typical monitors (~$5,000-$10,000 each)"}]}
    assert _accept_web_price_items(guess, lines, None) == []
    assert _accept_web_price_items(parsed, lines, {"https://other.example/x"}) == []
    assert len(_accept_web_price_items(parsed, lines, {"https://bigpigtrap.com/collections/big-pig-traps?x=1"})) == 1


def test_web_list_price_batch_respects_owner_lock(monkeypatch):
    from m3.policy import owner_settings
    from m3.research.auto_pipeline import run_web_list_price_batch

    monkeypatch.setattr(
        owner_settings,
        "load_owner_settings",
        lambda: {"openai_paid_web_search_authorized": True, "openai_web_price_lookup_authorized": False},
    )
    out = run_web_list_price_batch(limit=2)
    assert out["skipped"] == "paid_web_search_not_authorized" and out["looked_up"] == 0


def test_repair_lane_is_supervised():
    import inspect

    src = inspect.getsource(parallel_lanes._supervisor_main)
    assert '("repair", lambda: _repair_loop(stop))' in src
