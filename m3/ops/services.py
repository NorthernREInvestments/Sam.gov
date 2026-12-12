"""Sam Operations business logic — durable supplier / task / application writes."""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from m3.audit import record_audit
from m3.models import (
    Supplier,
    SupplierActivity,
    SupplierApplication,
    SupplierApplicationEvent,
    SupplierCategory,
    SupplierCategoryLink,
    SupplierContact,
    Task,
    User,
)
from m3.ops.constants import APPLICATION_STATUSES
from m3.services import normalize_supplier_key

_APP_STATUS_SET = {s for s, _ in APPLICATION_STATUSES}


def _slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")
    return s[:120] or "category"


def _domain(website: str | None) -> str | None:
    if not website:
        return None
    raw = website.strip()
    if not raw.startswith("http"):
        raw = "https://" + raw
    try:
        host = (urlparse(raw).hostname or "").lower()
    except Exception:
        return None
    if host.startswith("www."):
        host = host[4:]
    return host or None


def find_supplier_duplicates(
    db: Session,
    *,
    name: str,
    website: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    exclude_id: uuid.UUID | None = None,
) -> list[Supplier]:
    """Likely duplicates — never auto-merge."""
    hits: dict[uuid.UUID, Supplier] = {}
    key = normalize_supplier_key(name, website)
    q = db.query(Supplier).filter(Supplier.normalized_key == key)
    if exclude_id:
        q = q.filter(Supplier.id != exclude_id)
    for s in q.limit(5).all():
        hits[s.id] = s
    dom = _domain(website)
    if dom:
        like = f"%{dom}%"
        q2 = db.query(Supplier).filter(Supplier.website.ilike(like))
        if exclude_id:
            q2 = q2.filter(Supplier.id != exclude_id)
        for s in q2.limit(5).all():
            hits[s.id] = s
    if email:
        q3 = db.query(Supplier).filter(
            or_(Supplier.general_email.ilike(email.strip()), SupplierContact.email.ilike(email.strip()))
        ).join(SupplierContact, SupplierContact.supplier_id == Supplier.id, isouter=True)
        if exclude_id:
            q3 = q3.filter(Supplier.id != exclude_id)
        for s in q3.limit(5).all():
            hits[s.id] = s
    if phone:
        digits = re.sub(r"\D+", "", phone)
        if len(digits) >= 7:
            like = f"%{digits[-7:]}%"
            q4 = db.query(Supplier).filter(
                or_(Supplier.general_phone.ilike(like), SupplierContact.phone.ilike(like))
            ).join(SupplierContact, SupplierContact.supplier_id == Supplier.id, isouter=True)
            if exclude_id:
                q4 = q4.filter(Supplier.id != exclude_id)
            for s in q4.limit(5).all():
                hits[s.id] = s
    return list(hits.values())[:8]


def list_active_categories(db: Session) -> list[SupplierCategory]:
    return (
        db.query(SupplierCategory)
        .filter(SupplierCategory.is_active.is_(True))
        .order_by(SupplierCategory.sort_order.asc(), SupplierCategory.name.asc())
        .all()
    )


def add_category(db: Session, *, name: str, actor: User | None = None) -> SupplierCategory:
    name = (name or "").strip()
    if not name:
        raise ValueError("category_name_required")
    slug = _slugify(name)
    existing = db.query(SupplierCategory).filter(
        or_(SupplierCategory.slug == slug, SupplierCategory.name.ilike(name))
    ).one_or_none()
    if existing:
        if not existing.is_active:
            existing.is_active = True
            db.add(existing)
            db.commit()
            db.refresh(existing)
        return existing
    cat = SupplierCategory(name=name, slug=slug, is_active=True, sort_order=500)
    db.add(cat)
    db.flush()
    record_audit(
        db,
        action="ops.category_create",
        entity_type="supplier_category",
        entity_id=str(cat.id),
        actor_user_id=actor.id if actor else None,
        actor_label=actor.email if actor else "system",
        after={"name": name, "slug": slug},
    )
    db.commit()
    db.refresh(cat)
    return cat


def set_supplier_categories(db: Session, supplier: Supplier, category_ids: list[uuid.UUID]) -> None:
    existing = {link.category_id: link for link in supplier.category_links}
    wanted = set(category_ids)
    for cid, link in list(existing.items()):
        if cid not in wanted:
            db.delete(link)
    for cid in wanted:
        if cid not in existing:
            db.add(SupplierCategoryLink(supplier_id=supplier.id, category_id=cid))
    # Mirror names into legacy JSONB for older UI/search
    names = [
        c.name
        for c in db.query(SupplierCategory).filter(SupplierCategory.id.in_(list(wanted) or [uuid.uuid4()])).all()
    ]
    supplier.product_categories = names


def create_supplier(
    db: Session,
    *,
    actor: User,
    name: str,
    website: str | None = None,
    general_phone: str | None = None,
    general_email: str | None = None,
    business_address: str | None = None,
    geo_coverage: str | None = None,
    brands: list[str] | None = None,
    internal_notes: str | None = None,
    category_ids: list[uuid.UUID] | None = None,
    data_origin: str = "operator",
    force: bool = False,
    catalog_url: str | None = None,
    catalog_login_required: bool = False,
    catalog_username: str | None = None,
    catalog_password: str | None = None,
) -> tuple[Supplier, list[Supplier]]:
    name = (name or "").strip()
    if not name:
        raise ValueError("name_required")
    dups = find_supplier_duplicates(db, name=name, website=website, email=general_email, phone=general_phone)
    if dups and not force:
        return dups[0], dups
    key = normalize_supplier_key(name, website)
    clash = db.query(Supplier).filter_by(normalized_key=key).one_or_none()
    if clash and not force:
        return clash, [clash]
    if clash and force:
        key = f"{key}-{uuid.uuid4().hex[:8]}"
    sup = Supplier(
        name=name,
        website=(website or None) or None,
        general_phone=(general_phone or None) or None,
        general_email=(general_email or None) or None,
        business_address=(business_address or None) or None,
        geo_coverage=(geo_coverage or None) or None,
        brands=brands or [],
        internal_notes=(internal_notes or None) or None,
        catalog_url=(catalog_url or "").strip() or None,
        catalog_login_required=bool(catalog_login_required),
        catalog_username=((catalog_username or "").strip() or None) if catalog_login_required else None,
        catalog_password=((catalog_password or "").strip() or None) if catalog_login_required else None,
        normalized_key=key,
        created_by=actor.id,
        assigned_to=actor.id,
        data_origin=data_origin,
        record_status="active",
        relationship_status="lead",
        credit_application_status="not_started",
    )
    db.add(sup)
    db.flush()
    if category_ids:
        set_supplier_categories(db, sup, category_ids)
    # Ensure a current application row exists
    ensure_current_application(db, supplier=sup, actor=actor, status="not_contacted")
    log_activity(
        db,
        supplier=sup,
        actor=actor,
        activity_type="note",
        summary=f"Supplier record created: {name}",
        outcome="created",
    )
    record_audit(
        db,
        action="supplier.create",
        entity_type="supplier",
        entity_id=str(sup.id),
        actor_user_id=actor.id,
        actor_label=actor.email,
        after={"name": name, "origin": data_origin},
    )
    db.commit()
    db.refresh(sup)
    return sup, []


def ensure_current_application(
    db: Session,
    *,
    supplier: Supplier,
    actor: User | None = None,
    status: str = "not_contacted",
) -> SupplierApplication:
    app = (
        db.query(SupplierApplication)
        .filter(SupplierApplication.supplier_id == supplier.id, SupplierApplication.is_current.is_(True))
        .order_by(SupplierApplication.created_at.desc())
        .first()
    )
    if app:
        return app
    app = SupplierApplication(
        supplier_id=supplier.id,
        status=status if status in _APP_STATUS_SET else "not_contacted",
        is_current=True,
        created_by=actor.id if actor else None,
        updated_by=actor.id if actor else None,
    )
    db.add(app)
    db.flush()
    db.add(
        SupplierApplicationEvent(
            application_id=app.id,
            from_status=None,
            to_status=app.status,
            note="Application tracking opened",
            actor_user_id=actor.id if actor else None,
        )
    )
    return app


def update_application_status(
    db: Session,
    *,
    application: SupplierApplication,
    to_status: str,
    actor: User,
    note: str | None = None,
    submitted_on: date | None = None,
    last_response_on: date | None = None,
    approved_credit_terms: str | None = None,
    approved_limit: float | None = None,
    next_action: str | None = None,
    follow_up_on: date | None = None,
) -> SupplierApplication:
    if to_status not in _APP_STATUS_SET:
        raise ValueError("invalid_application_status")
    from_status = application.status
    application.status = to_status
    application.updated_by = actor.id
    if submitted_on is not None:
        application.submitted_on = submitted_on
    if last_response_on is not None:
        application.last_response_on = last_response_on
    if approved_credit_terms is not None:
        application.approved_credit_terms = approved_credit_terms or None
    if approved_limit is not None:
        application.approved_limit = approved_limit
    if next_action is not None:
        application.next_action = next_action or None
    if follow_up_on is not None:
        application.follow_up_on = follow_up_on
    if note is not None:
        application.notes = note
    # Mirror onto supplier legacy fields for dashboard compatibility
    supplier = application.supplier
    if to_status == "approved":
        supplier.credit_application_status = "approved"
        supplier.account_approval_status = "approved"
        if approved_credit_terms:
            supplier.payment_terms = approved_credit_terms
        if approved_limit is not None:
            supplier.approved_credit_limit = approved_limit
    elif to_status == "denied":
        supplier.credit_application_status = "denied"
        supplier.account_approval_status = "denied"
    elif to_status in {"application_submitted", "awaiting_response", "additional_info_required"}:
        supplier.credit_application_status = "submitted"
    elif to_status in {"application_started", "application_requested", "contacted"}:
        supplier.credit_application_status = "in_progress"
    if follow_up_on:
        supplier.follow_up_on = follow_up_on
    db.add(application)
    db.add(supplier)
    db.add(
        SupplierApplicationEvent(
            application_id=application.id,
            from_status=from_status,
            to_status=to_status,
            note=note,
            actor_user_id=actor.id,
        )
    )
    log_activity(
        db,
        supplier=supplier,
        actor=actor,
        activity_type="application",
        summary=f"Application status: {from_status} → {to_status}",
        outcome=to_status,
        next_action=next_action,
    )
    db.commit()
    db.refresh(application)
    return application


INCOMPLETE_NOTE = "(Saved incomplete — add details later)"
INCOMPLETE_CONTACT_NAME = "Contact (name TBD)"
INCOMPLETE_TASK_TITLE = "Follow-up (details later)"


def log_activity(
    db: Session,
    *,
    supplier: Supplier,
    actor: User | None,
    activity_type: str,
    summary: str,
    outcome: str | None = None,
    next_action: str | None = None,
    contact_id: uuid.UUID | None = None,
    occurred_at: datetime | None = None,
    meta: dict[str, Any] | None = None,
    commit: bool = False,
) -> SupplierActivity:
    act = SupplierActivity(
        supplier_id=supplier.id,
        contact_id=contact_id,
        activity_type=activity_type,
        summary=(summary or "").strip() or INCOMPLETE_NOTE,
        outcome=outcome,
        next_action=next_action,
        occurred_at=occurred_at or datetime.now(timezone.utc),
        recorded_by=actor.id if actor else None,
        meta=meta or {},
    )
    db.add(act)
    if commit:
        db.commit()
        db.refresh(act)
    return act


def create_task(
    db: Session,
    *,
    actor: User,
    title: str,
    body: str = "",
    due_on: date | None = None,
    priority: str = "normal",
    category: str | None = None,
    assigned_to: uuid.UUID | None = None,
    supplier_id: uuid.UUID | None = None,
    contact_id: uuid.UUID | None = None,
) -> Task:
    title = (title or "").strip() or INCOMPLETE_TASK_TITLE
    task = Task(
        title=title,
        body=body or "",
        due_on=due_on,
        priority=priority if priority in {"low", "normal", "high"} else "normal",
        category=category,
        assigned_to=assigned_to or actor.id,
        created_by=actor.id,
        supplier_id=supplier_id,
        contact_id=contact_id,
        entity_type="supplier" if supplier_id else None,
        entity_id=str(supplier_id) if supplier_id else None,
        status="open",
    )
    db.add(task)
    db.flush()
    if supplier_id:
        sup = db.get(Supplier, supplier_id)
        if sup:
            if due_on:
                sup.follow_up_on = due_on
            log_activity(
                db,
                supplier=sup,
                actor=actor,
                activity_type="follow_up",
                summary=f"Follow-up scheduled: {title}",
                next_action=title,
                contact_id=contact_id,
                meta={"task_id": str(task.id), "due_on": due_on.isoformat() if due_on else None},
            )
    record_audit(
        db,
        action="task.create",
        entity_type="task",
        entity_id=str(task.id),
        actor_user_id=actor.id,
        actor_label=actor.email,
        after={"title": title, "supplier_id": str(supplier_id) if supplier_id else None},
    )
    db.commit()
    db.refresh(task)
    return task


def complete_task(db: Session, *, task: Task, actor: User) -> Task:
    if task.status == "completed":
        return task
    task.status = "completed"
    task.completed_at = datetime.now(timezone.utc)
    task.completed_by = actor.id
    db.add(task)
    if task.supplier_id:
        sup = db.get(Supplier, task.supplier_id)
        if sup:
            log_activity(
                db,
                supplier=sup,
                actor=actor,
                activity_type="follow_up",
                summary=f"Follow-up completed: {task.title}",
                outcome="completed",
                contact_id=task.contact_id,
                meta={"task_id": str(task.id)},
            )
    db.commit()
    db.refresh(task)
    return task


def reschedule_task(db: Session, *, task: Task, actor: User, due_on: date) -> Task:
    task.due_on = due_on
    if task.status == "completed":
        task.status = "open"
        task.completed_at = None
        task.completed_by = None
    db.add(task)
    if task.supplier_id:
        sup = db.get(Supplier, task.supplier_id)
        if sup:
            sup.follow_up_on = due_on
            log_activity(
                db,
                supplier=sup,
                actor=actor,
                activity_type="follow_up",
                summary=f"Follow-up rescheduled to {due_on.isoformat()}: {task.title}",
                next_action=task.title,
                contact_id=task.contact_id,
                meta={"task_id": str(task.id)},
            )
    db.commit()
    db.refresh(task)
    return task


def dashboard_stats(db: Session, *, user: User) -> dict[str, Any]:
    today = date.today()
    open_q = db.query(Task).filter(Task.status == "open")
    # Sam sees her tasks; owner sees all open ops tasks
    if user.role != "owner" and not getattr(user, "is_primary_owner", False):
        open_q = open_q.filter(Task.assigned_to == user.id)
    due_today = open_q.filter(Task.due_on == today).count()
    overdue = open_q.filter(Task.due_on != None, Task.due_on < today).count()  # noqa: E711
    awaiting = (
        db.query(SupplierApplication)
        .filter(
            SupplierApplication.is_current.is_(True),
            SupplierApplication.status.in_(
                ["application_submitted", "awaiting_response", "additional_info_required"]
            ),
        )
        .count()
    )
    pending_apps = (
        db.query(SupplierApplication)
        .filter(
            SupplierApplication.is_current.is_(True),
            SupplierApplication.status.in_(
                [
                    "contacted",
                    "application_requested",
                    "application_started",
                    "application_submitted",
                    "awaiting_response",
                    "additional_info_required",
                    "reconsideration_requested",
                ]
            ),
        )
        .count()
    )
    approved = (
        db.query(SupplierApplication)
        .filter(SupplierApplication.is_current.is_(True), SupplierApplication.status == "approved")
        .count()
    )
    week_ago = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    from datetime import timedelta

    week_ago = week_ago - timedelta(days=7)
    recent_contacted = (
        db.query(SupplierActivity.supplier_id)
        .filter(
            SupplierActivity.activity_type.in_(["call", "email", "response"]),
            SupplierActivity.occurred_at >= week_ago,
        )
        .distinct()
        .count()
    )
    from m3.models import BidPackage, Opportunity

    active_opps = db.query(Opportunity).filter(
        ~Opportunity.status.in_(["archived", "not_interested", "lost", "cancelled"])
    )
    lifecycle = {
        "active_qualified": active_opps.filter(Opportunity.readiness_stage.in_(["quote_worthy", "commercially_verified", "financeable_candidate", "bid_ready", "owner_approved"])).count(),
        "bid_ready": active_opps.filter(Opportunity.readiness_stage == "bid_ready").count(),
        "owner_review": active_opps.filter(Opportunity.readiness_stage == "owner_approved").count(),
        "submitted": active_opps.filter(Opportunity.readiness_stage == "submitted").count(),
        "awarded": active_opps.filter(Opportunity.readiness_stage == "awarded").count(),
        "value_research": active_opps.filter(
            Opportunity.estimated_value_unknown.is_(True),
            Opportunity.status.in_(["saved", "pursuing", "open", "active", "researching"]),
        ).count(),
        "potential_revenue": 0.0,
        "projected_profit": None,
    }
    rev = 0.0
    for o in active_opps.filter(Opportunity.committed_award_value != None).limit(500).all():  # noqa: E711
        if o.committed_award_value:
            rev += float(o.committed_award_value)
    lifecycle["potential_revenue"] = rev
    bid_pkgs = db.query(BidPackage).filter(
        BidPackage.status.in_(["draft", "ready_for_owner_review", "owner_approved"])
    ).count()
    lifecycle["bids_in_preparation"] = bid_pkgs
    from m3.research.change_watch import unresolved_gov_changes

    gov_changes = unresolved_gov_changes(db, limit=25)
    lifecycle["gov_changes"] = len(gov_changes)
    pursuit = owner_pursuit_candidates(db, limit=25)
    lifecycle["pursuit_review"] = len(owner_pursuit_candidates(db, limit=500))
    _manual_all = manual_action_queue(db, limit=500)
    manual = _manual_all[:30]
    lifecycle["manual_next_steps"] = len(_manual_all)
    return {
        "due_today": due_today,
        "overdue": overdue,
        "awaiting_response": awaiting,
        "pending_applications": pending_apps,
        "approved_accounts": approved,
        "recently_contacted": recent_contacted,
        "lifecycle": lifecycle,
        "gov_changes": gov_changes,
        "gov_changes_count": len(gov_changes),
        "pursuit_candidates": pursuit,
        "pursuit_count": lifecycle["pursuit_review"],
        "manual_actions": manual,
        "manual_actions_count": len(_manual_all),
    }


def owner_pursuit_candidates(db: Session, *, limit: int = 40) -> list[dict[str, Any]]:
    """Worth Reviewing: research-complete AND commercially promising.

    Documents-read alone never qualifies. Bid-ready+ rows that already passed
    remain visible. List/dashboard views trust the persisted Worth flags (set by
    the funnel gate) — they must not rescan thousands of rows + re-run the
    research-complete evaluator on every page load.
    """
    from datetime import datetime, timezone

    from m3.models import Opportunity

    advanced_stages = ("bid_ready", "owner_approved", "submitted", "awarded")
    # JSONB contains keeps this to the small Worth set instead of 5k full-table
    # Python scans that made Home / Ops feel frozen while the drain ran.
    rows = (
        db.query(Opportunity)
        .filter(~Opportunity.status.in_(["archived", "not_interested", "lost", "cancelled"]))
        .filter(
            or_(
                Opportunity.raw_evidence.contains({"worth_reviewing_commercial": True}),
                Opportunity.raw_evidence.contains({"owner_pursuit_review": True}),
                Opportunity.readiness_stage.in_(list(advanced_stages)),
            )
        )
        .order_by(Opportunity.deadline_at.asc().nulls_last(), Opportunity.updated_at.desc())
        .limit(max(80, int(limit) * 4))
        .all()
    )
    from m3.research.auto_pipeline import _title_non_product_blocker, apply_worth_reviewing_flag

    now = datetime.now(timezone.utc)
    out: list[dict[str, Any]] = []
    scrubbed = 0
    for o in rows:
        raw = o.raw_evidence if isinstance(o.raw_evidence, dict) else {}
        stage = (o.readiness_stage or "").strip()
        commercial = bool(raw.get("worth_reviewing_commercial") or raw.get("owner_pursuit_review"))
        advanced_done = stage in advanced_stages
        if raw.get("pursuit_dismissed_at") and not commercial and not advanced_done:
            continue
        if not (commercial or advanced_done):
            continue
        # Drop sticky Worth flags on service / software / rental / construction /
        # perishable / license buys so JSONB list views stay honest after gate catch-up.
        if not advanced_done:
            from m3.research.auto_pipeline import _scope_and_license_blockers

            if _title_non_product_blocker(o) or _scope_and_license_blockers(o):
                apply_worth_reviewing_flag(o)
                db.add(o)
                scrubbed += 1
                continue
        if stage not in {"submitted", "awarded"} and o.deadline_at is not None:
            dl = o.deadline_at
            if dl.tzinfo is None:
                dl = dl.replace(tzinfo=timezone.utc)
            if dl < now:
                continue
        value = dict(raw.get("value_research") or {})
        package = raw.get("research_package") if isinstance(raw.get("research_package"), dict) else {}
        dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
        out.append(
            {
                "opportunity_id": str(o.id),
                "title": o.display_title or o.title,
                "solicitation_number": o.solicitation_number,
                "source_key": o.source_key,
                "status": o.status,
                "readiness_stage": stage or "discovered",
                "deadline_at": o.deadline_at.isoformat() if o.deadline_at else None,
                "openai_kept": bool(raw.get("openai_kept") or raw.get("openai_product_fit")),
                "openai_supplier_quote_ready": bool(raw.get("openai_supplier_quote_ready")),
                "match_reason": (
                    ", ".join(raw.get("worth_reviewing_reasons") or [])
                    or (raw.get("openai_match_reason") or raw.get("match_reason") or "")
                )[:240],
                "owner_pursuit_review": commercial,
                "documents_read": bool(
                    dual.get("review_complete")
                    or (package.get("documents_read") if package else False)
                ),
                "research_complete": bool(
                    package.get("research_complete")
                    if package
                    else commercial
                ),
                "value_class": value.get("class"),
                "value_amount": value.get("amount"),
                "value_display": (
                    f"~${float(value['amount']):,.0f} ballpark"
                    if value.get("amount")
                    else None
                ),
                "award_basis": (dual.get("award_basis") or {}).get("type"),
                "line_item_count": len(dual.get("line_items") or []),
                "shipping_fob": (dual.get("shipping_delivery") or {}).get("fob"),
                "next_action": (raw.get("auto_pipeline") or {}).get("next_action"),
                "manual_actions": (package.get("remaining_manual_actions") or [])[:5],
                "research_package": package or None,
            }
        )
        if len(out) >= limit:
            break
    if scrubbed:
        try:
            db.commit()
        except Exception:
            db.rollback()
    return out


def manual_action_queue(db: Session, *, limit: int = 40) -> list[dict[str, Any]]:
    """Owner/Sam queue: opportunities where the next step requires a human."""
    from m3.models import BidPackage, Opportunity, Task
    from m3.ops import cost_estimates as costs
    from m3.research.change_watch import unresolved_gov_changes

    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(item: dict[str, Any]) -> None:
        oid = str(item.get("opportunity_id") or "")
        key = f"{item.get('action_key')}:{oid}:{item.get('href')}"
        if key in seen:
            return
        seen.add(key)
        out.append(item)

    # 1) Open sourcing tasks (Sam)
    tasks = (
        db.query(Task)
        .filter(Task.status == "open", Task.category == "sourcing")
        .order_by(Task.updated_at.desc())
        .limit(40)
        .all()
    )
    for t in tasks:
        oid = t.entity_id if t.entity_type == "opportunity" else None
        _add(
            {
                "action_key": "get_supplier_quotes",
                "human_action": "Get firm supplier quotes",
                "title": t.title,
                "detail": (t.body or "")[:180],
                "opportunity_id": oid,
                "href": f"/opportunities/{oid}" if oid else "/ops/tasks",
                "priority": t.priority or "high",
            }
        )

    # 2) Quote-worthy / commercially promising without firm quote
    for c in owner_pursuit_candidates(db, limit=60):
        oid = c["opportunity_id"]
        stage = c.get("readiness_stage") or ""
        est = costs.current_estimate(db, uuid.UUID(oid))
        has_firm = est is not None and est.classification in {
            costs.COST_QUOTED,
            costs.COST_CONFIRMED,
        }
        if stage in {"quote_worthy", "product_verified"} or c.get("owner_pursuit_review"):
            if not has_firm:
                _add(
                    {
                        "action_key": "source_or_review",
                        "human_action": "Review commercially promising opportunity / source quotes",
                        "title": c.get("title"),
                        "detail": c.get("match_reason") or c.get("value_class") or stage,
                        "opportunity_id": oid,
                        "href": f"/opportunities/{oid}",
                        "priority": "high" if stage == "quote_worthy" else "normal",
                        "readiness_stage": stage,
                        "value_amount": c.get("value_amount"),
                    }
                )

    # 3) Bid packages awaiting owner approval
    pkgs = (
        db.query(BidPackage)
        .filter(BidPackage.status == "ready_for_owner_review")
        .order_by(BidPackage.updated_at.desc())
        .limit(20)
        .all()
    )
    for p in pkgs:
        oid = str(p.opportunity_id) if p.opportunity_id else None
        _add(
            {
                "action_key": "owner_approve_bid",
                "human_action": "Review and approve bid package",
                "title": f"Bid package ready",
                "detail": p.status,
                "opportunity_id": oid,
                "href": f"/ops/opportunities/{oid}/bid-package" if oid else "/ops",
                "priority": "high",
            }
        )

    # 4) Government listing/package changes
    for g in unresolved_gov_changes(db, limit=20):
        _add(
            {
                "action_key": "review_gov_update",
                "human_action": "Review government update / amendment",
                "title": g.get("title"),
                "detail": ", ".join(g.get("reasons") or [])[:180],
                "opportunity_id": g.get("opportunity_id"),
                "href": f"/opportunities/{g.get('opportunity_id')}",
                "priority": "high",
            }
        )

    # 5) Dual-pass complete with clarifications needing owner send
    # Prefer JSONB flag hit; fall back to a small recent window (not 2k).
    opps = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .filter(
            or_(
                Opportunity.raw_evidence.contains({"needs_owner_review": True}),
                Opportunity.raw_evidence.contains({"material_change_detected": True}),
            )
        )
        .order_by(Opportunity.updated_at.desc())
        .limit(80)
        .all()
    )
    for o in opps:
        raw = o.raw_evidence if isinstance(o.raw_evidence, dict) else {}
        dual = dict(raw.get("dual_pass") or {})
        reviewed = bool(dual.get("complete") or dual.get("review_complete"))
        clarifications = dual.get("clarifications") or []
        if reviewed and (raw.get("needs_owner_review") or clarifications):
            first_q = ""
            if clarifications and isinstance(clarifications[0], dict):
                first_q = str(
                    clarifications[0].get("recommended_question")
                    or clarifications[0].get("what_is_unknown")
                    or ""
                )[:150]
            _add(
                {
                    "action_key": "review_clarifications",
                    "human_action": "Review clarification / CO questions (do not auto-send)",
                    "title": o.display_title or o.title,
                    "detail": first_q or "Document review flagged owner follow-up",
                    "opportunity_id": str(o.id),
                    "href": f"/opportunities/{o.id}",
                    "priority": "normal",
                }
            )
        if len(out) >= limit:
            break

    # Priority sort: high first
    pri = {"high": 0, "normal": 1, "low": 2}
    out.sort(key=lambda r: pri.get(str(r.get("priority") or "normal"), 1))
    return out[:limit]


def priority_tasks(db: Session, *, user: User, limit: int = 40) -> list[Task]:
    today = date.today()
    q = db.query(Task).filter(Task.status == "open")
    if user.role != "owner" and not getattr(user, "is_primary_owner", False):
        q = q.filter(Task.assigned_to == user.id)
    tasks = q.limit(200).all()

    def sort_key(t: Task):
        overdue = 0 if (t.due_on and t.due_on < today) else 1
        due_today = 0 if (t.due_on and t.due_on == today) else 1
        pri = {"high": 0, "normal": 1, "low": 2}.get(t.priority or "normal", 1)
        due = t.due_on.toordinal() if t.due_on else 10**9
        return (overdue, due_today, pri, due)

    tasks.sort(key=sort_key)
    return tasks[:limit]


def recent_activities(db: Session, *, limit: int = 25) -> list[SupplierActivity]:
    return (
        db.query(SupplierActivity)
        .options(joinedload(SupplierActivity.supplier))
        .order_by(SupplierActivity.occurred_at.desc())
        .limit(limit)
        .all()
    )


def update_supplier_profile(
    db: Session,
    *,
    supplier: Supplier,
    actor: User,
    name: str | None = None,
    website: str | None = None,
    general_phone: str | None = None,
    general_email: str | None = None,
    business_address: str | None = None,
    geo_coverage: str | None = None,
    brands: list[str] | None = None,
    internal_notes: str | None = None,
    relationship_status: str | None = None,
    category_ids: list[uuid.UUID] | None = None,
    company_description: str | None = None,
    organization_kind: str | None = None,
    catalog_url: str | None = None,
    catalog_login_required: bool | None = None,
    catalog_username: str | None = None,
    catalog_password: str | None = None,
    api_enabled: bool | None = None,
    api_key: str | None = None,
    api_secret: str | None = None,
    api_base_url: str | None = None,
    api_account_id: str | None = None,
    api_notes: str | None = None,
) -> Supplier:
    if name is not None and name.strip():
        supplier.name = name.strip()
    if company_description is not None:
        supplier.company_description = company_description.strip() or None
    if organization_kind is not None and organization_kind in {"supplier", "financing", "both"}:
        supplier.organization_kind = organization_kind
    if website is not None:
        supplier.website = website.strip() or None
    if general_phone is not None:
        supplier.general_phone = general_phone.strip() or None
    if general_email is not None:
        supplier.general_email = general_email.strip() or None
    if business_address is not None:
        supplier.business_address = business_address.strip() or None
    if geo_coverage is not None:
        supplier.geo_coverage = geo_coverage.strip() or None
    if brands is not None:
        supplier.brands = brands
    if internal_notes is not None:
        supplier.internal_notes = internal_notes.strip() or None
    if catalog_url is not None:
        supplier.catalog_url = catalog_url.strip() or None
    if catalog_login_required is not None:
        supplier.catalog_login_required = bool(catalog_login_required)
        if not catalog_login_required:
            supplier.catalog_username = None
            supplier.catalog_password = None
    if supplier.catalog_login_required:
        if catalog_username is not None:
            supplier.catalog_username = catalog_username.strip() or None
        if catalog_password is not None and catalog_password.strip():
            supplier.catalog_password = catalog_password.strip()
    api_changed = False
    if api_enabled is not None:
        supplier.api_enabled = bool(api_enabled)
        api_changed = True
        if not supplier.api_enabled:
            # Keep stored secrets unless cleared explicitly via blank overwrite below.
            pass
    if api_key is not None:
        # Blank means "leave unchanged" when a key already exists; "clear" when disabled.
        stripped = api_key.strip()
        if stripped:
            supplier.api_key = stripped
            api_changed = True
        elif not supplier.api_enabled:
            supplier.api_key = None
            api_changed = True
    if api_secret is not None:
        stripped = api_secret.strip()
        if stripped:
            supplier.api_secret = stripped
            api_changed = True
        elif not supplier.api_enabled:
            supplier.api_secret = None
            api_changed = True
    if api_base_url is not None:
        supplier.api_base_url = api_base_url.strip() or None
        api_changed = True
    if api_account_id is not None:
        supplier.api_account_id = api_account_id.strip() or None
        api_changed = True
    if api_notes is not None:
        supplier.api_notes = api_notes.strip() or None
        api_changed = True
    if api_base_url is not None or api_enabled is not None:
        # Default TD SYNNEX regional host when Sam leaves base URL blank.
        name_l = (supplier.name or "").lower()
        if (
            supplier.api_enabled
            and not (supplier.api_base_url or "").strip()
            and ("td synnex" in name_l or "tdsynnex" in name_l or "synnex" in name_l)
        ):
            supplier.api_base_url = "https://api.us.tdsynnex.com"
            api_changed = True
    if api_changed and supplier.api_enabled and (supplier.api_key or "").strip():
        from datetime import datetime, timezone

        supplier.api_configured_at = datetime.now(timezone.utc)
    if relationship_status is not None and relationship_status.strip():
        supplier.relationship_status = relationship_status.strip()
    if category_ids is not None:
        set_supplier_categories(db, supplier, category_ids)
    db.add(supplier)
    log_activity(
        db,
        supplier=supplier,
        actor=actor,
        activity_type="note",
        summary="Supplier profile updated",
        outcome="updated",
    )
    db.commit()
    db.refresh(supplier)
    return supplier


def update_supplier_terms(
    db: Session,
    *,
    supplier: Supplier,
    actor: User,
    fields: dict[str, Any],
) -> Supplier:
    """Update credit/shipping terms. Unknown stays unknown — never coerce blank to no."""
    str_fields = {
        "net30_available",
        "net45_available",
        "net60_available",
        "willing_to_reconsider",
        "gov_reseller_pricing",
        "blind_shipping",
        "dropship_capability",
        "gpc_accepted",
        "personal_guarantee_required",
        "personal_credit_required",
        "accepts_lender_direct_pay",
        "accepts_factoring_remit",
        "accepts_loc_or_assurance",
        "ship_after_lender_pay",
        "deposit_required",
        "payment_terms",
        "minimum_order",
        "freight_arrangements",
        "lead_time_notes",
        "return_policy",
        "restocking_fees",
        "denial_reason",
        "shipping_policy",
        "deposit_percentage",
    }
    for key in str_fields:
        if key not in fields:
            continue
        val = fields[key]
        if key.endswith("_available") or key in {
            "willing_to_reconsider",
            "gov_reseller_pricing",
            "blind_shipping",
            "dropship_capability",
            "gpc_accepted",
            "personal_guarantee_required",
            "personal_credit_required",
            "accepts_lender_direct_pay",
            "accepts_factoring_remit",
            "accepts_loc_or_assurance",
            "ship_after_lender_pay",
            "deposit_required",
        }:
            v = (str(val) if val is not None else "unknown").strip().lower()
            setattr(supplier, key, v if v in {"yes", "no", "unknown"} else "unknown")
        else:
            setattr(supplier, key, (str(val).strip() or None) if val is not None else None)
    if "approved_credit_limit" in fields:
        raw = fields["approved_credit_limit"]
        if raw is None or str(raw).strip() == "":
            supplier.approved_credit_limit = None
        else:
            try:
                supplier.approved_credit_limit = float(raw)
            except (TypeError, ValueError):
                pass
    if "terms_last_verified_on" in fields:
        supplier.terms_last_verified_on = fields["terms_last_verified_on"]
    if "docs_checklist" in fields and isinstance(fields["docs_checklist"], dict):
        supplier.docs_checklist = fields["docs_checklist"]
    db.add(supplier)
    log_activity(
        db,
        supplier=supplier,
        actor=actor,
        activity_type="account",
        summary="Credit / shipping terms updated",
        outcome="terms_saved",
        meta={
            "personal_guarantee_required": supplier.personal_guarantee_required,
            "personal_credit_required": supplier.personal_credit_required,
        },
    )
    db.commit()
    db.refresh(supplier)
    return supplier


def add_contact(
    db: Session,
    *,
    supplier: Supplier,
    actor: User,
    name: str,
    role: str | None = None,
    phone: str | None = None,
    email: str | None = None,
    preferred_method: str | None = None,
    notes: str | None = None,
    is_primary: bool = False,
) -> SupplierContact:
    name = (name or "").strip()
    if not name:
        # Allow phone/email-only saves; Sam can fill the name later.
        name = INCOMPLETE_CONTACT_NAME
    if is_primary:
        for c in supplier.contacts:
            c.is_primary = False
            db.add(c)
    contact = SupplierContact(
        supplier_id=supplier.id,
        name=name,
        role=(role or None) or None,
        phone=(phone or None) or None,
        email=(email or None) or None,
        preferred_method=(preferred_method or None) or None,
        notes=(notes or None) or None,
        is_primary=bool(is_primary),
    )
    db.add(contact)
    db.flush()
    log_activity(
        db,
        supplier=supplier,
        actor=actor,
        activity_type="note",
        summary=f"Contact added: {name}" + (f" ({role})" if role else ""),
        outcome="contact_added",
        contact_id=contact.id,
    )
    db.commit()
    db.refresh(contact)
    return contact


def archive_supplier(db: Session, *, supplier: Supplier, actor: User) -> Supplier:
    supplier.record_status = "archived"
    db.add(supplier)
    log_activity(
        db,
        supplier=supplier,
        actor=actor,
        activity_type="note",
        summary="Supplier archived (not deleted)",
        outcome="archived",
    )
    db.commit()
    db.refresh(supplier)
    return supplier


def search_suppliers(
    db: Session,
    *,
    q: str = "",
    status: str | None = None,
    category_id: uuid.UUID | None = None,
    include_archived: bool = False,
    exclude_synthetic: bool = True,
    limit: int = 100,
    filter_new: bool = False,
) -> list[Supplier]:
    query = db.query(Supplier)
    # Default supplier directory: product suppliers + both (financing-only lives under /ops/financing)
    query = query.filter(
        or_(
            Supplier.organization_kind.is_(None),
            Supplier.organization_kind.in_(["supplier", "both"]),
        )
    )
    if exclude_synthetic:
        query = query.filter(
            or_(Supplier.data_origin.is_(None), ~Supplier.data_origin.in_(["phase1_synthetic", "acceptance_harness"]))
        )
    if not include_archived:
        query = query.filter(or_(Supplier.record_status.is_(None), Supplier.record_status == "active"))
    if filter_new:
        # Sam "New Suppliers" queue: early-stage relationships, newest first.
        query = query.filter(Supplier.relationship_status.in_(["lead", "contacted", "applied"]))
    elif status:
        query = query.filter(Supplier.relationship_status == status)
    if category_id:
        query = query.join(SupplierCategoryLink).filter(SupplierCategoryLink.category_id == category_id)
    q = (q or "").strip()
    if q:
        like = f"%{q}%"
        query = query.filter(
            or_(
                Supplier.name.ilike(like),
                Supplier.general_email.ilike(like),
                Supplier.general_phone.ilike(like),
                Supplier.website.ilike(like),
            )
        )
    if filter_new:
        return query.order_by(Supplier.created_at.desc(), Supplier.name.asc()).limit(limit).all()
    return query.order_by(Supplier.name.asc()).limit(limit).all()
