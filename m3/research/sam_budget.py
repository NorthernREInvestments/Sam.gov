"""SAM.gov spend ledgers — keyed Opportunities API vs unkeyed attachments.

Evidence (2026-12-13 production audit):
- One official GSA Opportunities API entitlement (~1,000 keyed requests/day).
- Internal 900/100 split was our allocation of that entitlement — not two
  quotas issued by SAM.
- Public attachment list/download succeeded unkeyed with no recorded HTTP 429
  even after >1,000 successful downloads. Unkeyed traffic must not be reported
  as "SAM API exhausted."

KIND_SEARCH  — keyed api.sam.gov calls (search, noticedesc).
KIND_PDF     — unkeyed attachment download keeps (operational throttle only).
               Listing is free/unmetered; successful file keeps are counted.

Spend counters are never reset to evade ceilings — owner changes ceilings only.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from m3.config import get_settings

_LOCK = threading.RLock()

# Controlled increase proposal for unkeyed attachment keeps (not keyed spend).
# Owner sets SAM_UNKEYED_ATTACHMENT_BUDGET (preferred) or raises
# SAM_PDF_DOWNLOAD_BUDGET. Code does not change Railway env automatically.
PROPOSED_UNKEYED_ATTACHMENT_BUDGET = 2500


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
    if not discovery_on:
        return False
    return bool(sam_api_key())


def sam_api_key() -> str:
    s = get_settings()
    return (s.sam_gov_api_key or os.getenv("SAM_GOV_API_KEY") or "").strip()


def _int_env(*names: str, default: int = 0) -> int:
    s = get_settings()
    settings_map = {
        "SAM_DAILY_API_BUDGET": s.sam_daily_api_budget,
        "SAM_API_CALL_LIMIT": s.sam_api_call_limit,
        "SAM_DAILY_CALL_BUDGET": s.sam_daily_call_budget,
        "SAM_PDF_DOWNLOAD_BUDGET": s.sam_pdf_download_budget,
        "SAM_UNKEYED_ATTACHMENT_BUDGET": int(
            getattr(s, "sam_unkeyed_attachment_budget", 0) or 0
        ),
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
    """Max keyed Opportunities API calls (search/noticedesc) per Denver day."""
    return _int_env(
        "SAM_DAILY_API_BUDGET",
        "SAM_API_CALL_LIMIT",
        "SAM_DAILY_CALL_BUDGET",
        default=0,
    )


def unkeyed_attachment_daily_budget() -> int:
    """Operational ceiling for successful unkeyed attachment keeps.

    Prefer ``SAM_UNKEYED_ATTACHMENT_BUDGET``, else legacy ``SAM_PDF_DOWNLOAD_BUDGET``.
    This is NOT GSA keyed quota. Default capacity 2500/day (not a spend target).
    """
    return _int_env(
        "SAM_UNKEYED_ATTACHMENT_BUDGET",
        "SAM_PDF_DOWNLOAD_BUDGET",
        default=PROPOSED_UNKEYED_ATTACHMENT_BUDGET,
    )


def pdf_daily_budget() -> int:
    """Alias for unkeyed attachment operational ceiling (legacy name)."""
    return unkeyed_attachment_daily_budget()


def pdf_soft_cap_ignored() -> bool:
    """Owner override: ignore the configured unkeyed operational ceiling.

    Real stop for external throttle is HTTP 429 + backoff — not this flag.
    When ignored, still bound by ``SAM_UNKEYED_SOFT_IGNORE_CEILING`` (default 5000)
    as a safety valve — not the old false "shared GSA 1000" hard stop.
    """
    return _truthy(os.getenv("SAM_PDF_IGNORE_SOFT_CAP"))


def unkeyed_soft_ignore_ceiling() -> int:
    return _int_env("SAM_UNKEYED_SOFT_IGNORE_CEILING", default=5000) or 5000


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


@contextmanager
def _interprocess_lock(lock_path: Path) -> Iterator[None]:
    """Exclusive lock so uvicorn + parallel_lanes child do not clobber ledgers."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            if fh.read(1) == b"":
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if sys.platform == "win32":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            fh.close()
        except Exception:
            pass


def _save(kind: str, data: dict[str, Any]) -> None:
    """Atomic ledger write under inter-process lock + unique temp file."""
    path = _ledger_path(kind)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with _interprocess_lock(lock_path):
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
    # Unkeyed soft-cap ignore: allow past configured ceiling up to safety valve.
    # Do NOT use the old false "shared GSA 1000" hard stop.
    if kind == KIND_PDF and pdf_soft_cap_ignored():
        return used_today(kind) + units <= unkeyed_soft_ignore_ceiling()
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
        enriched = dict(meta or {})
        if kind == KIND_SEARCH:
            enriched.setdefault("traffic", "keyed")
        elif kind == KIND_PDF:
            enriched.setdefault("traffic", "unkeyed")
        entries.append(
            {
                "at": datetime.now(timezone.utc).isoformat(),
                "units": units,
                "meta": enriched,
            }
        )
        if len(entries) > 500:
            row["entries"] = entries[-500:]
        for old in sorted(days)[:-LEDGER_KEEP_DAYS]:
            days.pop(old, None)
        _save(kind, data)
        _USED_CACHE.pop(kind, None)
        return int(row["used"])


KIND_SEARCH = "sam_search"
KIND_PDF = "sam_pdf"
KIND_UNKEYED = KIND_PDF  # alias — successful unkeyed attachment keeps


def search_snapshot() -> dict[str, Any]:
    ceiling = search_daily_budget()
    used = used_today(KIND_SEARCH)
    return {
        "kind": KIND_SEARCH,
        "traffic": "keyed",
        "day": budget_day_key(),
        "ceiling": ceiling,
        "used": used,
        "remaining": max(0, ceiling - used),
        "authorized": sam_live_authorized(),
        "has_api_key": bool(sam_api_key()),
        "label": "keyed_opportunities_api",
    }


def pdf_snapshot() -> dict[str, Any]:
    ceiling = unkeyed_attachment_daily_budget()
    used = used_today(KIND_PDF)
    ignore = pdf_soft_cap_ignored()
    out: dict[str, Any] = {
        "kind": KIND_PDF,
        "traffic": "unkeyed",
        "day": budget_day_key(),
        "ceiling": ceiling,
        "used": used,
        "remaining": (
            max(0, unkeyed_soft_ignore_ceiling() - used)
            if ignore
            else max(0, ceiling - used)
        ),
        "soft_cap_ignored": ignore,
        "soft_ignore_ceiling": unkeyed_soft_ignore_ceiling(),
        "proposed_ceiling": PROPOSED_UNKEYED_ATTACHMENT_BUDGET,
        "authorized": sam_live_authorized(),
        "label": "unkeyed_attachment_operational",
        "not_gsa_keyed_quota": True,
    }
    try:
        from m3.research.sam_download_policy import metrics_snapshot

        out["metrics"] = metrics_snapshot()
    except Exception as exc:
        out["metrics_error"] = f"{type(exc).__name__}:{exc}"[:120]
    return out


def keyed_ceiling_reached() -> bool:
    ceil = search_daily_budget()
    return ceil > 0 and used_today(KIND_SEARCH) >= ceil


def unkeyed_operational_cap_reached() -> bool:
    if pdf_soft_cap_ignored():
        return used_today(KIND_PDF) >= unkeyed_soft_ignore_ceiling()
    ceil = unkeyed_attachment_daily_budget()
    return ceil > 0 and used_today(KIND_PDF) >= ceil
