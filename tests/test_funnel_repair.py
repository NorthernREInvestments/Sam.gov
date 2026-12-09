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


def test_repair_lane_is_supervised():
    import inspect

    src = inspect.getsource(parallel_lanes._supervisor_main)
    assert '("repair", lambda: _repair_loop(stop))' in src
