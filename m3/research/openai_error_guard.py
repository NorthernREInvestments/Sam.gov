"""Back-to-back OpenAI API failure hard-stop (mirrors NextBid b2b guard).

Two consecutive paid OpenAI API failures → disable paid research in DB policy
and write an audit marker. Owner must clear the trip before spend resumes.
BudgetDenied / cache hits do not count. Success clears the streak.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings

BACK_TO_BACK_ERROR_LIMIT = 2

_lock = threading.RLock()
_error_streak: int = 0
_error_streak_events: list[dict[str, Any]] = []


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _audit_path() -> Path:
    root = get_settings().data_root() / "openai_checkpoints"
    root.mkdir(parents=True, exist_ok=True)
    return root / "OPENAI_BACK_TO_BACK_ERROR_AUDIT.json"


def reset_openai_error_streak() -> None:
    global _error_streak, _error_streak_events
    with _lock:
        _error_streak = 0
        _error_streak_events = []


def openai_error_streak_status() -> dict[str, Any]:
    with _lock:
        tripped = False
        try:
            if _audit_path().exists():
                data = json.loads(_audit_path().read_text(encoding="utf-8"))
                tripped = bool(data.get("tripped")) and not data.get("cleared")
        except Exception:
            tripped = False
        return {
            "streak": int(_error_streak),
            "limit": BACK_TO_BACK_ERROR_LIMIT,
            "tripped": tripped,
            "events": list(_error_streak_events),
        }


def openai_spend_blocked() -> tuple[bool, str]:
    """Fail-closed gate for paid OpenAI calls."""
    st = openai_error_streak_status()
    if st.get("tripped"):
        return True, "openai_back_to_back_errors_tripped"
    return False, "ok"


def clear_openai_error_trip(*, note: str = "owner_clear") -> dict[str, Any]:
    """Owner-authorized clear of the durable trip marker."""
    reset_openai_error_streak()
    path = _audit_path()
    payload = {
        "tripped": False,
        "cleared": True,
        "cleared_at": _utc(),
        "note": note,
        "limit": BACK_TO_BACK_ERROR_LIMIT,
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def record_openai_success() -> None:
    reset_openai_error_streak()


def record_openai_api_failure(event: dict[str, Any]) -> dict[str, Any]:
    """Count a real paid-API failure. Trip at 2 → pause paid research."""
    global _error_streak, _error_streak_events
    with _lock:
        _error_streak = int(_error_streak) + 1
        row = {**dict(event), "at": _utc(), "streak_after": int(_error_streak)}
        _error_streak_events = (list(_error_streak_events) + [row])[-8:]
        streak = int(_error_streak)
        events = list(_error_streak_events)

    if streak < BACK_TO_BACK_ERROR_LIMIT:
        return {"tripped": False, "streak": streak, "limit": BACK_TO_BACK_ERROR_LIMIT}

    audit: dict[str, Any] = {
        "tripped": True,
        "cleared": False,
        "reason": "back_to_back_openai_api_errors",
        "limit": BACK_TO_BACK_ERROR_LIMIT,
        "streak": streak,
        "events": events,
        "tripped_at": _utc(),
        "action": "paid_research_disabled",
        "resume_requires_owner_authorization": True,
        "owner_note": (
            "Two consecutive OpenAI API failures. Paid research paused. "
            "Audit before re-enabling."
        ),
    }
    try:
        _audit_path().write_text(json.dumps(audit, indent=2, default=str), encoding="utf-8")
    except Exception:
        pass

    # Durable pause: flip DB policy so all lanes stop spending.
    try:
        from m3.db import SessionLocal
        from m3.research.budget import ensure_budget_policy

        db = SessionLocal()
        try:
            policy = ensure_budget_policy(db, apply_temporary=False)
            policy.paid_research_enabled = False
            db.add(policy)
            db.commit()
            audit["policy_paid_research_enabled"] = False
        finally:
            db.close()
    except Exception as exc:
        audit["policy_pause_error"] = f"{type(exc).__name__}:{exc}"[:160]

    try:
        _audit_path().write_text(json.dumps(audit, indent=2, default=str), encoding="utf-8")
    except Exception:
        pass
    return audit
