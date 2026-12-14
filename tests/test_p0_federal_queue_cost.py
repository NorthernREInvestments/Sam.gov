"""P0: federal-only park, bounded advanced queue, spend attribution (offline, no prod DB)."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from m3.research import advanced_queue as aq
from m3.research.budget import normalize_spend_meta
from m3.research.free_source_step_pipeline import free_only_source_keys, min_lead_days


def test_min_lead_days_default_is_five(monkeypatch):
    monkeypatch.delenv("M3_MIN_LEAD_DAYS", raising=False)
    assert min_lead_days() == 5
    assert min_lead_days() != 7


def test_five_day_lead_window_scraps_close_deadlines(monkeypatch):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    from m3.research.free_source_step_pipeline import past_deadline_scrap_reason

    monkeypatch.delenv("M3_MIN_LEAD_DAYS", raising=False)
    denver = ZoneInfo("America/Denver")
    # Fixed clock: Dec 12 evening Denver — Dec 17 close must PASS (5 calendar days).
    now = datetime(2026, 12, 12, 23, 0, tzinfo=denver).astimezone(timezone.utc)
    assert past_deadline_scrap_reason(
        {"deadline_at": "2026-12-11T18:00:00-07:00"}, now=now
    ).startswith("past_deadline")
    assert past_deadline_scrap_reason(
        {"deadline_at": "2026-12-15T12:00:00-07:00"}, now=now
    ).startswith("closes_within_5_days")
    assert (
        past_deadline_scrap_reason(
            {"deadline_at": "2026-12-17T09:00:00-07:00"}, now=now
        )
        is None
    )
    assert (
        past_deadline_scrap_reason(
            {"deadline_at": "2026-12-22T09:00:00-07:00"}, now=now
        )
        is None
    )
    # Owner override admits short-lead seats at discovery.
    assert (
        past_deadline_scrap_reason(
            {
                "deadline_at": "2026-12-15T12:00:00-07:00",
                "owner_short_deadline_override": True,
            },
            now=now,
        )
        is None
    )
    # Retained path does not scrap solely for short lead.
    assert (
        past_deadline_scrap_reason(
            {"deadline_at": "2026-12-15T12:00:00-07:00"},
            now=now,
            enforce_min_lead=False,
        )
        is None
    )


def test_free_only_source_keys_empty_when_federal_only(monkeypatch):
    monkeypatch.setenv("FEDERAL_ONLY_MODE", "true")
    monkeypatch.setenv("STATE_LOCAL_DISCOVERY_ENABLED", "false")
    from m3.config import get_settings

    get_settings.cache_clear()
    try:
        assert free_only_source_keys() == []
    finally:
        get_settings.cache_clear()


def test_normalize_spend_meta_stamps_attribution():
    meta = normalize_spend_meta(
        {"identity_key": "abc"},
        stage="dual_pass",
        provider="openai",
        call_outcome="ok",
    )
    assert meta["opportunity_id"] == "abc"
    assert meta["stage"] == "dual_pass"
    assert meta["provider"] == "openai"
    assert meta["call_outcome"] == "ok"


def test_advanced_queue_in_flight_preferred_and_limit(monkeypatch):
    monkeypatch.setenv("ADVANCED_RESEARCH_QUEUE_LIMIT", "2")
    from m3.config import get_settings

    get_settings.cache_clear()
    try:
        assert aq.queue_limit() == 2
        id1, id2, id3 = uuid4(), uuid4(), uuid4()
        o1 = SimpleNamespace(id=id1, raw_evidence={"advanced_research": {"status": "in_flight"}})
        o2 = SimpleNamespace(id=id2, raw_evidence={"advanced_research": {"status": "in_flight"}})
        o3 = SimpleNamespace(id=id3, raw_evidence={})
        assert aq.is_in_flight(o1) and aq.is_in_flight(o2) and not aq.is_in_flight(o3)

        class FakeDB:
            def get(self, _model, key):
                return {id1: o1, id2: o2, id3: o3}.get(key)

        ordered = aq.prefer_in_flight_first(FakeDB(), [str(id3), str(id1), str(id2)])
        assert ordered[0] in {str(id1), str(id2)}
        assert ordered[-1] == str(id3)
    finally:
        get_settings.cache_clear()
