"""Canonical acquisition schedule policy (times + limits).

Owner rule (2026-12-06): run **7 days a week** unless manually turned off
(`SCHEDULER_ENABLED` / `FREE_SCHEDULER_ENABLED` / `SAM_SCHEDULER_ENABLED` /
NextBid emergency lock). Opt back into Mon–Fri-only with
`M3_ACQUISITION_WEEKDAYS_ONLY=true`.

Free portals: twice daily (default 08:00 and 15:00 America/Denver).
SAM.gov federal: three times daily (default 05:00, 12:00, 17:00).
Paid portals (NextBid): once daily at 08:00 local when unlocked, capped by API limits.

Does not enable the scheduler — only defines when runs are due.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo


DEFAULT_FREE_TIMES = ("08:00", "15:00")
DEFAULT_SAM_TIMES = ("05:00", "12:00", "17:00")
DEFAULT_PAID_TIME = "08:00"
DEFAULT_TZ = "America/Denver"


def acquisition_weekdays_only() -> bool:
    """True only when owner opts into Mon–Fri acquisition (legacy)."""
    raw = (os.getenv("M3_ACQUISITION_WEEKDAYS_ONLY") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def is_acquisition_weekday(now_local: datetime) -> bool:
    """Whether acquisition slots may fire on this local calendar day.

    Default: every day. With ``M3_ACQUISITION_WEEKDAYS_ONLY``, Mon–Fri only.
    """
    if not acquisition_weekdays_only():
        return True
    return now_local.weekday() < 5  # 0=Mon … 4=Fri


def funnel_drain_all_days() -> bool:
    """Funnel drain runs 7 days by default (deadlines don't pause on weekends).

    Set ``M3_FUNNEL_DRAIN_ALL_DAYS=0`` only to force Mon–Fri drain. Daily
    budgets (SAM / OpenAI) remain hard caps regardless of day.
    """
    raw = (os.getenv("M3_FUNNEL_DRAIN_ALL_DAYS") or "").strip().lower()
    if raw:
        return raw in {"1", "true", "yes", "on"}
    if acquisition_weekdays_only():
        try:
            from m3.config import get_settings

            return bool(getattr(get_settings(), "m3_funnel_drain_all_days", False))
        except Exception:
            return False
    # Default on: 7-day drain unless weekdays-only mode is opted in.
    return True


def _parse_hhmm(token: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", token or "")
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None
    return h, mi


def parse_time_list(raw: str | None, *, default: tuple[str, ...]) -> list[tuple[int, int]]:
    text = (raw or "").strip()
    parts = [p for p in re.split(r"[,;\s]+", text) if p] if text else list(default)
    if not parts:
        parts = list(default)
    out: list[tuple[int, int]] = []
    for p in parts:
        parsed = _parse_hhmm(p)
        if parsed and parsed not in out:
            out.append(parsed)
    if not out:
        for d in default:
            parsed = _parse_hhmm(d)
            if parsed:
                out.append(parsed)
    return out


def schedule_timezone() -> str:
    try:
        from m3.config import get_settings

        tz = (get_settings().scheduler_timezone or "").strip()
        if tz:
            return tz
    except Exception:
        pass
    return (os.getenv("SCHEDULER_TIMEZONE") or DEFAULT_TZ).strip() or DEFAULT_TZ


def free_refresh_slots() -> list[tuple[int, int]]:
    """Local clock times for free-portal pulls (default 8am + 3pm)."""
    raw = (os.getenv("FREE_REFRESH_TIMES") or "").strip()
    if not raw:
        try:
            from m3.config import get_settings

            raw = (get_settings().free_refresh_times or "").strip()
        except Exception:
            raw = ""
    if raw:
        return parse_time_list(raw, default=DEFAULT_FREE_TIMES)
    hour = int(os.getenv("DAILY_REFRESH_HOUR") or "8")
    minute = int(os.getenv("DAILY_REFRESH_MINUTE") or "0")
    slots = [(hour, minute)]
    if (15, 0) not in slots and hour != 15:
        slots.append((15, 0))
    return slots


def sam_refresh_slots() -> list[tuple[int, int]]:
    """Local clock times for SAM.gov federal discovery (default 05:00 / 12:00 / 17:00)."""
    raw = (os.getenv("SAM_REFRESH_TIMES") or "").strip()
    if not raw:
        try:
            from m3.config import get_settings

            raw = (get_settings().sam_refresh_times or "").strip()
        except Exception:
            raw = ""
    return parse_time_list(raw, default=DEFAULT_SAM_TIMES)


def paid_refresh_slot() -> tuple[int, int]:
    """Local clock time for paid/NextBid daily pull (default 8am)."""
    raw = (os.getenv("PAID_REFRESH_TIME") or os.getenv("NEXTBID_REFRESH_TIME") or "").strip()
    if not raw:
        try:
            from m3.config import get_settings

            raw = (get_settings().paid_refresh_time or "").strip()
        except Exception:
            raw = ""
    raw = raw or DEFAULT_PAID_TIME
    parsed = _parse_hhmm(raw)
    if parsed:
        return parsed
    hour = int(os.getenv("NEXTBID_REFRESH_HOUR") or os.getenv("DAILY_REFRESH_HOUR") or "8")
    minute = int(os.getenv("NEXTBID_REFRESH_MINUTE") or "0")
    return hour, minute


def slot_key(day: str, hour: int, minute: int) -> str:
    return f"{day}T{hour:02d}:{minute:02d}"


def _due_slots_for(
    slots: list[tuple[int, int]],
    *,
    now_local: datetime,
    already_ran: set[str] | None = None,
) -> list[dict[str, Any]]:
    if not is_acquisition_weekday(now_local):
        return []
    already = already_ran or set()
    day = now_local.date().isoformat()
    due: list[dict[str, Any]] = []
    for hour, minute in slots:
        key = slot_key(day, hour, minute)
        reached = (now_local.hour, now_local.minute) >= (hour, minute)
        if reached and key not in already:
            due.append({"slot": key, "hour": hour, "minute": minute, "day": day})
    return due


def due_free_slots(
    *,
    now_local: datetime,
    already_ran: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Which free slots are due now and not yet completed today."""
    return _due_slots_for(free_refresh_slots(), now_local=now_local, already_ran=already_ran)


def due_sam_slots(
    *,
    now_local: datetime,
    already_ran: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Which SAM.gov slots are due now and not yet completed today."""
    return _due_slots_for(sam_refresh_slots(), now_local=now_local, already_ran=already_ran)


def paid_due(
    *,
    now_local: datetime,
    last_run_day: str | None = None,
) -> dict[str, Any]:
    hour, minute = paid_refresh_slot()
    day = now_local.date().isoformat()
    key = slot_key(day, hour, minute)
    reached = (now_local.hour, now_local.minute) >= (hour, minute)
    already = last_run_day == day
    weekday_ok = is_acquisition_weekday(now_local)
    return {
        "slot": key,
        "hour": hour,
        "minute": minute,
        "day": day,
        "due": bool(weekday_ok and reached and not already),
        "already_ran_today": already,
        "reached_clock": reached,
        "weekday_ok": weekday_ok,
        "skipped_weekend": not weekday_ok,
    }


def local_now(tz_name: str | None = None) -> datetime:
    name = tz_name or schedule_timezone()
    try:
        tz = ZoneInfo(name)
    except Exception:
        tz = ZoneInfo(DEFAULT_TZ)
    return datetime.now(tz)


def next_slot_after(
    slots: list[tuple[int, int]],
    *,
    now_local: datetime | None = None,
) -> dict[str, Any] | None:
    """Next acquisition-day slot after now (later today or next allowed day)."""
    now = now_local or local_now()
    if not slots:
        return None
    for day_offset in range(0, 8):
        day_dt = now + timedelta(days=day_offset)
        if not is_acquisition_weekday(day_dt):
            continue
        day = day_dt.date().isoformat()
        for hour, minute in sorted(slots):
            if day_offset == 0 and (hour, minute) <= (now.hour, now.minute):
                continue
            return {
                "slot": slot_key(day, hour, minute),
                "hour": hour,
                "minute": minute,
                "day": day,
                "local_time": f"{hour:02d}:{minute:02d}",
                "timezone": schedule_timezone(),
            }
    return None


def free_scheduler_enabled() -> bool:
    try:
        from m3.config import get_settings

        s = get_settings()
        if not bool(s.scheduler_enabled):
            return False
        return bool(getattr(s, "free_scheduler_enabled", True))
    except Exception:
        pass
    if (os.getenv("SCHEDULER_ENABLED") or "").strip().lower() not in {"1", "true", "yes"}:
        return False
    raw = (os.getenv("FREE_SCHEDULER_ENABLED") or "true").strip().lower()
    return raw in {"1", "true", "yes"}


def sam_scheduler_enabled() -> bool:
    try:
        from m3.config import get_settings

        s = get_settings()
        if not bool(s.scheduler_enabled):
            return False
        return bool(getattr(s, "sam_scheduler_enabled", True))
    except Exception:
        pass
    if (os.getenv("SCHEDULER_ENABLED") or "").strip().lower() not in {"1", "true", "yes"}:
        return False
    raw = (os.getenv("SAM_SCHEDULER_ENABLED") or "true").strip().lower()
    return raw in {"1", "true", "yes"}


def startup_discovery_disabled() -> bool:
    """When True, application startup must not harvest or resume acquisition jobs."""
    try:
        from m3.config import get_settings

        return bool(get_settings().m3_disable_startup_discovery)
    except Exception:
        pass
    raw = (os.getenv("M3_DISABLE_STARTUP_DISCOVERY") or "1").strip().lower()
    return raw in {"1", "true", "yes"}


def schedule_summary() -> dict[str, Any]:
    free = free_refresh_slots()
    sam = sam_refresh_slots()
    paid_h, paid_m = paid_refresh_slot()
    now = local_now()
    weekdays_only = acquisition_weekdays_only()
    return {
        "timezone": schedule_timezone(),
        "weekdays_only": weekdays_only,
        "acquisition_days": "Mon-Fri" if weekdays_only else "all 7 days",
        "funnel_drain_all_days": funnel_drain_all_days(),
        "free_refresh_times": [f"{h:02d}:{m:02d}" for h, m in free],
        "sam_refresh_times": [f"{h:02d}:{m:02d}" for h, m in sam],
        "paid_refresh_time": f"{paid_h:02d}:{paid_m:02d}",
        "free_scheduler_enabled": free_scheduler_enabled(),
        "sam_scheduler_enabled": sam_scheduler_enabled(),
        "startup_discovery_disabled": startup_discovery_disabled(),
        "next_free_slot": next_slot_after(free, now_local=now),
        "next_sam_slot": next_slot_after(sam, now_local=now),
        "sam_call_cap": "daily_search_budget_only",
        "scheduled_acquisition_allow_openai": True,
        "free_note": (
            "Weekdays only: free state/local board + change-watch; "
            "no bundled SAM; OpenAI within budget after deterministic screen"
        ),
        "sam_note": (
            "Weekdays only: separate SAM.gov discovery slots; broad paged sweep "
            "(no NAICS gate, no per-slot cap) bounded only by the daily SAM "
            "search budget; OpenAI before PDFs; ambiguous titles to OpenAI"
        ),
        "paid_note": (
            "Weekdays only: NextBid once daily at paid time, "
            "subject to API limits + emergency lock"
        ),
        "scheduler_enabled_env": _scheduler_enabled_flag(),
    }


def _scheduler_enabled_flag() -> bool:
    try:
        from m3.config import get_settings

        if bool(get_settings().scheduler_enabled):
            return True
    except Exception:
        pass
    return (os.getenv("SCHEDULER_ENABLED") or "").strip().lower() in {"1", "true", "yes"}
