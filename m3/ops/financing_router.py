"""Financing workspace routes — /ops/financing* and arrangement/match helpers."""

from __future__ import annotations

import uuid
from datetime import date
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, joinedload

from m3 import BUILD_ID
from m3.db import get_db
from m3.models import FinancingProgram, Opportunity, Supplier, User
from m3.ops import constants as C
from m3.ops import financing as fin
from m3.ops import financing_services as fsvc
from m3.ops import matching as match
from m3.ops import services as ops
from m3.security import has_perm, is_primary_owner
from m3.web.deps import current_user

BASE_DIR = Path(__file__).resolve().parents[2]
TEMPLATES = Jinja2Templates(directory=str(BASE_DIR / "m3" / "web" / "templates"))
router = APIRouter(prefix="/ops", tags=["sam-financing"])


def _login() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _redir(path: str, message: str | None = None, kind: str = "ok") -> RedirectResponse:
    if message:
        sep = "&" if "?" in path else "?"
        path = f"{path}{sep}flash={quote(message)}&flash_kind={kind}"
    return RedirectResponse(path, status_code=303)


def _with_tab(path: str, return_tab: str | None) -> str:
    tab = (return_tab or "").strip()
    if not tab:
        return path
    sep = "&" if "?" in path else "?"
    return f"{path}{sep}tab={quote(tab)}"


def _can_ops(user: User | None) -> bool:
    if not user:
        return False
    if user.role in {"owner", "supplier_manager"} or getattr(user, "is_primary_owner", False):
        return True
    return has_perm(user.role, user.extra_permissions, "ops.workspace")


def _can_approve(user: User | None) -> bool:
    if not user:
        return False
    if is_primary_owner(user) or user.role == "owner":
        return True
    return has_perm(user.role, user.extra_permissions, "financing.approve")


def _can_write_company_finance(user: User | None) -> bool:
    if not user:
        return False
    if is_primary_owner(user) or user.role == "owner":
        return True
    return has_perm(user.role, user.extra_permissions, "company_finance.write")


def _flash(request: Request):
    msg = (request.query_params.get("flash") or "").strip()
    if not msg:
        return None
    return {"message": msg, "kind": (request.query_params.get("flash_kind") or "ok")}


def _ctx(request: Request, user: User | None, ops_nav: str = "", **extra):
    return {
        "request": request,
        "user": user,
        "nav": "ops",
        "ops_nav": ops_nav,
        "flash": _flash(request),
        "build": BUILD_ID,
        "yn_options": C.YN_UNKNOWN,
        "org_kinds": C.ORG_KINDS,
        "financing_types": C.FINANCING_TYPES,
        "verification_statuses": C.VERIFICATION_STATUSES,
        "financing_questions": C.FINANCING_QUESTIONS,
        "supplier_questions": C.SUPPLIER_QUESTIONS,
        "owner_decisions": C.ARRANGEMENT_OWNER_DECISIONS,
        "can_approve": _can_approve(user),
        "can_write_company_finance": _can_write_company_finance(user),
        **extra,
    }


def _yn(raw: str | None) -> str:
    v = (raw or "unknown").strip().lower()
    return v if v in {"yes", "no", "unknown"} else "unknown"


def _f(raw: str | None) -> float | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


@router.get("/financing", response_class=HTMLResponse)
def financing_list(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login()
    if not _can_ops(user):
        return RedirectResponse("/", status_code=303)
    q = (request.query_params.get("q") or "").strip()
    items = fsvc.list_financing_orgs(db, q=q)
    # Attach program counts + quick eval
    rows = []
    for org in items:
        programs = db.query(FinancingProgram).filter_by(provider_id=org.id, record_status="active").all()
        evals = []
        for p in programs:
            terms = dict(p.terms or {})
            terms["financing_type"] = p.financing_type
            evals.append(fin.evaluate_program_for_m3(terms))
        rows.append({"org": org, "programs": programs, "evals": evals})
    return TEMPLATES.TemplateResponse(
        "ops/financing_list.html",
        _ctx(
            request,
            user,
            ops_nav="financing",
            rows=rows,
            q=q,
            capability=fsvc.build_financing_capability_profile(db),
        ),
    )


@router.get("/financing/new", response_class=HTMLResponse)
def financing_new_form(request: Request, user: User | None = Depends(current_user)):
    if not user:
        return _login()
    if not _can_ops(user):
        return _redir("/ops/financing", "Permission denied.", "err")
    return TEMPLATES.TemplateResponse(
        "ops/financing_form.html",
        _ctx(request, user, ops_nav="financing", form={}, duplicates=[]),
    )


@router.post("/financing/new")
def financing_create(
    request: Request,
    name: str = Form(...),
    website: str = Form(""),
    organization_kind: str = Form("financing"),
    company_description: str = Form(""),
    general_phone: str = Form(""),
    general_email: str = Form(""),
    business_address: str = Form(""),
    # First financing program (optional — add more later on the record)
    program_name: str = Form(""),
    financing_type: str = Form("other"),
    program_description: str = Form(""),
    personal_guarantee_required: str = Form("unknown"),
    personal_credit_check_required: str = Form("unknown"),
    personal_indemnity_required: str = Form("unknown"),
    upfront_owner_cash_required: str = Form("unknown"),
    owner_cash_collateral_required: str = Form("unknown"),
    startup_companies_accepted: str = Form("unknown"),
    direct_supplier_payment_supported: str = Form("unknown"),
    m3_application_approved: str = Form("unknown"),
    minimum_financing_amount: str = Form(""),
    maximum_financing_amount: str = Form(""),
    minimum_gross_margin_pct: str = Form(""),
    minimum_months_in_business: str = Form(""),
    minimum_annual_revenue: str = Form(""),
    # Primary contact (optional)
    contact_name: str = Form(""),
    contact_role: str = Form(""),
    contact_phone: str = Form(""),
    contact_email: str = Form(""),
    contact_preferred_method: str = Form(""),
    contact_notes: str = Form(""),
    force: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login()
    if not _can_ops(user):
        return _redir("/ops/financing", "Permission denied.", "err")
    form = {
        "name": name,
        "website": website,
        "organization_kind": organization_kind,
        "company_description": company_description,
        "general_phone": general_phone,
        "general_email": general_email,
        "business_address": business_address,
        "program_name": program_name,
        "financing_type": financing_type,
        "program_description": program_description,
        "personal_guarantee_required": personal_guarantee_required,
        "personal_credit_check_required": personal_credit_check_required,
        "personal_indemnity_required": personal_indemnity_required,
        "upfront_owner_cash_required": upfront_owner_cash_required,
        "owner_cash_collateral_required": owner_cash_collateral_required,
        "startup_companies_accepted": startup_companies_accepted,
        "direct_supplier_payment_supported": direct_supplier_payment_supported,
        "m3_application_approved": m3_application_approved,
        "minimum_financing_amount": minimum_financing_amount,
        "maximum_financing_amount": maximum_financing_amount,
        "minimum_gross_margin_pct": minimum_gross_margin_pct,
        "minimum_months_in_business": minimum_months_in_business,
        "minimum_annual_revenue": minimum_annual_revenue,
        "contact_name": contact_name,
        "contact_role": contact_role,
        "contact_phone": contact_phone,
        "contact_email": contact_email,
        "contact_preferred_method": contact_preferred_method,
        "contact_notes": contact_notes,
    }
    org, dups = fsvc.create_financing_org(
        db,
        actor=user,
        name=name,
        website=website or None,
        organization_kind=organization_kind,
        company_description=company_description or None,
        general_phone=general_phone or None,
        general_email=general_email or None,
        business_address=business_address or None,
        force=force == "1",
    )
    if dups and force != "1":
        return TEMPLATES.TemplateResponse(
            "ops/financing_form.html",
            _ctx(
                request,
                user,
                ops_nav="financing",
                form=form,
                duplicates=dups,
                flash={"message": "Possible duplicate — open existing or Create anyway.", "kind": "err"},
            ),
        )
    # Template sections beyond company basics — the same program terms and
    # contact fields the detail page edits later.
    program_terms = {
        "personal_guarantee_required": _yn(personal_guarantee_required),
        "personal_credit_check_required": _yn(personal_credit_check_required),
        "personal_indemnity_required": _yn(personal_indemnity_required),
        "upfront_owner_cash_required": _yn(upfront_owner_cash_required),
        "owner_cash_collateral_required": _yn(owner_cash_collateral_required),
        "startup_companies_accepted": _yn(startup_companies_accepted),
        "direct_supplier_payment_supported": _yn(direct_supplier_payment_supported),
        "m3_application_approved": _yn(m3_application_approved),
        "minimum_financing_amount": _f(minimum_financing_amount),
        "maximum_financing_amount": _f(maximum_financing_amount),
        "minimum_gross_margin_pct": _f(minimum_gross_margin_pct),
        "minimum_months_in_business": _f(minimum_months_in_business),
        "minimum_annual_revenue": _f(minimum_annual_revenue),
    }
    terms_touched = any(
        v not in ("unknown", None) for v in program_terms.values()
    )
    if program_name.strip() or program_description.strip() or terms_touched:
        prog = fsvc.add_program(
            db,
            provider=org,
            actor=user,
            name=program_name.strip() or "Primary financing program",
            financing_type=financing_type,
            description=program_description or None,
            terms=program_terms,
        )
        _ = prog
    if any(
        [
            contact_name.strip(),
            contact_role.strip(),
            contact_phone.strip(),
            contact_email.strip(),
            contact_notes.strip(),
        ]
    ):
        ops.add_contact(
            db,
            supplier=org,
            actor=user,
            name=contact_name,
            role=contact_role or None,
            phone=contact_phone or None,
            email=contact_email or None,
            preferred_method=contact_preferred_method or None,
            notes=contact_notes or None,
            is_primary=True,
        )
    return _redir(f"/ops/financing/{org.id}", f"Saved “{org.name}”.")


@router.get("/financing/{org_id}", response_class=HTMLResponse)
def financing_detail(
    org_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login()
    if not _can_ops(user):
        return RedirectResponse("/", status_code=303)
    org = (
        db.query(Supplier)
        .options(joinedload(Supplier.contacts), joinedload(Supplier.activities))
        .filter(Supplier.id == org_id)
        .one_or_none()
    )
    if not org:
        return _redir("/ops/financing", "Not found.", "err")
    programs = (
        db.query(FinancingProgram)
        .filter_by(provider_id=org.id)
        .order_by(FinancingProgram.created_at.desc())
        .all()
    )
    from m3.ops.company_profile import m3_profile

    profile = m3_profile(db)
    program_evals = []
    for p in programs:
        terms = dict(p.terms or {})
        terms["financing_type"] = p.financing_type
        ev = fin.evaluate_program_for_m3(
            terms,
            m3_months_in_business=profile.get("months_in_business"),
            m3_annual_revenue=profile.get("annual_revenue"),
        )
        program_evals.append({"program": p, "eval": ev, "blurb": fin.recommendation_blurb(ev, name=p.name)})
    activities = sorted(org.activities or [], key=lambda a: a.occurred_at or date.min, reverse=True)[:40]
    from m3.models import OpsChecklistAnswer

    answers = {
        a.question_key: a
        for a in db.query(OpsChecklistAnswer).filter_by(org_id=org.id, program_id=None).all()
    }
    return TEMPLATES.TemplateResponse(
        "ops/financing_detail.html",
        _ctx(
            request,
            user,
            ops_nav="financing",
            org=org,
            program_evals=program_evals,
            activities=activities,
            answers=answers,
            today=date.today(),
        ),
    )


@router.post("/financing/{org_id}/profile")
def financing_update_profile(
    org_id: uuid.UUID,
    name: str = Form(...),
    website: str = Form(""),
    organization_kind: str = Form("financing"),
    company_description: str = Form(""),
    general_phone: str = Form(""),
    general_email: str = Form(""),
    business_address: str = Form(""),
    relationship_status: str = Form("lead"),
    return_tab: str = Form("overview"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not _can_ops(user):
        return _login() if not user else _redir(f"/ops/financing/{org_id}", "Permission denied.", "err")
    org = db.get(Supplier, org_id)
    if not org:
        return _redir("/ops/financing", "Not found.", "err")
    ops.update_supplier_profile(
        db,
        supplier=org,
        actor=user,
        name=name,
        website=website,
        general_phone=general_phone,
        general_email=general_email,
        business_address=business_address,
        company_description=company_description,
        organization_kind=organization_kind,
        relationship_status=relationship_status,
    )
    return _redir(
        _with_tab(f"/ops/financing/{org_id}", return_tab or "overview"),
        "Company information saved. Edit anytime as things change.",
    )


@router.post("/financing/{org_id}/programs")
def financing_add_program(
    org_id: uuid.UUID,
    name: str = Form(...),
    financing_type: str = Form("other"),
    description: str = Form(""),
    return_tab: str = Form("programs"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not _can_ops(user):
        return _login() if not user else _redir("/ops/financing", "Permission denied.", "err")
    org = db.get(Supplier, org_id)
    if not org:
        return _redir("/ops/financing", "Not found.", "err")
    fsvc.add_program(db, provider=org, actor=user, name=name, financing_type=financing_type, description=description or None)
    return _redir(_with_tab(f"/ops/financing/{org_id}", return_tab or "programs"), "Program added.")


@router.post("/financing/{org_id}/programs/{program_id}/terms")
def financing_update_program_terms(
    org_id: uuid.UUID,
    program_id: uuid.UUID,
    personal_guarantee_required: str = Form("unknown"),
    personal_credit_check_required: str = Form("unknown"),
    personal_indemnity_required: str = Form("unknown"),
    upfront_owner_cash_required: str = Form("unknown"),
    owner_cash_collateral_required: str = Form("unknown"),
    startup_companies_accepted: str = Form("unknown"),
    direct_supplier_payment_supported: str = Form("unknown"),
    minimum_financing_amount: str = Form(""),
    maximum_financing_amount: str = Form(""),
    minimum_contract_value: str = Form(""),
    maximum_contract_value: str = Form(""),
    maximum_combined_exposure: str = Form(""),
    pct_fulfillment_costs_covered: str = Form(""),
    financing_fees: str = Form(""),
    maximum_duration_months: str = Form(""),
    multiple_simultaneous_allowed: str = Form("unknown"),
    supplier_payment_requirements: str = Form(""),
    supplier_credit_terms_compatible: str = Form("unknown"),
    eligible_buyer_types: str = Form(""),
    eligible_product_categories: str = Form(""),
    terms_source: str = Form(""),
    terms_confirmed_on: str = Form(""),
    minimum_gross_margin_pct: str = Form(""),
    minimum_months_in_business: str = Form(""),
    minimum_annual_revenue: str = Form(""),
    m3_application_approved: str = Form("unknown"),
    program_name: str = Form(""),
    financing_type: str = Form("other"),
    description: str = Form(""),
    return_tab: str = Form("requirements"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not _can_ops(user):
        return _login() if not user else _redir(f"/ops/financing/{org_id}", "Permission denied.", "err")
    prog = db.get(FinancingProgram, program_id)
    if not prog or prog.provider_id != org_id:
        return _redir(f"/ops/financing/{org_id}", "Program not found.", "err")
    fsvc.update_program_terms(
        db,
        program=prog,
        actor=user,
        name=program_name or None,
        financing_type=financing_type,
        description=description,
        terms_patch={
            "personal_guarantee_required": _yn(personal_guarantee_required),
            "personal_credit_check_required": _yn(personal_credit_check_required),
            "personal_indemnity_required": _yn(personal_indemnity_required),
            "upfront_owner_cash_required": _yn(upfront_owner_cash_required),
            "owner_cash_collateral_required": _yn(owner_cash_collateral_required),
            "startup_companies_accepted": _yn(startup_companies_accepted),
            "direct_supplier_payment_supported": _yn(direct_supplier_payment_supported),
            "minimum_financing_amount": _f(minimum_financing_amount),
            "maximum_financing_amount": _f(maximum_financing_amount),
            "minimum_contract_value": _f(minimum_contract_value),
            "maximum_contract_value": _f(maximum_contract_value),
            "maximum_combined_exposure": _f(maximum_combined_exposure),
            "pct_fulfillment_costs_covered": _f(pct_fulfillment_costs_covered),
            "financing_fees": financing_fees.strip() or None,
            "maximum_duration_months": _f(maximum_duration_months),
            "multiple_simultaneous_allowed": _yn(multiple_simultaneous_allowed),
            "supplier_payment_requirements": supplier_payment_requirements.strip() or None,
            "supplier_credit_terms_compatible": _yn(supplier_credit_terms_compatible),
            "eligible_buyer_types": eligible_buyer_types.strip() or None,
            "eligible_product_categories": eligible_product_categories.strip() or None,
            "verification": {
                "status": "confirmed" if (terms_source.strip() or terms_confirmed_on.strip()) else "unverified",
                "source": terms_source.strip() or None,
                "confirmed_on": terms_confirmed_on.strip() or None,
            },
            "minimum_gross_margin_pct": _f(minimum_gross_margin_pct),
            "minimum_months_in_business": _f(minimum_months_in_business),
            "minimum_annual_revenue": _f(minimum_annual_revenue),
            "m3_application_approved": _yn(m3_application_approved),
        },
    )
    return _redir(
        _with_tab(f"/ops/financing/{org_id}", return_tab or "requirements"),
        "Saved. Incomplete answers stay UNKNOWN — update anytime.",
    )


@router.post("/financing/{org_id}/checklist")
def financing_checklist(
    org_id: uuid.UUID,
    question_key: str = Form(...),
    status: str = Form("answered"),
    answer_text: str = Form(""),
    yn_value: str = Form("unknown"),
    verification_status: str = Form("unverified"),
    return_tab: str = Form("requirements"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not _can_ops(user):
        return _login() if not user else _redir(f"/ops/financing/{org_id}", "Permission denied.", "err")
    fsvc.upsert_checklist_answer(
        db,
        org_id=org_id,
        question_key=question_key,
        actor=user,
        status=status,
        answer_text=answer_text or None,
        yn_value=_yn(yn_value),
        verification_status=verification_status,
    )
    return _redir(
        _with_tab(f"/ops/financing/{org_id}", return_tab or "requirements"),
        "Saved. Skip anything you don't know yet.",
    )


@router.post("/financing/{org_id}/activity")
def financing_log_activity(
    org_id: uuid.UUID,
    summary: str = Form(""),
    activity_type: str = Form("financing"),
    subject: str = Form(""),
    outcome: str = Form(""),
    next_action: str = Form(""),
    verification_status: str = Form("reported_verbally"),
    follow_up_on: str = Form(""),
    schedule_followup: str = Form(""),
    followup_title: str = Form(""),
    return_tab: str = Form("notes"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not _can_ops(user):
        return _login() if not user else _redir(f"/ops/financing/{org_id}", "Permission denied.", "err")
    org = db.get(Supplier, org_id)
    if not org:
        return _redir("/ops/financing", "Not found.", "err")
    due = None
    if (follow_up_on or "").strip():
        try:
            due = date.fromisoformat(follow_up_on.strip())
        except ValueError:
            due = None
    act = ops.log_activity(
        db,
        supplier=org,
        actor=user,
        activity_type=activity_type if activity_type in {k for k, _ in C.ACTIVITY_TYPES} else "financing",
        summary=summary,
        outcome=outcome or None,
        next_action=next_action or None,
        commit=False,
    )
    act.subject = subject or None
    act.verification_status = verification_status or "unverified"
    act.follow_up_on = due
    db.add(act)
    db.commit()
    if schedule_followup in {"1", "on", "true", "yes"} and due:
        ops.create_task(
            db,
            actor=user,
            title=(followup_title or "").strip() or f"Follow-up: {org.name}",
            body=next_action or summary,
            due_on=due,
            category="financing_call",
            supplier_id=org.id,
        )
    elif schedule_followup in {"1", "on", "true", "yes"} and not due:
        pass
    return _redir(
        _with_tab(f"/ops/financing/{org_id}", return_tab or "notes"),
        "Saved. You can add more details anytime.",
    )


@router.get("/arrangements", response_class=HTMLResponse)
def arrangements_list(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login()
    if not _can_ops(user):
        return RedirectResponse("/", status_code=303)
    from m3.models import FinancingArrangement

    rows = (
        db.query(FinancingArrangement)
        .order_by(FinancingArrangement.updated_at.desc())
        .limit(100)
        .all()
    )
    return TEMPLATES.TemplateResponse(
        "ops/arrangements_list.html",
        _ctx(request, user, ops_nav="financing", rows=rows),
    )


@router.get("/arrangements/new", response_class=HTMLResponse)
def arrangement_new_form(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login()
    if not _can_ops(user):
        return _redir("/ops/arrangements", "Permission denied.", "err")
    suppliers = ops.search_suppliers(db, limit=300)
    lenders = fsvc.list_financing_orgs(db)
    programs = db.query(FinancingProgram).filter_by(record_status="active").all()
    opps = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing"]))
        .order_by(Opportunity.updated_at.desc())
        .limit(100)
        .all()
    )
    return TEMPLATES.TemplateResponse(
        "ops/arrangement_form.html",
        _ctx(
            request,
            user,
            ops_nav="financing",
            suppliers=suppliers,
            lenders=lenders,
            programs=programs,
            opportunities=opps,
            calc=None,
        ),
    )


@router.post("/arrangements/new")
def arrangement_create(
    name: str = Form(...),
    opportunity_id: str = Form(""),
    contract_value: str = Form(""),
    product_cost: str = Form(""),
    freight_cost: str = Form(""),
    other_costs: str = Form(""),
    financing_cost: str = Form(""),
    financing_amount: str = Form(""),
    assumption_label: str = Form("estimated"),
    notes: str = Form(""),
    supplier_ids: Annotated[list[str] | None, Form()] = None,
    program_ids: Annotated[list[str] | None, Form()] = None,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not _can_ops(user):
        return _login() if not user else _redir("/ops/arrangements", "Permission denied.", "err")
    oid = None
    if opportunity_id.strip():
        try:
            oid = uuid.UUID(opportunity_id.strip())
        except Exception:
            oid = None
    sids = []
    for r in supplier_ids or []:
        try:
            sids.append(uuid.UUID(r))
        except Exception:
            pass
    pids = []
    for r in program_ids or []:
        try:
            pids.append(uuid.UUID(r))
        except Exception:
            pass
    arr = fsvc.create_arrangement(
        db,
        actor=user,
        name=name,
        opportunity_id=oid,
        contract_value=_f(contract_value),
        product_cost=_f(product_cost),
        freight_cost=_f(freight_cost),
        other_costs=_f(other_costs),
        financing_cost=_f(financing_cost),
        financing_amount=_f(financing_amount),
        supplier_ids=sids,
        program_ids=pids,
        notes=notes or None,
        assumption_label=assumption_label or "estimated",
    )
    return _redir(f"/ops/arrangements/{arr.id}", "Arrangement saved as draft (not owner-approved).")


@router.get("/arrangements/{arrangement_id}", response_class=HTMLResponse)
def arrangement_detail(
    arrangement_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login()
    if not _can_ops(user):
        return RedirectResponse("/", status_code=303)
    arr = fsvc.get_arrangement(db, arrangement_id)
    if not arr:
        return _redir("/ops/arrangements", "Not found.", "err")
    return TEMPLATES.TemplateResponse(
        "ops/arrangement_detail.html",
        _ctx(request, user, ops_nav="financing", arr=arr),
    )


@router.post("/arrangements/{arrangement_id}/decide")
def arrangement_decide(
    arrangement_id: uuid.UUID,
    decision: str = Form(...),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login()
    if not _can_approve(user):
        return _redir(f"/ops/arrangements/{arrangement_id}", "Only the owner can approve financing for use.", "err")
    arr = fsvc.get_arrangement(db, arrangement_id)
    if not arr:
        return _redir("/ops/arrangements", "Not found.", "err")
    try:
        fsvc.owner_decide_arrangement(db, arrangement=arr, actor=user, decision=decision)
    except ValueError:
        return _redir(f"/ops/arrangements/{arrangement_id}", "Invalid decision.", "err")
    return _redir(f"/ops/arrangements/{arrangement_id}", f"Owner decision recorded: {decision}.")


@router.post("/arrangements/calculate")
def arrangement_calculate(
    request: Request,
    contract_value: str = Form(""),
    product_cost: str = Form(""),
    freight_cost: str = Form(""),
    other_costs: str = Form(""),
    financing_cost: str = Form(""),
    financing_amount: str = Form(""),
    assumption_label: str = Form("illustrative"),
    user: User | None = Depends(current_user),
    db: Session = Depends(get_db),
):
    if not user or not _can_ops(user):
        return _login() if not user else _redir("/ops/arrangements", "Permission denied.", "err")
    calc = fin.calculate_scenario(
        contract_revenue=_f(contract_value),
        product_cost=_f(product_cost),
        freight=_f(freight_cost),
        other_costs=_f(other_costs),
        financing_cost=_f(financing_cost),
        financing_amount=_f(financing_amount),
        assumption_label=assumption_label or "illustrative",
    )
    suppliers = ops.search_suppliers(db, limit=300)
    lenders = fsvc.list_financing_orgs(db)
    programs = db.query(FinancingProgram).filter_by(record_status="active").all()
    opps = db.query(Opportunity).filter(Opportunity.status.in_(["saved", "pursuing"])).limit(100).all()
    return TEMPLATES.TemplateResponse(
        "ops/arrangement_form.html",
        _ctx(
            request,
            user,
            ops_nav="financing",
            suppliers=suppliers,
            lenders=lenders,
            programs=programs,
            opportunities=opps,
            calc=calc,
            form={
                "contract_value": contract_value,
                "product_cost": product_cost,
                "freight_cost": freight_cost,
                "other_costs": other_costs,
                "financing_cost": financing_cost,
                "financing_amount": financing_amount,
                "assumption_label": assumption_label,
            },
        ),
    )


@router.get("/fulfillment", response_class=HTMLResponse)
def fulfillment_explorer(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """Ops dashboard entry: search opportunities and open the same fulfillment analysis."""
    if not user:
        return _login()
    if not _can_ops(user):
        return RedirectResponse("/", status_code=303)
    from m3.ops.fulfillment import fulfillment_workspace

    q = (request.query_params.get("q") or "").strip()
    filter_key = (request.query_params.get("filter") or "").strip()
    min_value = (request.query_params.get("min_value") or "").strip()
    max_value = (request.query_params.get("max_value") or "").strip()
    workspace = fulfillment_workspace(
        db,
        q=q,
        filter_key=filter_key,
        min_value=min_value or None,
        max_value=max_value or None,
    )
    return TEMPLATES.TemplateResponse(
        "ops/fulfillment_explorer.html",
        _ctx(request, user, ops_nav="fulfillment", workspace=workspace),
    )


@router.get("/company-profile", response_class=HTMLResponse)
def company_profile_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login()
    if not _can_ops(user) and not has_perm(user.role, user.extra_permissions, "company_finance.read"):
        return RedirectResponse("/", status_code=303)
    from m3.ops import company_profile as cprof

    profile = cprof.m3_profile(db)
    audits = cprof.recent_finance_audits(db, limit=15)
    return TEMPLATES.TemplateResponse(
        "ops/company_profile.html",
        _ctx(request, user, ops_nav="company", profile=profile, audits=audits),
    )


@router.post("/company-profile")
def company_profile_save(
    request: Request,
    formation_date: str = Form(""),
    trailing_12_month_revenue: str = Form(""),
    calendar_year_revenue: str = Form(""),
    calendar_year: str = Form(""),
    revenue_notes: str = Form(""),
    legal_name: str = Form("M3 Supply LLC"),
    state: str = Form("NE"),
    cage_code: str = Form(""),
    uei: str = Form(""),
    sam_registration_status: str = Form(""),
    sam_expiration_date: str = Form(""),
    dibbs_registration_status: str = Form(""),
    piee_registration_status: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login()
    if not _can_write_company_finance(user):
        return _redir("/ops/company-profile", "Only the owner can edit official financial data.", "err")
    from datetime import date as date_cls

    from m3.ops import company_profile as cprof

    def _parse_date(raw: str):
        raw = (raw or "").strip()
        if not raw:
            return None
        try:
            return date_cls.fromisoformat(raw[:10])
        except ValueError:
            return None

    def _parse_year(raw: str):
        raw = (raw or "").strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    cprof.update_profile(
        db,
        actor=user,
        formation_date=_parse_date(formation_date),
        trailing_12_month_revenue=_f(trailing_12_month_revenue),
        calendar_year_revenue=_f(calendar_year_revenue),
        calendar_year=_parse_year(calendar_year),
        revenue_notes=revenue_notes,
        legal_name=legal_name,
        state=state,
        cage_code=cage_code,
        uei=uei,
        sam_registration_status=sam_registration_status,
        sam_expiration_date=_parse_date(sam_expiration_date),
        dibbs_registration_status=dibbs_registration_status,
        piee_registration_status=piee_registration_status,
    )
    return _redir("/ops/company-profile", "Company financial profile updated.")


@router.get("/opportunities/{opportunity_id}/fulfillment", response_class=HTMLResponse)
def opportunity_fulfillment(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """Opportunity → suppliers + financing options (two-way strategy view)."""
    if not user:
        return _login()
    if not _can_ops(user) and not has_perm(user.role, user.extra_permissions, "opportunities.read"):
        return RedirectResponse("/", status_code=303)
    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return _redir("/ops/fulfillment", "Opportunity not found.", "err")
    from m3.ops.fulfillment import build_fulfillment_brief

    brief = build_fulfillment_brief(db, opp)
    suppliers = (
        db.query(Supplier)
        .filter(Supplier.organization_kind.in_(["supplier", "both"]), Supplier.record_status == "active")
        .order_by(Supplier.name)
        .limit(80)
        .all()
    )
    # Link to bid package workspace from fulfillment analysis
    return TEMPLATES.TemplateResponse(
        "ops/opportunity_fulfillment.html",
        _ctx(
            request,
            user,
            ops_nav="fulfillment",
            brief=brief,
            opportunity=opp,
            cost_suppliers=suppliers,
        ),
    )


@router.post("/opportunities/{opportunity_id}/cost-estimate")
def opportunity_cost_estimate_save(
    opportunity_id: uuid.UUID,
    classification: str = Form("draft_estimate"),
    unit_cost: str = Form(""),
    quantity: str = Form(""),
    product_cost: str = Form(""),
    freight_cost: str = Form(""),
    other_costs: str = Form(""),
    supplier_org_id: str = Form(""),
    quote_date: str = Form(""),
    quote_valid_until: str = Form(""),
    source_notes: str = Form(""),
    documentation_ref: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login()
    if not _can_ops(user):
        return _redir(f"/ops/opportunities/{opportunity_id}/fulfillment", "Permission denied.", "err")
    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return _redir("/ops/fulfillment", "Opportunity not found.", "err")
    from datetime import date as date_cls

    from m3.ops import cost_estimates as cest

    def _d(raw: str):
        raw = (raw or "").strip()
        if not raw:
            return None
        try:
            return date_cls.fromisoformat(raw[:10])
        except ValueError:
            return None

    sid = None
    if (supplier_org_id or "").strip():
        try:
            sid = uuid.UUID(supplier_org_id.strip())
        except Exception:
            sid = None

    cest.save_estimate(
        db,
        opportunity_id=opportunity_id,
        actor=user,
        classification=classification,
        unit_cost=_f(unit_cost),
        quantity=_f(quantity),
        product_cost=_f(product_cost),
        freight_cost=_f(freight_cost),
        other_costs=_f(other_costs),
        supplier_org_id=sid,
        quote_date=_d(quote_date),
        quote_valid_until=_d(quote_valid_until),
        source_notes=source_notes,
        documentation_ref=documentation_ref,
    )
    label = "Draft estimate saved (UNCONFIRMED)."
    if classification == "supplier_quoted":
        label = "Supplier quote recorded (not yet confirmed cost)."
    elif classification == "confirmed_cost":
        label = "Confirmed cost saved."
    return _redir(f"/ops/opportunities/{opportunity_id}/fulfillment", label)


@router.get("/financing/{org_id}/match", response_class=HTMLResponse)
def financing_match_opportunities(
    org_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """Lender/supplier relationship → which open opportunities may now be approachable."""
    if not user:
        return _login()
    if not _can_ops(user):
        return RedirectResponse("/", status_code=303)
    org = (
        db.query(Supplier)
        .options(joinedload(Supplier.category_links))
        .filter(Supplier.id == org_id)
        .one_or_none()
    )
    if not org:
        return _redir("/ops/financing", "Not found.", "err")
    # Reuse matcher; financing orgs often match via description keywords / linked categories
    matches = match.match_opportunities_for_supplier(db, org)
    programs = db.query(FinancingProgram).filter_by(provider_id=org.id, record_status="active").all()
    from m3.ops.company_profile import m3_profile
    from m3.ops import financing as finmod

    profile = m3_profile(db)
    program_cards = []
    for p in programs:
        terms = dict(p.terms or {})
        terms["financing_type"] = p.financing_type
        ev = finmod.evaluate_program_for_m3(
            terms,
            m3_months_in_business=profile.get("months_in_business"),
            m3_annual_revenue=profile.get("annual_revenue"),
        )
        program_cards.append({"program": p, "eval": ev, "blurb": finmod.recommendation_blurb(ev, name=p.name)})
    return TEMPLATES.TemplateResponse(
        "ops/financing_matches.html",
        _ctx(
            request,
            user,
            ops_nav="financing",
            org=org,
            matches=matches,
            program_cards=program_cards,
        ),
    )


@router.get("/suppliers/{supplier_id}/match", response_class=HTMLResponse)
def supplier_match_opportunities(
    supplier_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login()
    if not _can_ops(user):
        return RedirectResponse("/", status_code=303)
    supplier = (
        db.query(Supplier)
        .options(joinedload(Supplier.category_links))
        .filter(Supplier.id == supplier_id)
        .one_or_none()
    )
    if not supplier:
        return _redir("/ops/suppliers", "Not found.", "err")
    matches = match.match_opportunities_for_supplier(db, supplier)
    return TEMPLATES.TemplateResponse(
        "ops/supplier_matches.html",
        _ctx(request, user, ops_nav="suppliers", supplier=supplier, matches=matches),
    )


@router.post("/suppliers/{supplier_id}/link-opportunity")
def supplier_link_opportunity(
    supplier_id: uuid.UUID,
    opportunity_id: str = Form(...),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not _can_ops(user):
        return _login() if not user else _redir(f"/ops/suppliers/{supplier_id}", "Permission denied.", "err")
    try:
        oid = uuid.UUID(opportunity_id.strip())
    except Exception:
        return _redir(f"/ops/suppliers/{supplier_id}/match", "Invalid opportunity.", "err")
    match.link_org_to_opportunity(
        db,
        opportunity_id=oid,
        org_id=supplier_id,
        link_role="supplier",
        actor_id=user.id,
        notes=notes or None,
    )
    return _redir(f"/ops/suppliers/{supplier_id}/match", "Opportunity linked.")


@router.get("/opportunities/{opportunity_id}/bid-package", response_class=HTMLResponse)
def bid_package_page(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """Assemble / review versioned bid package — never auto-submits."""
    if not user:
        return _login()
    if not _can_ops(user):
        return RedirectResponse("/", status_code=303)
    opp = db.query(Opportunity).filter(Opportunity.id == opportunity_id).one_or_none()
    if not opp:
        return _redir("/ops/fulfillment", "Opportunity not found.", "err")
    from m3.models import BidPackage, BidPackageVersion
    from m3.ops import bid_packages as bp

    pkg = (
        db.query(BidPackage)
        .filter(BidPackage.opportunity_id == opp.id)
        .order_by(BidPackage.created_at.desc())
        .first()
    )
    versions = []
    if pkg:
        versions = (
            db.query(BidPackageVersion)
            .filter(BidPackageVersion.package_id == pkg.id)
            .order_by(BidPackageVersion.version.desc())
            .all()
        )
    preview = bp.assemble_snapshot(
        db,
        opportunity=opp,
        proposed_bid_value=opp.proposed_bid_value,
        solicitation_complete=False,
        financing_confirmed=False,
    )
    return TEMPLATES.TemplateResponse(
        "ops/bid_package.html",
        _ctx(
            request,
            user,
            ops_nav="fulfillment",
            opportunity=opp,
            package=pkg,
            versions=versions,
            preview=preview,
        ),
    )


@router.post("/opportunities/{opportunity_id}/bid-package")
def bid_package_create(
    opportunity_id: uuid.UUID,
    proposed_bid_value: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not _can_ops(user):
        return _login() if not user else _redir("/ops/fulfillment", "Permission denied.", "err")
    opp = db.query(Opportunity).filter(Opportunity.id == opportunity_id).one_or_none()
    if not opp:
        return _redir("/ops/fulfillment", "Opportunity not found.", "err")
    from m3.ops import bid_packages as bp

    result = bp.create_or_version_package(
        db,
        opportunity=opp,
        actor=user,
        proposed_bid_value=_f(proposed_bid_value) or opp.proposed_bid_value,
        solicitation_complete=False,
        financing_confirmed=False,
    )
    label = result.get("completeness_label") or "needs_manual_completion"
    return _redir(
        f"/ops/opportunities/{opportunity_id}/bid-package",
        f"Bid package v{result.get('version')} saved ({label}). Not submitted.",
    )


@router.post("/bid-packages/{package_id}/versions/{version}/approve")
def bid_package_approve(
    package_id: uuid.UUID,
    version: int,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not _can_approve(user):
        return _login() if not user else _redir("/ops/fulfillment", "Owner approval required.", "err")
    from m3.ops import bid_packages as bp

    result = bp.mark_owner_approved(db, package_id=package_id, version=version, actor=user)
    if not result.get("ok"):
        return _redir("/ops/fulfillment", result.get("error") or "Approve failed.", "err")
    return _redir(
        "/ops/fulfillment",
        "Owner approved package version. You must still sign and submit externally.",
    )
