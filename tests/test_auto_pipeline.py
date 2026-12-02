"""Auto pipeline progression + commercial Worth Reviewing gate (offline)."""

from __future__ import annotations

from types import SimpleNamespace

from m3.research.auto_pipeline import (
    ACTION_DONE,
    ACTION_HISTORICAL,
    ACTION_VALUE,
    decide_next_action,
    enqueue_auto_pipeline,
    evaluate_worth_reviewing,
    pipeline_state,
)


def _opp(**kwargs):
    raw = kwargs.pop("raw_evidence", {})
    return SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        title=kwargs.get("title", "Test widgets"),
        display_title=kwargs.get("title", "Test widgets"),
        quantity=kwargs.get("quantity"),
        committed_award_value=kwargs.get("committed_award_value"),
        readiness_stage=kwargs.get("readiness_stage"),
        raw_evidence=raw,
        estimated_value_min=None,
        estimated_value_max=None,
        estimated_value_unknown=True,
        value_estimate_method=None,
    )


def test_product_fit_alone_is_not_worth_reviewing():
    opp = _opp(raw_evidence={"openai_kept": True, "openai_product_fit": True})
    d = evaluate_worth_reviewing(opp)
    assert d["worth_reviewing"] is False
    assert "insufficient_commercial_evidence" in d["blockers"]


def test_supported_estimate_above_threshold_is_worth_reviewing():
    opp = _opp(
        quantity="1000",
        raw_evidence={
            "value_research": {
                "class": "supported_preliminary_estimate",
                "amount": 500000,
                "gate": {"ok": True},
            },
            "historical_research": {"usable_unit_prices": 2, "awards": [{"awardee": "ACME"}]},
        },
    )
    d = evaluate_worth_reviewing(opp)
    assert d["worth_reviewing"] is True
    assert any(r.startswith("value_") for r in d["reasons"])


def test_confirmed_below_threshold_blocked():
    opp = _opp(
        raw_evidence={
            "value_research": {"class": "confirmed_below_threshold", "amount": 50000},
            "historical_research": {"usable_unit_prices": 5},
            "supplier_research": {"match_count": 3},
        }
    )
    d = evaluate_worth_reviewing(opp)
    assert d["worth_reviewing"] is False
    assert "confirmed_below_financing_threshold" in d["blockers"]


def test_enqueue_clears_premature_pursuit_flag():
    opp = _opp(raw_evidence={"openai_kept": True, "owner_pursuit_review": True})
    enqueue_auto_pipeline(opp, reason="test")
    assert opp.raw_evidence.get("owner_pursuit_review") is False
    assert opp.raw_evidence.get("openai_product_fit") is True
    state = pipeline_state(opp)
    assert state["next_action"] == ACTION_VALUE


def test_decide_next_skips_to_historical_after_value():
    opp = _opp(
        raw_evidence={
            "auto_pipeline": {"completed": [ACTION_VALUE], "next_action": ACTION_HISTORICAL}
        }
    )
    assert decide_next_action(opp) == ACTION_HISTORICAL


def test_non_worth_stops_before_package():
    opp = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": [
                    ACTION_VALUE,
                    ACTION_HISTORICAL,
                    "competitive_intel",
                    "supplier_research",
                    "prelim_financial",
                    "worth_reviewing_gate",
                ]
            },
            "worth_reviewing_commercial": False,
            "owner_pursuit_review": False,
        }
    )
    assert decide_next_action(opp) == ACTION_DONE


def test_auto_pipeline_drain_skips_weekend(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from m3.research import nextbid_schedule as sched

    monkeypatch.setattr(
        sched,
        "local_now",
        lambda: datetime(2026, 11, 28, 10, 0, tzinfo=ZoneInfo("America/Denver")),  # Saturday
    )
    out = sched.run_auto_pipeline_drain(force=False)
    assert out.get("skipped") == "weekend"
