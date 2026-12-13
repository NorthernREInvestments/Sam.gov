"""SAM.gov daily budgets — search/API calls vs attachment credits.

Owner configures ceilings via Railway/env. No hidden hard cap of 10.
Owner model (2026-12-03): of 1,000 total daily SAM calls, 900 go to
attachment work (listing a notice's attachments + downloading files,
tracked as KIND_PDF) and 100 are reserved for searches, description
fetches, and manual/night work (KIND_SEARCH). Pools are tracked
separately so neither can silently consume the other. Spend counters
are never reset to evade ceilings — owner changes ceilings only.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from m3.config import get_settings

_LOCK = threading.RLock()


def _tz() -> ZoneInfo:
    name = (os.getenv("SCHEDULER_TIMEZONE") or get_settings().scheduler_timezone or "America/Denver").strip()
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("America/Denver")


def budget_day_key() -> str:
    return datetime.now(timezone.utc).astimezone(_tz()).date().isoformat()


def _truthy(raw: str | None) -> bool:
    return (raw or "").strip().lower() in {"1", "true", "yes", "on"}


def sam_live_authorized() -> bool:
    """Owner unlock: federal discovery enabled (or SAM_LIVE_ENABLED) + API key."""
    s = get_settings()
    discovery_on = s.sam_federal_discovery_enabled or _truthy(
        os.getenv("SAM_FEDERAL_DISCOVERY_ENABLED")
    )
    live_on = s.sam_live_enabled or _truthy(os.getenv("SAM_LIVE_ENABLED"))
    if not (discovery_on or live_on):
        return False
    # Broad discovery still requires the explicit discovery flag
    if not discovery_on:
        return False
    return bool(sam_api_key())


def sam_api_key() -> str:
    s = get_settings()
    return (s.sam_gov_api_key or os.getenv("SAM_GOV_API_KEY") or "").strip()


def _int_env(*names: str, default: int = 0) -> int:
    s = get_settings()
    # Settings fields first for known keys
    settings_map = {
        "SAM_DAILY_API_BUDGET": s.sam_daily_api_budget,
        "SAM_API_CALL_LIMIT": s.sam_api_call_limit,
        "SAM_DAILY_CALL_BUDGET": s.sam_daily_call_budget,
        "SAM_PDF_DOWNLOAD_BUDGET": s.sam_pdf_download_budget,
    }
    for name in names:
        if name in settings_map and int(settings_map[name] or 0) > 0:
            return int(settings_map[name])
        raw = (os.getenv(name) or "").strip()
        if not raw:
            continue
        try:
            return max(0, int(float(raw)))
        except ValueError:
            continue
    return max(0, int(default))


def search_daily_budget() -> int:
    """Max live Opportunities API search/detail calls per operational day."""
    return _int_env(
        "SAM_DAILY_API_BUDGET",
        "SAM_API_CALL_LIMIT",
        "SAM_DAILY_CALL_BUDGET",
        default=0,
    )


def pdf_daily_budget() -> int:
    """Max attachment credits per operational day (owner: 900 of 1,000;
    listing + downloads share this pool; 100 reserved for search/manual)."""
    return _int_env("SAM_PDF_DOWNLOAD_BUDGET", default=0)


def pdf_soft_cap_ignored() -> bool:
    """Owner overnight override: ignore the internal 900 soft-cap ledger block.

    Spend is still recorded. Stop condition for discovery is SAM HTTP 429,
    not our counter. Set ``SAM_PDF_IGNORE_SOFT_CAP=1`` (tonight).
    """
    return _truthy(os.getenv("SAM_PDF_IGNORE_SOFT_CAP"))


def federal_days_back() -> int:
    s = get_settings()
    if s.sam_federal_days_back and s.sam_federal_days_back > 0:
        return int(s.sam_federal_days_back)
    return _int_env("SAM_FEDERAL_DAYS_BACK", default=30) or 30


def _ledger_path(kind: str) -> Path:
    p = get_settings().data_root() / "sam_ledger" / f"{kind}_daily.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _load(kind: str) -> dict[str, Any]:
    path = _ledger_path(kind)
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"kind": kind, "days": {}}


# Budget checks run per candidate across dozens of workers; re-parsing the
# ledger each time serialized them. Cache today's count by file mtime/size.
_USED_CACHE: dict[str, tuple[tuple[int, int], str, int]] = {}
LEDGER_KEEP_DAYS = 7


def _cached_used(kind: str, day: str) -> int:
    path = _ledger_path(kind)
    try:
        st = path.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = (0, 0)
    hit = _USED_CACHE.get(kind)
    if hit and hit[0] == sig and hit[1] == day:
        return hit[2]
    data = _load(kind)
    used = int(((data.get("days") or {}).get(day) or {}).get("used") or 0)
    _USED_CACHE[kind] = (sig, day, used)
    return used


def _save(kind: str, data: dict[str, Any]) -> None:
    """Atomic ledger write — unique temp file (shared ``.tmp`` races abort spends)."""
    import os
    import tempfile

    path = _ledger_path(kind)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{path.stem}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, default=str)
        Path(tmp_name).replace(path)
    except Exception:
        try:
            Path(tmp_name).unlink(missing_ok=True)
        except Exception:
            pass
        raise


def used_today(kind: str) -> int:
    day = budget_day_key()
    with _LOCK:
        return _cached_used(kind, day)


def remaining_today(kind: str, *, ceiling: int) -> int:
    return max(0, int(ceiling) - used_today(kind))


def can_spend(kind: str, units: int, *, ceiling: int) -> bool:
    if units <= 0:
        return True
    # Soft-cap ignore continues past the internal 900 ledger, but never past
    # the hard SAM pool of 1000/day (shared with search).
    if kind == KIND_PDF and pdf_soft_cap_ignored():
        return used_today(kind) + units <= 1000
    if ceiling <= 0:
        return False
    return used_today(kind) + units <= ceiling


def record_spend(kind: str, units: int = 1, *, meta: dict[str, Any] | None = None) -> int:
    if units <= 0:
        return used_today(kind)
    day = budget_day_key()
    with _LOCK:
        data = _load(kind)
        days = data.setdefault("days", {})
        row = days.setdefault(day, {"used": 0, "entries": []})
        row["used"] = int(row.get("used") or 0) + int(units)
        entries = row.setdefault("entries", [])
        entries.append(
            {
                "at": datetime.now(timezone.utc).isoformat(),
                "units": units,
                "meta": meta or {},
            }
        )
        # Keep ledger bounded
        if len(entries) > 500:
            row["entries"] = entries[-500:]
        for old in sorted(days)[:-LEDGER_KEEP_DAYS]:
            days.pop(old, None)
        _save(kind, data)
        _USED_CACHE.pop(kind, None)
        return int(row["used"])


KIND_SEARCH = "sam_search"
KIND_PDF = "sam_pdf"


def search_snapshot() -> dict[str, Any]:
    ceiling = search_daily_budget()
    used = used_today(KIND_SEARCH)
    return {
        "kind": KIND_SEARCH,
        "day": budget_day_key(),
        "ceiling": ceiling,
        "used": used,
        "remaining": max(0, ceiling - used),
        "authorized": sam_live_authorized(),
        "has_api_key": bool(sam_api_key()),
    }


def pdf_snapshot() -> dict[str, Any]:
    ceiling = pdf_daily_budget()
    used = used_today(KIND_PDF)
    ignore = pdf_soft_cap_ignored()
    out: dict[str, Any] = {
        "kind": KIND_PDF,
        "day": budget_day_key(),
        "ceiling": ceiling,
        "used": used,
        "remaining": 999999 if ignore else max(0, ceiling - used),
        "soft_cap_ignored": ignore,
        "authorized": sam_live_authorized(),
    }
    try:
        from m3.research.sam_download_policy import metrics_snapshot

        out["metrics"] = metrics_snapshot()
    except Exception as exc:
        out["metrics_error"] = f"{type(exc).__name__}:{exc}"[:120]
    return out
