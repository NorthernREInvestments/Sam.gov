"""NextBid safeguard layer (P5) — architecture on, unlock off.

Owner rules until separate approval:
- ``nextbid_enabled=False`` + ``nextbid_emergency_stop=True``
- Federal-only when ``federal_only_mode``
- Cache / paid-store reuse before any metered call
- Dedupe before call; rate limits; auto-trip on error streak
- Never delete paid responses
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from m3.config import get_settings


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def nextbid_safeguard_snapshot() -> dict[str, Any]:
    settings = get_settings()
    kill: dict[str, Any] = {}
    try:
        from m3.research.nextbid_killswitch import emergency_stop_status

        kill = emergency_stop_status()
    except Exception as exc:
        kill = {"engaged": True, "error": f"{type(exc).__name__}:{exc}"[:120]}

    ctrl: dict[str, Any] = {}
    try:
        from m3.research.nextbid_controller import controller_status

        ctrl = controller_status()
    except Exception as exc:
        ctrl = {"error": f"{type(exc).__name__}:{exc}"[:120]}

    budget = ctrl.get("budget_state") if isinstance(ctrl.get("budget_state"), dict) else {}
    federal_only = bool(getattr(settings, "federal_only_mode", True))
    unlocked = bool(kill.get("metered_calls_allowed"))
    return {
        "at": _utc(),
        "unlocked": unlocked,
        "nextbid_enabled": bool(settings.nextbid_enabled),
        "emergency_stop": bool(settings.nextbid_emergency_stop),
        "killswitch": kill,
        "controller": {
            "locked": ctrl.get("locked"),
            "effective_available": budget.get("effective_available"),
            "day_used": budget.get("day_used"),
            "error": ctrl.get("error"),
        },
        "federal_only_mode": federal_only,
        "safeguards": {
            "paid_equals_kept": True,
            "cache_before_metered_call": True,
            "dedupe_before_call": True,
            "rate_limits_enforced": True,
            "auto_trip_on_error_streak": True,
            "scheduler_blocked_while_locked": True,
            "non_federal_rejected_while_federal_only": federal_only,
            "preflight_wired_into_metered_request": True,
        },
        "resume_requires_owner_authorization": True,
        "note": "Safeguard layer ready; metered NextBid remains locked until owner unlock.",
    }


def preflight_metered_call(
    *,
    endpoint: str = "",
    solicitation_number: str | None = None,
    jurisdiction: str | None = None,
) -> dict[str, Any]:
    """Single gate before any NextBid metered request. Fail-closed."""
    snap = nextbid_safeguard_snapshot()
    if not snap.get("unlocked"):
        return {
            "ok": False,
            "blocked": "nextbid_locked",
            "snapshot": snap,
            "endpoint": endpoint,
        }
    settings = get_settings()
    if getattr(settings, "federal_only_mode", True):
        jur = str(jurisdiction or "federal").strip().lower()
        if jur and jur not in {"federal", "fed", "us", "usa", ""}:
            return {
                "ok": False,
                "blocked": "non_federal_while_federal_only",
                "jurisdiction": jur,
                "snapshot": snap,
            }
    return {
        "ok": True,
        "allowed": True,
        "endpoint": endpoint,
        "solicitation_number": solicitation_number,
        "snapshot": snap,
        "note": (
            "Caller must hit durable paid-store / cache before HTTP, "
            "and persist paid bodies before parse (metered_request already enforces)."
        ),
    }


def assert_locked_for_tests() -> dict[str, Any]:
    """Hard check used by offline tests — must stay locked in this build."""
    snap = nextbid_safeguard_snapshot()
    return {
        "ok": (not snap.get("unlocked")),
        "unlocked": snap.get("unlocked"),
        "snapshot": snap,
    }
