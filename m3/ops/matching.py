"""Opportunity ↔ supplier matching helpers (read-only over existing Opportunity rows)."""

from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from m3.models import Opportunity, OpportunityOrgLink, Supplier
from m3.provenance import ACTIVE_OPP_STATUSES
from m3.research.opportunity_ui_ready import opportunity_ui_ready


def _tokens(*parts: str | None) -> set[str]:
    blob = " ".join(p for p in parts if p)
    return {t for t in re.findall(r"[a-z0-9]{3,}", blob.lower()) if t not in {"and", "the", "for", "with"}}


def match_opportunities_for_supplier(db: Session, supplier: Supplier, *, limit: int = 40) -> list[dict[str, Any]]:
    """Find active opportunities that may match supplier categories/brands/geo (heuristic)."""
    cats = [c for c in (supplier.product_categories or []) if c]
    brands = [b for b in (supplier.brands or []) if b]
    # Also from category links
    for link in supplier.category_links or []:
        if link.category and link.category.name:
            cats.append(link.category.name)
    needles = _tokens(*(cats + brands), supplier.name, supplier.geo_coverage, supplier.company_description)
    q = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(list(ACTIVE_OPP_STATUSES)))
        .filter(Opportunity.deadline_at.isnot(None))
        .order_by(Opportunity.deadline_at.asc())
        .limit(400)
    )
    out: list[dict[str, Any]] = []
    for o in q.all():
        item = {
            "title": o.title,
            "display_title": o.display_title,
            "solicitation_number": o.solicitation_number,
            "official_url": o.official_url,
            "deadline_at": o.deadline_at.isoformat() if o.deadline_at else None,
            "product_category": o.product_category,
            "requirement_class": o.requirement_class,
            "quantity": o.quantity,
            "evidence": o.raw_evidence or {},
        }
        ready, _ = opportunity_ui_ready(item)
        if not ready:
            continue
        hay = _tokens(
            o.display_title,
            o.title,
            o.product_category,
            o.buyer_name,
            o.geo_state,
            o.geo_location,
            str((o.raw_evidence or {}).get("what_they_want") or ""),
        )
        score = len(needles & hay)
        # Category string overlap boost
        for c in cats:
            if c and o.product_category and c.lower() in (o.product_category or "").lower():
                score += 3
            if c and ((o.display_title or o.title or "").lower().find(c.lower()) >= 0):
                score += 2
        for b in brands:
            if b and b.lower() in (o.display_title or o.title or "").lower():
                score += 4
        if score <= 0 and not cats and not brands:
            continue
        if score <= 0:
            continue
        out.append(
            {
                "opportunity_id": str(o.id),
                "title": o.display_title or o.title,
                "deadline_at": o.deadline_at.isoformat() if o.deadline_at else None,
                "product_category": o.product_category,
                "source_key": o.source_key,
                "score": score,
                "official_url": o.official_url,
            }
        )
    out.sort(key=lambda r: (-r["score"], r.get("deadline_at") or ""))
    return out[:limit]


def match_suppliers_for_opportunity(db: Session, opportunity: Opportunity, *, limit: int = 30) -> list[dict[str, Any]]:
    hay = _tokens(
        opportunity.display_title,
        opportunity.title,
        opportunity.product_category,
        opportunity.geo_state,
        str((opportunity.raw_evidence or {}).get("what_they_want") or ""),
    )
    orgs = (
        db.query(Supplier)
        .filter(
            or_(Supplier.record_status.is_(None), Supplier.record_status == "active"),
            Supplier.organization_kind.in_(["supplier", "both"]),
            or_(
                Supplier.data_origin.is_(None),
                ~Supplier.data_origin.in_(["phase1_synthetic", "acceptance_harness"]),
            ),
        )
        .limit(400)
        .all()
    )
    out: list[dict[str, Any]] = []
    for s in orgs:
        cats = list(s.product_categories or [])
        brands = list(s.brands or [])
        needles = _tokens(*(cats + brands), s.name, s.geo_coverage)
        score = len(needles & hay)
        if opportunity.product_category:
            for c in cats:
                if c and c.lower() in opportunity.product_category.lower():
                    score += 3
        # Prefer suppliers Sam already wired for pricing/sourcing.
        has_catalog_url = bool((getattr(s, "catalog_url", None) or "").strip())
        if has_catalog_url:
            score += 2
        if score <= 0 and not has_catalog_url:
            continue
        if score <= 0 and has_catalog_url:
            # Keep URL-catalog suppliers visible as sourcing leads even without
            # brand/category token overlap yet.
            score = 1
        out.append(
            {
                "org_id": str(s.id),
                "name": s.name,
                "organization_kind": s.organization_kind,
                "score": score,
                "catalog_url": getattr(s, "catalog_url", None),
                "catalog_login_required": bool(getattr(s, "catalog_login_required", False)),
                "personal_guarantee_required": s.personal_guarantee_required,
                "accepts_lender_direct_pay": getattr(s, "accepts_lender_direct_pay", "unknown"),
            }
        )
    out.sort(key=lambda r: -r["score"])
    return out[:limit]


def link_org_to_opportunity(
    db: Session,
    *,
    opportunity_id: uuid.UUID,
    org_id: uuid.UUID,
    link_role: str = "supplier",
    actor_id: uuid.UUID | None = None,
    notes: str | None = None,
) -> OpportunityOrgLink:
    existing = (
        db.query(OpportunityOrgLink)
        .filter_by(opportunity_id=opportunity_id, org_id=org_id, link_role=link_role)
        .one_or_none()
    )
    if existing:
        if notes:
            existing.notes = notes
            db.add(existing)
            db.commit()
            db.refresh(existing)
        return existing
    row = OpportunityOrgLink(
        opportunity_id=opportunity_id,
        org_id=org_id,
        link_role=link_role,
        notes=notes,
        created_by=actor_id,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row
