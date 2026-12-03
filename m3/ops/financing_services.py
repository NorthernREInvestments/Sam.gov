"""CRUD helpers for financing programs, arrangements, checklist answers."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session, joinedload

from m3.audit import record_audit
from m3.models import (
    FinancingArrangement,
    FinancingArrangementParty,
    FinancingProgram,
    OpsChecklistAnswer,
    Supplier,
    User,
)
from m3.ops.financing import calculate_scenario, evaluate_program_for_m3, evaluate_supplier_credit_path
from m3.services import normalize_supplier_key


def list_financing_orgs(db: Session, *, q: str = "", limit: int = 200) -> list[Supplier]:
    query = db.query(Supplier).filter(
        Supplier.organization_kind.in_(["financing", "both"]),
        (Supplier.record_status.is_(None)) | (Supplier.record_status == "active"),
    )
    q = (q or "").strip()
    if q:
        like = f"%{q}%"
        query = query.filter(Supplier.name.ilike(like))
    return query.order_by(Supplier.name.asc()).limit(limit).all()


def build_financing_capability_profile(db: Session) -> dict[str, Any]:
    """What M3 can actually finance today — from confirmed program facts only.

    Multiple companies/programs stay separate; capacities are never summed
    into a fake combined purchasing power. Unverified leads are counted as
    research pipeline, never as available financing.
    """
    orgs = list_financing_orgs(db, limit=500)
    programs_out: list[dict[str, Any]] = []
    confirmed_min_funding: float | None = None
    confirmed_max_funding: float | None = None
    counts = {"leads_unverified": 0, "programs": 0, "m3_approved_programs": 0}
    for org in orgs:
        if (org.relationship_status or "") == "lead" and not org.financing_programs:
            counts["leads_unverified"] += 1
        for prog in org.financing_programs or []:
            if (prog.record_status or "active") != "active":
                continue
            counts["programs"] += 1
            terms = dict(prog.terms or {})
            ev = evaluate_program_for_m3({**terms, "financing_type": prog.financing_type})
            approved = str(terms.get("m3_application_approved") or "unknown") == "yes"
            if approved:
                counts["m3_approved_programs"] += 1
                lo = terms.get("minimum_financing_amount")
                hi = terms.get("maximum_financing_amount")
                if isinstance(lo, (int, float)):
                    confirmed_min_funding = lo if confirmed_min_funding is None else min(confirmed_min_funding, float(lo))
                if isinstance(hi, (int, float)):
                    confirmed_max_funding = hi if confirmed_max_funding is None else max(confirmed_max_funding, float(hi))
            programs_out.append(
                {
                    "org": org.name,
                    "org_id": str(org.id),
                    "program": prog.name,
                    "program_id": str(prog.id),
                    "financing_type": prog.financing_type,
                    "owner_state": ev.get("owner_state"),
                    "classification": ev.get("classification"),
                    "minimum_financing_amount": terms.get("minimum_financing_amount"),
                    "maximum_financing_amount": terms.get("maximum_financing_amount"),
                    "minimum_contract_value": terms.get("minimum_contract_value"),
                    "maximum_contract_value": terms.get("maximum_contract_value"),
                    "m3_approved": approved,
                    "verification": terms.get("verification") or {"status": "unverified"},
                }
            )
    return {
        "programs": programs_out,
        "counts": counts,
        "lowest_confirmed_minimum_funding": confirmed_min_funding,
        "highest_confirmed_maximum_funding": confirmed_max_funding,
        "note": (
            "Only M3-approved programs with recorded terms count as confirmed capacity. "
            "Capacities across lenders are never added together."
        ),
    }


def evaluate_opportunity_financing(
    db: Session,
    *,
    contract_value: float | None,
    fulfillment_cost: float | None,
    gross_margin_pct: float | None = None,
) -> list[dict[str, Any]]:
    """Per-program compatibility for one contract, funding math done right.

    financing_amount = fulfillment cost (what must actually be financed),
    never the contract revenue. Unknown fulfillment cost -> the funding
    gates report 'additional information required', not a pass.
    """
    out: list[dict[str, Any]] = []
    for org in list_financing_orgs(db, limit=500):
        for prog in org.financing_programs or []:
            if (prog.record_status or "active") != "active":
                continue
            terms = dict(prog.terms or {})
            ev = evaluate_program_for_m3(
                {**terms, "financing_type": prog.financing_type},
                contract_amount=contract_value,
                financing_amount=fulfillment_cost,
                gross_margin_pct=gross_margin_pct,
                needs_pre_delivery_funding=True,
            )
            out.append(
                {
                    "org": org.name,
                    "program": prog.name,
                    "owner_state": ev.get("owner_state"),
                    "classification": ev.get("classification"),
                    "reasons": ev.get("reasons") or [],
                    "missing": ev.get("missing") or [],
                }
            )
    return out


def create_financing_org(
    db: Session,
    *,
    actor: User,
    name: str,
    website: str | None = None,
    organization_kind: str = "financing",
    company_description: str | None = None,
    general_phone: str | None = None,
    general_email: str | None = None,
    business_address: str | None = None,
    force: bool = False,
) -> tuple[Supplier, list[Supplier]]:
    kind = organization_kind if organization_kind in {"financing", "both", "supplier"} else "financing"
    return _create_org(
        db,
        actor=actor,
        name=name,
        website=website,
        organization_kind=kind,
        company_description=company_description,
        general_phone=general_phone,
        general_email=general_email,
        business_address=business_address,
        force=force,
    )


def _create_org(
    db: Session,
    *,
    actor: User,
    name: str,
    website: str | None,
    organization_kind: str,
    company_description: str | None,
    general_phone: str | None,
    general_email: str | None,
    business_address: str | None = None,
    force: bool,
) -> tuple[Supplier, list[Supplier]]:
    from m3.ops.services import find_supplier_duplicates, ensure_current_application, log_activity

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
    org = Supplier(
        name=name,
        website=website or None,
        organization_kind=organization_kind,
        company_description=company_description or None,
        business_address=business_address or None,
        general_phone=general_phone or None,
        general_email=general_email or None,
        normalized_key=key,
        created_by=actor.id,
        assigned_to=actor.id,
        data_origin="operator",
        record_status="active",
        relationship_status="lead",
        personal_guarantee_required="unknown",
        personal_credit_required="unknown",
    )
    db.add(org)
    db.flush()
    if organization_kind in {"supplier", "both"}:
        ensure_current_application(db, supplier=org, actor=actor, status="not_contacted")
    log_activity(
        db,
        supplier=org,
        actor=actor,
        activity_type="note",
        summary=f"Organization record created ({organization_kind}): {name}",
        outcome="created",
    )
    record_audit(
        db,
        action="ops.org_create",
        entity_type="supplier",
        entity_id=str(org.id),
        actor_user_id=actor.id,
        actor_label=actor.email,
        after={"name": name, "kind": organization_kind},
    )
    db.commit()
    db.refresh(org)
    return org, []


def add_program(
    db: Session,
    *,
    provider: Supplier,
    actor: User,
    name: str,
    financing_type: str = "other",
    description: str | None = None,
    terms: dict[str, Any] | None = None,
) -> FinancingProgram:
    prog = FinancingProgram(
        provider_id=provider.id,
        name=(name or "").strip() or "Untitled program",
        financing_type=financing_type or "other",
        description=description,
        terms=terms or {},
        relationship_meta={"contact_status": "not_contacted"},
        created_by=actor.id,
        updated_by=actor.id,
    )
    db.add(prog)
    db.commit()
    db.refresh(prog)
    return prog


def update_program_terms(
    db: Session,
    *,
    program: FinancingProgram,
    actor: User,
    terms_patch: dict[str, Any],
    name: str | None = None,
    financing_type: str | None = None,
    description: str | None = None,
) -> FinancingProgram:
    before = dict(program.terms or {})
    merged = dict(before)
    for k, v in (terms_patch or {}).items():
        merged[k] = v
    program.terms = merged
    if name is not None and name.strip():
        program.name = name.strip()
    if financing_type:
        program.financing_type = financing_type
    if description is not None:
        program.description = description
    program.updated_by = actor.id
    db.add(program)
    record_audit(
        db,
        action="ops.financing_program_terms",
        entity_type="financing_program",
        entity_id=str(program.id),
        actor_user_id=actor.id,
        actor_label=actor.email,
        before={"terms": before},
        after={"terms": merged},
    )
    db.commit()
    db.refresh(program)
    return program


def upsert_checklist_answer(
    db: Session,
    *,
    org_id: uuid.UUID,
    question_key: str,
    actor: User,
    status: str = "answered",
    answer_text: str | None = None,
    yn_value: str = "unknown",
    verification_status: str = "unverified",
    program_id: uuid.UUID | None = None,
) -> OpsChecklistAnswer:
    row = (
        db.query(OpsChecklistAnswer)
        .filter_by(org_id=org_id, program_id=program_id, question_key=question_key)
        .one_or_none()
    )
    if not row:
        row = OpsChecklistAnswer(org_id=org_id, program_id=program_id, question_key=question_key)
    row.status = status
    row.answer_text = answer_text
    row.yn_value = yn_value if yn_value in {"yes", "no", "unknown"} else "unknown"
    row.verification_status = verification_status
    row.updated_by = actor.id
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def create_arrangement(
    db: Session,
    *,
    actor: User,
    name: str,
    opportunity_id: uuid.UUID | None = None,
    contract_value: float | None = None,
    product_cost: float | None = None,
    freight_cost: float | None = None,
    other_costs: float | None = None,
    financing_cost: float | None = None,
    financing_amount: float | None = None,
    supplier_ids: list[uuid.UUID] | None = None,
    program_ids: list[uuid.UUID] | None = None,
    notes: str | None = None,
    assumption_label: str = "estimated",
) -> FinancingArrangement:
    scenario = calculate_scenario(
        contract_revenue=contract_value,
        product_cost=product_cost,
        freight=freight_cost,
        other_costs=other_costs,
        financing_cost=financing_cost,
        financing_amount=financing_amount,
        assumption_label=assumption_label,
    )
    # Build evaluation from linked programs/suppliers
    reasons: list[str] = []
    classification = "more_information_needed"
    margin = scenario.get("gross_margin_pct")
    for pid in program_ids or []:
        prog = db.get(FinancingProgram, pid)
        if not prog:
            continue
        terms = dict(prog.terms or {})
        terms["financing_type"] = prog.financing_type
        ev = evaluate_program_for_m3(
            terms,
            contract_amount=contract_value,
            gross_margin_pct=margin,
            needs_pre_delivery_funding=True,
        )
        reasons.extend([f"{prog.name}: {r}" for r in ev["reasons"][:4]])
        classification = ev["classification"]
    for sid in supplier_ids or []:
        sup = db.get(Supplier, sid)
        if not sup:
            continue
        sev = evaluate_supplier_credit_path(
            {
                "personal_guarantee_required": sup.personal_guarantee_required,
                "personal_credit_required": sup.personal_credit_required,
                "accepts_lender_direct_pay": getattr(sup, "accepts_lender_direct_pay", "unknown"),
                "net30_available": sup.net30_available,
                "net45_available": sup.net45_available,
                "net60_available": sup.net60_available,
            }
        )
        reasons.extend([f"{sup.name}: {r}" for r in sev["reasons"][:3]])
        if sev["classification"] == "blocked" and classification != "blocked":
            # Supplier credit blocked doesn't kill lender-pay path
            reasons.append(f"{sup.name}: supplier-credit path blocked; lender-pay may still apply.")

    arr = FinancingArrangement(
        name=(name or "").strip() or "Untitled arrangement",
        opportunity_id=opportunity_id,
        contract_value=contract_value,
        product_cost=product_cost,
        freight_cost=freight_cost,
        other_costs=other_costs,
        financing_cost=financing_cost,
        financing_amount=financing_amount,
        scenario=scenario,
        classification=classification,
        classification_reasons=reasons,
        assumption_label=assumption_label,
        owner_decision="proposed",
        approval_status="draft",
        notes=notes,
        created_by=actor.id,
        updated_by=actor.id,
    )
    db.add(arr)
    db.flush()
    for sid in supplier_ids or []:
        db.add(FinancingArrangementParty(arrangement_id=arr.id, role="supplier", org_id=sid))
    for pid in program_ids or []:
        prog = db.get(FinancingProgram, pid)
        db.add(
            FinancingArrangementParty(
                arrangement_id=arr.id,
                role="lender_program",
                org_id=prog.provider_id if prog else None,
                program_id=pid,
            )
        )
    record_audit(
        db,
        action="ops.arrangement_create",
        entity_type="financing_arrangement",
        entity_id=str(arr.id),
        actor_user_id=actor.id,
        actor_label=actor.email,
        after={"name": arr.name, "classification": classification},
    )
    db.commit()
    db.refresh(arr)
    return arr


def owner_decide_arrangement(
    db: Session,
    *,
    arrangement: FinancingArrangement,
    actor: User,
    decision: str,
) -> FinancingArrangement:
    if decision not in {"approved_for_use", "rejected", "pending", "proposed", "withdrawn"}:
        raise ValueError("invalid_decision")
    arrangement.owner_decision = decision
    arrangement.updated_by = actor.id
    if decision == "approved_for_use":
        arrangement.approval_status = "approved"
        arrangement.approved_by = actor.id
        arrangement.approved_at = datetime.now(timezone.utc)
    elif decision == "rejected":
        arrangement.approval_status = "rejected"
    db.add(arrangement)
    record_audit(
        db,
        action="ops.arrangement_owner_decision",
        entity_type="financing_arrangement",
        entity_id=str(arrangement.id),
        actor_user_id=actor.id,
        actor_label=actor.email,
        after={"owner_decision": decision},
    )
    db.commit()
    db.refresh(arrangement)
    return arrangement


def get_arrangement(db: Session, arrangement_id: uuid.UUID) -> FinancingArrangement | None:
    return (
        db.query(FinancingArrangement)
        .options(joinedload(FinancingArrangement.parties))
        .filter(FinancingArrangement.id == arrangement_id)
        .one_or_none()
    )
