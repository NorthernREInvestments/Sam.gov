"""Sam's morning hunt list — what supplier to find, for what, by when.

Owner rule: every morning we should be able to answer "do we need a
supplier for 15 ball valves? 2 city buses?" without opening contracts
one by one. This rolls up every contract that is quote-worthy (or has an
open sourcing task) into one deadline-ordered list: product lines with
quantities from the dual-pass read, buyer, days left, ballpark value,
and whether any known supplier already matches.

Supplier *costs* are never invented here — where no supplier is known,
the row says so plainly: that is precisely what Sam hunts.

Status vocabulary (2026-12-04): documents_read ≠ research_complete ≠
Worth Reviewing ≠ bid-ready.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from sqlalchemy import or_

from m3.models import Opportunity, Task

QUOTE_WORTHY_STAGES = {"quote_worthy", "commercially_verified", "financeable_candidate"}


def _raw(opp: Opportunity) -> dict[str, Any]:
    return opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}


def format_line_items(opp: Opportunity, *, max_lines: int = 5) -> list[str]:
    raw = _raw(opp)
    dual = raw.get("dual_pass") or {}
    items = dual.get("line_items") or []
    lines: list[str] = []
    for it in items[:max_lines]:
        if not isinstance(it, dict):
            continue
        qty = str(it.get("quantity") or "").strip()
        uom = str(it.get("uom") or "").strip()
        desc = str(it.get("description") or "").strip()
        if not desc:
            continue
        head = " ".join(p for p in (qty, uom) if p)
        line = f"{head} × {desc}" if head else desc
        tags = [str(it.get(k)) for k in ("mpn", "nsn", "manufacturer") if it.get(k)]
        if tags:
            line += f" ({', '.join(tags)})"
        lines.append(line)
    if not lines:
        want = raw.get("what_they_want") or opp.display_title or opp.title or "Product"
        qty = opp.quantity or "quantity unknown"
        lines = [f"{qty} × {want}"]
    return lines


def format_hunt_row(opp: Opportunity, *, task_id: str | None, now: datetime) -> dict[str, Any]:
    raw = _raw(opp)
    # Prefer persisted research_package / dual_pass stamps for list speed.
    package = raw.get("research_package") if isinstance(raw.get("research_package"), dict) else {}
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    docs_read = bool(
        package.get("documents_read")
        if package
        else dual.get("review_complete") or dual.get("complete")
    )
    research_complete = bool(package.get("research_complete")) if package else False
    if package.get("research_complete") is None and (
        raw.get("worth_reviewing_commercial") or raw.get("owner_pursuit_review")
    ):
        research_complete = True
    missing = package.get("missing") or package.get("gaps") or []
    dl = opp.deadline_at
    if dl is not None and dl.tzinfo is None:
        dl = dl.replace(tzinfo=timezone.utc)
    days_left = (dl - now).days if dl else None
    value = raw.get("value_research") or {}
    supplier = raw.get("supplier_research") or {}
    return {
        "opp": opp,
        "id": str(opp.id),
        "title": opp.display_title or opp.title,
        "buyer": opp.buyer_name or "Unknown buyer",
        "lines": format_line_items(opp),
        "deadline": dl,
        "days_left": days_left,
        "value_amount": value.get("amount"),
        "value_class": value.get("class"),
        "stage": opp.readiness_stage,
        "documents_read": docs_read,
        "research_complete": research_complete,
        "worth_reviewing": bool(
            raw.get("worth_reviewing_commercial") or raw.get("owner_pursuit_review")
        ),
        "task_id": task_id,
        "supplier_matches": int(supplier.get("match_count") or 0),
        "needs_supplier": int(supplier.get("match_count") or 0) == 0,
        "official_url": opp.official_url,
        "research_missing": missing if isinstance(missing, list) else [],
    }


def build_hunt_list(db: Session, *, limit: int = 100) -> dict[str, Any]:
    """Quote-worthy / sourcing-tasked contracts, soonest deadline first."""
    now = datetime.now(timezone.utc)
    tasks = (
        db.query(Task)
        .filter(Task.status == "open", Task.category == "sourcing", Task.entity_type == "opportunity")
        .all()
    )
    task_by_opp = {str(t.entity_id): str(t.id) for t in tasks if t.entity_id}
    import uuid as _uuid

    task_opp_ids = []
    for eid in task_by_opp:
        try:
            task_opp_ids.append(_uuid.UUID(eid))
        except Exception:
            continue
    opps = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .filter(
            or_(
                Opportunity.readiness_stage.in_(sorted(QUOTE_WORTHY_STAGES)),
                Opportunity.id.in_(task_opp_ids or [_uuid.UUID(int=0)]),
                Opportunity.raw_evidence.contains({"worth_reviewing_commercial": True}),
                Opportunity.raw_evidence.contains({"owner_pursuit_review": True}),
            )
        )
        .order_by(Opportunity.deadline_at.asc().nulls_last())
        .limit(max(limit * 2, 100))
        .all()
    )
    rows: list[dict[str, Any]] = []
    for opp in opps:
        rows.append(format_hunt_row(opp, task_id=task_by_opp.get(str(opp.id)), now=now))
    rows.sort(key=lambda r: (r["deadline"] is None, r["deadline"] or now))
    by_category: dict[str, int] = {}
    for r in rows:
        cat = (r["opp"].product_category or "uncategorized") or "uncategorized"
        by_category[cat] = by_category.get(cat, 0) + 1
    return {
        "rows": rows[:limit],
        "total": len(rows),
        "documents_read": sum(1 for r in rows if r["documents_read"]),
        "research_complete": sum(1 for r in rows if r["research_complete"]),
        "worth_reviewing": sum(1 for r in rows if r["worth_reviewing"]),
        "awaiting_quote": sum(1 for r in rows if r["task_id"]),
        "needs_supplier": sum(1 for r in rows if r["needs_supplier"]),
        "with_task": sum(1 for r in rows if r["task_id"]),
        "by_category": dict(sorted(by_category.items(), key=lambda kv: -kv[1])),
        "generated_at": now,
    }
