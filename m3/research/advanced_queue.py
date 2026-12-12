"""Bounded advanced (expensive) research queue.

Owner rule (2026-12-12): finish opportunities already in deep research before
admitting more into PDF / OpenAI lanes. Cheap Stage A screening is unaffected.

State lives on opportunity.raw_evidence['advanced_research'] so it survives
restarts. Limit comes from Settings.advanced_research_queue_limit.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from m3.config import get_settings
from m3.models import Opportunity

_KEY = "advanced_research"
_IN_FLIGHT = frozenset({"queued", "in_flight", "active"})


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def queue_limit() -> int:
    try:
        n = int(getattr(get_settings(), "advanced_research_queue_limit", 25) or 25)
    except Exception:
        n = 25
    return max(1, min(n, 500))


def _raw(opp: Opportunity) -> dict[str, Any]:
    raw = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
    return dict(raw)


def advanced_state(opp: Opportunity) -> dict[str, Any]:
    raw = _raw(opp)
    st = raw.get(_KEY)
    return dict(st) if isinstance(st, dict) else {}


def is_in_flight(opp: Opportunity) -> bool:
    return str(advanced_state(opp).get("status") or "").lower() in _IN_FLIGHT


def count_in_flight(db: Session) -> int:
    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(("saved", "pursuing", "researching")))
        .all()
    )
    return sum(1 for o in rows if is_in_flight(o))


def can_admit_new(db: Session) -> bool:
    return count_in_flight(db) < queue_limit()


def admit_opportunity(db: Session, opp: Opportunity, *, reason: str = "advanced_admit") -> dict[str, Any]:
    """Mark opportunity as in the advanced queue. Idempotent if already in-flight."""
    if is_in_flight(opp):
        return {"ok": True, "already": True, **advanced_state(opp)}
    try:
        from m3.research.eligibility_rank import should_stop_spend

        if should_stop_spend(opp):
            return {
                "ok": False,
                "skipped": "hold_stop_spend",
                "reason": "stage_b_or_owner_hold",
            }
    except Exception:
        pass
    if not can_admit_new(db):
        return {
            "ok": False,
            "skipped": "advanced_queue_full",
            "limit": queue_limit(),
            "in_flight": count_in_flight(db),
        }
    raw = _raw(opp)
    raw[_KEY] = {
        "status": "in_flight",
        "admitted_at": _utc(),
        "reason": str(reason or "advanced_admit")[:120],
    }
    opp.raw_evidence = raw
    flag_modified(opp, "raw_evidence")
    try:
        from m3.research.workflow import STAGE_IN_PIPELINE, set_workflow_stage

        set_workflow_stage(opp, STAGE_IN_PIPELINE, reason="admitted_to_advanced_queue", actor="system", force=True)
    except Exception:
        pass
    db.add(opp)
    return {"ok": True, "already": False, **raw[_KEY]}


def mark_stage(opp: Opportunity, *, stage: str, extra: dict[str, Any] | None = None) -> None:
    raw = _raw(opp)
    st = dict(raw.get(_KEY) or {}) if isinstance(raw.get(_KEY), dict) else {}
    if not st:
        st = {"status": "in_flight", "admitted_at": _utc()}
    st["status"] = st.get("status") or "in_flight"
    st["stage"] = str(stage or "")[:64]
    st["stage_at"] = _utc()
    if extra:
        st.update({k: v for k, v in extra.items() if k not in {"status"}})
    raw[_KEY] = st
    opp.raw_evidence = raw
    flag_modified(opp, "raw_evidence")


def release_or_complete(opp: Opportunity, *, outcome: str = "done") -> None:
    raw = _raw(opp)
    st = dict(raw.get(_KEY) or {}) if isinstance(raw.get(_KEY), dict) else {}
    st["status"] = str(outcome or "done")[:32]
    st["completed_at"] = _utc()
    raw[_KEY] = st
    opp.raw_evidence = raw
    flag_modified(opp, "raw_evidence")


def prefer_in_flight_first(db: Session, candidate_ids: list[str]) -> list[str]:
    """Reorder ids so already-admitted opportunities come first."""
    if not candidate_ids:
        return []
    inflight: list[str] = []
    rest: list[str] = []
    for oid in candidate_ids:
        try:
            opp = db.get(Opportunity, UUID(str(oid)))
        except Exception:
            rest.append(oid)
            continue
        if opp is not None and is_in_flight(opp):
            inflight.append(oid)
        else:
            rest.append(oid)
    return inflight + rest


def queue_snapshot(db: Session) -> dict[str, Any]:
    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(("saved", "pursuing", "researching")))
        .all()
    )
    items = []
    for o in rows:
        if not is_in_flight(o):
            continue
        st = advanced_state(o)
        items.append(
            {
                "id": str(o.id),
                "solicitation_number": o.solicitation_number,
                "title": (o.display_title or o.title or "")[:80],
                "status": st.get("status"),
                "stage": st.get("stage"),
                "admitted_at": st.get("admitted_at"),
            }
        )
    items.sort(key=lambda r: str(r.get("admitted_at") or ""))
    return {
        "limit": queue_limit(),
        "in_flight": len(items),
        "slots_remaining": max(0, queue_limit() - len(items)),
        "finish_in_flight_first": True,
        "items": items[:50],
        "federal_only_mode": bool(getattr(get_settings(), "federal_only_mode", True)),
        "state_local_discovery_enabled": bool(
            getattr(get_settings(), "state_local_discovery_enabled", False)
        ),
        "nextbid_emergency_stop": bool(getattr(get_settings(), "nextbid_emergency_stop", True)),
        "planning_openai_daily_usd": float(
            getattr(get_settings(), "planning_openai_daily_usd", 3.0) or 3.0
        ),
        "planning_note": "Planning budgets are not live until owner raises ceilings.",
    }
