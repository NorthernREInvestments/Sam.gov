"""Free 8am/3pm, SAM 5am/12pm/5pm, paid 8am schedule due logic + slot locks."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from m3.research.schedule_policy import (
    due_free_slots,
    due_sam_slots,
    funnel_drain_all_days,
    is_acquisition_weekday,
    next_slot_after,
    paid_due,
    parse_time_list,
    schedule_summary,
    slot_key,
    startup_discovery_disabled,
)


def test_funnel_drain_all_days_env(monkeypatch):
    monkeypatch.delenv("M3_ACQUISITION_WEEKDAYS_ONLY", raising=False)
    monkeypatch.delenv("M3_FUNNEL_DRAIN_ALL_DAYS", raising=False)
    assert funnel_drain_all_days() is True  # default 7-day
    monkeypatch.setenv("M3_FUNNEL_DRAIN_ALL_DAYS", "1")
    assert funnel_drain_all_days() is True
    monkeypatch.setenv("M3_FUNNEL_DRAIN_ALL_DAYS", "0")
    assert funnel_drain_all_days() is False


def test_default_free_slots_8_and_15(monkeypatch):
    monkeypatch.delenv("FREE_REFRESH_TIMES", raising=False)
    monkeypatch.setenv("DAILY_REFRESH_HOUR", "8")
    monkeypatch.setenv("DAILY_REFRESH_MINUTE", "0")
    from m3.research import schedule_policy as sp

    slots = sp.free_refresh_slots()
    assert (8, 0) in slots
    assert (15, 0) in slots


def test_default_sam_slots_5_12_17(monkeypatch):
    monkeypatch.setenv("SAM_REFRESH_TIMES", "05:00,12:00,17:00")
    from m3.research import schedule_policy as sp

    assert sp.sam_refresh_slots() == [(5, 0), (12, 0), (17, 0)]


def test_parse_free_times_env(monkeypatch):
    monkeypatch.setenv("FREE_REFRESH_TIMES", "08:00,15:00")
    from m3.research import schedule_policy as sp

    assert sp.free_refresh_slots() == [(8, 0), (15, 0)]


def test_due_both_slots_after_3pm():
    now = datetime(2026, 11, 26, 15, 5, tzinfo=ZoneInfo("America/Denver"))
    due = due_free_slots(now_local=now, already_ran=set())
    assert [d["slot"] for d in due] == [
        slot_key("2026-11-26", 8, 0),
        slot_key("2026-11-26", 15, 0),
    ]


def test_due_sam_all_three_after_5pm(monkeypatch):
    monkeypatch.setenv("SAM_REFRESH_TIMES", "05:00,12:00,17:00")
    now = datetime(2026, 11, 26, 17, 5, tzinfo=ZoneInfo("America/Denver"))
    due = due_sam_slots(now_local=now, already_ran=set())
    assert [d["slot"] for d in due] == [
        slot_key("2026-11-26", 5, 0),
        slot_key("2026-11-26", 12, 0),
        slot_key("2026-11-26", 17, 0),
    ]


def test_due_sam_skips_already_ran_morning(monkeypatch):
    monkeypatch.setenv("SAM_REFRESH_TIMES", "05:00,12:00,17:00")
    now = datetime(2026, 11, 26, 12, 5, tzinfo=ZoneInfo("America/Denver"))
    ran = {slot_key("2026-11-26", 5, 0)}
    due = due_sam_slots(now_local=now, already_ran=ran)
    assert [d["hour"] for d in due] == [12]


def test_due_skips_already_ran_morning():
    now = datetime(2026, 11, 26, 15, 5, tzinfo=ZoneInfo("America/Denver"))
    ran = {slot_key("2026-11-26", 8, 0)}
    due = due_free_slots(now_local=now, already_ran=ran)
    assert len(due) == 1
    assert due[0]["hour"] == 15


def test_before_8am_nothing_due():
    now = datetime(2026, 11, 26, 7, 59, tzinfo=ZoneInfo("America/Denver"))
    assert due_free_slots(now_local=now, already_ran=set()) == []


def test_before_5am_sam_nothing_due(monkeypatch):
    monkeypatch.setenv("SAM_REFRESH_TIMES", "05:00,12:00,17:00")
    now = datetime(2026, 11, 26, 4, 59, tzinfo=ZoneInfo("America/Denver"))
    assert due_sam_slots(now_local=now, already_ran=set()) == []


def test_paid_due_once_at_8():
    morning = datetime(2026, 11, 26, 8, 1, tzinfo=ZoneInfo("America/Denver"))
    assert paid_due(now_local=morning, last_run_day=None)["due"] is True
    assert paid_due(now_local=morning, last_run_day="2026-11-26")["due"] is False
    early = datetime(2026, 11, 26, 7, 0, tzinfo=ZoneInfo("America/Denver"))
    assert paid_due(now_local=early, last_run_day=None)["due"] is False


def test_parse_time_list_and_summary(monkeypatch):
    assert parse_time_list("9:30, 15:00", default=("08:00",)) == [(9, 30), (15, 0)]
    monkeypatch.setenv("FREE_REFRESH_TIMES", "08:00,15:00")
    monkeypatch.setenv("SAM_REFRESH_TIMES", "05:00,12:00,17:00")
    monkeypatch.setenv("PAID_REFRESH_TIME", "08:00")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    from m3.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setattr(
        "m3.research.schedule_policy._scheduler_enabled_flag",
        lambda: False,
    )
    s = schedule_summary()
    assert s["free_refresh_times"] == ["08:00", "15:00"]
    assert s["sam_refresh_times"] == ["05:00", "12:00", "17:00"]
    assert s["paid_refresh_time"] == "08:00"
    assert s["scheduler_enabled_env"] is False
    assert s["scheduled_acquisition_allow_openai"] is True
    assert s["sam_call_cap"] == "daily_search_budget_only"


def test_scheduler_blocked_still(monkeypatch):
    from m3.research.nextbid_schedule import run_scheduled_acquisition

    res = run_scheduled_acquisition(force=True)
    assert res.get("ok") is False


def test_default_runs_saturday_sunday(monkeypatch):
    monkeypatch.delenv("M3_ACQUISITION_WEEKDAYS_ONLY", raising=False)
    monkeypatch.setenv("SAM_REFRESH_TIMES", "05:00,12:00,17:00")
    sat = datetime(2026, 11, 28, 17, 5, tzinfo=ZoneInfo("America/Denver"))
    sun = datetime(2026, 11, 29, 15, 5, tzinfo=ZoneInfo("America/Denver"))
    fri = datetime(2026, 11, 27, 17, 5, tzinfo=ZoneInfo("America/Denver"))
    assert is_acquisition_weekday(fri) is True
    assert is_acquisition_weekday(sat) is True
    assert is_acquisition_weekday(sun) is True
    assert len(due_free_slots(now_local=sat, already_ran=set())) == 2
    assert len(due_sam_slots(now_local=sat, already_ran=set())) == 3
    assert paid_due(now_local=sat, last_run_day=None)["due"] is True
    assert paid_due(now_local=sat, last_run_day=None)["skipped_weekend"] is False


def test_weekdays_only_opt_in_skips_weekend(monkeypatch):
    monkeypatch.setenv("M3_ACQUISITION_WEEKDAYS_ONLY", "true")
    monkeypatch.setenv("SAM_REFRESH_TIMES", "05:00,12:00,17:00")
    sat = datetime(2026, 11, 28, 15, 5, tzinfo=ZoneInfo("America/Denver"))
    fri = datetime(2026, 11, 27, 17, 5, tzinfo=ZoneInfo("America/Denver"))
    assert is_acquisition_weekday(sat) is False
    assert due_free_slots(now_local=sat, already_ran=set()) == []
    assert due_sam_slots(now_local=sat, already_ran=set()) == []
    assert paid_due(now_local=sat, last_run_day=None)["skipped_weekend"] is True
    assert paid_due(now_local=fri, last_run_day=None)["due"] is True


def test_schedule_summary_seven_day_default(monkeypatch):
    monkeypatch.delenv("M3_ACQUISITION_WEEKDAYS_ONLY", raising=False)
    monkeypatch.setenv("FREE_REFRESH_TIMES", "08:00,15:00")
    monkeypatch.setenv("SAM_REFRESH_TIMES", "05:00,12:00,17:00")
    s = schedule_summary()
    assert s["weekdays_only"] is False
    assert s["acquisition_days"] == "all 7 days"
    assert s["funnel_drain_all_days"] is True


def test_next_slot_after_skips_past():
    now = datetime(2026, 11, 26, 9, 0, tzinfo=ZoneInfo("America/Denver"))
    nxt = next_slot_after([(8, 0), (15, 0)], now_local=now)
    assert nxt is not None
    assert nxt["hour"] == 15


def test_startup_discovery_disabled_default(monkeypatch):
    monkeypatch.setenv("M3_DISABLE_STARTUP_DISCOVERY", "1")
    from m3.config import get_settings

    get_settings.cache_clear()
    assert startup_discovery_disabled() is True


def test_durable_slot_claim(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    from m3.config import get_settings
    from m3.research.scheduler_locks import (
        claim_slot,
        load_claimed_slots,
        release_run_lock,
        try_acquire_run_lock,
    )

    get_settings.cache_clear()
    first = claim_slot("free", "2026-11-26T08:00")
    second = claim_slot("free", "2026-11-26T08:00")
    assert first["claimed"] is True
    assert second["claimed"] is False
    assert "2026-11-26T08:00" in load_claimed_slots("free", day_prefix="2026-11-26")
    lock1 = try_acquire_run_lock("free")
    lock2 = try_acquire_run_lock("free")
    assert lock1["acquired"] is True
    assert lock2["acquired"] is False
    release_run_lock("free")
    lock3 = try_acquire_run_lock("free")
    assert lock3["acquired"] is True
    release_run_lock("free")


def test_deterministic_keep_no_openai():
    from m3.research.free_source_step_pipeline import step3_deterministic_keep

    items = [
        {
            "external_key": "x1",
            "title": "Office Supplies",
            "official_url": "https://example.com",
        }
    ]
    out = step3_deterministic_keep(
        items, source_key="nebraska_spb", authorize_public_docs=True
    )
    assert out["openai_calls"] == 0
    assert out["openai_spent_usd"] == 0.0
    assert out["kept_count"] == 1
    assert out["kept"][0]["triage"]["deterministic_only"] is True
    assert out["kept"][0]["docs_fetch_gate"]["authorized"] is True


def test_continue_pipeline_skips_openai(monkeypatch):
    from m3.research import free_source_step_pipeline as pipe

    monkeypatch.setattr(pipe, "_wire_sam_gov_spec", lambda: None)
    monkeypatch.setattr(pipe, "os_env_setup", lambda: None)
    monkeypatch.setattr(pipe, "_write_summary", lambda *a, **k: None)
    monkeypatch.setattr(
        pipe,
        "step6_keep_or_trash",
        lambda **kw: {
            "step": 6,
            "name": "KEEP_OR_TRASH",
            "kept_count": len(kw.get("kept_items") or []),
            "trashed_count": len(kw.get("trashed_items") or []),
            "ui_promote": {"promoted": 0},
        },
    )
    items = [
        {
            "external_key": "t1",
            "title": "Ballpoint Pens Bulk",
            "official_url": "https://example.com/1",
            "deadline_at": "2099-12-31",
            "solicitation_number": "T-1",
        }
    ]
    result = pipe.continue_free_source_steps_after_list(
        items,
        source_key="nebraska_spb",
        read_docs=False,
        allow_openai=False,
    )
    assert result.get("allow_openai") is False
    triage_step = next(s for s in result["steps"] if s.get("name") == "BODY_TRIAGE")
    assert triage_step.get("mode") == "deterministic_no_openai"
    assert triage_step.get("openai_spent_usd") == 0.0
    doc_read = next(s for s in result["steps"] if s.get("name") == "DOC_READ")
    assert doc_read.get("skipped") is True
