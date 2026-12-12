"""Bid follow-up correspondence — retain 6 months after contract complete."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from m3.models import BidFollowupMessage, BidFollowupThread, Opportunity

RETENTION_AFTER_COMPLETE = timedelta(days=182)  # ~6 months


def _utc() -> datetime:
    return datetime.now(timezone.utc)


def soft_hide_expired(db: Session) -> int:
    """Mark threads past retain_until as soft_hidden (still readable by id)."""
    now = _utc()
    rows = (
        db.query(BidFollowupThread)
        .filter(
            BidFollowupThread.status == "active",
            BidFollowupThread.retain_until.isnot(None),
            BidFollowupThread.retain_until < now,
        )
        .all()
    )
    for t in rows:
        t.status = "soft_hidden"
        db.add(t)
    if rows:
        db.commit()
    return len(rows)


def mark_contract_complete(db: Session, opportunity_id: UUID | str, *, completed_at: datetime | None = None) -> None:
    completed = completed_at or _utc()
    retain = completed + RETENTION_AFTER_COMPLETE
    threads = (
        db.query(BidFollowupThread)
        .filter(BidFollowupThread.opportunity_id == UUID(str(opportunity_id)))
        .all()
    )
    for t in threads:
        t.contract_completed_at = completed
        t.retain_until = retain
        db.add(t)
    if threads:
        db.commit()


def list_active_threads(db: Session, *, include_hidden: bool = False, limit: int = 100) -> list[dict[str, Any]]:
    soft_hide_expired(db)
    q = db.query(BidFollowupThread)
    if not include_hidden:
        q = q.filter(BidFollowupThread.status == "active")
    rows = q.order_by(BidFollowupThread.updated_at.desc()).limit(limit).all()
    out: list[dict[str, Any]] = []
    for t in rows:
        opp = db.get(Opportunity, t.opportunity_id)
        last = (
            db.query(BidFollowupMessage)
            .filter(BidFollowupMessage.thread_id == t.id)
            .order_by(BidFollowupMessage.created_at.desc())
            .first()
        )
        out.append(
            {
                "id": str(t.id),
                "title": t.title,
                "status": t.status,
                "opportunity_id": str(t.opportunity_id),
                "opportunity_title": (opp.display_title or opp.title) if opp else "—",
                "solicitation_number": getattr(opp, "solicitation_number", None) if opp else None,
                "retain_until": t.retain_until.isoformat() if t.retain_until else None,
                "last_body": (last.body or "")[:160] if last else "",
                "last_at": last.created_at.isoformat() if last and last.created_at else None,
                "href": f"/ops/bid-followups/{t.id}",
            }
        )
    return out


def threads_for_opportunity(db: Session, opportunity_id: UUID | str) -> list[BidFollowupThread]:
    return (
        db.query(BidFollowupThread)
        .filter(BidFollowupThread.opportunity_id == UUID(str(opportunity_id)))
        .order_by(BidFollowupThread.updated_at.desc())
        .all()
    )


def get_or_create_thread(
    db: Session,
    opportunity_id: UUID | str,
    *,
    user_id: UUID | None = None,
    title: str | None = None,
    supplier_id: UUID | str | None = None,
) -> BidFollowupThread:
    oid = UUID(str(opportunity_id))
    existing = (
        db.query(BidFollowupThread)
        .filter(
            BidFollowupThread.opportunity_id == oid,
            BidFollowupThread.status == "active",
        )
        .order_by(BidFollowupThread.created_at.asc())
        .first()
    )
    if existing:
        return existing
    opp = db.get(Opportunity, oid)
    thread = BidFollowupThread(
        opportunity_id=oid,
        supplier_id=UUID(str(supplier_id)) if supplier_id else None,
        title=(title or (opp.display_title or opp.title if opp else "Bid follow-up"))[:255],
        created_by=user_id,
        status="active",
    )
    db.add(thread)
    db.commit()
    db.refresh(thread)
    return thread


def add_message(
    db: Session,
    thread_id: UUID | str,
    *,
    body: str,
    kind: str = "note",
    user_id: UUID | None = None,
    author_label: str | None = None,
) -> BidFollowupMessage:
    thread = db.get(BidFollowupThread, UUID(str(thread_id)))
    if thread is None:
        raise ValueError("thread_not_found")
    msg = BidFollowupMessage(
        thread_id=thread.id,
        kind=(kind or "note")[:32],
        body=(body or "").strip(),
        author_user_id=user_id,
        author_label=(author_label or "")[:255] or None,
    )
    db.add(msg)
    thread.updated_at = _utc()
    db.add(thread)
    db.commit()
    db.refresh(msg)
    return msg


def thread_detail(db: Session, thread_id: UUID | str) -> dict[str, Any] | None:
    thread = db.get(BidFollowupThread, UUID(str(thread_id)))
    if thread is None:
        return None
    opp = db.get(Opportunity, thread.opportunity_id)
    msgs = (
        db.query(BidFollowupMessage)
        .filter(BidFollowupMessage.thread_id == thread.id)
        .order_by(BidFollowupMessage.created_at.asc())
        .all()
    )
    return {
        "thread": thread,
        "opportunity": opp,
        "messages": msgs,
        "retain_until": thread.retain_until,
        "status": thread.status,
    }
