"""Sam Operations FastAPI routes — /ops/* workspace."""

from __future__ import annotations

import uuid
from datetime import date
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, joinedload

from m3 import BUILD_ID
from m3.db import get_db
from m3.models import (
    CatalogProduct,
    CatalogUpload,
    Supplier,
    SupplierActivity,
    SupplierApplication,
    SupplierCategory,
    SupplierCategoryLink,
    SupplierContact,
    Task,
    User,
)
from m3.ops import constants as C
from m3.ops import guides as guides_mod
from m3.ops import services as ops
from m3.security import has_perm
from m3.services import catalog_max_bytes
from m3.web.deps import current_user

BASE_DIR = Path(__file__).resolve().parents[2]
TEMPLATES = Jinja2Templates(directory=str(BASE_DIR / "m3" / "web" / "templates"))

router = APIRouter(prefix="/ops", tags=["sam-operations"])


def _login_redirect() -> RedirectResponse:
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
    return has_perm(user.role, user.extra_permissions, "ops.workspace") or has_perm(
        user.role, user.extra_permissions, "suppliers.write"
    )


def _can_read_ops(user: User | None) -> bool:
    if not user:
        return False
    if _can_ops(user):
        return True
    return has_perm(user.role, user.extra_permissions, "suppliers.read")


def _flash_from_query(request: Request) -> dict | None:
    msg = (request.query_params.get("flash") or "").strip()
    if not msg:
        return None
    kind = (request.query_params.get("flash_kind") or "ok").strip() or "ok"
    return {"message": msg, "kind": kind}


def _pipeline_ctx(db: Session | None, ops_nav: str) -> dict:
    """Shared Opportunities stage rail for quote/underwriting/lender pages."""
    try:
        from m3.db import SessionLocal
        from m3.research.workflow import (
            STAGE_AWAITING_LENDER,
            STAGE_READY_FOR_FINANCING,
            STAGE_READY_FOR_QUOTE,
            tab_counts,
            ui_pipeline_tabs,
        )

        own_session = False
        if db is None:
            db = SessionLocal()
            own_session = True
        try:
            counts = tab_counts(db)
        finally:
            if own_session:
                db.close()
        active = {
            "quote_ready": STAGE_READY_FOR_QUOTE,
            "underwriting": STAGE_READY_FOR_FINANCING,
            "finance_review": STAGE_READY_FOR_FINANCING,
            "awaiting_lender": STAGE_AWAITING_LENDER,
            "bid_followups": STAGE_READY_FOR_QUOTE,
        }.get(ops_nav, STAGE_READY_FOR_QUOTE)
        return {
            "pipeline_tabs": ui_pipeline_tabs(counts),
            "pipeline_active": active,
        }
    except Exception:
        return {}


def _ctx(request: Request, user: User | None, ops_nav: str = "", db: Session | None = None, **extra):
    flash = _flash_from_query(request) or getattr(request, "session_flash", None)
    pipe = {}
    if ops_nav in {
        "quote_ready",
        "underwriting",
        "finance_review",
        "awaiting_lender",
        "bid_followups",
    }:
        pipe = _pipeline_ctx(db, ops_nav)
    return {
        "request": request,
        "user": user,
        "nav": "ops" if user and user.role == "supplier_manager" else "opportunities",
        "ops_nav": ops_nav,
        "flash": flash,
        "build": BUILD_ID,
        "app_statuses": C.APPLICATION_STATUSES,
        "task_categories": C.TASK_CATEGORIES,
        "activity_types": C.ACTIVITY_TYPES,
        "yn_options": C.YN_UNKNOWN,
        "doc_keys": C.DOC_CHECKLIST_KEYS,
        "catalog_max_bytes": catalog_max_bytes(),
        **pipe,
        **extra,
    }


def _parse_date(raw: str | None) -> date | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _parse_uuid_list(values: list[str] | None) -> list[uuid.UUID]:
    out: list[uuid.UUID] = []
    for r in values or []:
        try:
            out.append(uuid.UUID(str(r)))
        except Exception:
            continue
    return out


def _yn(raw: str | None) -> str:
    v = (raw or "unknown").strip().lower()
    return v if v in {"yes", "no", "unknown"} else "unknown"


def _get_supplier(db: Session, supplier_id: uuid.UUID) -> Supplier | None:
    return (
        db.query(Supplier)
        .options(
            joinedload(Supplier.contacts),
            joinedload(Supplier.category_links).joinedload(SupplierCategoryLink.category),
            joinedload(Supplier.applications),
            joinedload(Supplier.activities),
        )
        .filter(Supplier.id == supplier_id)
        .one_or_none()
    )


# ── Dashboard ──────────────────────────────────────────────────────────────


@router.get("/guides", response_class=HTMLResponse)
def ops_guides(request: Request, user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return RedirectResponse("/", status_code=303)
    return TEMPLATES.TemplateResponse(
        "ops/guides.html",
        _ctx(request, user, ops_nav="guides", guides=guides_mod.get_guides()),
    )


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def ops_dashboard(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return RedirectResponse("/", status_code=303)
    stats = ops.dashboard_stats(db, user=user)
    tasks = ops.priority_tasks(db, user=user, limit=30)
    activities = ops.recent_activities(db, limit=20)
    sup_ids = [t.supplier_id for t in tasks if t.supplier_id]
    suppliers = {}
    if sup_ids:
        suppliers = {s.id: s for s in db.query(Supplier).filter(Supplier.id.in_(sup_ids)).all()}
    return TEMPLATES.TemplateResponse(
        "ops/dashboard.html",
        _ctx(
            request,
            user,
            ops_nav="dashboard",
            stats=stats,
            tasks=tasks,
            activities=activities,
            suppliers=suppliers,
            gov_changes=stats.get("gov_changes") or [],
            pursuit_candidates=stats.get("pursuit_candidates") or [],
            manual_actions=stats.get("manual_actions") or [],
            today=date.today(),
        ),
    )


# ── Suppliers ──────────────────────────────────────────────────────────────


@router.get("/suppliers", response_class=HTMLResponse)
def ops_suppliers_list(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return RedirectResponse("/", status_code=303)
    q = (request.query_params.get("q") or "").strip()
    status = (request.query_params.get("status") or "").strip() or None
    filter_mode = (request.query_params.get("filter") or "").strip().lower()
    filter_new = filter_mode == "new"
    cat_raw = (request.query_params.get("category") or "").strip()
    category_id = None
    if cat_raw:
        try:
            category_id = uuid.UUID(cat_raw)
        except Exception:
            category_id = None
    items = ops.search_suppliers(
        db,
        q=q,
        status=None if filter_new else status,
        category_id=category_id,
        filter_new=filter_new,
        limit=150 if filter_new else 100,
    )
    from sqlalchemy import func as sa_func

    catalog_stats: dict = {}
    if items:
        ids = [s.id for s in items]
        for sid, n in (
            db.query(CatalogUpload.supplier_id, sa_func.count(CatalogUpload.id))
            .filter(CatalogUpload.supplier_id.in_(ids))
            .group_by(CatalogUpload.supplier_id)
            .all()
        ):
            catalog_stats.setdefault(sid, {"uploads": 0, "products": 0})["uploads"] = int(n)
        for sid, n in (
            db.query(CatalogProduct.supplier_id, sa_func.count(CatalogProduct.id))
            .filter(CatalogProduct.supplier_id.in_(ids))
            .group_by(CatalogProduct.supplier_id)
            .all()
        ):
            catalog_stats.setdefault(sid, {"uploads": 0, "products": 0})["products"] = int(n)
    ctx = _ctx(
        request,
        user,
        ops_nav="suppliers",
        items=items,
        q=q,
        status="" if filter_new else (status or ""),
        category_id=str(category_id) if category_id else "",
        categories=ops.list_active_categories(db),
        catalog_stats=catalog_stats,
        filter_new=filter_new,
    )
    if filter_new and user.role == "supplier_manager":
        ctx["nav"] = "sam_new_suppliers"
    return TEMPLATES.TemplateResponse("ops/suppliers_list.html", ctx)


@router.get("/suppliers/new", response_class=HTMLResponse)
def ops_supplier_new_form(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops", "You do not have permission to add suppliers.", "err")
    return TEMPLATES.TemplateResponse(
        "ops/supplier_form.html",
        _ctx(
            request,
            user,
            ops_nav="suppliers",
            categories=ops.list_active_categories(db),
            duplicates=[],
            form={},
            mode="new",
        ),
    )


@router.post("/suppliers/new")
def ops_supplier_create(
    request: Request,
    name: str = Form(...),
    website: str = Form(""),
    general_phone: str = Form(""),
    general_email: str = Form(""),
    business_address: str = Form(""),
    geo_coverage: str = Form(""),
    brands: str = Form(""),
    internal_notes: str = Form(""),
    relationship_status: str = Form("lead"),
    # Primary contact (optional — fill what you know)
    contact_name: str = Form(""),
    contact_role: str = Form(""),
    contact_phone: str = Form(""),
    contact_email: str = Form(""),
    contact_preferred_method: str = Form(""),
    contact_notes: str = Form(""),
    # Credit & payment terms (optional — Unknown stays Unknown)
    net30_available: str = Form("unknown"),
    net45_available: str = Form("unknown"),
    net60_available: str = Form("unknown"),
    willing_to_reconsider: str = Form("unknown"),
    gov_reseller_pricing: str = Form("unknown"),
    dropship_capability: str = Form("unknown"),
    blind_shipping: str = Form("unknown"),
    gpc_accepted: str = Form("unknown"),
    personal_guarantee_required: str = Form("unknown"),
    personal_credit_required: str = Form("unknown"),
    accepts_lender_direct_pay: str = Form("unknown"),
    accepts_factoring_remit: str = Form("unknown"),
    ship_after_lender_pay: str = Form("unknown"),
    payment_terms: str = Form(""),
    approved_credit_limit: str = Form(""),
    minimum_order: str = Form(""),
    freight_arrangements: str = Form(""),
    lead_time_notes: str = Form(""),
    return_policy: str = Form(""),
    restocking_fees: str = Form(""),
    denial_reason: str = Form(""),
    terms_last_verified_on: str = Form(""),
    catalog_url: str = Form(""),
    catalog_login_required: str = Form(""),
    catalog_username: str = Form(""),
    catalog_password: str = Form(""),
    force: str = Form(""),
    docs_checked: Annotated[list[str] | None, Form()] = None,
    category_ids: Annotated[list[str] | None, Form()] = None,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops", "Permission denied.", "err")
    brand_list = [b.strip() for b in brands.split(",") if b.strip()]
    cats = _parse_uuid_list(category_ids or [])
    form_data = {
        "name": name,
        "website": website,
        "general_phone": general_phone,
        "general_email": general_email,
        "business_address": business_address,
        "geo_coverage": geo_coverage,
        "brands": brands,
        "internal_notes": internal_notes,
        "relationship_status": relationship_status,
        "contact_name": contact_name,
        "contact_role": contact_role,
        "contact_phone": contact_phone,
        "contact_email": contact_email,
        "contact_preferred_method": contact_preferred_method,
        "contact_notes": contact_notes,
        "net30_available": net30_available,
        "net45_available": net45_available,
        "net60_available": net60_available,
        "willing_to_reconsider": willing_to_reconsider,
        "gov_reseller_pricing": gov_reseller_pricing,
        "dropship_capability": dropship_capability,
        "blind_shipping": blind_shipping,
        "gpc_accepted": gpc_accepted,
        "personal_guarantee_required": personal_guarantee_required,
        "personal_credit_required": personal_credit_required,
        "accepts_lender_direct_pay": accepts_lender_direct_pay,
        "accepts_factoring_remit": accepts_factoring_remit,
        "ship_after_lender_pay": ship_after_lender_pay,
        "payment_terms": payment_terms,
        "approved_credit_limit": approved_credit_limit,
        "minimum_order": minimum_order,
        "freight_arrangements": freight_arrangements,
        "lead_time_notes": lead_time_notes,
        "return_policy": return_policy,
        "restocking_fees": restocking_fees,
        "denial_reason": denial_reason,
        "terms_last_verified_on": terms_last_verified_on,
        "catalog_url": catalog_url,
        "catalog_login_required": catalog_login_required,
        "catalog_username": catalog_username,
    }
    try:
        sup, dups = ops.create_supplier(
            db,
            actor=user,
            name=name,
            website=website or None,
            general_phone=general_phone or None,
            general_email=general_email or None,
            business_address=business_address or None,
            geo_coverage=geo_coverage or None,
            brands=brand_list,
            internal_notes=internal_notes or None,
            category_ids=cats or None,
            force=force == "1",
            catalog_url=catalog_url or None,
            catalog_login_required=(catalog_login_required == "1"),
            catalog_username=catalog_username or None,
            catalog_password=catalog_password or None,
        )
    except ValueError as exc:
        return TEMPLATES.TemplateResponse(
            "ops/supplier_form.html",
            _ctx(
                request,
                user,
                ops_nav="suppliers",
                categories=ops.list_active_categories(db),
                duplicates=[],
                form=form_data,
                mode="new",
                flash={"message": f"Could not create supplier: {exc}", "kind": "err"},
            ),
            status_code=400,
        )
    if dups and force != "1":
        return TEMPLATES.TemplateResponse(
            "ops/supplier_form.html",
            _ctx(
                request,
                user,
                ops_nav="suppliers",
                categories=ops.list_active_categories(db),
                duplicates=dups,
                form=form_data,
                mode="new",
                flash={
                    "message": "Possible duplicate found. Open an existing supplier, or confirm Create Anyway.",
                    "kind": "err",
                },
            ),
        )
    # Template sections beyond company basics — same fields as the detail
    # page, saved now and editable later exactly the same way.
    if relationship_status and relationship_status != (sup.relationship_status or "lead"):
        ops.update_supplier_profile(
            db, supplier=sup, actor=user, relationship_status=relationship_status
        )
    checked = set(docs_checked or [])
    ops.update_supplier_terms(
        db,
        supplier=sup,
        actor=user,
        fields={
            "net30_available": _yn(net30_available),
            "net45_available": _yn(net45_available),
            "net60_available": _yn(net60_available),
            "willing_to_reconsider": _yn(willing_to_reconsider),
            "gov_reseller_pricing": _yn(gov_reseller_pricing),
            "dropship_capability": _yn(dropship_capability),
            "blind_shipping": _yn(blind_shipping),
            "gpc_accepted": _yn(gpc_accepted),
            "personal_guarantee_required": _yn(personal_guarantee_required),
            "personal_credit_required": _yn(personal_credit_required),
            "accepts_lender_direct_pay": _yn(accepts_lender_direct_pay),
            "accepts_factoring_remit": _yn(accepts_factoring_remit),
            "ship_after_lender_pay": _yn(ship_after_lender_pay),
            "payment_terms": payment_terms,
            "approved_credit_limit": approved_credit_limit,
            "minimum_order": minimum_order,
            "freight_arrangements": freight_arrangements,
            "lead_time_notes": lead_time_notes,
            "return_policy": return_policy,
            "restocking_fees": restocking_fees,
            "denial_reason": denial_reason,
            "terms_last_verified_on": _parse_date(terms_last_verified_on),
            "docs_checklist": {key: (key in checked) for key, _ in C.DOC_CHECKLIST_KEYS},
        },
    )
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
            supplier=sup,
            actor=user,
            name=contact_name,
            role=contact_role or None,
            phone=contact_phone or None,
            email=contact_email or None,
            preferred_method=contact_preferred_method or None,
            notes=contact_notes or None,
            is_primary=True,
        )
    return _redir(f"/ops/suppliers/{sup.id}", f"Supplier “{sup.name}” saved.")


@router.get("/suppliers/{supplier_id}", response_class=HTMLResponse)
def ops_supplier_detail(
    supplier_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return RedirectResponse("/", status_code=303)
    supplier = _get_supplier(db, supplier_id)
    if not supplier:
        return _redir("/ops/suppliers", "Supplier not found.", "err")
    app = ops.ensure_current_application(db, supplier=supplier, actor=user)
    db.commit()
    activities = (
        db.query(SupplierActivity)
        .filter_by(supplier_id=supplier.id)
        .order_by(SupplierActivity.occurred_at.desc())
        .limit(50)
        .all()
    )
    tasks = (
        db.query(Task)
        .filter(Task.supplier_id == supplier.id)
        .order_by(Task.created_at.desc())
        .limit(40)
        .all()
    )
    events = sorted(app.events, key=lambda e: e.created_at or date.min, reverse=True) if app else []
    linked_cats = [link.category_id for link in supplier.category_links]
    users = db.query(User).filter(User.is_active.is_(True)).order_by(User.full_name.asc()).all()
    catalog_uploads = (
        db.query(CatalogUpload)
        .filter(CatalogUpload.supplier_id == supplier.id)
        .order_by(CatalogUpload.created_at.desc())
        .limit(20)
        .all()
    )
    catalog_products = (
        db.query(CatalogProduct)
        .filter(CatalogProduct.supplier_id == supplier.id)
        .order_by(CatalogProduct.row_index.asc())
        .limit(50)
        .all()
    )
    catalog_product_total = (
        db.query(CatalogProduct).filter(CatalogProduct.supplier_id == supplier.id).count()
    )
    return TEMPLATES.TemplateResponse(
        "ops/supplier_detail.html",
        _ctx(
            request,
            user,
            ops_nav="suppliers",
            supplier=supplier,
            application=app,
            activities=activities,
            tasks=tasks,
            app_events=events,
            categories=ops.list_active_categories(db),
            linked_category_ids=linked_cats,
            users=users,
            today=date.today(),
            can_write=_can_ops(user),
            catalog_uploads=catalog_uploads,
            catalog_products=catalog_products,
            catalog_product_total=catalog_product_total,
        ),
    )


@router.post("/suppliers/{supplier_id}/profile")
def ops_supplier_update_profile(
    supplier_id: uuid.UUID,
    name: str = Form(...),
    website: str = Form(""),
    general_phone: str = Form(""),
    general_email: str = Form(""),
    business_address: str = Form(""),
    geo_coverage: str = Form(""),
    brands: str = Form(""),
    internal_notes: str = Form(""),
    relationship_status: str = Form("lead"),
    category_ids: Annotated[list[str] | None, Form()] = None,
    catalog_url: str = Form(""),
    catalog_login_required: str = Form(""),
    catalog_username: str = Form(""),
    catalog_password: str = Form(""),
    return_tab: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir(f"/ops/suppliers/{supplier_id}", "Permission denied.", "err")
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return _redir("/ops/suppliers", "Supplier not found.", "err")
    brand_list = [b.strip() for b in brands.split(",") if b.strip()]
    before_url = (supplier.catalog_url or "").strip()
    ops.update_supplier_profile(
        db,
        supplier=supplier,
        actor=user,
        name=name,
        website=website,
        general_phone=general_phone,
        general_email=general_email,
        business_address=business_address,
        geo_coverage=geo_coverage,
        brands=brand_list,
        internal_notes=internal_notes,
        relationship_status=relationship_status,
        category_ids=_parse_uuid_list(category_ids or []),
        catalog_url=catalog_url,
        catalog_login_required=(catalog_login_required == "1"),
        catalog_username=catalog_username,
        catalog_password=catalog_password,
    )
    after_url = (supplier.catalog_url or "").strip()
    if after_url and after_url != before_url:
        ops.log_activity(
            db,
            supplier=supplier,
            actor=user,
            activity_type="note",
            summary=f"Online catalog saved: {after_url}",
            outcome="catalog_url_saved",
            meta={"catalog_url": after_url},
            commit=True,
        )
    saved_msg = "Saved. Incomplete fields can be updated later."
    if (return_tab or "").strip() == "products":
        if after_url:
            saved_msg = "Catalog access saved. Open the link under Catalog on file to verify."
        else:
            saved_msg = "Products & catalog settings saved."
    return _redir(
        _with_tab(f"/ops/suppliers/{supplier_id}", return_tab or "overview"),
        saved_msg,
    )


@router.post("/suppliers/{supplier_id}/terms")
def ops_supplier_update_terms(
    supplier_id: uuid.UUID,
    net30_available: str = Form("unknown"),
    net45_available: str = Form("unknown"),
    net60_available: str = Form("unknown"),
    willing_to_reconsider: str = Form("unknown"),
    gov_reseller_pricing: str = Form("unknown"),
    dropship_capability: str = Form("unknown"),
    blind_shipping: str = Form("unknown"),
    gpc_accepted: str = Form("unknown"),
    personal_guarantee_required: str = Form("unknown"),
    personal_credit_required: str = Form("unknown"),
    accepts_lender_direct_pay: str = Form("unknown"),
    accepts_factoring_remit: str = Form("unknown"),
    ship_after_lender_pay: str = Form("unknown"),
    payment_terms: str = Form(""),
    approved_credit_limit: str = Form(""),
    minimum_order: str = Form(""),
    freight_arrangements: str = Form(""),
    lead_time_notes: str = Form(""),
    return_policy: str = Form(""),
    restocking_fees: str = Form(""),
    denial_reason: str = Form(""),
    terms_last_verified_on: str = Form(""),
    docs_checked: Annotated[list[str] | None, Form()] = None,
    return_tab: str = Form("credit"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir(f"/ops/suppliers/{supplier_id}", "Permission denied.", "err")
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return _redir("/ops/suppliers", "Supplier not found.", "err")
    checked = set(docs_checked or [])
    checklist = {key: (key in checked) for key, _ in C.DOC_CHECKLIST_KEYS}

    ops.update_supplier_terms(
        db,
        supplier=supplier,
        actor=user,
        fields={
            "net30_available": _yn(net30_available),
            "net45_available": _yn(net45_available),
            "net60_available": _yn(net60_available),
            "willing_to_reconsider": _yn(willing_to_reconsider),
            "gov_reseller_pricing": _yn(gov_reseller_pricing),
            "dropship_capability": _yn(dropship_capability),
            "blind_shipping": _yn(blind_shipping),
            "gpc_accepted": _yn(gpc_accepted),
            "personal_guarantee_required": _yn(personal_guarantee_required),
            "personal_credit_required": _yn(personal_credit_required),
            "accepts_lender_direct_pay": _yn(accepts_lender_direct_pay),
            "accepts_factoring_remit": _yn(accepts_factoring_remit),
            "ship_after_lender_pay": _yn(ship_after_lender_pay),
            "payment_terms": payment_terms,
            "approved_credit_limit": approved_credit_limit,
            "minimum_order": minimum_order,
            "freight_arrangements": freight_arrangements,
            "lead_time_notes": lead_time_notes,
            "return_policy": return_policy,
            "restocking_fees": restocking_fees,
            "denial_reason": denial_reason,
            "terms_last_verified_on": _parse_date(terms_last_verified_on),
            "docs_checklist": checklist,
        },
    )
    return _redir(
        _with_tab(f"/ops/suppliers/{supplier_id}", return_tab or "credit"),
        "Saved. Unknowns stay unknown — update anytime.",
    )


@router.post("/suppliers/{supplier_id}/contacts")
def ops_add_contact(
    supplier_id: uuid.UUID,
    name: str = Form(""),
    role: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    preferred_method: str = Form(""),
    notes: str = Form(""),
    is_primary: str = Form(""),
    return_tab: str = Form("contacts"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir(f"/ops/suppliers/{supplier_id}", "Permission denied.", "err")
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return _redir("/ops/suppliers", "Supplier not found.", "err")
    kind = getattr(supplier, "organization_kind", "supplier") or "supplier"
    base = (
        f"/ops/financing/{supplier_id}"
        if kind in {"financing", "both"}
        else f"/ops/suppliers/{supplier_id}"
    )
    dest = _with_tab(base, return_tab or "contacts")
    # Need at least one scrap of info so we don't create empty rows by accident
    if not any(
        [
            (name or "").strip(),
            (phone or "").strip(),
            (email or "").strip(),
            (notes or "").strip(),
            (role or "").strip(),
        ]
    ):
        return _redir(dest, "Add a name, phone, email, or note — even a partial one — then save.", "err")
    try:
        contact = ops.add_contact(
            db,
            supplier=supplier,
            actor=user,
            name=name,
            role=role or None,
            phone=phone or None,
            email=email or None,
            preferred_method=preferred_method or None,
            notes=notes or None,
            is_primary=is_primary in {"1", "on", "true", "yes"},
        )
    except ValueError as exc:
        return _redir(dest, f"Contact not saved: {exc}", "err")
    return _redir(dest, f"Contact “{contact.name}” saved. You can update details later.")


@router.post("/suppliers/{supplier_id}/activity")
def ops_log_activity(
    supplier_id: uuid.UUID,
    activity_type: str = Form("call"),
    summary: str = Form(""),
    outcome: str = Form(""),
    next_action: str = Form(""),
    contact_id: str = Form(""),
    schedule_followup: str = Form(""),
    followup_due: str = Form(""),
    followup_title: str = Form(""),
    return_tab: str = Form("notes"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir(f"/ops/suppliers/{supplier_id}", "Permission denied.", "err")
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return _redir("/ops/suppliers", "Supplier not found.", "err")
    cid = None
    if contact_id.strip():
        try:
            cid = uuid.UUID(contact_id.strip())
        except Exception:
            cid = None
    atype = activity_type if activity_type in {k for k, _ in C.ACTIVITY_TYPES} else "note"
    ops.log_activity(
        db,
        supplier=supplier,
        actor=user,
        activity_type=atype,
        summary=summary,
        outcome=outcome or None,
        next_action=next_action or None,
        contact_id=cid,
        commit=True,
    )
    dest = _with_tab(f"/ops/suppliers/{supplier_id}", return_tab or "notes")
    if schedule_followup in {"1", "on", "true", "yes"}:
        due = _parse_date(followup_due) or date.today()
        title = (followup_title or "").strip() or f"Follow-up: {supplier.name}"
        ops.create_task(
            db,
            actor=user,
            title=title,
            body=next_action or summary,
            due_on=due,
            priority="normal",
            category="follow_up",
            assigned_to=user.id,
            supplier_id=supplier.id,
            contact_id=cid,
        )
        return _redir(dest, "Saved. You can add more details anytime.")
    return _redir(dest, "Saved. You can add more details anytime.")


@router.post("/suppliers/{supplier_id}/application")
def ops_update_application(
    supplier_id: uuid.UUID,
    status: str = Form(...),
    note: str = Form(""),
    submitted_on: str = Form(""),
    last_response_on: str = Form(""),
    approved_credit_terms: str = Form(""),
    approved_limit: str = Form(""),
    next_action: str = Form(""),
    follow_up_on: str = Form(""),
    return_tab: str = Form("applications"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir(f"/ops/suppliers/{supplier_id}", "Permission denied.", "err")
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return _redir("/ops/suppliers", "Supplier not found.", "err")
    app = ops.ensure_current_application(db, supplier=supplier, actor=user)
    limit_val = None
    if approved_limit.strip():
        try:
            limit_val = float(approved_limit.strip())
        except ValueError:
            limit_val = None
    try:
        ops.update_application_status(
            db,
            application=app,
            to_status=status,
            actor=user,
            note=note or None,
            submitted_on=_parse_date(submitted_on),
            last_response_on=_parse_date(last_response_on),
            approved_credit_terms=approved_credit_terms or None,
            approved_limit=limit_val,
            next_action=next_action or None,
            follow_up_on=_parse_date(follow_up_on),
        )
    except ValueError:
        return _redir(
            _with_tab(f"/ops/suppliers/{supplier_id}", return_tab or "applications"),
            "Invalid application status.",
            "err",
        )
    return _redir(
        _with_tab(f"/ops/suppliers/{supplier_id}", return_tab or "applications"),
        "Application updated. You can refine details later.",
    )


@router.post("/suppliers/{supplier_id}/tasks")
def ops_create_supplier_task(
    supplier_id: uuid.UUID,
    title: str = Form(""),
    body: str = Form(""),
    due_on: str = Form(""),
    priority: str = Form("normal"),
    category: str = Form("follow_up"),
    contact_id: str = Form(""),
    assigned_to: str = Form(""),
    return_tab: str = Form("notes"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir(f"/ops/suppliers/{supplier_id}", "Permission denied.", "err")
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return _redir("/ops/suppliers", "Supplier not found.", "err")
    cid = None
    if contact_id.strip():
        try:
            cid = uuid.UUID(contact_id.strip())
        except Exception:
            cid = None
    assignee = user.id
    if assigned_to.strip() and has_perm(user.role, user.extra_permissions, "tasks.assign"):
        try:
            assignee = uuid.UUID(assigned_to.strip())
        except Exception:
            assignee = user.id
    ops.create_task(
        db,
        actor=user,
        title=title,
        body=body,
        due_on=_parse_date(due_on),
        priority=priority,
        category=category or None,
        assigned_to=assignee,
        supplier_id=supplier.id,
        contact_id=cid,
    )
    return _redir(
        _with_tab(f"/ops/suppliers/{supplier_id}", return_tab or "notes"),
        "Follow-up saved. You can edit details later.",
    )


@router.post("/suppliers/{supplier_id}/archive")
def ops_archive_supplier(
    supplier_id: uuid.UUID,
    confirm: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir(f"/ops/suppliers/{supplier_id}", "Permission denied.", "err")
    if confirm != "archive":
        return _redir(f"/ops/suppliers/{supplier_id}", "Archive cancelled — confirmation required.", "err")
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return _redir("/ops/suppliers", "Supplier not found.", "err")
    ops.archive_supplier(db, supplier=supplier, actor=user)
    return _redir("/ops/suppliers", f"“{supplier.name}” archived (not deleted).")


# ── Tasks ──────────────────────────────────────────────────────────────────


@router.get("/tasks", response_class=HTMLResponse)
def ops_tasks(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return RedirectResponse("/", status_code=303)
    view = (request.query_params.get("view") or "open").strip()
    q = db.query(Task)
    if user.role != "owner" and not getattr(user, "is_primary_owner", False):
        q = q.filter(Task.assigned_to == user.id)
    today = date.today()
    if view == "overdue":
        q = q.filter(Task.status == "open", Task.due_on != None, Task.due_on < today)  # noqa: E711
    elif view == "today":
        q = q.filter(Task.status == "open", Task.due_on == today)
    elif view == "upcoming":
        q = q.filter(Task.status == "open", Task.due_on != None, Task.due_on > today)  # noqa: E711
    elif view == "completed":
        q = q.filter(Task.status == "completed")
    else:
        q = q.filter(Task.status == "open")
        view = "open"
    tasks = q.order_by(Task.due_on.asc(), Task.created_at.desc()).limit(150).all()
    sup_ids = [t.supplier_id for t in tasks if t.supplier_id]
    suppliers = {}
    if sup_ids:
        suppliers = {s.id: s for s in db.query(Supplier).filter(Supplier.id.in_(sup_ids)).all()}
    users = db.query(User).filter(User.is_active.is_(True)).order_by(User.full_name.asc()).all()
    all_suppliers = ops.search_suppliers(db, limit=300)
    return TEMPLATES.TemplateResponse(
        "ops/tasks.html",
        _ctx(
            request,
            user,
            ops_nav="tasks",
            tasks=tasks,
            view=view,
            suppliers=suppliers,
            users=users,
            all_suppliers=all_suppliers,
            today=today,
            can_write=_can_ops(user),
        ),
    )


@router.post("/tasks")
def ops_tasks_create(
    title: str = Form(""),
    body: str = Form(""),
    due_on: str = Form(""),
    priority: str = Form("normal"),
    category: str = Form("other"),
    supplier_id: str = Form(""),
    assigned_to: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops/tasks", "Permission denied.", "err")
    sid = None
    if supplier_id.strip():
        try:
            sid = uuid.UUID(supplier_id.strip())
        except Exception:
            sid = None
    assignee = user.id
    if assigned_to.strip() and has_perm(user.role, user.extra_permissions, "tasks.assign"):
        try:
            assignee = uuid.UUID(assigned_to.strip())
        except Exception:
            assignee = user.id
    ops.create_task(
        db,
        actor=user,
        title=title,
        body=body,
        due_on=_parse_date(due_on),
        priority=priority,
        category=category or None,
        assigned_to=assignee,
        supplier_id=sid,
    )
    return _redir("/ops/tasks", "Task created.")


@router.post("/tasks/{task_id}/done")
def ops_task_done(
    task_id: uuid.UUID,
    next: str = Form("/ops"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops", "Permission denied.", "err")
    task = db.get(Task, task_id)
    if not task:
        return _redir(next or "/ops", "Task not found.", "err")
    ops.complete_task(db, task=task, actor=user)
    dest = next if next.startswith("/") else "/ops"
    return _redir(dest, "Task completed (history kept).")


@router.post("/tasks/{task_id}/reschedule")
def ops_task_reschedule(
    task_id: uuid.UUID,
    due_on: str = Form(...),
    next: str = Form("/ops/tasks"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops/tasks", "Permission denied.", "err")
    task = db.get(Task, task_id)
    due = _parse_date(due_on)
    if not task or not due:
        return _redir(next or "/ops/tasks", "Could not reschedule.", "err")
    ops.reschedule_task(db, task=task, actor=user, due_on=due)
    dest = next if next.startswith("/") else "/ops/tasks"
    return _redir(dest, f"Task rescheduled to {due.isoformat()}.")


# ── Applications overview ───────────────────────────────────────────────────


@router.get("/applications", response_class=HTMLResponse)
def ops_applications(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return RedirectResponse("/", status_code=303)
    status = (request.query_params.get("status") or "").strip()
    q = db.query(SupplierApplication).options(joinedload(SupplierApplication.supplier)).filter(
        SupplierApplication.is_current.is_(True)
    )
    if status:
        q = q.filter(SupplierApplication.status == status)
    apps = q.order_by(SupplierApplication.updated_at.desc()).limit(200).all()
    # Hide synthetic test suppliers
    apps = [
        a
        for a in apps
        if a.supplier
        and (a.supplier.data_origin or "") not in {"phase1_synthetic", "acceptance_harness"}
        and (a.supplier.record_status or "active") == "active"
    ]
    return TEMPLATES.TemplateResponse(
        "ops/applications.html",
        _ctx(request, user, ops_nav="applications", apps=apps, status_filter=status),
    )


# ── Categories ──────────────────────────────────────────────────────────────


@router.get("/categories", response_class=HTMLResponse)
def ops_categories(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return RedirectResponse("/", status_code=303)
    cats = db.query(SupplierCategory).order_by(SupplierCategory.sort_order.asc(), SupplierCategory.name.asc()).all()
    return TEMPLATES.TemplateResponse(
        "ops/categories.html",
        _ctx(request, user, ops_nav="suppliers", categories=cats, can_write=_can_ops(user)),
    )


@router.post("/categories")
def ops_category_add(
    name: str = Form(...),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops/categories", "Permission denied.", "err")
    try:
        cat = ops.add_category(db, name=name, actor=user)
    except ValueError as exc:
        return _redir("/ops/categories", f"Could not add category: {exc}", "err")
    return _redir("/ops/categories", f"Category “{cat.name}” ready to use.")


# ── Documents groundwork ────────────────────────────────────────────────────


@router.get("/documents", response_class=HTMLResponse)
def ops_documents(request: Request, user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return RedirectResponse("/", status_code=303)
    return TEMPLATES.TemplateResponse(
        "ops/documents.html",
        _ctx(request, user, ops_nav="documents"),
    )


# ── Quick-add modal pages (full-page simple forms) ──────────────────────────


@router.get("/quick/log-call", response_class=HTMLResponse)
def ops_quick_log_call(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
    supplier_id: str | None = Query(None),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops", "Permission denied.", "err")
    suppliers = ops.search_suppliers(db, limit=300)
    preselect = supplier_id or ""
    contacts: list[SupplierContact] = []
    if preselect:
        try:
            sid = uuid.UUID(preselect)
            contacts = db.query(SupplierContact).filter_by(supplier_id=sid).all()
        except Exception:
            pass
    return TEMPLATES.TemplateResponse(
        "ops/quick_log_call.html",
        _ctx(
            request,
            user,
            ops_nav="dashboard",
            suppliers=suppliers,
            contacts=contacts,
            preselect=preselect,
        ),
    )


@router.post("/quick/log-call")
def ops_quick_log_call_post(
    supplier_id: str = Form(...),
    summary: str = Form(""),
    outcome: str = Form(""),
    next_action: str = Form(""),
    contact_id: str = Form(""),
    schedule_followup: str = Form(""),
    followup_due: str = Form(""),
    followup_title: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops", "Permission denied.", "err")
    try:
        sid = uuid.UUID(supplier_id)
    except Exception:
        return _redir("/ops/quick/log-call", "Select a supplier.", "err")
    return ops_log_activity(
        supplier_id=sid,
        activity_type="call",
        summary=summary,
        outcome=outcome,
        next_action=next_action,
        contact_id=contact_id,
        schedule_followup=schedule_followup,
        followup_due=followup_due,
        followup_title=followup_title,
        db=db,
        user=user,
    )


@router.get("/quote-ready", response_class=HTMLResponse)
def ops_quote_ready_list(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return _redir("/ops", "Permission denied.", "err")
    from m3.policy.qualification import BID_READY_PRETAX_PROFIT_FLOOR_USD
    from m3.research.quote_ready import list_quote_ready_contracts

    items = list_quote_ready_contracts(db, limit=100)
    return TEMPLATES.TemplateResponse(
        "ops/quote_ready_list.html",
        _ctx(
            request,
            user,
            ops_nav="quote_ready",
            db=db,
            items=items,
            bid_ready_floor_usd=float(BID_READY_PRETAX_PROFIT_FLOOR_USD),
            flash=_flash_from_query(request),
        ),
    )


@router.get("/quote-ready/{opportunity_id}", response_class=HTMLResponse)
def ops_quote_ready_form(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return _redir("/ops", "Permission denied.", "err")
    from m3.models import Opportunity
    from m3.research.quote_ready import build_quote_package, is_quote_ready

    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return _redir("/ops/quote-ready", "Contract not found.", "err")
    if not is_quote_ready(opp):
        return _redir(
            "/ops/quote-ready",
            "That contract is not Quote Ready yet (research incomplete).",
            "err",
        )
    pkg = build_quote_package(opp)
    return TEMPLATES.TemplateResponse(
        "ops/quote_ready_form.html",
        _ctx(
            request,
            user,
            ops_nav="quote_ready",
            pkg=pkg,
            flash=_flash_from_query(request),
            can_write=_can_ops(user),
        ),
    )


@router.post("/quote-ready/{opportunity_id}/submit")
async def ops_quote_ready_submit(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops/quote-ready", "Permission denied.", "err")
    from m3.models import Opportunity
    from m3.research.quote_ready import submit_supplier_quote

    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return _redir("/ops/quote-ready", "Contract not found.", "err")
    form = await request.form()
    payload = {k: form.get(k) for k in form.keys()}
    result = submit_supplier_quote(db, opp, payload, actor_id=user.id)
    db.commit()
    if not result.get("ok"):
        return _redir(
            f"/ops/quote-ready/{opportunity_id}",
            result.get("error") or "Could not save quote.",
            "err",
        )
    if result.get("firm"):
        count = result.get("quote_count") or 1
        msg = (
            f"Quote #{count} saved (shipping + lead time). "
            "In Ready for Underwriting — add more quotes anytime from Quote Ready."
        )
        return _redir(f"/ops/underwriting/{opportunity_id}", msg, "ok")
    missing = []
    if not result.get("shipping_accounted"):
        missing.append("shipping")
    if not result.get("lead_time_recorded"):
        missing.append("estimated lead time")
    need = " and ".join(missing) if missing else "product total, shipping, and lead time"
    return _redir(
        f"/ops/quote-ready/{opportunity_id}",
        f"Quote saved as draft — add {need} to complete.",
        "ok",
    )


@router.get("/underwriting", response_class=HTMLResponse)
@router.get("/finance-review", response_class=HTMLResponse)
def ops_underwriting_list(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return _redir("/ops", "Permission denied.", "err")
    from m3.research.underwriting import list_underwriting_queue

    items = list_underwriting_queue(db, limit=100)
    return TEMPLATES.TemplateResponse(
        "ops/underwriting_list.html",
        _ctx(
            request,
            user,
            ops_nav="underwriting",
            items=items,
            flash=_flash_from_query(request),
        ),
    )


@router.get("/underwriting/{opportunity_id}", response_class=HTMLResponse)
@router.get("/finance-review/{opportunity_id}", response_class=HTMLResponse)
def ops_underwriting_detail(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return _redir("/ops", "Permission denied.", "err")
    from m3.models import Opportunity
    from m3.research.underwriting import build_underwriting_package
    from m3.research.workflow import (
        STAGE_AWAITING_LENDER,
        STAGE_READY_FOR_FINANCING,
        STAGE_READY_TO_BID,
    )

    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return _redir("/ops/underwriting", "Contract not found.", "err")

    raw = dict(opp.raw_evidence) if isinstance(opp.raw_evidence, dict) else {}
    wf = raw.get("workflow") if isinstance(raw.get("workflow"), dict) else {}
    stage = str(wf.get("stage") or "")
    # Allow read-only numbers while awaiting lender / after bid path; decisions only for underwriting stage.
    if stage not in {STAGE_READY_FOR_FINANCING, STAGE_AWAITING_LENDER, STAGE_READY_TO_BID}:
        return _redir(
            "/ops/underwriting",
            "That contract is not Ready for Underwriting yet (need a firm quote with lead time).",
            "err",
        )
    pkg = build_underwriting_package(opp)
    read_only = stage != STAGE_READY_FOR_FINANCING
    return TEMPLATES.TemplateResponse(
        "ops/underwriting_detail.html",
        _ctx(
            request,
            user,
            ops_nav="underwriting",
            pkg=pkg,
            flash=_flash_from_query(request),
            can_write=_can_ops(user) and not read_only,
            read_only=read_only,
            workflow_stage=stage,
        ),
    )


@router.post("/underwriting/{opportunity_id}/decide")
@router.post("/finance-review/{opportunity_id}/decide")
async def ops_underwriting_decide(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops/underwriting", "Permission denied.", "err")
    from m3.models import Opportunity
    from m3.research.underwriting import owner_underwriting_decision
    from m3.research.underwriting_report import write_underwriting_report

    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return _redir("/ops/underwriting", "Contract not found.", "err")
    form = await request.form()
    decision = str(form.get("decision") or "").strip()
    note = str(form.get("note") or "").strip()
    selected = str(form.get("selected_quote_id") or "").strip()
    overall_bid = str(form.get("overall_bid") or "").strip()
    result = owner_underwriting_decision(
        opp,
        decision=decision,
        note=note,
        selected_quote_id=selected,
        overall_bid=overall_bid or None,
        actor=getattr(user, "email", None) or "owner",
    )
    if result.get("ok"):
        try:
            write_underwriting_report(opp)
        except Exception:
            pass
        db.commit()
        if decision == "skip":
            return _redir("/ops/underwriting", "Marked skip — moved to Rejected.", "ok")
        if decision == "need_more_quotes":
            return _redir(
                f"/ops/quote-ready/{opportunity_id}",
                "Need more supplier quotes — open the form and add another.",
                "ok",
            )
        if decision in {"approve_for_finance", "finance_ready", "bid_ready_path", "approve"}:
            return _redir(
                f"/ops/awaiting-lender/{opportunity_id}",
                "Approved — lender brief ready to download. Nothing was sent automatically.",
                "ok",
            )
        return _redir(
            f"/ops/underwriting/{opportunity_id}",
            f"Decision saved: {decision}.",
            "ok",
        )
    if result.get("error") == "incomplete_package":
        missing = ", ".join(result.get("missing") or []) or "required fields"
        return _redir(
            f"/ops/underwriting/{opportunity_id}",
            f"Package not built — still finding: {missing}. Use the find plan (never invent).",
            "err",
        )
    return _redir(
        f"/ops/underwriting/{opportunity_id}",
        result.get("error") or "Could not save decision.",
        "err",
    )


@router.get("/awaiting-lender", response_class=HTMLResponse)
def ops_awaiting_lender_list(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return _redir("/ops", "Permission denied.", "err")
    from m3.research.finance_package import list_awaiting_lender

    items = list_awaiting_lender(db, limit=100)
    return TEMPLATES.TemplateResponse(
        "ops/awaiting_lender_list.html",
        _ctx(
            request,
            user,
            ops_nav="awaiting_lender",
            items=items,
            flash=_flash_from_query(request),
        ),
    )


@router.get("/awaiting-lender/{opportunity_id}", response_class=HTMLResponse)
def ops_awaiting_lender_detail(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return _redir("/ops", "Permission denied.", "err")
    from m3.models import Opportunity
    from m3.research.finance_package import get_lender_package_view
    from m3.research.workflow import STAGE_AWAITING_LENDER

    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return _redir("/ops/awaiting-lender", "Contract not found.", "err")
    raw = dict(opp.raw_evidence) if isinstance(opp.raw_evidence, dict) else {}
    wf = raw.get("workflow") if isinstance(raw.get("workflow"), dict) else {}
    if str(wf.get("stage") or "") != STAGE_AWAITING_LENDER:
        return _redir(
            "/ops/awaiting-lender",
            "That contract is not awaiting a lender decision.",
            "err",
        )
    view = get_lender_package_view(opp)
    return TEMPLATES.TemplateResponse(
        "ops/awaiting_lender_detail.html",
        _ctx(
            request,
            user,
            ops_nav="awaiting_lender",
            view=view,
            flash=_flash_from_query(request),
            can_write=_can_ops(user),
        ),
    )


@router.get("/awaiting-lender/{opportunity_id}/download")
def ops_awaiting_lender_download(
    opportunity_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
    fmt: str = Query("txt"),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return _redir("/ops", "Permission denied.", "err")
    from fastapi.responses import FileResponse
    from m3.models import Opportunity

    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return _redir("/ops/awaiting-lender", "Not found.", "err")
    raw = dict(opp.raw_evidence) if isinstance(opp.raw_evidence, dict) else {}
    pkg = raw.get("finance_package") if isinstance(raw.get("finance_package"), dict) else {}
    path = pkg.get("docx_path") if fmt == "docx" and pkg.get("docx_path") else pkg.get("path")
    if not path:
        return _redir(f"/ops/awaiting-lender/{opportunity_id}", "Package file missing.", "err")
    from pathlib import Path as _P

    p = _P(str(path))
    if not p.is_file():
        return _redir(f"/ops/awaiting-lender/{opportunity_id}", "Package file not on disk.", "err")
    media = (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if p.suffix.lower() == ".docx"
        else "text/plain"
    )
    return FileResponse(p, filename=p.name, media_type=media)


@router.post("/awaiting-lender/{opportunity_id}/sent")
async def ops_awaiting_lender_sent(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops/awaiting-lender", "Permission denied.", "err")
    from m3.models import Opportunity
    from m3.research.finance_package import mark_package_sent

    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return _redir("/ops/awaiting-lender", "Not found.", "err")
    form = await request.form()
    result = mark_package_sent(
        opp,
        finance_company=str(form.get("finance_company") or "").strip(),
        actor=getattr(user, "email", None) or "owner",
    )
    db.commit()
    if not result.get("ok"):
        return _redir(
            f"/ops/awaiting-lender/{opportunity_id}",
            result.get("error") or "Could not mark sent.",
            "err",
        )
    return _redir(
        f"/ops/awaiting-lender/{opportunity_id}",
        "Noted: you sent it yourself — waiting on yay/nay. (Nothing was emailed by M3.)",
        "ok",
    )


@router.post("/awaiting-lender/{opportunity_id}/decide")
async def ops_awaiting_lender_decide(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops/awaiting-lender", "Permission denied.", "err")
    from m3.models import Opportunity
    from m3.research.finance_package import record_lender_decision

    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return _redir("/ops/awaiting-lender", "Not found.", "err")
    form = await request.form()
    result = record_lender_decision(
        opp,
        decision=str(form.get("decision") or "").strip(),
        note=str(form.get("note") or "").strip(),
        finance_company=str(form.get("finance_company") or "").strip(),
        actor=getattr(user, "email", None) or "owner",
    )
    if not result.get("ok"):
        return _redir(
            f"/ops/awaiting-lender/{opportunity_id}",
            result.get("error") or "Could not save lender decision.",
            "err",
        )
    db.commit()
    if result.get("decision") == "approved":
        return RedirectResponse(
            "/opportunities?wf=ready_to_bid&flash=Lender%20yay%20%E2%80%94%20Ready%20to%20Bid&flash_kind=ok",
            status_code=303,
        )
    return _redir(
        f"/ops/underwriting/{opportunity_id}",
        "Lender nay — back to underwriting to pick another path or skip.",
        "ok",
    )


@router.get("/bid-followups", response_class=HTMLResponse)
def ops_bid_followups_list(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return _redir("/ops", "Permission denied.", "err")
    from m3.ops import bid_followups as bf

    threads = bf.list_active_threads(db, limit=100)
    return TEMPLATES.TemplateResponse(
        "ops/bid_followups_list.html",
        _ctx(request, user, ops_nav="bid_followups", db=db, threads=threads),
    )


@router.post("/bid-followups/start")
async def ops_bid_followups_start(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
    opportunity_id: Annotated[str, Form()] = "",
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops/bid-followups", "Permission denied.", "err")
    from m3.ops import bid_followups as bf

    try:
        thread = bf.get_or_create_thread(
            db,
            opportunity_id.strip(),
            user_id=user.id,
        )
    except Exception as exc:
        return _redir("/ops/bid-followups", f"Could not start thread: {exc}", "err")
    return _redir(f"/ops/bid-followups/{thread.id}", "Thread ready.")


@router.get("/bid-followups/{thread_id}", response_class=HTMLResponse)
def ops_bid_followup_detail(
    thread_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not _can_read_ops(user):
        return _redir("/ops/bid-followups", "Permission denied.", "err")
    from m3.ops import bid_followups as bf

    detail = bf.thread_detail(db, thread_id)
    if not detail:
        return _redir("/ops/bid-followups", "Thread not found.", "err")
    return TEMPLATES.TemplateResponse(
        "ops/bid_followup_detail.html",
        _ctx(
            request,
            user,
            ops_nav="bid_followups",
            db=db,
            thread=detail["thread"],
            opportunity=detail["opportunity"],
            messages=detail["messages"],
            retain_until=detail.get("retain_until"),
            status=detail.get("status"),
        ),
    )


@router.post("/bid-followups/{thread_id}/message")
async def ops_bid_followup_message(
    thread_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
    body: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = "note",
):
    if not user:
        return _login_redirect()
    if not _can_ops(user):
        return _redir("/ops/bid-followups", "Permission denied.", "err")
    from m3.ops import bid_followups as bf

    try:
        bf.add_message(
            db,
            thread_id,
            body=body,
            kind=kind,
            user_id=user.id,
            author_label=user.full_name or user.email,
        )
    except Exception as exc:
        return _redir(f"/ops/bid-followups/{thread_id}", f"Could not save: {exc}", "err")
    return _redir(f"/ops/bid-followups/{thread_id}", "Saved.")
