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


def test_repair_lane_is_supervised():
    import inspect

    src = inspect.getsource(parallel_lanes._supervisor_main)
    assert '("repair", lambda: _repair_loop(stop))' in src
