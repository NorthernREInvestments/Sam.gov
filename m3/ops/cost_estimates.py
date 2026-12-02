"""Opportunity fulfillment cost estimates — draft vs quoted vs confirmed.

Draft estimates are UNCONFIRMED / PRELIMINARY and never make a deal financially executable.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from m3.audit import record_audit
from m3.models import OpportunityCostEstimate, User

COST_DRAFT = "draft_estimate"
COST_QUOTED = "supplier_quoted"
COST_CONFIRMED = "confirmed_cost"

COST_CLASSIFICATIONS = (
    (COST_DRAFT, "Draft estimate (UNCONFIRMED)"),
    (COST_QUOTED, "Supplier quoted"),
    (COST_CONFIRMED, "Confirmed cost"),
)


def _total(
    product_cost: float | None,
    freight: float | None,
    other: float | None,
    *,
    unit_cost: float | None = None,
    quantity: float | None = None,
) -> float | None:
    prod = product_cost
    if prod is None and unit_cost is not None and quantity is not None:
        prod = float(unit_cost) * float(quantity)
    parts = [p for p in (prod, freight, other) if p is not None]
    if not parts and prod is None:
        return None
    return float(prod or 0) + float(freight or 0) + float(other or 0)


def current_estimate(db: Session, opportunity_id: uuid.UUID) -> OpportunityCostEstimate | None:
    return (
        db.query(OpportunityCostEstimate)
        .filter(
            OpportunityCostEstimate.opportunity_id == opportunity_id,
            OpportunityCostEstimate.is_current.is_(True),
        )
        .order_by(OpportunityCostEstimate.version.desc())
        .first()
    )


def estimate_history(db: Session, opportunity_id: uuid.UUID, *, limit: int = 25) -> list[OpportunityCostEstimate]:
    return (
        db.query(OpportunityCostEstimate)
        .filter(OpportunityCostEstimate.opportunity_id == opportunity_id)
        .order_by(OpportunityCostEstimate.version.desc())
        .limit(limit)
        .all()
    )


def serialize_estimate(row: OpportunityCostEstimate | None) -> dict[str, Any] | None:
    if not row:
        return None
    label = dict(COST_CLASSIFICATIONS).get(row.classification, row.classification)
    is_draft = row.classification == COST_DRAFT
    return {
        "id": str(row.id),
        "opportunity_id": str(row.opportunity_id),
        "classification": row.classification,
        "classification_label": label,
        "is_current": row.is_current,
        "version": row.version,
        "unit_cost": row.unit_cost,
        "quantity": row.quantity,
        "product_cost": row.product_cost,
        "freight_cost": row.freight_cost,
        "other_costs": row.other_costs,
        "total_fulfillment_cost": row.total_fulfillment_cost,
        "supplier_org_id": str(row.supplier_org_id) if row.supplier_org_id else None,
        "quote_date": row.quote_date.isoformat() if row.quote_date else None,
        "quote_valid_until": row.quote_valid_until.isoformat() if row.quote_valid_until else None,
        "source_notes": row.source_notes,
        "documentation_ref": row.documentation_ref,
        "entered_by": str(row.entered_by) if row.entered_by else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "is_unconfirmed": is_draft,
        "is_preliminary": is_draft or row.classification == COST_QUOTED,
        "can_support_executable": row.classification == COST_CONFIRMED,
        "assumption_label": (
            "PRELIMINARY (draft estimate — UNCONFIRMED)"
            if is_draft
            else (
                "supplier_quoted (not yet confirmed for this transaction)"
                if row.classification == COST_QUOTED
                else "confirmed_cost"
            )
        ),
    }


def save_estimate(
    db: Session,
    *,
    opportunity_id: uuid.UUID,
    actor: User,
    classification: str,
    unit_cost: float | None = None,
    quantity: float | None = None,
    product_cost: float | None = None,
    freight_cost: float | None = None,
    other_costs: float | None = None,
    supplier_org_id: uuid.UUID | None = None,
    quote_date: date | None = None,
    quote_valid_until: date | None = None,
    source_notes: str | None = None,
    documentation_ref: str | None = None,
) -> OpportunityCostEstimate:
    cls = (classification or COST_DRAFT).strip().lower()
    if cls not in {COST_DRAFT, COST_QUOTED, COST_CONFIRMED}:
        cls = COST_DRAFT

    prior = current_estimate(db, opportunity_id)
    version = (prior.version + 1) if prior else 1
    if product_cost is None and unit_cost is not None and quantity is not None:
        product_cost = float(unit_cost) * float(quantity)
    total = _total(product_cost, freight_cost, other_costs, unit_cost=unit_cost, quantity=quantity)

    if prior:
        prior.is_current = False
        db.add(prior)

    row = OpportunityCostEstimate(
        opportunity_id=opportunity_id,
        classification=cls,
        is_current=True,
        version=version,
        supersedes_id=prior.id if prior else None,
        unit_cost=unit_cost,
        quantity=quantity,
        product_cost=product_cost,
        freight_cost=freight_cost,
        other_costs=other_costs,
        total_fulfillment_cost=total,
        supplier_org_id=supplier_org_id,
        quote_date=quote_date,
        quote_valid_until=quote_valid_until,
        source_notes=(source_notes or "").strip() or None,
        documentation_ref=(documentation_ref or "").strip() or None,
        entered_by=actor.id,
    )
    db.add(row)
    db.flush()
    record_audit(
        db,
        action="cost_estimate.save",
        entity_type="opportunity_cost_estimate",
        entity_id=str(row.id),
        actor_user_id=actor.id,
        actor_label=actor.email,
        before={"prior_id": str(prior.id), "prior_classification": prior.classification} if prior else None,
        after=serialize_estimate(row),
        origin="manual",
        meta={"opportunity_id": str(opportunity_id), "classification": cls},
    )
    # Auto commercial reevaluation when a real supplier quote/cost is recorded.
    if cls in {COST_QUOTED, COST_CONFIRMED}:
        try:
            from m3.models import Opportunity
            from m3.research.auto_pipeline import reevaluate_after_supplier_cost

            opp = db.get(Opportunity, opportunity_id)
            if opp is not None:
                expired = bool(
                    quote_valid_until and quote_valid_until < date.today()
                )
                reevaluate_after_supplier_cost(
                    db,
                    opp,
                    landed_cost=total,
                    classification=cls,
                    quote_expired=expired,
                )
        except Exception:
            pass
    db.commit()
    db.refresh(row)
    return row


def opportunities_awaiting_quotes(db: Session, *, limit: int = 40) -> list[dict[str, Any]]:
    """Active/pursuing opps with no current cost estimate, or only a draft."""
    from m3.models import Opportunity

    opps = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing"]))
        .order_by(Opportunity.updated_at.desc())
        .limit(200)
        .all()
    )
    out = []
    for o in opps:
        cur = current_estimate(db, o.id)
        if cur is None or cur.classification == COST_DRAFT:
            out.append(
                {
                    "opportunity_id": str(o.id),
                    "title": o.display_title or o.title,
                    "status": o.status,
                    "cost_status": "no_estimate" if cur is None else "draft_only",
                    "deadline_at": o.deadline_at.isoformat() if o.deadline_at else None,
                }
            )
        if len(out) >= limit:
            break
    return out
