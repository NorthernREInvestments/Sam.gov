"""OpenAI Batch API evaluation and gated helpers (default OFF).

Batch is ~50% cheaper for non-urgent work but adds hours of latency.
Do not enable in production without owner authorization and deadline-aware routing.

Eligible (when OPENAI_BATCH_ENABLED=1):
- Non-urgent dual-pass / every-word on packages with distant deadlines
- Historical evidence interpretation
- Supplier research interpretation
- Qualification evaluations without imminent response deadlines

Not eligible (stay synchronous):
- Deadline-urgent dual-pass / Worth gates
- Interactive owner/command-center calls
- Anything that must unblock a live drain lane immediately
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any


def batch_enabled() -> bool:
    return (os.getenv("OPENAI_BATCH_ENABLED") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def deadline_allows_batch(
    deadline_at: datetime | str | None,
    *,
    min_lead_hours: float = 72.0,
) -> bool:
    """True when the solicitation deadline is far enough for batch latency."""
    if not deadline_at:
        return False
    try:
        if isinstance(deadline_at, str):
            dt = datetime.fromisoformat(deadline_at.replace("Z", "+00:00"))
        else:
            dt = deadline_at
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except Exception:
        return False
    return dt >= datetime.now(timezone.utc) + timedelta(hours=min_lead_hours)


def batch_suitability(
    *,
    stage: str,
    deadline_at: datetime | str | None = None,
    urgent: bool = False,
) -> dict[str, Any]:
    stage_l = (stage or "").strip().lower()
    sync_only = {
        "worth_gate",
        "command_center",
        "interactive",
        "deadline_urgent",
    }
    if urgent or stage_l in sync_only:
        return {
            "use_batch": False,
            "reason": "synchronous_required",
            "enabled": batch_enabled(),
        }
    if not batch_enabled():
        return {
            "use_batch": False,
            "reason": "batch_disabled_owner_flag",
            "enabled": False,
            "note": "Set OPENAI_BATCH_ENABLED=1 only after owner review.",
        }
    if not deadline_allows_batch(deadline_at):
        return {
            "use_batch": False,
            "reason": "deadline_too_near_or_missing",
            "enabled": True,
        }
    return {
        "use_batch": True,
        "reason": "nonurgent_eligible",
        "enabled": True,
        "estimated_discount": "approximately_50_percent_vs_sync",
        "latency_note": "Batch jobs may take up to 24h; prioritize by deadline.",
    }
