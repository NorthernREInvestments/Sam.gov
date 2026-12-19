"""M3 2.0 Build 002 — FastAPI application entrypoint."""

from __future__ import annotations

import base64
import json
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from m3 import BUILD_ID
from m3.audit import record_audit
from m3.bootstrap import init_database
from m3.config import get_settings
from m3.db import get_db
from m3.invites import (
    accept_invitation,
    bump_session_version,
    create_invitation,
    detach_user_for_safe_delete,
    find_valid_invitation,
    is_protected_samantha,
    user_has_business_activity,
)
from m3.web.activity import enrich_activity_events, format_activity_time
from m3.models import (
    AuditEvent,
    CatalogProduct,
    CatalogUpload,
    Opportunity,
    PackageDocument,
    ResearchRun,
    ResearchSpendEvent,
    SearchProfile,
    SolicitationPackage,
    Supplier,
    Task,
    User,
    UserInvitation,
)
from m3.provenance import ACTIVE_OPP_STATUSES, build_cleanup_preview
from m3.research.budget import ensure_budget_policy, spending_snapshot, update_owner_policy
from m3.research.commercial import build_commercial_evidence
from m3.research.engine import (
    cancel_research_run,
    run_contract_discovery,
    run_historical_award_research,
    run_supplier_discovery,
)
from m3.security import hash_password, has_perm, is_primary_owner, issue_session_token
from m3.services import (
    CatalogTooLarge,
    authenticate,
    catalog_import_mode,
    catalog_max_bytes,
    exact_mpn_matches,
    ingest_catalog,
    new_catalog_storage_path,
    normalize_supplier_key,
    register_stored_catalog,
    save_opportunity,
    save_supplier_from_discovery,
    schedule_catalog_import,
    stored_catalog_review_note,
)
from m3.ops.command_center_router import router as ops_command_center_router
from m3.ops.financing_router import router as ops_financing_router
from m3.ops.router import router as ops_router
from m3.web.deps import current_user
from m3.web.display import enrich_discovery_item, unknown
from m3.web.labels import label
from m3.web.titles import build_display_title

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES = Jinja2Templates(directory=str(BASE_DIR / "m3" / "web" / "templates"))

app = FastAPI(title="M3 Supply", version="2.0.0")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "m3" / "web" / "static")), name="static")
app.include_router(ops_router)
app.include_router(ops_financing_router)
app.include_router(ops_command_center_router)


def _b64json(value: object) -> str:
    # Drop nested display-only keys before persisting payload size
    if isinstance(value, dict):
        payload = {k: v for k, v in value.items() if k not in {"display", "saved_id"}}
    else:
        payload = value
    return base64.urlsafe_b64encode(json.dumps(payload, default=str).encode("utf-8")).decode("ascii")


TEMPLATES.env.filters["b64json"] = _b64json
TEMPLATES.env.filters["urlencode"] = lambda v: quote(str(v or ""), safe="")


def _opp_heading(o: Opportunity) -> str:
    if getattr(o, "display_title", None):
        return str(o.display_title)
    return build_display_title(
        official_title=o.title,
        buyer_name=o.buyer_name,
        solicitation_number=o.solicitation_number,
    )["display_title"]


TEMPLATES.env.filters["opp_heading"] = _opp_heading


def _active_opps(db: Session):
    """Genuine active saved/pursuing product-resale opportunities for dashboard counts."""
    return (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(list(ACTIVE_OPP_STATUSES)))
        .filter(or_(Opportunity.data_origin.is_(None), Opportunity.data_origin != "acceptance_harness"))
        .filter(
            or_(
                Opportunity.requirement_class.is_(None),
                ~Opportunity.requirement_class.in_(["services", "construction"]),
            )
        )
    )


def _opp_item_from_model(o: Opportunity) -> dict:
    ev = o.raw_evidence or {}
    return {
        "external_key": o.external_key,
        "title": o.title,
        "display_title": o.display_title,
        "solicitation_number": o.solicitation_number,
        "buyer_name": o.buyer_name,
        "geo_state": o.geo_state,
        "geo_city": ev.get("geo_city"),
        "geo_location": o.geo_location,
        "deadline_at": o.deadline_at.isoformat() if o.deadline_at else None,
        "deadline_timezone": ev.get("deadline_timezone"),
        "procurement_type": o.procurement_type,
        "product_category": o.product_category,
        "set_aside": o.set_aside,
        "set_aside_verified": o.set_aside_verified,
        "estimated_value_min": o.estimated_value_min,
        "estimated_value_max": o.estimated_value_max,
        "estimated_value_unknown": o.estimated_value_unknown,
        "value_estimate_method": o.value_estimate_method,
        "value_evidence": ev.get("value_evidence"),
        "value_evidence_class": ev.get("value_evidence_class"),
        "official_url": o.official_url,
        "documents_available": o.documents_available,
        "quantity": o.quantity,
        "requirement_class": o.requirement_class,
        "classification_evidence": ev.get("classification_evidence"),
        "source_key": o.source_key,
        "source_verified_at": o.source_verified_at.isoformat() if o.source_verified_at else None,
        "evidence": ev,
        "field_status": ev.get("field_status") or {},
        "unavailable_reasons": ev.get("unavailable_reasons") or {},
        "saved_id": str(o.id),
        "status": o.status,
    }


def _find_package(db: Session, item: dict, *, opportunity_id=None) -> SolicitationPackage | None:
    from m3.research.package import _identity_key

    pkg = None
    if opportunity_id:
        pkg = (
            db.query(SolicitationPackage)
            .filter(SolicitationPackage.opportunity_id == opportunity_id)
            .order_by(SolicitationPackage.updated_at.desc())
            .first()
        )
    if not pkg:
        ek = item.get("external_key")
        if ek:
            pkg = (
                db.query(SolicitationPackage)
                .filter(SolicitationPackage.external_key == ek)
                .order_by(SolicitationPackage.updated_at.desc())
                .first()
            )
    if not pkg:
        pkg = db.query(SolicitationPackage).filter_by(identity_key=_identity_key(item)).one_or_none()
    return pkg


def _package_view(db: Session, item: dict, *, opportunity_id=None, action_base: str) -> dict:
    pkg = _find_package(db, item, opportunity_id=opportunity_id)
    docs = []
    if pkg:
        for d in pkg.documents or []:
            docs.append(
                {
                    "id": str(d.id),
                    "document_title": d.document_title,
                    "original_filename": d.original_filename,
                    "document_type": d.document_type,
                    "download_status": d.download_status,
                    "extraction_status": d.extraction_status,
                    "failure_reason": d.failure_reason,
                    "file_size": d.file_size,
                    "is_amendment": d.is_amendment,
                    "download_href": (
                        f"/packages/{pkg.id}/documents/{d.id}/file"
                        if d.download_status == "downloaded" and d.storage_path
                        else None
                    ),
                }
            )
    package_dict = None
    change_watch = {"watching": False}
    listing_change_watch = {"watching": False, "change_unresolved": False, "owner_change_log": []}
    from m3.research.change_watch import listing_watch_state_public, watch_state_public

    if pkg:
        package_dict = {
            "id": str(pkg.id),
            "package_status": pkg.package_status,
            "authoritative_url": pkg.authoritative_url,
            "url_kind": pkg.url_kind,
            "platform": pkg.platform,
            "identified_count": pkg.identified_count,
            "downloaded_count": pkg.downloaded_count,
            "missing_count": pkg.missing_count,
            "extracted_count": pkg.extracted_count,
            "extraction_status": pkg.extraction_status,
            "last_verified_at": pkg.last_verified_at.isoformat() if pkg.last_verified_at else None,
            "access_issues": list(pkg.access_issues or []),
            "amendment_summary": pkg.amendment_summary or {},
        }
        change_watch = watch_state_public(pkg)
    if opportunity_id:
        opp_row = db.get(Opportunity, opportunity_id)
        listing_change_watch = listing_watch_state_public(opp_row)
    return {
        "package": package_dict,
        "package_documents": docs,
        "change_watch": change_watch,
        "listing_change_watch": listing_change_watch,
        "package_actions": {
            "acquire": f"{action_base}/package/acquire",
            "refresh": f"{action_base}/package/refresh",
            "retry": f"{action_base}/package/retry",
            "upload": f"{action_base}/package/upload",
            "zip": f"/packages/{pkg.id}/zip" if pkg and pkg.downloaded_count else None,
        },
    }


def _catalog_match_count(db: Session, item: dict) -> int:
    title = str(item.get("title") or "")
    # Look for obvious part-like tokens; exact MPN search only
    tokens = re.findall(r"\b[A-Z0-9][A-Z0-9\-]{3,}\b", title.upper())
    n = 0
    seen = set()
    for t in tokens[:8]:
        if t in seen:
            continue
        seen.add(t)
        n += len(exact_mpn_matches(db, t))
    return n


def _detail_display(item: dict) -> dict:
    enriched = enrich_discovery_item(item)
    d = enriched["display"]
    d["procurement_type"] = label(item.get("procurement_type")) if item.get("procurement_type") else "Unknown"
    d["source_key"] = unknown(item.get("source_key"))
    d["source_verified_at"] = unknown(item.get("source_verified_at"))
    evidence = item.get("classification_evidence") or (item.get("evidence") or {}).get("classification_evidence")
    if isinstance(evidence, list):
        d["classification_evidence"] = "; ".join(str(x) for x in evidence) if evidence else "Unknown"
    else:
        d["classification_evidence"] = unknown(evidence)
    d["value_evidence"] = unknown(
        item.get("value_evidence") or (item.get("evidence") or {}).get("value_evidence"),
        "Not Yet Researched",
    )
    d["value_method"] = label(item.get("value_estimate_method")) if item.get("value_estimate_method") else "Not Yet Researched"
    return d


def _supplier_form_options() -> dict:
    return {
        "relationship_options": [(v, label(v)) for v in ["lead", "contacted", "active", "inactive", "blocked"]],
        "app_status_options": [(v, label(v)) for v in ["not_started", "in_progress", "submitted", "pending", "approved", "denied"]],
        "approval_options": [(v, label(v)) for v in ["not_started", "pending", "approved", "denied"]],
        "dealer_options": [(v, label(v)) for v in ["not_started", "pending", "approved", "denied", "n_a"]],
        "yn_options": [(v, label(v)) for v in ["unknown", "yes", "no"]],
        "address_types": [
            ("headquarters", "Headquarters"),
            ("sales_office", "Sales Office"),
            ("regional_office", "Regional Office"),
            ("distribution_location", "Distribution Location"),
        ],
    }


@app.on_event("startup")
def _startup() -> None:
    # NEVER block Railway healthchecks. init_database + scheduler boot can exceed
    # the 30s window (volume/DB), which left production on 502.
    import threading

    def _boot() -> None:
        try:
            init_database()
            print("startup init_database ok", flush=True)
        except Exception as exc:
            print(f"startup init_database failed: {type(exc).__name__}:{exc}", flush=True)
        try:
            from m3.research.schedule_policy import startup_discovery_disabled

            if not startup_discovery_disabled():
                from m3.db import SessionLocal
                from m3.research.population_acquire import resume_incomplete_jobs

                db = SessionLocal()
                try:
                    resume_incomplete_jobs(db)
                finally:
                    db.close()
        except Exception as exc:
            print(f"startup discovery resume skipped: {type(exc).__name__}:{exc}", flush=True)
        try:
            from m3.research.scheduler import start_active_schedulers

            start_active_schedulers()
        except Exception as exc:
            print(f"startup scheduler init failed: {type(exc).__name__}:{exc}", flush=True)

    threading.Thread(target=_boot, name="m3-boot", daemon=True).start()


def _flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session_flash = {"message": message, "kind": kind}  # type: ignore[attr-defined]


def _flash_redirect(path: str, message: str, kind: str = "ok") -> RedirectResponse:
    from urllib.parse import quote

    sep = "&" if "?" in path else "?"
    return RedirectResponse(
        f"{path}{sep}flash={quote(message)}&flash_kind={quote(kind)}",
        status_code=303,
    )


def _flash_from_query(request: Request) -> dict | None:
    msg = (request.query_params.get("flash") or "").strip()
    if not msg:
        return None
    kind = (request.query_params.get("flash_kind") or "ok").strip() or "ok"
    return {"message": msg, "kind": kind}


def _ctx(request: Request, user: User | None, nav: str = "", **extra):
    flash = _flash_from_query(request) or getattr(request, "session_flash", None)
    return {
        "request": request,
        "user": user,
        "nav": nav,
        "flash": flash,
        "build": BUILD_ID,
        "catalog_max_bytes": catalog_max_bytes(),
        **extra,
    }


def _supplier_catalog_context(db: Session, supplier_id: uuid.UUID) -> dict:
    uploads = (
        db.query(CatalogUpload)
        .filter(CatalogUpload.supplier_id == supplier_id)
        .order_by(CatalogUpload.created_at.desc())
        .limit(20)
        .all()
    )
    products = (
        db.query(CatalogProduct)
        .filter(CatalogProduct.supplier_id == supplier_id)
        .order_by(CatalogProduct.row_index.asc())
        .limit(50)
        .all()
    )
    product_total = (
        db.query(CatalogProduct).filter(CatalogProduct.supplier_id == supplier_id).count()
    )
    return {
        "catalog_uploads": uploads,
        "catalog_products": products,
        "catalog_product_total": product_total,
    }


def _login_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _slim_pipe_batch(payload: object) -> dict | None:
    """Keep /healthz small — never echo per-opp result arrays."""
    if not isinstance(payload, dict):
        return None
    return {
        "candidates": payload.get("candidates"),
        "completed": payload.get("completed"),
        "advanced_steps": payload.get("advanced_steps"),
        "files_downloaded": payload.get("files_downloaded"),
        "portal_or_empty_terminals": payload.get("portal_or_empty_terminals"),
        "elapsed_sec": payload.get("elapsed_sec"),
        "workers": payload.get("workers"),
    }


@app.get("/healthz")
def healthz():
    # Keep this path cheap — heavy status was contending with research threads
    # and timing out Railway/browser checks while login still worked.
    return {"ok": True, "build": BUILD_ID}


@app.get("/healthz/detail")
def healthz_detail():
    auto_pipeline = {"started": None}
    try:
        from m3.research.nextbid_schedule import auto_pipeline_scheduler_status

        st = auto_pipeline_scheduler_status()
        last = st.get("last_result") or {}
        auto_pipeline = {
            "started": st.get("started"),
            "paused": st.get("paused"),
            "interval_sec": st.get("interval_sec"),
            "enabled": (st.get("config") or {}).get("enabled"),
            "last_ok": st.get("last_ok"),
            "running": last.get("running"),
            "started_at": last.get("started_at"),
            "finished_at": last.get("finished_at") or st.get("finished_at"),
            "advanced_steps_total": last.get("advanced_steps_total"),
            "any_timed_out": last.get("any_timed_out"),
            "phase_timings": last.get("phase_timings"),
            "parallel_docs": _slim_pipe_batch(last.get("parallel_docs")),
            "parallel_free": _slim_pipe_batch(last.get("parallel_free")),
            "error": last.get("error"),
            "skipped": last.get("skipped"),
            "last_error": st.get("last_error"),
        }
    except Exception as exc:  # noqa: BLE001
        auto_pipeline = {"started": False, "error": f"{type(exc).__name__}:{exc}"[:120]}
    quality_audit: dict = {}
    try:
        from m3.research.nextbid_schedule import production_quality_audit_scheduler_status

        qa = production_quality_audit_scheduler_status()
        last = qa.get("last_result") or {}
        quality_audit = {
            "started": qa.get("started"),
            "interval_sec": qa.get("interval_sec"),
            "last_ok": qa.get("last_ok"),
            "fixed_anything": last.get("fixed_anything"),
            "docs_recovered": ((last.get("extract_repair") or {}).get("docs_recovered")),
            "fields_repaired": ((last.get("field_scrub") or {}).get("opps_repaired")),
            "at": qa.get("at"),
        }
    except Exception as exc:  # noqa: BLE001
        quality_audit = {"started": False, "error": f"{type(exc).__name__}:{exc}"[:120]}
    sam_pdf: dict = {}
    try:
        from m3.research import sam_budget as _sb

        sam_pdf = _sb.pdf_snapshot()
    except Exception as exc:  # noqa: BLE001
        sam_pdf = {"error": f"{type(exc).__name__}:{exc}"[:120]}
    watchdog: dict = {}
    try:
        from m3.research.drain_watchdog import snapshot as watchdog_snapshot

        watchdog = watchdog_snapshot()
    except Exception as exc:  # noqa: BLE001
        watchdog = {"error": f"{type(exc).__name__}:{exc}"[:120]}
    stage_age: dict = {}
    try:
        from m3.research.parallel_lanes import parallel_lanes_status

        stage_age = ((parallel_lanes_status().get("status_file") or {}).get("stage_age")) or {}
    except Exception as exc:  # noqa: BLE001
        stage_age = {"error": f"{type(exc).__name__}:{exc}"[:120]}
    batch_orchestrator: dict = {}
    try:
        from m3.research.batch_comprehensive import batch_orchestrator_status

        batch_orchestrator = batch_orchestrator_status()
    except Exception as exc:  # noqa: BLE001
        batch_orchestrator = {"error": f"{type(exc).__name__}:{exc}"[:120]}
    scheduler_summary: dict = {}
    try:
        from m3.research.scheduler import scheduler_runtime_summary

        scheduler_summary = scheduler_runtime_summary()
    except Exception as exc:  # noqa: BLE001
        scheduler_summary = {"error": f"{type(exc).__name__}:{exc}"[:120]}
    return {
        "ok": True,
        "build": BUILD_ID,
        "batch_orchestrator": batch_orchestrator,
        "scheduler": scheduler_summary,
        "auto_pipeline": auto_pipeline,
        "quality_audit": quality_audit,
        "sam_pdf": sam_pdf,
        "watchdog": watchdog,
        "stage_age": stage_age,
    }


@app.get("/api/m3/procurement/queues")
def procurement_queues_api(user: User | None = Depends(current_user)):
    """Owner queues for verified fits vs promising/missing/restricted (Build 002P).

    Unresolved opportunities are never returned under verified_procurement_fits.
    """
    if user is None:
        return JSONResponse({"ok": False, "error": "auth_required"}, status_code=401)
    from m3.config import get_settings

    root = get_settings().data_root() / "procurement_queues"
    index_path = root / "index.json"
    if not index_path.exists():
        return {"ok": True, "queues": {}, "note": "queues_not_built_yet"}
    index = json.loads(index_path.read_text(encoding="utf-8"))
    detail: dict = {}
    for qname in (index.get("queues") or {}):
        qp = root / f"{qname}.json"
        if qp.exists():
            payload = json.loads(qp.read_text(encoding="utf-8"))
            detail[qname] = {
                "count": payload.get("count"),
                "sample": (payload.get("rows") or [])[:25],
            }
    # Guard: never surface unresolved under verified / bid-ready keys
    for protected in (
        "verified_procurement_fits",
        "qualified_commercial_evaluation",
        "bids_ready_for_owner_approval",
    ):
        if protected in detail:
            rows = detail[protected].get("sample") or []
            detail[protected]["sample"] = [
                r for r in rows if not r.get("unresolved") and (r.get("disposition") or protected)
            ]
    return {
        "ok": True,
        "build": BUILD_ID,
        "index": index,
        "queues": detail,
        "verified_never_includes_unresolved": True,
        "stage_c_is_not_bid_eligible": True,
    }


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, user: User | None = Depends(current_user)):
    if user:
        return RedirectResponse("/", status_code=303)
    return TEMPLATES.TemplateResponse("login.html", _ctx(request, None))


@app.post("/login")
def login_submit(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    user = authenticate(db, email, password)
    if not user:
        return TEMPLATES.TemplateResponse(
            "login.html",
            _ctx(request, None, flash={"message": "Invalid email or password", "kind": "err"}),
            status_code=401,
        )
    # Sam (supplier_manager) lands in Operations workspace
    landing = "/ops" if user.role == "supplier_manager" else "/"
    resp = RedirectResponse(landing, status_code=303)
    settings = get_settings()
    # Secure cookies on Railway HTTPS; allow local http for development
    host = (request.headers.get("host") or "").lower()
    secure = not host.startswith("127.0.0.1") and not host.startswith("localhost")
    resp.set_cookie(
        settings.session_cookie,
        issue_session_token(str(user.id), getattr(user, "session_version", 1) or 1),
        httponly=True,
        samesite="lax",
        secure=secure,
        max_age=settings.session_max_age_seconds,
    )
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(get_settings().session_cookie)
    return resp


@app.get("/signup", response_class=HTMLResponse)
def signup_form(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if user:
        return RedirectResponse("/", status_code=303)
    token = (request.query_params.get("token") or "").strip()
    invitation = find_valid_invitation(db, token) if token else None
    flash = None
    if token and not invitation:
        flash = {"message": "Invitation is invalid, expired, or already used.", "kind": "err"}
    return TEMPLATES.TemplateResponse(
        "signup.html",
        _ctx(
            request,
            None,
            invitation=invitation,
            token=token,
            role_label=label(invitation.role) if invitation else "",
            flash=flash,
        ),
    )


@app.post("/signup")
def signup_submit(
    request: Request,
    token: str = Form(...),
    full_name: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    db: Session = Depends(get_db),
):
    if password != password_confirm or len(password) < 10:
        return TEMPLATES.TemplateResponse(
            "signup.html",
            _ctx(
                request,
                None,
                invitation=find_valid_invitation(db, token),
                token=token,
                role_label="",
                flash={"message": "Passwords must match and be at least 10 characters.", "kind": "err"},
            ),
            status_code=400,
        )
    created = accept_invitation(db, raw_token=token, full_name=full_name, password=password)
    if not created:
        return TEMPLATES.TemplateResponse(
            "signup.html",
            _ctx(
                request,
                None,
                invitation=None,
                token=token,
                flash={"message": "Could not accept invitation. It may be expired or the email already exists.", "kind": "err"},
            ),
            status_code=400,
        )
    resp = RedirectResponse("/", status_code=303)
    settings = get_settings()
    host = (request.headers.get("host") or "").lower()
    secure = not host.startswith("127.0.0.1") and not host.startswith("localhost")
    resp.set_cookie(
        settings.session_cookie,
        issue_session_token(str(created.id), created.session_version or 1),
        httponly=True,
        samesite="lax",
        secure=secure,
        max_age=settings.session_max_age_seconds,
    )
    return resp


@app.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    # Sam's home is Quote Ready (not the legacy Ops overview)
    if user.role == "supplier_manager" and not (request.query_params.get("tab") or "").strip():
        return RedirectResponse("/ops/quote-ready", status_code=303)

    from m3.research.workflow import (
        STAGE_AWAITING_LENDER,
        STAGE_AWAITING_QUOTES,
        STAGE_READY_FOR_FINANCING,
        list_for_stage,
        tab_counts,
    )

    now = datetime.now(timezone.utc)
    heard_back: list[dict] = []
    waiting: list[dict] = []
    needs_you: list[dict] = []
    gov_updates: list[dict] = []

    # Thin inbox — do not mirror full Research / Quote Ready lists
    for o in list_for_stage(db, STAGE_AWAITING_LENDER, limit=12):
        waiting.append(
            {
                "title": o.display_title or o.title,
                "detail": "Awaiting lender",
                "when": None,
                "href": f"/ops/awaiting-lender/{o.id}",
            }
        )
    for o in list_for_stage(db, STAGE_AWAITING_QUOTES, limit=12):
        waiting.append(
            {
                "title": o.display_title or o.title,
                "detail": "Awaiting supplier quotes",
                "when": None,
                "href": f"/ops/quote-ready/{o.id}",
            }
        )
    for o in list_for_stage(db, STAGE_READY_FOR_FINANCING, limit=8):
        needs_you.append(
            {
                "title": o.display_title or o.title,
                "detail": "Ready for underwriting decision",
                "when": None,
                "href": f"/ops/underwriting/{o.id}",
            }
        )
    try:
        from m3.ops.services import manual_action_queue

        for a in manual_action_queue(db, limit=12):
            needs_you.append(
                {
                    "title": a.get("human_action") or a.get("title") or "Action",
                    "detail": a.get("title") or a.get("detail") or "",
                    "when": None,
                    "href": a.get("href") or "/opportunities",
                }
            )
    except Exception:
        pass
    try:
        overdue = (
            _supplier_directory(db.query(Supplier))
            .filter(
                Supplier.follow_up_on != None,  # noqa: E711
                Supplier.follow_up_on <= date.today(),
                or_(Supplier.data_origin.is_(None), Supplier.data_origin != "acceptance_harness"),
            )
            .order_by(Supplier.follow_up_on.asc())
            .limit(8)
            .all()
        )
        for s in overdue:
            needs_you.append(
                {
                    "title": f"Follow up · {s.name}",
                    "detail": f"Due {s.follow_up_on}",
                    "when": str(s.follow_up_on),
                    "href": f"/ops/suppliers/{s.id}",
                }
            )
    except Exception:
        pass
    try:
        amended = (
            db.query(Opportunity)
            .filter(Opportunity.status.in_(("saved", "pursuing", "researching")))
            .order_by(Opportunity.updated_at.desc())
            .limit(40)
            .all()
        )
        for o in amended:
            raw = o.raw_evidence if isinstance(o.raw_evidence, dict) else {}
            if raw.get("listing_change") or (raw.get("change_watch") or {}).get("needs_ack"):
                gov_updates.append(
                    {
                        "title": o.display_title or o.title,
                        "detail": "Government listing update",
                        "when": None,
                        "href": f"/opportunities/{o.id}",
                    }
                )
            if len(gov_updates) >= 10:
                break
    except Exception:
        pass

    source_chips = []
    try:
        from m3.config import get_settings
        from m3.research.fedsift_client import fedsift_enabled
        from m3.research.nextbid_safeguards import nextbid_safeguard_snapshot

        s = get_settings()
        source_chips = [
            {"label": "SAM", "on": bool(getattr(s, "sam_federal_discovery_enabled", False))},
            {"label": "NextBid", "on": bool(nextbid_safeguard_snapshot().get("unlocked"))},
            {"label": "FedSift", "on": bool(fedsift_enabled())},
        ]
    except Exception:
        source_chips = []

    return TEMPLATES.TemplateResponse(
        "home.html",
        _ctx(
            request,
            user,
            "dashboard",
            heard_back=heard_back[:20],
            waiting=waiting[:20],
            needs_you=needs_you[:20],
            gov_updates=gov_updates[:15],
            source_chips=source_chips,
        ),
    )


@app.get("/more", response_class=HTMLResponse)
def more_page(request: Request, user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    return TEMPLATES.TemplateResponse("more.html", _ctx(request, user, "more"))


@app.get("/opportunities/upload", response_class=HTMLResponse)
def opportunities_upload(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not has_perm(user.role, user.extra_permissions, "opportunities.read"):
        return RedirectResponse("/", status_code=303)
    from m3.models import UploadBatch
    from m3.research.batch_documents import batch_document_visibility
    from m3.research.batch_preliminary import batch_preliminary_visibility
    from m3.research.sam_sheet import load_import_status, load_last_import, start_sheet_import_worker
    from m3.research.workflow import tab_counts, ui_pipeline_tabs

    try:
        start_sheet_import_worker()
    except Exception:
        pass
    counts = tab_counts(db)
    recent_batches = (
        db.query(UploadBatch)
        .filter(UploadBatch.is_shadow.is_(False))
        .order_by(UploadBatch.created_at.desc())
        .limit(10)
        .all()
    )
    latest_batch_visibility = (
        batch_document_visibility(db, recent_batches[0].id) if recent_batches else None
    )
    latest_prelim_visibility = (
        batch_preliminary_visibility(db, recent_batches[0].id) if recent_batches else None
    )
    from m3.research.batch_comprehensive import batch_step4_visibility

    latest_step4_visibility = (
        batch_step4_visibility(db, recent_batches[0].id) if recent_batches else None
    )
    return TEMPLATES.TemplateResponse(
        "opportunities_upload.html",
        _ctx(
            request,
            user,
            "opportunities",
            pipeline_tabs=ui_pipeline_tabs(counts),
            pipeline_active="upload",
            sam_sheet_last=load_last_import(),
            sam_sheet_import=load_import_status(),
            recent_batches=recent_batches,
            latest_batch_visibility=latest_batch_visibility,
            latest_prelim_visibility=latest_prelim_visibility,
            latest_step4_visibility=latest_step4_visibility,
        ),
    )


@app.get("/ops/batches")
def ops_list_batches(
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    from m3.models import UploadBatch

    batches = (
        db.query(UploadBatch)
        .order_by(UploadBatch.created_at.desc())
        .limit(25)
        .all()
    )
    return JSONResponse(
        {
            "ok": True,
            "batches": [
                {
                    "id": str(b.id),
                    "filename": b.filename,
                    "source_type": b.source_type,
                    "status": b.status,
                    "is_shadow": bool(b.is_shadow),
                    "reference_date": b.reference_date.isoformat() if b.reference_date else None,
                    "counts": dict(b.counts_json or {}),
                    "created_at": b.created_at.isoformat() if b.created_at else None,
                }
                for b in batches
            ],
        }
    )


@app.get("/ops/batches/{batch_id}/visibility")
def ops_batch_visibility(
    batch_id: str,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    from m3.research.batch_documents import batch_document_visibility

    try:
        bid = uuid.UUID(batch_id)
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid_batch_id"}, status_code=400)
    vis = batch_document_visibility(db, bid)
    return JSONResponse(vis, status_code=200 if vis.get("ok") else 404)


@app.post("/ops/batches/{batch_id}/acquire-docs")
def ops_batch_acquire_docs(
    batch_id: str,
    max_items: int = Form(25),
    allow_keyed_fallback: bool = Form(False),
    max_keyed_calls: int = Form(0),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    from m3.research.batch_documents import run_batch_document_acquisition

    try:
        bid = uuid.UUID(batch_id)
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid_batch_id"}, status_code=400)
    res = run_batch_document_acquisition(
        db,
        bid,
        max_items=max(1, min(int(max_items or 25), 200)),
        use_public_daily_extract=True,
        allow_keyed_fallback=bool(allow_keyed_fallback),
        max_keyed_calls=max(0, min(int(max_keyed_calls or 0), 100)),
        commit=True,
    )
    return JSONResponse(res, status_code=200 if res.get("ok") else 404)


@app.get("/ops/batches/{batch_id}/preliminary")
def ops_batch_preliminary_visibility(
    batch_id: str,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    from m3.research.batch_preliminary import (
        batch_preliminary_visibility,
        query_progressive_research_queue,
    )

    try:
        bid = uuid.UUID(batch_id)
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid_batch_id"}, status_code=400)
    vis = batch_preliminary_visibility(db, bid)
    if not vis.get("ok"):
        return JSONResponse(vis, status_code=404)
    vis["progressive_queue_top25"] = query_progressive_research_queue(db, bid, limit=25)
    return JSONResponse(vis)


@app.post("/ops/batches/{batch_id}/qualify-prelim")
def ops_batch_qualify_prelim(
    batch_id: str,
    max_items: int = Form(50),
    include_pending_docs: bool = Form(True),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    from m3.research.batch_preliminary import run_batch_preliminary_qualification

    try:
        bid = uuid.UUID(batch_id)
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid_batch_id"}, status_code=400)
    res = run_batch_preliminary_qualification(
        db,
        bid,
        max_items=max(1, min(int(max_items or 50), 500)),
        include_pending_docs=bool(include_pending_docs),
        respect_preferred_cap=True,
        commit=True,
    )
    return JSONResponse(res, status_code=200 if res.get("ok") else 404)


@app.get("/ops/batches/{batch_id}/step4")
def ops_batch_step4_visibility(
    batch_id: str,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not has_perm(user.role, user.extra_permissions, "opportunities.read"):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    from m3.research.batch_comprehensive import batch_step4_visibility

    try:
        bid = uuid.UUID(batch_id)
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid_batch_id"}, status_code=400)
    vis = batch_step4_visibility(db, bid)
    return JSONResponse(vis, status_code=200 if vis.get("ok") else 404)


@app.post("/ops/batches/{batch_id}/run-step4")
def ops_batch_run_step4(
    batch_id: str,
    max_items: int = Form(15),
    include_investigations: bool = Form(True),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    from m3.research.batch_comprehensive import run_batch_step4_orchestrator

    try:
        bid = uuid.UUID(batch_id)
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid_batch_id"}, status_code=400)
    res = run_batch_step4_orchestrator(
        db,
        bid,
        max_items=max(1, min(int(max_items or 15), 100)),
        include_investigations=bool(include_investigations),
        respect_preferred_cap=True,
        commit=True,
    )
    return JSONResponse(res, status_code=200 if res.get("ok") else 404)


# ---- Opportunities ----
@app.get("/opportunities", response_class=HTMLResponse)
def opportunities_list(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    if not has_perm(user.role, user.extra_permissions, "opportunities.read"):
        return RedirectResponse("/", status_code=303)

    from m3.research.workflow import (
        TAB_DEFS,
        STAGE_IN_PIPELINE,
        STAGE_READY_FOR_QUOTE,
        STAGE_AWAITING_QUOTES,
        list_for_stage,
        sync_workflow_stage,
        tab_counts,
        ui_pipeline_tabs,
    )

    # Default human queue is Research (Worth is background-only).
    wf = (request.query_params.get("wf") or STAGE_IN_PIPELINE).strip().lower()
    valid_wf = {k for k, _ in TAB_DEFS}
    if wf not in valid_wf:
        wf = STAGE_IN_PIPELINE
    # Quote Ready UI covers awaiting_quotes too when opened via list
    if wf == STAGE_AWAITING_QUOTES:
        return RedirectResponse("/ops/quote-ready", status_code=303)
    if wf == STAGE_READY_FOR_QUOTE:
        return RedirectResponse("/ops/quote-ready", status_code=303)
    sort = (request.query_params.get("sort") or "deadline").strip().lower()
    if sort not in {"deadline", "value", "completion"}:
        sort = "deadline"

    counts = tab_counts(db)
    items = list_for_stage(db, wf, limit=80, sort=sort)

    # Light sync for unlabeled rows in this page only (keeps list fast)
    synced = 0
    for o in items:
        ev = o.raw_evidence if isinstance(o.raw_evidence, dict) else {}
        if not (isinstance(ev.get("workflow"), dict) and ev["workflow"].get("stage")):
            try:
                sync_workflow_stage(o)
                db.add(o)
                synced += 1
            except Exception:
                pass
        if synced >= 25:
            break
    if synced:
        try:
            db.commit()
            counts = tab_counts(db)
            items = list_for_stage(db, wf, limit=80, sort=sort)
        except Exception:
            db.rollback()

    rows = []
    for o in items:
        item = _opp_item_from_model(o)
        ev = o.raw_evidence if isinstance(o.raw_evidence, dict) else {}
        _sup = ev.get("supplier_research") if isinstance(ev.get("supplier_research"), dict) else {}
        catalog_n = int(_sup.get("match_count") or 0)
        row = enrich_discovery_item(item, saved=True, catalog_matches=catalog_n)
        _amt = ((ev.get("value_research") or {}).get("amount"))
        if _amt is None:
            _amt = o.estimated_value_max if o.estimated_value_max is not None else o.estimated_value_min
        if _amt is not None and not (0 < float(_amt) <= 10_000_000_000):
            _amt = None
        row["estimate_amount"] = float(_amt) if _amt is not None else None
        row["value_state"] = "known" if row["estimate_amount"] is not None else "unknown"
        row["saved_id"] = str(o.id)
        row["official_url"] = o.official_url
        row["status_label"] = label(o.status)
        wf_blob = ev.get("workflow") if isinstance(ev.get("workflow"), dict) else {}
        row["workflow_stage"] = wf_blob.get("stage") or wf
        row["workflow_reason"] = wf_blob.get("reason") or wf_blob.get("hold_reason") or wf_blob.get("reject_reason") or ""
        cl = ev.get("research_checklist") if isinstance(ev.get("research_checklist"), dict) else {}
        audit = cl.get("last_audit") if isinstance(cl.get("last_audit"), dict) else {}
        row["research_percent"] = audit.get("percent")
        if row["research_percent"] is None:
            try:
                from m3.research.research_checklist import completion_stats, ensure_checklist_skeleton

                row["research_percent"] = completion_stats(ensure_checklist_skeleton(o)).get("percent")
            except Exception:
                row["research_percent"] = None
        adv = ev.get("advanced_research") if isinstance(ev.get("advanced_research"), dict) else {}
        row["research_activity"] = adv.get("stage") or (ev.get("auto_pipeline") or {}).get("next_action") or ""
        row["paused_reason"] = (cl.get("paused_reason") if isinstance(cl, dict) else None) or ""
        if wf == STAGE_IN_PIPELINE:
            row["show_pipeline_meta"] = True
        rows.append(row)

    pipeline_tabs = ui_pipeline_tabs(counts)
    pipeline_active = wf if wf != "worth_investigating" else STAGE_IN_PIPELINE
    return TEMPLATES.TemplateResponse(
        "opportunities_list.html",
        _ctx(
            request,
            user,
            "opportunities",
            rows=rows,
            opp_tab="saved",
            pipeline_tabs=pipeline_tabs,
            pipeline_active=pipeline_active,
            workflow_tabs=pipeline_tabs,
            workflow_filter=wf,
            sort_filter=sort,
            value_state_counts={
                "known": sum(1 for r in rows if r.get("value_state") == "known"),
                "partial": 0,
                "unknown": sum(1 for r in rows if r.get("value_state") == "unknown"),
            },
        ),
    )


@app.get("/opportunities/find", response_class=HTMLResponse)
def opportunities_find(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    if not has_perm(user.role, user.extra_permissions, "opportunities.search"):
        return RedirectResponse("/", status_code=303)

    qp = request.query_params
    profile_id = qp.get("profile")
    filters = {
        "keyword": qp.get("keyword") or "",
        "search_mode": qp.get("search_mode") or "broad",
        "exclude_keywords": qp.get("exclude_keywords") or "",
        "value_bands": qp.getlist("value_bands"),
        "custom_value_min": qp.get("custom_value_min") or None,
        "custom_value_max": qp.get("custom_value_max") or None,
        "include_unknown_value": qp.get("include_unknown_value") == "1" or not qp.getlist("value_bands"),
        "set_asides": qp.getlist("set_asides"),
        "states": [s.strip().upper() for s in (qp.get("states") or "").split(",") if s.strip()],
        "states_raw": qp.get("states") or "",
        "product_categories": [c.strip() for c in (qp.get("product_categories") or "").split(",") if c.strip()],
        "categories_raw": qp.get("product_categories") or "",
        "days_remaining_max": qp.get("days_remaining_max") or None,
        "product_resale_only": qp.get("product_resale_only", "1") == "1",
        "discover_sources": (qp.getlist("discover_sources") or ["1"])[-1],
    }
    if profile_id:
        prof = db.get(SearchProfile, profile_id)
        if prof and prof.owner_id == user.id:
            filters.update(prof.filters or {})
            filters["states_raw"] = ",".join(filters.get("states") or [])
            filters["categories_raw"] = ",".join(filters.get("product_categories") or [])
            filters["product_resale_only"] = bool(filters.get("product_resale_only", True))

    ran = any(
        k in qp
        for k in (
            "keyword",
            "value_bands",
            "states",
            "product_categories",
            "run",
            "profile",
            "set_asides",
            "continue_run",
        )
    )
    result = {
        "count": 0,
        "items": [],
        "sources_succeeded": [],
        "limitations": [],
        "unfiltered_count": 0,
        "run_id": None,
        "progress": {},
        "incomplete": False,
        "all_matching_count": 0,
        "estimated_cost_usd": 0,
    }
    if ran:
        for key in ("custom_value_min", "custom_value_max", "days_remaining_max"):
            if filters[key] in ("", None):
                filters[key] = None
            else:
                try:
                    filters[key] = float(filters[key]) if key != "days_remaining_max" else int(filters[key])
                except ValueError:
                    filters[key] = None
        continue_id = None
        if qp.get("continue_run"):
            try:
                continue_id = uuid.UUID(qp.get("continue_run") or "")
            except ValueError:
                continue_id = None
        try:
            page_offset = int(qp.get("offset") or 0)
        except ValueError:
            page_offset = 0
        page_size = get_settings().research_display_page_size
        result = run_contract_discovery(
            db,
            user_id=user.id,
            filters=filters,
            limit=page_size,
            offset=page_offset,
            continue_run_id=continue_id,
            # Build 002A: OpenAI source discovery on by default; opt out with discover_sources=0
            # Hidden+checkbox may yield ["0","1"] — use last value
            enable_openai_sources=(
                (qp.getlist("discover_sources") or ["1"])[-1] != "0"
            ),
        )
        if qp.get("save_profile"):
            name = f"Search {datetime.utcnow().strftime('%Y-%m-%d %H:%M')}"
            db.add(SearchProfile(owner_id=user.id, name=name, kind="contracts", filters=filters))
            db.commit()

    saved_keys = {r[0] for r in db.query(Opportunity.external_key).all() if r[0]}
    rows = []
    for item in result.get("items") or []:
        matches = _catalog_match_count(db, item)
        row = enrich_discovery_item(item, saved=item.get("external_key") in saved_keys, catalog_matches=matches)
        if item.get("external_key") in saved_keys:
            opp = db.query(Opportunity).filter_by(external_key=item["external_key"]).one_or_none()
            if opp:
                row["saved_id"] = str(opp.id)
        rows.append(row)

    # Preserve filter context for return links / save redirects
    qdict = []
    for k, v in qp.multi_items():
        if k not in {"save_profile"}:
            qdict.append((k, v))
    if not any(k == "run" for k, _ in qdict) and ran:
        qdict.append(("run", "1"))
    return_to = "/opportunities/find"
    if qdict:
        return_to += "?" + urlencode(qdict)

    value_options = [
        ("under_5k", "Under $5,000"),
        ("5k_15k", "$5,000–$15,000"),
        ("15k_50k", "$15,000–$50,000"),
        ("50k_150k", "$50,000–$150,000"),
        ("150k_500k", "$150,000–$500,000"),
        ("500k_1m", "$500,000–$1M"),
        ("over_1m", "Over $1M"),
        ("unknown", "Unknown value"),
    ]
    set_aside_options = [
        ("total_small_business", "Total small business"),
        ("partial_small_business", "Partial small business"),
        ("8a", "8(a)"),
        ("hubzone", "HUBZone"),
        ("sdvosb", "SDVOSB"),
        ("vosb", "VOSB"),
        ("wosb", "WOSB"),
        ("edwosb", "EDWOSB"),
        ("unrestricted", "Unrestricted"),
        ("state_local_preference", "State/local preference"),
        ("other", "Other"),
        ("unknown", "Unknown"),
    ]
    flash = None
    if qp.get("saved") == "1":
        flash = {"message": "Opportunity saved. You are still in your search results.", "kind": "ok"}
    return TEMPLATES.TemplateResponse(
        "opportunities_find.html",
        _ctx(
            request,
            user,
            "opportunities",
            filters=filters,
            ran=ran,
            result=result,
            progress=result.get("progress") or {},
            rows=rows,
            run_id=result.get("run_id"),
            return_to=return_to,
            value_options=value_options,
            set_aside_options=set_aside_options,
            search_modes=[
                ("broad", "Broad product search"),
                ("exact_phrase", "Exact phrase"),
                ("exact_mpn", "Exact part number"),
            ],
            opp_tab="filter",
            flash=flash,
            spend=spending_snapshot(db, user_id=user.id) if is_primary_owner(user) else None,
        ),
    )


@app.get("/api/research/runs/{run_id}")
def api_research_run(run_id: uuid.UUID, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return {"ok": False, "error": "login_required"}
    run = db.get(ResearchRun, run_id)
    if not run:
        return {"ok": False, "error": "not_found"}
    return {
        "ok": True,
        "run_id": str(run.id),
        "status": run.status,
        "result_count": run.result_count,
        "progress": run.progress or {},
        "estimated_cost_usd": run.estimated_cost_usd,
        "sources_succeeded": run.sources_succeeded or [],
        "limitations": (run.limitations or [])[:10],
        "incomplete": (run.progress or {}).get("incomplete"),
    }


@app.post("/api/research/runs/{run_id}/cancel")
def api_research_cancel(run_id: uuid.UUID, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return {"ok": False}
    return {"ok": cancel_research_run(db, run_id)}


@app.post("/opportunities/save")
async def opportunities_save(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user or not has_perm(user.role, user.extra_permissions, "opportunities.write"):
        return RedirectResponse("/login", status_code=303)
    form = await request.form()
    raw = str(form.get("payload") or "")
    return_to = str(form.get("return_to") or "/opportunities/find")
    anchor = str(form.get("anchor") or "")
    try:
        item = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
    except Exception:
        return RedirectResponse(return_to or "/opportunities/find", status_code=303)
    save_opportunity(db, item, user)
    # Stay in filter/results context
    sep = "&" if "?" in return_to else "?"
    dest = f"{return_to}{sep}saved=1"
    if anchor:
        dest += f"#{anchor}"
    return RedirectResponse(dest, status_code=303)


@app.get("/opportunities/searches", response_class=HTMLResponse)
def opportunity_searches(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    profiles = db.query(SearchProfile).filter_by(owner_id=user.id, kind="contracts").order_by(SearchProfile.created_at.desc()).all()
    return TEMPLATES.TemplateResponse(
        "searches.html", _ctx(request, user, "opportunities", profiles=profiles, opp_tab="searches")
    )


@app.get("/opportunities/discover/{run_id}/{external_key}", response_class=HTMLResponse)
def opportunity_discover_detail(
    run_id: uuid.UUID,
    external_key: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    run = db.get(ResearchRun, run_id)
    item = None
    if run and isinstance(run.result_snapshot, list):
        for it in run.result_snapshot:
            if isinstance(it, dict) and it.get("external_key") == external_key:
                item = it
                break
    if not item:
        return RedirectResponse("/opportunities/find", status_code=303)
    saved = db.query(Opportunity).filter_by(external_key=external_key).one_or_none()
    matches = []
    for t in re.findall(r"\b[A-Z0-9][A-Z0-9\-]{3,}\b", str(item.get("title") or "").upper())[:8]:
        matches.extend(exact_mpn_matches(db, t))
    return_to = request.query_params.get("return_to") or "/opportunities/find"
    hist = item.get("_historical_awards") or []
    commercial = _commercial_from_item(item, matches)
    action_base = f"/opportunities/discover/{run_id}/{external_key}"
    pkg_view = _package_view(db, item, opportunity_id=saved.id if saved else None, action_base=action_base)
    return TEMPLATES.TemplateResponse(
        "opportunity_detail.html",
        _ctx(
            request,
            user,
            "opportunities",
            display=_detail_display(item),
            official_url=item.get("official_url"),
            saved_id=str(saved.id) if saved else None,
            payload=_b64json(item) if not saved else None,
            notes=saved.notes if saved else "",
            assigned_label="Unassigned",
            assigned_id=None,
            saved_by_label="Not saved",
            status_label="Discovered",
            can_write=has_perm(user.role, user.extra_permissions, "opportunities.write"),
            assignable_users=[],
            catalog_matches=matches[:20],
            historical_awards=hist,
            commercial=commercial,
            research_target=f"/opportunities/discover/{run_id}/{external_key}/research",
            return_to=return_to,
            opp_tab="filter",
            **pkg_view,
        ),
    )


def _commercial_from_item(item: dict, matches: list) -> dict:
    qty = None
    try:
        raw_q = item.get("quantity")
        if raw_q not in (None, ""):
            qty = float(re.sub(r"[^\d.]", "", str(raw_q).split()[0]))
    except Exception:
        qty = None
    cat = matches[0] if matches else None
    if isinstance(cat, dict):
        cat_price = cat.get("published_price")
        cat_supplier = str(cat.get("supplier_id") or "")
        cat_date = str(cat.get("price_effective_date") or "")
    else:
        cat_price = getattr(cat, "published_price", None) if cat else None
        cat_supplier = str(getattr(cat, "supplier_id", "") or "") if cat else None
        cat_date = str(getattr(cat, "price_effective_date", "") or "") if cat else None
    hist = (item.get("_historical_awards") or [None])[0]
    hist_price = None
    hist_match = None
    hist_reason = None
    hist_relevance = None
    if isinstance(hist, dict):
        try:
            hist_price = float(re.sub(r"[^\d.]", "", str(hist.get("unit_price") or ""))) if hist.get("unit_price") else None
        except Exception:
            hist_price = None
        hist_match = hist.get("match_class") or hist.get("match_type")
        hist_reason = hist.get("match_reason")
        hist_relevance = hist.get("relevance")
    return build_commercial_evidence(
        quantity=qty,
        historical_unit_price=hist_price,
        historical_match_type=hist_match,
        historical_match_reason=hist_reason,
        historical_relevance=hist_relevance,
        catalog_unit_price=cat_price,
        catalog_supplier=cat_supplier,
        catalog_effective_date=cat_date,
    )


@app.post("/opportunities/discover/{run_id}/{external_key}/research")
def opportunity_discover_research(
    run_id: uuid.UUID,
    external_key: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    run = db.get(ResearchRun, run_id)
    item = None
    idx = None
    if run and isinstance(run.result_snapshot, list):
        for i, it in enumerate(run.result_snapshot):
            if isinstance(it, dict) and it.get("external_key") == external_key:
                item = it
                idx = i
                break
    if not item:
        return RedirectResponse("/opportunities/find", status_code=303)
    q = f"{item.get('title') or ''} {item.get('buyer_name') or ''} {item.get('solicitation_number') or ''}".strip()
    hist = run_historical_award_research(
        db,
        user_id=user.id,
        query=q,
        product=item.get("title"),
        buyer=item.get("buyer_name"),
        part_number=item.get("part_number"),
    )
    item["_historical_awards"] = hist.get("awards") or []
    item["_historical_research_cost"] = hist.get("estimated_cost_usd")
    if idx is not None and run:
        snap = list(run.result_snapshot or [])
        snap[idx] = item
        run.result_snapshot = snap
        db.add(run)
        db.commit()
    return_to = request.query_params.get("return_to") or f"/opportunities/discover/{run_id}/{external_key}"
    return RedirectResponse(return_to, status_code=303)


@app.get("/opportunities/{opportunity_id}", response_class=HTMLResponse)
def opportunity_detail(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return RedirectResponse("/opportunities", status_code=303)
    item = _opp_item_from_model(opp)
    matches = []
    for t in re.findall(r"\b[A-Z0-9][A-Z0-9\-]{3,}\b", (opp.title or "").upper())[:8]:
        matches.extend(exact_mpn_matches(db, t))
    assignee = db.get(User, opp.assigned_to) if opp.assigned_to else None
    saver = db.get(User, opp.saved_by) if opp.saved_by else None
    return_to = request.query_params.get("return_to") or "/opportunities"
    assignable = []
    if has_perm(user.role, user.extra_permissions, "opportunities.write"):
        assignable = db.query(User).filter(User.is_active.is_(True)).order_by(User.full_name.asc()).all()
    # Optional: show awards from the research run just completed (?awards_run=)
    historical_awards = list(item.get("_historical_awards") or [])
    awards_run_id = request.query_params.get("awards_run")
    if awards_run_id and not historical_awards:
        try:
            hist_run = db.get(ResearchRun, uuid.UUID(str(awards_run_id)))
            if hist_run and hist_run.objective == "historical_awards":
                snap = hist_run.result_snapshot
                if isinstance(snap, list):
                    historical_awards = [a for a in snap if isinstance(a, dict)]
                    item["_historical_awards"] = historical_awards
        except Exception:
            pass
    commercial = _commercial_from_item(item, matches)
    pkg_view = _package_view(db, item, opportunity_id=opp.id, action_base=f"/opportunities/{opp.id}")
    ev = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
    _dual_ev = ev.get("dual_pass") if isinstance(ev.get("dual_pass"), dict) else {}
    _vr_ev = ev.get("value_research") if isinstance(ev.get("value_research"), dict) else {}
    from m3.research.valuation import parse_shipping_place, valuation_line_completeness

    value_completeness = valuation_line_completeness(
        dual_pass=_dual_ev, value_research=_vr_ev
    )
    value_profile = {
        "amount": _vr_ev.get("amount"),
        "cls": _vr_ev.get("class"),
        "source": _vr_ev.get("source"),
        "line_item_estimates": _vr_ev.get("line_item_estimates") or [],
        "estimate_partial": bool(
            _vr_ev.get("estimate_partial") or value_completeness.get("estimate_partial")
        ),
        "margin_floor": _vr_ev.get("margin_floor"),
        "ballpark": _vr_ev.get("ballpark") or {},
        "signals": _vr_ev.get("signals") or [],
        "sources_checked": _vr_ev.get("sources_checked") or [],
        "sources_exhausted": bool(_vr_ev.get("sources_exhausted")),
        "quantity_basis": _vr_ev.get("quantity_basis"),
        "published_estimates": _vr_ev.get("published_estimates") or [],
        "completeness": value_completeness,
        "unpriced_line_count": _vr_ev.get("unpriced_line_count"),
    }
    place = parse_shipping_place(
        _dual_ev.get("shipping_delivery") if isinstance(_dual_ev.get("shipping_delivery"), dict) else {}
    )
    doc_profile = {
        "review_complete": bool(_dual_ev.get("review_complete")),
        "line_items": _dual_ev.get("line_items") or [],
        "line_items_complete": bool(_dual_ev.get("line_items_complete")),
        "award_basis": _dual_ev.get("award_basis") or {},
        "shipping_delivery": _dual_ev.get("shipping_delivery") or {},
        "clarifications": _dual_ev.get("clarifications") or [],
        "place": place,
    }
    from m3.research.auto_pipeline import (
        _scope_and_license_blockers,
        _title_non_product_blocker,
        apply_worth_reviewing_flag,
    )
    from m3.research.research_complete import (
        build_research_package,
        evaluate_research_completion,
    )

    # Scrub sticky Worth flags when title/scope says we cannot bid this.
    if ev.get("worth_reviewing_commercial") or ev.get("owner_pursuit_review"):
        if _title_non_product_blocker(opp) or _scope_and_license_blockers(opp):
            apply_worth_reviewing_flag(opp)
            db.add(opp)
            db.commit()
            ev = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}

    research_completion = evaluate_research_completion(opp)
    research_checklist_ui = None
    try:
        from m3.research.budget import opportunity_cost_rollup
        from m3.research.research_checklist import (
            completion_stats,
            persist_checklist,
            sync_checklist_from_evidence,
            ui_payload,
        )

        cl = sync_checklist_from_evidence(opp)
        persist_checklist(opp, cl)
        db.add(opp)
        db.commit()
        research_checklist_ui = ui_payload(opp, refresh=False)
        st = completion_stats(cl)
        research_checklist_ui.update(
            {
                "percent": st["percent"],
                "outstanding": st["outstanding"],
                "blockers": st["blockers"],
                "disqualifying": st["disqualifying"],
                "paused_reason": cl.get("paused_reason"),
                "items": research_checklist_ui.get("items") or [],
            }
        )
        # Refresh item statuses from persisted checklist
        items_map = (cl.get("items") or {}) if isinstance(cl.get("items"), dict) else {}
        for row in research_checklist_ui.get("items") or []:
            src = items_map.get(row.get("key")) if isinstance(items_map.get(row.get("key")), dict) else {}
            if src:
                row["status"] = src.get("status") or row.get("status")
                row["explanation"] = src.get("explanation") or ""
                row["evidence"] = src.get("evidence") or []
                row["sources"] = src.get("sources") or []
        try:
            research_checklist_ui["cost"] = opportunity_cost_rollup(db, str(opp.id))
        except Exception:
            research_checklist_ui["cost"] = None
    except Exception:
        research_checklist_ui = None
    stage_b_ui = None
    try:
        from m3.research.eligibility_rank import apply_stage_b, should_stop_spend

        sb = ev.get("stage_b") if isinstance(ev.get("stage_b"), dict) else None
        if not sb:
            sb = apply_stage_b(opp, persist=True)
            db.add(opp)
            db.commit()
            ev = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else ev
        stage_b_ui = {
            "eligibility_result": (sb.get("eligibility") or {}).get("result"),
            "eligibility_reasons": (sb.get("eligibility") or {}).get("reasons") or [],
            "rank_score": ((sb.get("ranking") or {}).get("score")),
            "value_amount": (sb.get("value") or {}).get("amount"),
            "value_source": (sb.get("value") or {}).get("source"),
            "stop_spend": bool(sb.get("stop_spend") or should_stop_spend(opp)),
            "hold": ev.get("stage_b_hold") if isinstance(ev.get("stage_b_hold"), dict) else None,
            "potential_profit": (sb.get("potential_profitability") or {}).get("potential_pretax_profit"),
            "max_supplier_cost": (sb.get("potential_profitability") or {}).get(
                "max_allowable_supplier_cost"
            ),
            "bid_ready_floor_usd": sb.get("bid_ready_profit_floor_usd"),
            "rank_prefer_usd": sb.get("rank_prefer_value_usd"),
            "rank_prefer_high_usd": sb.get("rank_prefer_value_high_usd"),
        }
    except Exception:
        stage_b_ui = None
    stage_c_ui = None
    go_docs_ui = None
    try:
        from m3.research.go_word_docs import load_go_docs_meta
        from m3.research.notice_resolve import extract_hex_from_opportunity
        from m3.research.stage_c_go import stage_c_state

        sc = stage_c_state(opp)
        stage_c_ui = {
            "status": sc.get("status"),
            "hex_notice_id": sc.get("hex_notice_id") or extract_hex_from_opportunity(opp),
            "steps": sc.get("steps") or [],
            "completion_audit": sc.get("completion_audit"),
            "download": sc.get("download"),
            "resource_inventory": sc.get("resource_inventory"),
        }
        go_docs_ui = load_go_docs_meta(opp)
    except Exception:
        stage_c_ui = None
        go_docs_ui = None
    research_package = ev.get("research_package")
    if not isinstance(research_package, dict):
        research_package = build_research_package(opp)
    openai_pursuit = None
    stage = (opp.readiness_stage or "").strip()
    advanced_done = stage in {
        "bid_ready",
        "owner_approved",
        "submitted",
        "awarded",
    }
    # Keep `commercial` as the benchmark dict for the template — do NOT overwrite
    # it with a bool (that caused Internal Server Error on every detail open).
    worth_flag = bool(ev.get("worth_reviewing_commercial") or ev.get("owner_pursuit_review"))
    # Worth Reviewing banner only when research-complete + commercial (or already bid-ready+).
    show_pursuit = bool(
        (worth_flag and research_completion.get("research_complete")) or advanced_done
    ) and not (ev.get("pursuit_dismissed_at") and not worth_flag and not advanced_done)
    if show_pursuit:
        openai_pursuit = {
            "quote_ready": bool(ev.get("openai_supplier_quote_ready")),
            "match_reason": (
                ", ".join(ev.get("worth_reviewing_reasons") or [])
                or ev.get("openai_match_reason")
                or ev.get("match_reason")
                or ""
            ),
            "readiness_stage": stage or "discovered",
            "research_complete": True,
            "documents_read": bool(research_completion.get("documents_read")),
            "manual_actions": (research_package.get("remaining_manual_actions") or [])[:6],
        }
    from m3.research.workflow import (
        STAGE_AWAITING_LENDER,
        STAGE_IN_PIPELINE,
        STAGE_READY_FOR_FINANCING,
        STAGE_READY_FOR_QUOTE,
        STAGE_READY_TO_BID,
        tab_counts,
        ui_pipeline_tabs,
    )

    wf_blob = ev.get("workflow") if isinstance(ev.get("workflow"), dict) else {}
    workflow_stage = str(wf_blob.get("stage") or STAGE_IN_PIPELINE)
    primary_cta_href = f"/opportunities/{opp.id}"
    primary_cta_label = "Continue"
    if workflow_stage == STAGE_READY_FOR_QUOTE:
        primary_cta_href = f"/ops/quote-ready/{opp.id}"
        primary_cta_label = "Enter quotes"
    elif workflow_stage == STAGE_READY_FOR_FINANCING:
        primary_cta_href = f"/ops/underwriting/{opp.id}"
        primary_cta_label = "Underwrite"
    elif workflow_stage == STAGE_AWAITING_LENDER:
        primary_cta_href = f"/ops/awaiting-lender/{opp.id}"
        primary_cta_label = "Lender package"
    elif workflow_stage == STAGE_READY_TO_BID:
        primary_cta_href = f"/opportunities/{opp.id}"
        primary_cta_label = "Ready to bid"
    _amt = ((ev.get("value_research") or {}).get("amount"))
    if _amt is None:
        _amt = opp.estimated_value_max if opp.estimated_value_max is not None else opp.estimated_value_min
    try:
        estimate_amount = float(_amt) if _amt is not None else None
    except Exception:
        estimate_amount = None

    return TEMPLATES.TemplateResponse(
        "opportunity_detail.html",
        _ctx(
            request,
            user,
            "opportunities",
            display=_detail_display(item),
            official_url=opp.official_url,
            saved_id=str(opp.id),
            payload=None,
            notes=opp.notes or "",
            assigned_label=assignee.full_name if assignee else "Unassigned",
            assigned_id=opp.assigned_to,
            saved_by_label=(f"{saver.full_name} ({opp.created_at})" if saver else "Unknown"),
            status_label=label(opp.status),
            can_write=has_perm(user.role, user.extra_permissions, "opportunities.write"),
            assignable_users=assignable,
            catalog_matches=matches[:20],
            historical_awards=historical_awards,
            commercial=commercial,
            research_target=f"/opportunities/{opp.id}/research-awards",
            return_to=return_to,
            opp_tab="saved",
            openai_pursuit=openai_pursuit,
            doc_profile=doc_profile,
            value_profile=value_profile,
            research_completion=research_completion,
            research_package=research_package,
            research_checklist=research_checklist_ui,
            stage_b=stage_b_ui,
            stage_c=stage_c_ui,
            go_docs=go_docs_ui,
            pipeline_tabs=ui_pipeline_tabs(tab_counts(db)),
            pipeline_active=workflow_stage if workflow_stage != "worth_investigating" else STAGE_IN_PIPELINE,
            workflow_stage=workflow_stage,
            primary_cta_href=primary_cta_href,
            primary_cta_label=primary_cta_label,
            estimate_amount=estimate_amount,
            **pkg_view,
        ),
    )


@app.post("/opportunities/{opportunity_id}/stage-c")
async def opportunity_stage_c(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """Admit advanced queue + resolve hex + list attachments (network only if SAM unlocked)."""
    if not user:
        return _login_redirect()
    if not has_perm(user.role, user.extra_permissions, "opportunities.write"):
        return RedirectResponse(f"/opportunities/{opportunity_id}", status_code=303)
    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return RedirectResponse("/opportunities", status_code=303)
    form = await request.form()
    allow_network = str(form.get("allow_network") or "") == "1"
    download = str(form.get("download") or "") == "1"
    from m3.research.stage_c_go import run_stage_c_pipeline

    result = run_stage_c_pipeline(
        db, opp, allow_network=allow_network, download=download and allow_network
    )
    db.add(opp)
    db.commit()
    q = "stage_c=ok" if result.get("ok") else "stage_c=err"
    return RedirectResponse(f"/opportunities/{opportunity_id}?{q}", status_code=303)


@app.post("/opportunities/{opportunity_id}/go-docs")
async def opportunity_go_docs(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not has_perm(user.role, user.extra_permissions, "opportunities.write"):
        return RedirectResponse(f"/opportunities/{opportunity_id}", status_code=303)
    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return RedirectResponse("/opportunities", status_code=303)
    from m3.research.go_word_docs import generate_go_word_docs

    result = generate_go_word_docs(opp, require_audit=True)
    db.add(opp)
    db.commit()
    q = "go_docs=ok" if result.get("ok") else "go_docs=err"
    return RedirectResponse(f"/opportunities/{opportunity_id}?{q}", status_code=303)


@app.get("/opportunities/{opportunity_id}/go-docs/{kind}")
def opportunity_go_docs_download(
    opportunity_id: uuid.UUID,
    kind: str,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return RedirectResponse("/opportunities", status_code=303)
    from pathlib import Path as _P

    from m3.research.go_word_docs import load_go_docs_meta

    meta = load_go_docs_meta(opp) or {}
    path = meta.get("suppliers_path") if kind == "suppliers" else meta.get("finance_path")
    if kind not in {"suppliers", "finance"} or not path:
        return RedirectResponse(f"/opportunities/{opportunity_id}?go_docs=err", status_code=303)
    fp = _P(str(path))
    if not fp.is_file():
        return RedirectResponse(f"/opportunities/{opportunity_id}?go_docs=err", status_code=303)
    return FileResponse(
        fp,
        filename=fp.name,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


@app.post("/opportunities/{opportunity_id}/dismiss-pursuit")
async def opportunity_dismiss_pursuit(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not has_perm(user.role, user.extra_permissions, "opportunities.write"):
        return RedirectResponse(f"/opportunities/{opportunity_id}", status_code=303)
    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return RedirectResponse("/opportunities", status_code=303)
    ev = dict(opp.raw_evidence or {}) if isinstance(opp.raw_evidence, dict) else {}
    ev["owner_pursuit_review"] = False
    ev["pursuit_dismissed_at"] = datetime.now(timezone.utc).isoformat()
    ev["pursuit_dismissed_by"] = str(user.id)
    opp.raw_evidence = ev
    db.add(opp)
    record_audit(
        db,
        action="opportunity.pursuit_dismissed",
        entity_type="opportunity",
        entity_id=str(opp.id),
        actor_user_id=user.id,
        actor_label=user.email or user.full_name or "user",
        origin="manual",
        after={"solicitation_number": opp.solicitation_number},
    )
    db.commit()
    form = await request.form()
    return_to = str(form.get("return_to") or f"/opportunities/{opportunity_id}")
    if not return_to.startswith("/"):
        return_to = f"/opportunities/{opportunity_id}"
    return RedirectResponse(return_to, status_code=303)


@app.post("/opportunities/{opportunity_id}/acknowledge-change")
async def opportunity_acknowledge_change(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not has_perm(user.role, user.extra_permissions, "opportunities.write"):
        return RedirectResponse(f"/opportunities/{opportunity_id}", status_code=303)
    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return RedirectResponse("/opportunities", status_code=303)
    from m3.research.change_watch import acknowledge_change, acknowledge_listing_change

    acknowledge_listing_change(opp)
    pkgs = (
        db.query(SolicitationPackage)
        .filter(SolicitationPackage.opportunity_id == opp.id)
        .all()
    )
    for pkg in pkgs:
        acknowledge_change(pkg)
        db.add(pkg)
    db.add(opp)
    record_audit(
        db,
        action="solicitation.change_acknowledged",
        entity_type="opportunity",
        entity_id=str(opp.id),
        actor_user_id=user.id,
        actor_label=user.email or user.full_name or "user",
        origin="manual",
        after={"solicitation_number": opp.solicitation_number, "source_key": opp.source_key},
    )
    db.commit()
    form = await request.form()
    return_to = str(form.get("return_to") or f"/opportunities/{opportunity_id}")
    if not return_to.startswith("/"):
        return_to = f"/opportunities/{opportunity_id}"
    return RedirectResponse(return_to, status_code=303)


@app.post("/opportunities/{opportunity_id}/research-awards")
def opportunity_research_awards(
    opportunity_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return RedirectResponse("/opportunities", status_code=303)
    hist = run_historical_award_research(
        db,
        user_id=user.id,
        query=f"{opp.title} {opp.buyer_name or ''} {opp.solicitation_number or ''}",
        product=opp.title,
        buyer=opp.buyer_name,
    )
    # Store on opportunity notes meta via audit only — do not invent CRM fields
    record_audit(
        db,
        action="research.historical_awards",
        entity_type="opportunity",
        entity_id=str(opp.id),
        actor_user_id=user.id,
        actor_label=user.email,
        after={"count": len(hist.get("awards") or []), "estimated_cost_usd": hist.get("estimated_cost_usd")},
        research_run_id=uuid.UUID(hist["run_id"]) if hist.get("run_id") else None,
    )
    db.commit()
    return RedirectResponse(f"/opportunities/{opportunity_id}?awards_run={hist.get('run_id')}", status_code=303)


def _run_package_acquire(db: Session, item: dict, *, opportunity_id=None, research_run_id=None, refresh: bool = False, uploaded=None):
    from m3.research.package import acquire_solicitation_package

    return acquire_solicitation_package(
        db,
        item,
        opportunity_id=opportunity_id,
        research_run_id=research_run_id,
        refresh=refresh,
        uploaded_files=uploaded,
    )


@app.post("/opportunities/{opportunity_id}/package/acquire")
@app.post("/opportunities/{opportunity_id}/package/refresh")
@app.post("/opportunities/{opportunity_id}/package/retry")
async def opportunity_package_acquire(
    opportunity_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return RedirectResponse("/opportunities", status_code=303)
    item = _opp_item_from_model(opp)
    is_retry = request.url.path.endswith("/retry")
    refresh = request.url.path.endswith("/refresh") or is_retry
    if is_retry:
        # Prefer re-extracting stored blobs (fixes .bin DOCX mislabels) before re-download.
        from m3.research.package import reattempt_package_extractions

        pkg = _find_package(db, item, opportunity_id=opp.id)
        if pkg:
            reattempt_package_extractions(db, pkg)
            db.commit()
    _run_package_acquire(db, item, opportunity_id=opp.id, refresh=refresh)
    return RedirectResponse(f"/opportunities/{opportunity_id}", status_code=303)


@app.post("/opportunities/{opportunity_id}/package/upload")
async def opportunity_package_upload(
    opportunity_id: uuid.UUID,
    files: list[UploadFile] = File(default=[]),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    opp = db.get(Opportunity, opportunity_id)
    if not opp:
        return RedirectResponse("/opportunities", status_code=303)
    uploaded = []
    for f in files or []:
        data = await f.read()
        if data:
            uploaded.append({"filename": f.filename or "upload.bin", "data": data, "content_type": f.content_type or ""})
    item = _opp_item_from_model(opp)
    _run_package_acquire(db, item, opportunity_id=opp.id, uploaded=uploaded)
    return RedirectResponse(f"/opportunities/{opportunity_id}", status_code=303)


@app.post("/opportunities/discover/{run_id}/{external_key}/package/acquire")
@app.post("/opportunities/discover/{run_id}/{external_key}/package/refresh")
@app.post("/opportunities/discover/{run_id}/{external_key}/package/retry")
async def discover_package_acquire(
    run_id: uuid.UUID,
    external_key: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    run = db.get(ResearchRun, run_id)
    item = None
    if run and isinstance(run.result_snapshot, list):
        for it in run.result_snapshot:
            if isinstance(it, dict) and it.get("external_key") == external_key:
                item = it
                break
    if not item:
        return RedirectResponse("/opportunities/find", status_code=303)
    saved = db.query(Opportunity).filter_by(external_key=external_key).one_or_none()
    refresh = request.url.path.endswith("/refresh") or request.url.path.endswith("/retry")
    _run_package_acquire(
        db, item, opportunity_id=saved.id if saved else None, research_run_id=run_id, refresh=refresh
    )
    return RedirectResponse(f"/opportunities/discover/{run_id}/{external_key}", status_code=303)


@app.post("/opportunities/discover/{run_id}/{external_key}/package/upload")
async def discover_package_upload(
    run_id: uuid.UUID,
    external_key: str,
    files: list[UploadFile] = File(default=[]),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    run = db.get(ResearchRun, run_id)
    item = None
    if run and isinstance(run.result_snapshot, list):
        for it in run.result_snapshot:
            if isinstance(it, dict) and it.get("external_key") == external_key:
                item = it
                break
    if not item:
        return RedirectResponse("/opportunities/find", status_code=303)
    uploaded = []
    for f in files or []:
        data = await f.read()
        if data:
            uploaded.append({"filename": f.filename or "upload.bin", "data": data, "content_type": f.content_type or ""})
    saved = db.query(Opportunity).filter_by(external_key=external_key).one_or_none()
    _run_package_acquire(
        db, item, opportunity_id=saved.id if saved else None, research_run_id=run_id, uploaded=uploaded
    )
    return RedirectResponse(f"/opportunities/discover/{run_id}/{external_key}", status_code=303)


@app.get("/packages/{package_id}/documents/{document_id}/file")
def package_document_file(
    package_id: uuid.UUID,
    document_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    doc = db.get(PackageDocument, document_id)
    if not doc or doc.package_id != package_id or not doc.storage_path:
        return RedirectResponse("/", status_code=303)
    path = Path(doc.storage_path)
    if not path.exists():
        return RedirectResponse("/", status_code=303)
    return FileResponse(path, filename=doc.original_filename or path.name)


@app.get("/packages/{package_id}/zip")
def package_zip_download(
    package_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    pkg = db.get(SolicitationPackage, package_id)
    if not pkg:
        return RedirectResponse("/", status_code=303)
    import io
    import zipfile

    from fastapi.responses import Response

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for d in pkg.documents or []:
            if d.download_status != "downloaded" or not d.storage_path:
                continue
            p = Path(d.storage_path)
            if p.exists():
                zf.write(p, arcname=d.original_filename or p.name)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="package_{package_id}.zip"'},
    )


@app.get("/api/m3/nextbid/status")
def api_nextbid_status(
    user: User | None = Depends(current_user),
    live_usage: int = 0,
):
    """Controller + killswitch status. Never returns the API key. No metered calls.

    Does not call NextBid on startup/health. Optional free /v1/usage when live_usage=1.
    """
    if not user:
        return {"ok": False, "error": "auth_required"}
    settings = get_settings()
    from m3.research.nextbid_controller import controller_status, refresh_account_usage
    from m3.research.nextbid_schedule import (
        free_source_scheduler_status,
        sam_scheduler_status,
        scheduler_status,
    )

    ctrl = controller_status()
    usage_probe = None
    if int(live_usage or 0) == 1:
        try:
            usage_probe = refresh_account_usage(allow_when_locked=True)
        except Exception as exc:
            usage_probe = {"ok": False, "error": type(exc).__name__}
    return {
        "ok": True,
        "build": BUILD_ID,
        "enabled": bool(settings.nextbid_enabled),
        "controller": ctrl,
        "acquisition_locked": ctrl.get("locked"),
        "key_configured": bool((settings.nextbid_api_key or "").strip()),
        "scheduler": scheduler_status(),
        "free_source_daily_scheduler": free_source_scheduler_status(),
        "sam_daily_scheduler": sam_scheduler_status(),
        "usage_free_probe": usage_probe,
        "usage_note": "Pass live_usage=1 for free /v1/usage probe only; never metered from this endpoint.",
        "budgets": {
            "discovery": settings.nextbid_budget_discovery,
            "detail": settings.nextbid_budget_detail,
            "documents": settings.nextbid_budget_documents,
            "reserve": settings.nextbid_budget_reserve,
            "daily_limit": settings.nextbid_daily_call_limit,
            "job_limit": settings.nextbid_job_call_limit,
            "hard_stop_remaining": settings.nextbid_hard_stop_remaining,
            "page_size": settings.nextbid_page_size,
        },
        "resume_requires_owner_authorization": True,
        "do_not_begin_build_003": True,
    }


@app.get("/api/m3/sam/status")
def api_sam_status(user: User | None = Depends(current_user)):
    """SAM.gov unlock + budget snapshot. Never returns the API key."""
    if not user:
        return {"ok": False, "error": "auth_required"}
    from m3.research import sam_budget as sam_budget

    return {
        "ok": True,
        "build": BUILD_ID,
        "authorized": sam_budget.sam_live_authorized(),
        "key_configured": bool(sam_budget.sam_api_key()),
        "search_budget": sam_budget.search_snapshot(),
        "pdf_budget": sam_budget.pdf_snapshot(),
        "days_back": sam_budget.federal_days_back(),
        "note": "PDF/document credits are separate from search/API calls.",
    }


@app.post("/api/m3/sam/discover")
def api_sam_discover(
    user: User | None = Depends(current_user),
    max_calls: int = 20,
):
    """Owner-triggered federal SAM discovery (budgeted)."""
    if not user:
        return {"ok": False, "error": "auth_required"}
    if user.role not in {"owner"} and not getattr(user, "is_primary_owner", False):
        return {"ok": False, "error": "owner_required"}
    from m3.db import SessionLocal
    from m3.research.sam_discovery import run_federal_sam_discovery

    db = SessionLocal()
    try:
        result = run_federal_sam_discovery(
            db,
            actor=user,
            max_calls=max(1, min(int(max_calls), 100)),
            limit_per_call=1000,
            read_docs=True,
        )
        return {"ok": bool(result.get("ok")), "result": result}
    finally:
        db.close()


@app.post("/api/m3/nextbid/run")
def api_nextbid_run(
    user: User | None = Depends(current_user),
    force: bool = False,
    max_discovery: int = 40,
    max_detail: int = 50,
):
    """Owner-triggered acquisition — blocked by centralized controller unless authorized."""
    if not user or not has_perm(user.role, user.extra_permissions, "opportunities.write"):
        return {"ok": False, "error": "forbidden"}
    from m3.research.nextbid_controller import acquisition_locked, controller_status

    if acquisition_locked():
        return {
            "ok": False,
            "error": "acquisition_locked",
            "message": "NextBid acquisition locked. Owner authorization required.",
            "controller": controller_status(),
        }
    settings = get_settings()
    if not (settings.nextbid_api_key or "").strip():
        return {"ok": False, "error": "NEXTBID_API_KEY not configured", "requires_secure_configuration": True}
    from m3.research.nextbid_acquire import run_nextbid_acquisition

    # Hard caps: job ≤50, and discovery+detail must fit daily/test ceilings
    result = run_nextbid_acquisition(
        max_discovery_calls=min(max(int(max_discovery), 1), 50),
        max_detail=min(max(int(max_detail), 1), 50),
        detail_workers=2,
        checkpoint_name="nextbid_acquire_v1",
    )
    return {
        "ok": bool(result.get("ok")),
        "forced": bool(force),
        "usage_before": result.get("usage_before"),
        "usage_after": result.get("usage_after"),
        "discovery": result.get("discovery"),
        "qualification": {
            "stage_counts": (result.get("qualification") or {}).get("stage_counts"),
            "strict_m3_procurement_fits": (result.get("qualification") or {}).get(
                "strict_m3_procurement_fits"
            ),
            "fits": (result.get("qualification") or {}).get("fits") or [],
        },
        "budget": result.get("budget"),
        "source_yield": result.get("source_yield"),
    }


@app.get("/api/m3/package-jobs/{job_id}")
def api_package_job_status(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return {"ok": False, "error": "auth_required"}
    from m3.models import PackageAcquisitionJob
    from m3.research.population_acquire import job_metrics

    job = db.get(PackageAcquisitionJob, job_id)
    if not job:
        return {"ok": False, "error": "not_found"}
    return {"ok": True, **job_metrics(db, job)}


@app.post("/api/m3/package-jobs/{job_id}/resume")
def api_package_job_resume(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not has_perm(user.role, user.extra_permissions, "opportunities.write"):
        return {"ok": False, "error": "forbidden"}
    from m3.models import PackageAcquisitionJob
    from m3.research.population_acquire import start_background_worker, unpause_job

    job = db.get(PackageAcquisitionJob, job_id)
    if not job:
        return {"ok": False, "error": "not_found"}
    if job.status == "completed":
        return {"ok": True, "status": "completed", "started": False}
    if job.status in {"cancelled"}:
        return {"ok": False, "error": "cancelled"}
    if job.status == "paused":
        unpause_job(db, job_id)
        job = db.get(PackageAcquisitionJob, job_id)
    started = start_background_worker(job.id, workers=2)
    return {"ok": True, "status": job.status if job else None, "started": started}


@app.post("/api/m3/package-jobs/{job_id}/replan")
def api_package_job_replan(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """Apply progressive qualification to pending items (Build 002F)."""
    if not user or not has_perm(user.role, user.extra_permissions, "opportunities.write"):
        return {"ok": False, "error": "forbidden"}
    from m3.research.population_acquire import replan_pending_progressive

    return replan_pending_progressive(db, job_id)


@app.post("/api/m3/package-jobs/{job_id}/batch")
def api_package_job_batch(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
    batch_size: int = 40,
):
    """Process one bounded batch (for harness / ops). Production uses background worker."""
    if not user or not has_perm(user.role, user.extra_permissions, "opportunities.write"):
        return {"ok": False, "error": "forbidden"}
    from m3.research.population_acquire import process_job_batch

    return process_job_batch(db, job_id, batch_size=min(max(batch_size, 1), 100))


@app.post("/opportunities/{opportunity_id}/status")
def opportunity_set_status(
    opportunity_id: uuid.UUID,
    status: str = Form(...),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not has_perm(user.role, user.extra_permissions, "opportunities.write"):
        return RedirectResponse("/login", status_code=303)
    if status not in {"saved", "pursuing", "archived", "not_interested"}:
        return RedirectResponse(f"/opportunities/{opportunity_id}", status_code=303)
    opp = db.get(Opportunity, opportunity_id)
    if opp:
        before = {"status": opp.status}
        opp.status = status
        try:
            from m3.research.workflow import sync_workflow_stage

            # Archive / not_interested map to Rejected; cannot invent Ready for Quote via status.
            sync_workflow_stage(opp, actor=user.email or "user")
        except Exception:
            pass
        db.add(opp)
        record_audit(
            db,
            action="opportunity.status",
            entity_type="opportunity",
            entity_id=str(opp.id),
            actor_user_id=user.id,
            actor_label=user.email,
            before=before,
            after={"status": status},
        )
        db.commit()
    return RedirectResponse(f"/opportunities/{opportunity_id}", status_code=303)


@app.post("/opportunities/{opportunity_id}/unsave")
def opportunity_unsave(
    opportunity_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not has_perm(user.role, user.extra_permissions, "opportunities.write"):
        return RedirectResponse("/login", status_code=303)
    opp = db.get(Opportunity, opportunity_id)
    if opp:
        record_audit(
            db,
            action="opportunity.unsave",
            entity_type="opportunity",
            entity_id=str(opp.id),
            actor_user_id=user.id,
            actor_label=user.email,
            before={"title": opp.title, "status": opp.status},
        )
        db.delete(opp)
        db.commit()
    return RedirectResponse("/opportunities", status_code=303)


@app.post("/opportunities/{opportunity_id}/assign")
def opportunity_assign(
    opportunity_id: uuid.UUID,
    assigned_to: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not has_perm(user.role, user.extra_permissions, "opportunities.write"):
        return RedirectResponse("/login", status_code=303)
    opp = db.get(Opportunity, opportunity_id)
    if opp:
        before = {"assigned_to": str(opp.assigned_to) if opp.assigned_to else None}
        if assigned_to:
            try:
                opp.assigned_to = uuid.UUID(assigned_to)
            except ValueError:
                opp.assigned_to = None
        else:
            opp.assigned_to = None
        db.add(opp)
        record_audit(
            db,
            action="opportunity.assign",
            entity_type="opportunity",
            entity_id=str(opp.id),
            actor_user_id=user.id,
            actor_label=user.email,
            before=before,
            after={"assigned_to": str(opp.assigned_to) if opp.assigned_to else None},
        )
        db.commit()
    return RedirectResponse(f"/opportunities/{opportunity_id}", status_code=303)


@app.post("/opportunities/{opportunity_id}/notes")
def opportunity_notes(
    opportunity_id: uuid.UUID,
    notes: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not has_perm(user.role, user.extra_permissions, "opportunities.write"):
        return RedirectResponse("/login", status_code=303)
    opp = db.get(Opportunity, opportunity_id)
    if opp:
        before = {"notes": opp.notes}
        opp.notes = notes
        db.add(opp)
        record_audit(
            db,
            action="opportunity.notes",
            entity_type="opportunity",
            entity_id=str(opp.id),
            actor_user_id=user.id,
            actor_label=user.email,
            before=before,
            after={"notes": notes[:500]},
        )
        db.commit()
    return RedirectResponse(f"/opportunities/{opportunity_id}", status_code=303)


# ---- Suppliers ----
def _supplier_directory(query):
    """Supplier directory semantics: financing-only organizations live under
    Financing, never in supplier lists/counts (owner rule)."""
    return query.filter(
        or_(
            Supplier.organization_kind.is_(None),
            Supplier.organization_kind.in_(["supplier", "both"]),
        )
    )


def _catalog_stats_by_supplier(db: Session, supplier_ids: list[uuid.UUID]) -> dict[uuid.UUID, dict]:
    if not supplier_ids:
        return {}
    upload_rows = (
        db.query(CatalogUpload.supplier_id, func.count(CatalogUpload.id))
        .filter(CatalogUpload.supplier_id.in_(supplier_ids))
        .group_by(CatalogUpload.supplier_id)
        .all()
    )
    product_rows = (
        db.query(CatalogProduct.supplier_id, func.count(CatalogProduct.id))
        .filter(CatalogProduct.supplier_id.in_(supplier_ids))
        .group_by(CatalogProduct.supplier_id)
        .all()
    )
    out: dict[uuid.UUID, dict] = {sid: {"uploads": 0, "products": 0} for sid in supplier_ids}
    for sid, n in upload_rows:
        out.setdefault(sid, {"uploads": 0, "products": 0})["uploads"] = int(n)
    for sid, n in product_rows:
        out.setdefault(sid, {"uploads": 0, "products": 0})["products"] = int(n)
    return out


@app.get("/suppliers", response_class=HTMLResponse)
def suppliers_list(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    q = (request.query_params.get("q") or "").strip()
    query = _supplier_directory(db.query(Supplier))
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Supplier.name.ilike(like), Supplier.website.ilike(like)))
    items = query.order_by(Supplier.updated_at.desc()).limit(100).all()
    catalog_stats = _catalog_stats_by_supplier(db, [s.id for s in items])
    return TEMPLATES.TemplateResponse(
        "suppliers_list.html",
        _ctx(request, user, "suppliers", items=items, q=q, catalog_stats=catalog_stats),
    )


@app.get("/suppliers/find", response_class=HTMLResponse)
def suppliers_find(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    if not has_perm(user.role, user.extra_permissions, "suppliers.search"):
        return RedirectResponse("/", status_code=303)
    qp = request.query_params
    categories_raw = qp.get("product_categories") or ""
    keyword = qp.get("keyword") or ""
    ran = "product_categories" in qp or "keyword" in qp or qp.get("run") == "1"
    result = {"count": 0, "items": [], "sources_succeeded": [], "limitations": []}
    if ran:
        cats = [c.strip() for c in categories_raw.split(",") if c.strip()]
        result = run_supplier_discovery(
            db,
            user_id=user.id,
            filters={"product_categories": cats, "keyword": keyword},
            limit=None,
            enable_openai=qp.get("ai") != "0",
        )
    return TEMPLATES.TemplateResponse(
        "suppliers_find.html",
        _ctx(
            request,
            user,
            "suppliers",
            ran=ran,
            result=result,
            categories_raw=categories_raw,
            keyword=keyword,
            spend=spending_snapshot(db, user_id=user.id) if is_primary_owner(user) else None,
        ),
    )


@app.get("/suppliers/{supplier_id}/find-contracts", response_class=HTMLResponse)
def supplier_reverse_search(
    supplier_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login_redirect()
    if not has_perm(user.role, user.extra_permissions, "opportunities.search"):
        return RedirectResponse("/suppliers", status_code=303)
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return RedirectResponse("/suppliers", status_code=303)
    mode = request.query_params.get("mode") or "category"
    cats = list(supplier.product_categories or [])
    products = (
        db.query(CatalogProduct)
        .filter(CatalogProduct.supplier_id == supplier.id)
        .limit(100)
        .all()
    )
    keyword = ""
    search_mode = "broad"
    if mode == "exact_catalog" and products:
        # Use first available MPN as exact search; UI can refine
        mpns = [p.mpn for p in products if p.mpn]
        keyword = mpns[0] if mpns else (products[0].description or "")[:80]
        search_mode = "exact_mpn" if mpns else "broad"
    elif mode == "category":
        keyword = ", ".join(cats[:4]) if cats else (supplier.name or "")
        search_mode = "broad"
    else:
        keyword = ", ".join(cats[:3] + [supplier.name or ""])
        search_mode = "broad"
    filters = {
        "keyword": keyword,
        "search_mode": search_mode,
        "product_categories": cats,
        "product_resale_only": True,
        "include_unknown_value": True,
    }
    result = run_contract_discovery(db, user_id=user.id, filters=filters, limit=get_settings().research_display_page_size)
    rows = [enrich_discovery_item(i, catalog_matches=_catalog_match_count(db, i)) for i in (result.get("items") or [])]
    return TEMPLATES.TemplateResponse(
        "supplier_find_contracts.html",
        _ctx(
            request,
            user,
            "suppliers",
            supplier=supplier,
            mode=mode,
            result=result,
            rows=rows,
            run_id=result.get("run_id"),
        ),
    )


@app.post("/suppliers/save-discovery")
async def suppliers_save_discovery(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user or not has_perm(user.role, user.extra_permissions, "suppliers.write"):
        return RedirectResponse("/login", status_code=303)
    form = await request.form()
    try:
        item = json.loads(base64.urlsafe_b64decode(str(form.get("payload") or "").encode("ascii")).decode("utf-8"))
    except Exception:
        return RedirectResponse("/suppliers/find", status_code=303)
    save_supplier_from_discovery(db, item, user)
    return RedirectResponse("/suppliers", status_code=303)


@app.get("/suppliers/new", response_class=HTMLResponse)
def supplier_new_form(request: Request, user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    from m3.ops import constants as _ops_constants

    return TEMPLATES.TemplateResponse(
        "supplier_new.html",
        _ctx(
            request,
            user,
            "suppliers",
            yn_options=_ops_constants.YN_UNKNOWN,
            doc_keys=_ops_constants.DOC_CHECKLIST_KEYS,
        ),
    )


@app.post("/suppliers/new")
async def supplier_new_submit(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not has_perm(user.role, user.extra_permissions, "suppliers.write"):
        return RedirectResponse("/login", status_code=303)
    form = await request.form()

    def _s(key: str) -> str:
        return str(form.get(key) or "").strip()

    name = _s("name")
    if not name:
        return RedirectResponse("/suppliers/new", status_code=303)
    website = _s("website")
    key = normalize_supplier_key(name, website or None)
    if db.query(Supplier).filter_by(normalized_key=key).one_or_none():
        return RedirectResponse("/suppliers", status_code=303)
    sup = Supplier(
        name=name,
        website=website or None,
        normalized_key=key,
        supplier_type=_s("supplier_type") or None,
        product_categories=[c.strip() for c in _s("product_categories").split(",") if c.strip()],
        general_phone=_s("general_phone") or None,
        general_email=_s("general_email") or None,
        business_address=_s("business_address") or None,
        geo_coverage=_s("geo_coverage") or None,
        brands=[b.strip() for b in _s("brands").split(",") if b.strip()],
        internal_notes=_s("internal_notes") or None,
        relationship_status=_s("relationship_status") or "lead",
        organization_kind="supplier",
        record_status="active",
        created_by=user.id,
        assigned_to=user.id,
    )
    db.add(sup)
    db.flush()
    record_audit(
        db,
        action="supplier.create",
        entity_type="supplier",
        entity_id=str(sup.id),
        actor_user_id=user.id,
        actor_label=user.email,
        after={"name": name},
    )
    db.commit()
    # Same template sections as Sam Operations — saved on the same record and
    # editable later from either supplier page.
    from datetime import date as _date_cls

    from m3.ops import constants as _ops_constants
    from m3.ops.services import add_contact as _ops_add_contact
    from m3.ops.services import update_supplier_terms as _ops_update_terms

    def _yn(key: str) -> str:
        v = _s(key).lower()
        return v if v in {"yes", "no", "unknown"} else "unknown"

    def _d(key: str):
        raw = _s(key)
        if not raw:
            return None
        try:
            return _date_cls.fromisoformat(raw[:10])
        except ValueError:
            return None

    checked = set(form.getlist("docs_checked"))
    _ops_update_terms(
        db,
        supplier=sup,
        actor=user,
        fields={
            "net30_available": _yn("net30_available"),
            "net45_available": _yn("net45_available"),
            "net60_available": _yn("net60_available"),
            "willing_to_reconsider": _yn("willing_to_reconsider"),
            "gov_reseller_pricing": _yn("gov_reseller_pricing"),
            "dropship_capability": _yn("dropship_capability"),
            "blind_shipping": _yn("blind_shipping"),
            "gpc_accepted": _yn("gpc_accepted"),
            "personal_guarantee_required": _yn("personal_guarantee_required"),
            "personal_credit_required": _yn("personal_credit_required"),
            "accepts_lender_direct_pay": _yn("accepts_lender_direct_pay"),
            "accepts_factoring_remit": _yn("accepts_factoring_remit"),
            "ship_after_lender_pay": _yn("ship_after_lender_pay"),
            "payment_terms": _s("payment_terms"),
            "approved_credit_limit": _s("approved_credit_limit"),
            "minimum_order": _s("minimum_order"),
            "freight_arrangements": _s("freight_arrangements"),
            "lead_time_notes": _s("lead_time_notes"),
            "return_policy": _s("return_policy"),
            "restocking_fees": _s("restocking_fees"),
            "denial_reason": _s("denial_reason"),
            "terms_last_verified_on": _d("terms_last_verified_on"),
            "docs_checklist": {k: (k in checked) for k, _ in _ops_constants.DOC_CHECKLIST_KEYS},
        },
    )
    if any(
        _s(k)
        for k in ("contact_name", "contact_role", "contact_phone", "contact_email", "contact_notes")
    ):
        _ops_add_contact(
            db,
            supplier=sup,
            actor=user,
            name=_s("contact_name"),
            role=_s("contact_role") or None,
            phone=_s("contact_phone") or None,
            email=_s("contact_email") or None,
            preferred_method=_s("contact_preferred_method") or None,
            notes=_s("contact_notes") or None,
            is_primary=True,
        )
    return RedirectResponse(f"/suppliers/{sup.id}", status_code=303)


@app.get("/suppliers/follow-ups", response_class=HTMLResponse)
def supplier_followups(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    items = (
        _supplier_directory(db.query(Supplier))
        .filter(Supplier.follow_up_on != None)  # noqa: E711
        .order_by(Supplier.follow_up_on.asc())
        .limit(100)
        .all()
    )
    return TEMPLATES.TemplateResponse("followups.html", _ctx(request, user, "suppliers", items=items))


@app.get("/suppliers/catalogs", response_class=HTMLResponse)
def catalogs_page(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    q = (request.query_params.get("q") or "").strip()
    products = []
    if q:
        products = exact_mpn_matches(db, q)
        if not products:
            like = f"%{q}%"
            products = (
                db.query(CatalogProduct)
                .filter(
                    or_(
                        CatalogProduct.mpn.ilike(like),
                        CatalogProduct.supplier_sku.ilike(like),
                        CatalogProduct.description.ilike(like),
                    )
                )
                .limit(50)
                .all()
            )
    uploads = db.query(CatalogUpload).order_by(CatalogUpload.created_at.desc()).limit(20).all()
    # Existing + future: URL, uploads, products, API pricing, or catalog marked available.
    catalog_suppliers = (
        db.query(Supplier)
        .filter(
            or_(
                Supplier.catalog_url.isnot(None),
                Supplier.catalog_url != "",
                Supplier.catalog_available == "yes",
                Supplier.api_enabled.is_(True),
                Supplier.id.in_(db.query(CatalogUpload.supplier_id).distinct()),
                Supplier.id.in_(db.query(CatalogProduct.supplier_id).distinct()),
            )
        )
        .order_by(Supplier.updated_at.desc())
        .limit(200)
        .all()
    )
    catalog_stats = _catalog_stats_by_supplier(db, [s.id for s in catalog_suppliers])
    catalog_suppliers = [
        s
        for s in catalog_suppliers
        if (s.catalog_url or "").strip()
        or (s.catalog_available or "") == "yes"
        or (s.api_enabled and s.api_key)
        or catalog_stats.get(s.id, {}).get("uploads")
        or catalog_stats.get(s.id, {}).get("products")
    ]
    return TEMPLATES.TemplateResponse(
        "catalogs.html",
        _ctx(
            request,
            user,
            "suppliers",
            q=q,
            products=products,
            uploads=uploads,
            catalog_suppliers=catalog_suppliers,
            catalog_stats=catalog_stats,
        ),
    )


@app.get("/suppliers/{supplier_id}", response_class=HTMLResponse)
def supplier_detail(supplier_id: uuid.UUID, request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return RedirectResponse("/suppliers", status_code=303)
    opts = _supplier_form_options()
    return TEMPLATES.TemplateResponse(
        "supplier_detail.html",
        _ctx(
            request,
            user,
            "suppliers",
            supplier=supplier,
            address_type_label=label(supplier.address_type) if supplier.address_type else "",
            **opts,
            **_supplier_catalog_context(db, supplier_id),
        ),
    )


@app.get("/suppliers/{supplier_id}/catalog", response_class=HTMLResponse)
def supplier_catalog_view(
    supplier_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """Browse this supplier's saved catalog URL + imported price-list products."""
    if not user:
        return _login_redirect()
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return RedirectResponse("/suppliers", status_code=303)
    q = (request.query_params.get("q") or "").strip()
    ctx = _supplier_catalog_context(db, supplier_id)
    products = ctx["catalog_products"]
    if q:
        like = f"%{q}%"
        products = (
            db.query(CatalogProduct)
            .filter(CatalogProduct.supplier_id == supplier_id)
            .filter(
                or_(
                    CatalogProduct.mpn.ilike(like),
                    CatalogProduct.supplier_sku.ilike(like),
                    CatalogProduct.description.ilike(like),
                    CatalogProduct.brand.ilike(like),
                )
            )
            .order_by(CatalogProduct.row_index.asc())
            .limit(100)
            .all()
        )
    return TEMPLATES.TemplateResponse(
        "supplier_catalog.html",
        _ctx(
            request,
            user,
            "suppliers",
            supplier=supplier,
            q=q,
            catalog_uploads=ctx["catalog_uploads"],
            catalog_products=products,
            catalog_product_total=ctx["catalog_product_total"],
        ),
    )


@app.post("/suppliers/{supplier_id}/company")
async def supplier_company_update(
    supplier_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not has_perm(user.role, user.extra_permissions, "suppliers.write"):
        return RedirectResponse("/login", status_code=303)
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return RedirectResponse("/suppliers", status_code=303)
    form = await request.form()
    before = {
        "website": supplier.website,
        "business_address": supplier.business_address,
        "address_type": supplier.address_type,
        "general_phone": supplier.general_phone,
        "general_email": supplier.general_email,
    }
    supplier.website = (str(form.get("website") or "").strip() or None)
    supplier.business_address = (str(form.get("business_address") or "").strip() or None)
    supplier.address_type = (str(form.get("address_type") or "").strip() or None)
    supplier.general_phone = (str(form.get("general_phone") or "").strip() or None)
    supplier.general_email = (str(form.get("general_email") or "").strip() or None)
    db.add(supplier)
    record_audit(
        db,
        action="supplier.company_contact",
        entity_type="supplier",
        entity_id=str(supplier.id),
        actor_user_id=user.id,
        actor_label=user.email,
        before=before,
        after={
            "website": supplier.website,
            "business_address": supplier.business_address,
            "address_type": supplier.address_type,
            "general_phone": supplier.general_phone,
            "general_email": supplier.general_email,
        },
    )
    db.commit()
    return RedirectResponse(f"/suppliers/{supplier.id}", status_code=303)


@app.post("/suppliers/{supplier_id}/update")
async def supplier_update(supplier_id: uuid.UUID, request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user or not has_perm(user.role, user.extra_permissions, "suppliers.write"):
        return RedirectResponse("/login", status_code=303)
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return RedirectResponse("/suppliers", status_code=303)
    form = await request.form()
    before = {
        "reseller_application_status": supplier.reseller_application_status,
        "credit_application_status": supplier.credit_application_status,
        "payment_terms": supplier.payment_terms,
    }
    for field in (
        "relationship_status",
        "reseller_application_status",
        "credit_application_status",
        "account_approval_status",
        "dealer_authorization_status",
        "payment_terms",
        "personal_guarantee_required",
        "personal_credit_required",
        "next_action",
    ):
        if field in form:
            setattr(supplier, field, str(form.get(field) or ""))
    if form.get("approved_credit_limit"):
        try:
            supplier.approved_credit_limit = float(str(form.get("approved_credit_limit")))
        except ValueError:
            pass
    if form.get("follow_up_on"):
        try:
            supplier.follow_up_on = date.fromisoformat(str(form.get("follow_up_on")))
        except ValueError:
            supplier.follow_up_on = None
    else:
        supplier.follow_up_on = None
    db.add(supplier)
    record_audit(
        db,
        action="supplier.update",
        entity_type="supplier",
        entity_id=str(supplier.id),
        actor_user_id=user.id,
        actor_label=user.email,
        before=before,
        after={
            "reseller_application_status": supplier.reseller_application_status,
            "credit_application_status": supplier.credit_application_status,
            "payment_terms": supplier.payment_terms,
        },
    )
    db.commit()
    return RedirectResponse(f"/suppliers/{supplier.id}", status_code=303)


@app.post("/suppliers/{supplier_id}/contacts")
def supplier_add_contact(
    supplier_id: uuid.UUID,
    name: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not has_perm(user.role, user.extra_permissions, "suppliers.write"):
        return RedirectResponse("/login", status_code=303)
    from m3.models import SupplierContact

    db.add(SupplierContact(supplier_id=supplier_id, name=name or None, email=email or None, phone=phone or None))
    record_audit(
        db,
        action="supplier.contact_add",
        entity_type="supplier",
        entity_id=str(supplier_id),
        actor_user_id=user.id,
        actor_label=user.email,
        after={"email": email, "phone": phone},
    )
    db.commit()
    return RedirectResponse(f"/suppliers/{supplier_id}", status_code=303)


@app.post("/suppliers/{supplier_id}/notes")
def supplier_add_note(
    supplier_id: uuid.UUID,
    body: str = Form(...),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not has_perm(user.role, user.extra_permissions, "suppliers.write"):
        return RedirectResponse("/login", status_code=303)
    from m3.models import SupplierNote

    db.add(SupplierNote(supplier_id=supplier_id, author_id=user.id, body=body, kind="note"))
    record_audit(
        db,
        action="supplier.note",
        entity_type="supplier",
        entity_id=str(supplier_id),
        actor_user_id=user.id,
        actor_label=user.email,
        after={"len": len(body)},
    )
    db.commit()
    return RedirectResponse(f"/suppliers/{supplier_id}", status_code=303)


@app.post("/suppliers/{supplier_id}/api-access")
async def supplier_api_access(
    supplier_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """Save supplier pricing API credentials (e.g. TD SYNNEX) for Sam."""
    if not user or not has_perm(user.role, user.extra_permissions, "suppliers.write"):
        return RedirectResponse("/login", status_code=303)
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return RedirectResponse("/suppliers", status_code=303)
    form = await request.form()
    return_to = str(form.get("return_to") or "").strip()
    if not return_to.startswith("/"):
        return_to = f"/suppliers/{supplier.id}"
    before = {
        "api_enabled": supplier.api_enabled,
        "api_key_set": bool(supplier.api_key),
        "api_secret_set": bool(supplier.api_secret),
        "api_base_url": supplier.api_base_url,
        "api_account_id": supplier.api_account_id,
    }
    from m3.ops.services import log_activity, update_supplier_profile

    update_supplier_profile(
        db,
        supplier=supplier,
        actor=user,
        api_enabled=str(form.get("api_enabled") or "") == "1",
        api_key=str(form.get("api_key") or ""),
        api_secret=str(form.get("api_secret") or ""),
        api_base_url=str(form.get("api_base_url") or ""),
        api_account_id=str(form.get("api_account_id") or ""),
        api_notes=str(form.get("api_notes") or ""),
    )
    probe: dict | None = None
    if supplier.api_enabled and supplier.api_key and supplier.api_secret:
        from m3.research.supplier_api import probe_supplier_api

        probe = probe_supplier_api(supplier)
        # Persist a redacted check (never store tokens).
        supplier.api_last_check = {
            k: v
            for k, v in (probe or {}).items()
            if k not in {"token"} and not (isinstance(k, str) and "token" in k.lower())
        }
        if isinstance(probe.get("token"), dict):
            supplier.api_last_check["token"] = {
                "ok": probe["token"].get("ok"),
                "token_url": probe["token"].get("token_url"),
                "expires_in": probe["token"].get("expires_in"),
                "scope": probe["token"].get("scope"),
                "error": probe["token"].get("error"),
                "status": probe["token"].get("status"),
            }
    elif not supplier.api_enabled:
        supplier.api_last_check = None
    record_audit(
        db,
        action="supplier.api_access",
        entity_type="supplier",
        entity_id=str(supplier.id),
        actor_user_id=user.id,
        actor_label=user.email,
        before=before,
        after={
            "api_enabled": supplier.api_enabled,
            "api_key_set": bool(supplier.api_key),
            "api_secret_set": bool(supplier.api_secret),
            "api_base_url": supplier.api_base_url,
            "api_account_id": supplier.api_account_id,
            "api_check_status": (probe or {}).get("status") if probe else None,
        },
    )
    if supplier.api_enabled and supplier.api_key:
        log_activity(
            db,
            supplier=supplier,
            actor=user,
            activity_type="note",
            summary=(
                f"Supplier API check: {(probe or {}).get('status') or 'saved'}"
                if probe
                else "Supplier API key saved for pricing lookups"
            ),
            outcome=(probe or {}).get("status") or "api_key_saved",
            meta={
                "api_enabled": True,
                "api_base_url": supplier.api_base_url,
                "api_account_id": supplier.api_account_id,
                "api_check": {
                    "status": (probe or {}).get("status"),
                    "auth_ok": (probe or {}).get("auth_ok"),
                    "stellr_ok": (probe or {}).get("stellr_ok"),
                    "hardware_pa_ok": (probe or {}).get("hardware_pa_ok"),
                    "message": (probe or {}).get("message"),
                }
                if probe
                else None,
            },
            commit=False,
        )
    db.commit()
    if supplier.api_enabled and supplier.api_key and not supplier.api_secret:
        msg = f"API enabled for {supplier.name}, but Client Secret is missing (TD SYNNEX needs both)."
        return _flash_redirect(return_to, msg, "warn")
    if supplier.api_enabled and supplier.api_key:
        if probe and probe.get("status") == "ready":
            msg = f"API access OK for {supplier.name}: live Price & Availability reachable."
            return _flash_redirect(return_to, msg, "ok")
        if probe and probe.get("status") == "auth_ok_pa_missing":
            msg = (
                f"API login OK for {supplier.name}, but hardware Price & Availability "
                "is not enabled on this Developer Portal app yet. Enable GetPriceAvailability, then re-save."
            )
            return _flash_redirect(return_to, msg, "warn")
        if probe and probe.get("status") == "auth_failed":
            msg = f"API credentials rejected for {supplier.name}: {(probe.get('message') or '')[:160]}"
            return _flash_redirect(return_to, msg, "warn")
        msg = f"API access saved for {supplier.name}."
        if probe and probe.get("message"):
            msg = f"{msg} {probe['message'][:180]}"
        return _flash_redirect(return_to, msg, "ok" if (probe or {}).get("ok") else "warn")
    elif supplier.api_enabled:
        msg = f"API enabled for {supplier.name}, but no key was entered."
        return _flash_redirect(return_to, msg, "warn")
    else:
        msg = f"API access disabled for {supplier.name}."
    return _flash_redirect(return_to, msg)


@app.post("/suppliers/{supplier_id}/catalog-access")
async def supplier_catalog_access(
    supplier_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """Save online catalog URL + optional login (Sam product/pricing source)."""
    if not user or not has_perm(user.role, user.extra_permissions, "suppliers.write"):
        return RedirectResponse("/login", status_code=303)
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return RedirectResponse("/suppliers", status_code=303)
    form = await request.form()
    before = {
        "catalog_url": supplier.catalog_url,
        "catalog_login_required": supplier.catalog_login_required,
        "catalog_username": supplier.catalog_username,
    }
    from m3.ops.services import update_supplier_profile

    update_supplier_profile(
        db,
        supplier=supplier,
        actor=user,
        catalog_url=str(form.get("catalog_url") or ""),
        catalog_login_required=str(form.get("catalog_login_required") or "") == "1",
        catalog_username=str(form.get("catalog_username") or ""),
        catalog_password=str(form.get("catalog_password") or ""),
    )
    record_audit(
        db,
        action="supplier.catalog_access",
        entity_type="supplier",
        entity_id=str(supplier.id),
        actor_user_id=user.id,
        actor_label=user.email,
        before=before,
        after={
            "catalog_url": supplier.catalog_url,
            "catalog_login_required": supplier.catalog_login_required,
            "catalog_username": supplier.catalog_username,
        },
    )
    from m3.ops.services import log_activity

    if supplier.catalog_url:
        log_activity(
            db,
            supplier=supplier,
            actor=user,
            activity_type="note",
            summary=f"Online catalog saved: {supplier.catalog_url}",
            outcome="catalog_url_saved",
            meta={
                "catalog_url": supplier.catalog_url,
                "catalog_login_required": supplier.catalog_login_required,
            },
            commit=False,
        )
    db.commit()
    msg = (
        f"Catalog access saved for {supplier.name}."
        if supplier.catalog_url
        else f"Catalog URL cleared for {supplier.name}."
    )
    return _flash_redirect(f"/suppliers/{supplier.id}", msg)


async def _write_catalog_upload(upload: UploadFile, dest: Path, max_bytes: int) -> int:
    """Stream the upload to disk in 1 MB chunks. Never holds the whole file in RAM."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    try:
        with dest.open("wb") as out:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise CatalogTooLarge(total)
                out.write(chunk)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return total


@app.post("/suppliers/{supplier_id}/catalogs")
async def supplier_upload_catalog(
    supplier_id: uuid.UUID,
    file: UploadFile = File(...),
    return_to: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not has_perm(user.role, user.extra_permissions, "catalogs.write"):
        return RedirectResponse("/login", status_code=303)
    supplier = db.get(Supplier, supplier_id)
    if not supplier:
        return RedirectResponse("/suppliers", status_code=303)
    dest = (return_to or "").strip()
    if not dest.startswith("/"):
        dest = f"/suppliers/{supplier_id}"
    name = file.filename or "upload.bin"
    from m3.services import catalog_filename_allowed

    if not catalog_filename_allowed(name):
        return _flash_redirect(
            dest,
            f"Unsupported file type for “{name}”. Use .csv, .xlsx, .xls, .xlsm, .tsv, or .pdf.",
            "warn",
        )
    # The login lookup already opened a transaction and is holding a connection.
    # A multi-hundred-MB upload takes longer than the 30s idle-in-transaction
    # limit, which used to kill the request while the tab spinner was still
    # running. Release that connection before reading the body.
    actor_id = user.id
    db.close()
    stored = new_catalog_storage_path(name)
    max_bytes = catalog_max_bytes()
    try:
        nbytes = await _write_catalog_upload(file, stored, max_bytes)
    except CatalogTooLarge as exc:
        mb = max(1, exc.total // (1024 * 1024))
        cap = max_bytes // (1024 * 1024)
        return _flash_redirect(
            dest,
            f"File is too large ({mb} MB). Max is {cap} MB — export a smaller CSV.",
            "warn",
        )
    except Exception as e:
        return _flash_redirect(dest, f"Could not read upload ({type(e).__name__}). Try again.", "warn")
    if nbytes <= 0:
        stored.unlink(missing_ok=True)
        return _flash_redirect(dest, "Upload was empty — choose a CSV, Excel, or PDF price list.", "warn")

    supplier = db.get(Supplier, supplier_id)
    actor = db.get(User, actor_id)
    if not supplier or not actor:
        stored.unlink(missing_ok=True)
        return _flash_redirect(dest, "Upload could not be saved. Sign in and try again.", "warn")

    mode = catalog_import_mode(name, nbytes)
    from m3.ops.services import log_activity

    if mode == "sync":
        try:
            raw = stored.read_bytes()
            upload = ingest_catalog(
                db,
                supplier=supplier,
                user=actor,
                filename=name,
                content=raw,
                content_type=file.content_type or "",
                prestored_path=stored,
            )
        except Exception as e:
            db.rollback()
            stored.unlink(missing_ok=True)
            return _flash_redirect(
                dest,
                f"Upload failed for {name}: {type(e).__name__}. Nothing was saved — try CSV/Excel again.",
                "warn",
            )
        status = getattr(upload, "status", "") or "uploaded"
        count = int(getattr(upload, "product_count", 0) or 0)
        notes = (getattr(upload, "notes", "") or "").strip()
        log_activity(
            db,
            supplier=supplier,
            actor=actor,
            activity_type="note",
            summary=f"Price list uploaded: {name} · {status} · {count} products",
            outcome="catalog_file_uploaded",
            meta={"filename": name, "status": status, "product_count": count, "notes": notes[:240]},
            commit=True,
        )
        if status == "imported":
            return _flash_redirect(dest, f"Price list imported: {name} · {count} products.", "ok")
        if status == "needs_review":
            return _flash_redirect(dest, f"File saved for {supplier.name}: {name} ({notes or status})", "warn")
        return _flash_redirect(dest, f"Upload received for {supplier.name}: {name} · status {status}.", "ok")

    mb = max(1, nbytes // (1024 * 1024))
    if mode == "background":
        upload = register_stored_catalog(
            db,
            supplier=supplier,
            user=actor,
            filename=name,
            stored_path=stored,
            content_type=file.content_type or "",
            nbytes=nbytes,
            status="processing",
            notes=f"File saved ({mb} MB). Importing products… refresh this page to see progress.",
        )
        schedule_catalog_import(upload.id)
        log_activity(
            db,
            supplier=supplier,
            actor=actor,
            activity_type="note",
            summary=f"Price list saved: {name} · {mb} MB · import running",
            outcome="catalog_file_uploaded",
            meta={"filename": name, "status": "processing", "bytes": nbytes},
            commit=True,
        )
        return _flash_redirect(
            dest,
            (
                f"Saved {name} ({mb} MB) for {supplier.name}. "
                "The file is on the supplier record and products are importing — "
                "refresh this page in a few minutes. Do not upload it again."
            ),
            "ok",
        )

    notes = stored_catalog_review_note(name, nbytes)
    upload = register_stored_catalog(
        db,
        supplier=supplier,
        user=actor,
        filename=name,
        stored_path=stored,
        content_type=file.content_type or "",
        nbytes=nbytes,
        status="needs_review",
        notes=notes,
    )
    log_activity(
        db,
        supplier=supplier,
        actor=actor,
        activity_type="note",
        summary=f"Price list saved: {name} · {mb} MB · needs review",
        outcome="catalog_file_uploaded",
        meta={"filename": name, "status": upload.status, "bytes": nbytes, "notes": notes[:240]},
        commit=True,
    )
    return _flash_redirect(dest, f"File saved for {supplier.name}: {name}. {notes}", "warn")


@app.get("/hunt", response_class=HTMLResponse)
def hunt_page(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    from m3.research.hunt_list import build_hunt_list

    return TEMPLATES.TemplateResponse(
        "hunt.html",
        _ctx(request, user, "hunt", hunt=build_hunt_list(db)),
    )


# ---- Tasks ----
@app.get("/tasks", response_class=HTMLResponse)
def tasks_page(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    if user.role == "owner":
        tasks = db.query(Task).order_by(Task.created_at.desc()).limit(100).all()
    else:
        tasks = (
            db.query(Task)
            .filter(or_(Task.assigned_to == user.id, Task.created_by == user.id))
            .order_by(Task.created_at.desc())
            .limit(100)
            .all()
        )
    users = db.query(User).filter(User.is_active.is_(True)).all() if has_perm(user.role, user.extra_permissions, "tasks.assign") else []
    return TEMPLATES.TemplateResponse(
        "tasks.html",
        _ctx(request, user, "tasks", tasks=tasks, users=users, can_assign=bool(users)),
    )


@app.post("/tasks")
def tasks_create(
    title: str = Form(...),
    body: str = Form(""),
    due_on: str = Form(""),
    assigned_to: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not has_perm(user.role, user.extra_permissions, "tasks.write"):
        return RedirectResponse("/login", status_code=303)
    assignee = user.id
    if assigned_to and has_perm(user.role, user.extra_permissions, "tasks.assign"):
        try:
            assignee = uuid.UUID(assigned_to)
        except ValueError:
            assignee = user.id
    due = None
    if due_on:
        try:
            due = date.fromisoformat(due_on)
        except ValueError:
            due = None
    task = Task(title=title.strip(), body=body, due_on=due, assigned_to=assignee, created_by=user.id)
    db.add(task)
    db.flush()
    record_audit(
        db,
        action="task.create",
        entity_type="task",
        entity_id=str(task.id),
        actor_user_id=user.id,
        actor_label=user.email,
        after={"title": title},
    )
    db.commit()
    return RedirectResponse("/tasks", status_code=303)


@app.post("/tasks/{task_id}/done")
def task_done(task_id: uuid.UUID, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return RedirectResponse("/login", status_code=303)
    task = db.get(Task, task_id)
    if task:
        task.status = "done"
        db.add(task)
        record_audit(
            db,
            action="task.done",
            entity_type="task",
            entity_id=str(task.id),
            actor_user_id=user.id,
            actor_label=user.email,
        )
        db.commit()
    return RedirectResponse("/tasks", status_code=303)


def _invite_redirect(request: Request, raw: str, expires_at) -> RedirectResponse:
    base = str(request.base_url).rstrip("/")
    link = f"{base}/signup?token={raw}"
    exp = format_activity_time(expires_at)
    return RedirectResponse(
        f"/settings?invite_link={quote(link, safe='')}&invite_expires={quote(exp, safe='')}",
        status_code=303,
    )


# ---- Settings / users / audit ----
@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user:
        return _login_redirect()
    can = is_primary_owner(user)
    users = []
    invitations = []
    if can:
        users = (
            db.query(User)
            .filter(or_(User.team_status.is_(None), User.team_status == "active"))
            .order_by(User.created_at.asc())
            .all()
        )
        for u in users:
            u.role_label = label(u.role)  # type: ignore[attr-defined]
            if u.is_primary_owner:
                u.status_label = "Primary owner"  # type: ignore[attr-defined]
            elif u.pending_email:
                u.status_label = "Pending email confirmation"  # type: ignore[attr-defined]
            elif u.is_active:
                u.status_label = "Active"  # type: ignore[attr-defined]
            else:
                u.status_label = "Inactive"  # type: ignore[attr-defined]
        for inv in (
            db.query(UserInvitation)
            .filter(UserInvitation.status.in_(["pending", "expired"]))
            .order_by(UserInvitation.created_at.desc())
            .limit(40)
            .all()
        ):
            invitations.append(
                type(
                    "Inv",
                    (),
                    {
                        "id": inv.id,
                        "email": inv.email,
                        "invited_name": inv.invited_name,
                        "role": inv.role,
                        "role_label": label(inv.role),
                        "status": inv.status,
                        "status_label": label(inv.status),
                        "expires_at": inv.expires_at,
                        "expires_human": format_activity_time(inv.expires_at),
                    },
                )()
            )
    invite_link = request.query_params.get("invite_link") or ""
    invite_expires = request.query_params.get("invite_expires") or ""
    flash = None
    if invite_link:
        flash = {"message": "Invitation created. Copy the link and send it to the person.", "kind": "ok"}
    elif request.query_params.get("err") == "password":
        flash = {"message": "Password update failed — check length and confirmation.", "kind": "err"}
    elif request.query_params.get("err") == "duplicate":
        flash = {"message": "An active team member already uses that email.", "kind": "err"}
    elif request.query_params.get("removed") == "1":
        flash = {"message": "Team member removed from the active list. Login access revoked.", "kind": "ok"}
    elif request.query_params.get("archived") == "1":
        flash = {"message": "Team member archived. Historical attribution preserved; login revoked.", "kind": "ok"}
    return TEMPLATES.TemplateResponse(
        "settings.html",
        _ctx(
            request,
            user,
            "settings",
            can_manage_users=can,
            users=users,
            invitations=invitations,
            invite_link=invite_link,
            invite_expires=invite_expires,
            show_add_form=request.query_params.get("add") == "1",
            settings_tab="team",
            flash=flash,
        ),
    )


@app.post("/settings/profile")
def settings_profile(
    full_name: str = Form(...),
    password: str = Form(""),
    password_confirm: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    before = {"full_name": user.full_name}
    user.full_name = full_name.strip() or user.full_name
    if password:
        if password != password_confirm or len(password) < 10:
            return RedirectResponse("/settings?err=password", status_code=303)
        user.password_hash = hash_password(password)
        bump_session_version(db, user, actor=user, reason="self_password_change")
    db.add(user)
    record_audit(
        db,
        action="user.profile_update",
        entity_type="user",
        entity_id=str(user.id),
        actor_user_id=user.id,
        actor_label=user.email,
        before=before,
        after={"full_name": user.full_name, "password_changed": bool(password)},
    )
    db.commit()
    if password:
        # Re-issue cookie with new session_version
        resp = RedirectResponse("/settings", status_code=303)
        settings = get_settings()
        resp.set_cookie(
            settings.session_cookie,
            issue_session_token(str(user.id), user.session_version or 1),
            httponly=True,
            samesite="lax",
            max_age=settings.session_max_age_seconds,
        )
        return resp
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/invitations")
def settings_create_invitation(
    request: Request,
    email: str = Form(...),
    role: str = Form(...),
    full_name: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    if role not in {"supplier_manager", "contract_specialist"}:
        role = "contract_specialist"
    try:
        inv, raw = create_invitation(
            db, email=email, role=role, actor=user, full_name=full_name or None
        )
    except ValueError:
        return RedirectResponse("/settings?add=1&err=duplicate", status_code=303)
    return _invite_redirect(request, raw, inv.expires_at)


@app.post("/settings/invitations/{invite_id}/revoke")
def settings_revoke_invitation(
    invite_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    inv = db.get(UserInvitation, invite_id)
    if inv and inv.status in {"pending", "expired"}:
        inv.status = "revoked"
        db.add(inv)
        record_audit(
            db,
            action="user.invite_revoke",
            entity_type="invitation",
            entity_id=str(inv.id),
            actor_user_id=user.id,
            actor_label=user.email,
            after={"email": inv.email},
        )
        db.commit()
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/invitations/{invite_id}/renew")
def settings_renew_invitation(
    request: Request,
    invite_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    inv = db.get(UserInvitation, invite_id)
    if not inv:
        return RedirectResponse("/settings", status_code=303)
    new_inv, raw = create_invitation(
        db,
        email=inv.email,
        role=inv.role,
        actor=user,
        full_name=inv.invited_name,
        extra_permissions=inv.extra_permissions,
        purpose=inv.purpose or "new_user",
        target_user_id=inv.target_user_id,
    )
    return _invite_redirect(request, raw, new_inv.expires_at)


@app.get("/settings/users/{user_id}", response_class=HTMLResponse)
def settings_user_edit_page(
    user_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    target = db.get(User, user_id)
    if not target or target.is_primary_owner or (target.team_status or "active") != "active":
        return RedirectResponse("/settings", status_code=303)
    flash = None
    if request.query_params.get("email_pending") == "1":
        flash = {
            "message": "Email change started. Copy the invitation link from Team and send it to the new address.",
            "kind": "ok",
        }
    return TEMPLATES.TemplateResponse(
        "settings_user_edit.html",
        _ctx(request, user, "settings", target=target, flash=flash),
    )


@app.post("/settings/users/{user_id}/edit")
def settings_edit_user(
    user_id: uuid.UUID,
    request: Request,
    full_name: str = Form(...),
    email: str = Form(...),
    role: str = Form(...),
    is_active: str = Form("1"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    target = db.get(User, user_id)
    if not target or target.is_primary_owner:
        return RedirectResponse("/settings", status_code=303)
    if role not in {"supplier_manager", "contract_specialist"}:
        role = target.role
    new_email = email.lower().strip()
    before = {
        "full_name": target.full_name,
        "email": target.email,
        "role": target.role,
        "is_active": target.is_active,
    }
    target.full_name = full_name.strip() or target.full_name
    target.role = role
    want_active = is_active == "1"
    email_changed = new_email and new_email != (target.email or "").lower()
    invite_raw = None
    invite_exp = None
    if email_changed:
        conflict = (
            db.query(User)
            .filter(User.email == new_email, User.id != target.id, User.team_status == "active")
            .one_or_none()
        )
        if conflict:
            return RedirectResponse(f"/settings/users/{user_id}?err=duplicate", status_code=303)
        target.pending_email = new_email
        target.is_active = False
        bump_session_version(db, target, actor=user, reason="email_change_pending")
        inv, invite_raw = create_invitation(
            db,
            email=new_email,
            role=target.role,
            actor=user,
            full_name=target.full_name,
            purpose="email_change",
            target_user_id=target.id,
        )
        invite_exp = inv.expires_at
        record_audit(
            db,
            action="user.email_change_pending",
            entity_type="user",
            entity_id=str(target.id),
            actor_user_id=user.id,
            actor_label=user.email,
            before=before,
            after={"pending_email": new_email},
        )
    else:
        target.is_active = want_active
        if not want_active:
            bump_session_version(db, target, actor=user, reason="deactivated")
    db.add(target)
    record_audit(
        db,
        action="user.edit",
        entity_type="user",
        entity_id=str(target.id),
        actor_user_id=user.id,
        actor_label=user.email,
        before=before,
        after={
            "full_name": target.full_name,
            "email": target.email,
            "role": target.role,
            "is_active": target.is_active,
            "pending_email": target.pending_email,
        },
    )
    db.commit()
    if invite_raw:
        return _invite_redirect(request, invite_raw, invite_exp)
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/users/{user_id}/reset-password")
def settings_reset_password(
    user_id: uuid.UUID,
    password: str = Form(...),
    password_confirm: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    target = db.get(User, user_id)
    if not target or target.is_primary_owner:
        return RedirectResponse("/settings", status_code=303)
    if password != password_confirm or len(password) < 10:
        return RedirectResponse(f"/settings/users/{user_id}?err=password", status_code=303)
    target.password_hash = hash_password(password)
    db.add(target)
    record_audit(
        db,
        action="user.password_reset",
        entity_type="user",
        entity_id=str(target.id),
        actor_user_id=user.id,
        actor_label=user.email,
        after={"reset_by_primary_owner": True},
    )
    bump_session_version(db, target, actor=user, reason="password_reset")
    db.commit()
    return RedirectResponse(f"/settings/users/{user_id}", status_code=303)


@app.post("/settings/users/{user_id}/reinvite")
def settings_user_reinvite(
    user_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    target = db.get(User, user_id)
    if not target or target.is_primary_owner:
        return RedirectResponse("/settings", status_code=303)
    # Only useful while an email change is pending (activation for the corrected address).
    email = target.pending_email or target.email
    inv, raw = create_invitation(
        db,
        email=email,
        role=target.role,
        actor=user,
        full_name=target.full_name,
        purpose="email_change",
        target_user_id=target.id,
    )
    if not target.pending_email:
        target.pending_email = email
        target.is_active = False
        bump_session_version(db, target, actor=user, reason="reinvite_activation")
        db.add(target)
        db.commit()
    return _invite_redirect(request, raw, inv.expires_at)


@app.get("/settings/users/{user_id}/remove", response_class=HTMLResponse)
def settings_user_remove_page(
    user_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    target = db.get(User, user_id)
    if not target or target.is_primary_owner:
        return RedirectResponse("/settings", status_code=303)
    return TEMPLATES.TemplateResponse(
        "settings_user_remove.html",
        _ctx(
            request,
            user,
            "settings",
            target=target,
            role_label=label(target.role),
            has_activity=user_has_business_activity(db, target.id),
            is_samantha=is_protected_samantha(target),
        ),
    )


@app.post("/settings/users/{user_id}/remove")
def settings_user_remove(
    user_id: uuid.UUID,
    confirm: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    if confirm != "1":
        return RedirectResponse(f"/settings/users/{user_id}/remove", status_code=303)
    target = db.get(User, user_id)
    if not target or target.is_primary_owner or target.id == user.id:
        return RedirectResponse("/settings", status_code=303)

    # Revoke pending invitations for this email
    for inv in db.query(UserInvitation).filter(
        UserInvitation.email.in_([target.email, target.pending_email or ""]),
        UserInvitation.status == "pending",
    ).all():
        inv.status = "revoked"
        db.add(inv)

    has_activity = user_has_business_activity(db, target.id)
    bump_session_version(db, target, actor=user, reason="removed_from_team")
    if has_activity:
        target.is_active = False
        target.team_status = "archived"
        target.pending_email = None
        db.add(target)
        record_audit(
            db,
            action="user.archive",
            entity_type="user",
            entity_id=str(target.id),
            actor_user_id=user.id,
            actor_label=user.email,
            after={"email": target.email, "team_status": "archived"},
        )
        db.commit()
        return RedirectResponse("/settings?archived=1", status_code=303)

    email = target.email
    record_audit(
        db,
        action="user.remove",
        entity_type="user",
        entity_id=str(target.id),
        actor_user_id=user.id,
        actor_label=user.email,
        after={"email": email, "deleted": True},
    )
    # Keep audit history; drop FK links so unused test accounts can be removed.
    detach_user_for_safe_delete(db, target)
    db.delete(target)
    db.commit()
    return RedirectResponse("/settings?removed=1", status_code=303)


@app.get("/settings/company-policy", response_class=HTMLResponse)
def settings_company_policy(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    from m3.ops.openai_cost_estimates import planning_snapshot
    from m3.policy.owner_settings import load_owner_settings

    flash = None
    if request.query_params.get("saved") == "1":
        flash = {"message": "Company policy updated (audited).", "kind": "ok"}
    return TEMPLATES.TemplateResponse(
        "settings_company_policy.html",
        _ctx(
            request,
            user,
            "settings",
            settings_tab="company",
            policy=load_owner_settings(),
            cost_plan=planning_snapshot(),
            flash=flash,
            can_manage_users=True,
        ),
    )


@app.post("/settings/company-policy")
def settings_company_policy_update(
    min_committed_award_usd: str = Form("10000"),
    min_committed_award_exclusive: str = Form("0"),
    max_committed_award_usd: str = Form(""),
    gross_margin_min_before_financing: str = Form("0.20"),
    estimated_financing_pct_of_revenue: str = Form("0.06"),
    after_financing_profit_floor_usd: str = Form("0"),
    openai_daily_budget_usd: str = Form("1"),
    openai_per_job_budget_usd: str = Form("0.5"),
    openai_paid_web_search_authorized: str = Form("0"),
    source_sam_gov: str = Form("0"),
    source_dla_public: str = Form("0"),
    source_free_state_local: str = Form("0"),
    source_nextbid: str = Form("0"),
    source_fedsift: str = Form("0"),
    search_product_only: str = Form("0"),
    search_firm_qty: str = Form("0"),
    search_short_fulfillment: str = Form("0"),
    search_low_competition: str = Form("0"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)

    def _f(v: str, default: float) -> float:
        try:
            return float(v)
        except Exception:
            return default

    from m3.policy.owner_settings import save_owner_settings

    updated = save_owner_settings(
        {
            "min_committed_award_usd": max(0.0, _f(min_committed_award_usd, 10000)),
            "min_committed_award_exclusive": False,  # owner: $10k and up, inclusive
            "max_committed_award_usd": None,  # owner: no top limit
            "gross_margin_min_before_financing": min(0.99, max(0.0, _f(gross_margin_min_before_financing, 0.20))),
            "estimated_financing_pct_of_revenue": min(0.5, max(0.0, _f(estimated_financing_pct_of_revenue, 0.06))),
            "after_financing_profit_floor_usd": _f(after_financing_profit_floor_usd, 0.0),
            "openai_daily_budget_usd": max(0.0, _f(openai_daily_budget_usd, 1.0)),
            "openai_per_job_budget_usd": max(0.0, _f(openai_per_job_budget_usd, 0.5)),
            "openai_paid_web_search_authorized": openai_paid_web_search_authorized == "1",
            "source_preferences": {
                "sam_gov": source_sam_gov == "1",
                "dla_public": source_dla_public == "1",
                "free_state_local": source_free_state_local == "1",
                "nextbid": source_nextbid == "1",
                "fedsift": source_fedsift == "1",
            },
            "default_search": {
                "product_only": search_product_only == "1",
                "firm_quantities_required": search_firm_qty == "1",
                "prioritize_short_fulfillment": search_short_fulfillment == "1",
                "prioritize_low_competition": search_low_competition == "1",
            },
        },
        actor_id=str(user.id),
        actor_label=user.email,
    )
    # Keep DB research budget policy aligned with OpenAI ceilings.
    update_owner_policy(
        db,
        actor_id=user.id,
        daily_budget_usd=float(updated["openai_daily_budget_usd"]),
        per_job_budget_usd=float(updated["openai_per_job_budget_usd"]),
        paid_research_enabled=bool(updated["openai_paid_web_search_authorized"]),
    )
    record_audit(
        db,
        action="company_policy.update",
        entity_type="owner_settings",
        entity_id="company_policy",
        actor_user_id=user.id,
        actor_label=user.email,
        after=updated,
    )
    db.commit()
    return RedirectResponse("/settings/company-policy?saved=1", status_code=303)


@app.get("/settings/research", response_class=HTMLResponse)
def settings_research(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    ensure_budget_policy(db)
    snap = spending_snapshot(db, user_id=user.id)
    jobs = (
        db.query(ResearchRun)
        .order_by(ResearchRun.started_at.desc())
        .limit(40)
        .all()
    )
    spends = (
        db.query(ResearchSpendEvent)
        .order_by(ResearchSpendEvent.created_at.desc())
        .limit(40)
        .all()
    )
    flash = None
    if request.query_params.get("saved") == "1":
        flash = {"message": "Research budget policy updated.", "kind": "ok"}
    if request.query_params.get("sam_sheet") == "ok":
        flash = {"message": "SAM.gov spreadsheet imported — 0 search calls used. Shortlisted notices entered the normal research funnel.", "kind": "ok"}
    if request.query_params.get("sam_sheet") == "queued":
        flash = {
            "message": "SAM.gov import queued on Railway — safe to close this tab. Screening continues on the server.",
            "kind": "ok",
        }
    if request.query_params.get("sam_sheet") == "err":
        flash = {"message": "Could not queue SAM.gov import — file missing or unreadable. Re-upload and try again.", "kind": "err"}
    from m3.research.sam_sheet import load_last_import, load_import_status, start_sheet_import_worker

    try:
        start_sheet_import_worker()
    except Exception:
        pass

    advanced_queue = None
    cost_attribution = None
    try:
        from m3.research.advanced_queue import queue_snapshot
        from m3.research.budget import attribution_snapshot

        advanced_queue = queue_snapshot(db)
        cost_attribution = attribution_snapshot(db, days=30)
    except Exception:
        advanced_queue = None
        cost_attribution = None

    research_panel = None
    try:
        from m3.research.admin_metrics import owner_admin_research_panel

        research_panel = owner_admin_research_panel(db)
    except Exception:
        research_panel = None

    blind_csv_audit = None
    blind_csv_compare = None
    try:
        from m3.research.csv_blind_audit import load_last_benchmark_compare, load_last_blind_audit

        blind_csv_audit = load_last_blind_audit()
        blind_csv_compare = load_last_benchmark_compare()
        if blind_csv_compare and blind_csv_compare.get("report_path"):
            # Prefer full comparison payload when pointer exists
            from pathlib import Path
            import json as _json

            rp = Path(str(blind_csv_compare.get("report_path")))
            if rp.is_file():
                blind_csv_compare = _json.loads(rp.read_text(encoding="utf-8"))
    except Exception:
        blind_csv_audit = None
        blind_csv_compare = None

    return TEMPLATES.TemplateResponse(
        "settings_research.html",
        _ctx(
            request,
            user,
            "settings",
            settings_tab="research",
            spend=snap,
            jobs=jobs,
            spends=spends,
            flash=flash,
            can_manage_users=True,
            sam_sheet_last=load_last_import(),
            sam_sheet_import=load_import_status(),
            advanced_queue=advanced_queue,
            cost_attribution=cost_attribution,
            research_panel=research_panel,
            blind_csv_audit=blind_csv_audit,
            blind_csv_compare=blind_csv_compare,
        ),
    )


@app.post("/settings/research/blind-csv-audit")
def blind_csv_audit_run(
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    from m3.research.csv_blind_audit import resolve_default_csv, run_blind_audit_and_compare

    csv_path = resolve_default_csv()
    if csv_path is None:
        return RedirectResponse("/settings/research?blind_audit=err", status_code=303)
    try:
        result = run_blind_audit_and_compare(csv_path)
        if not result.get("ok"):
            return RedirectResponse("/settings/research?blind_audit=err", status_code=303)
    except Exception:
        return RedirectResponse("/settings/research?blind_audit=err", status_code=303)
    return RedirectResponse("/settings/research?blind_audit=ok", status_code=303)


@app.post("/settings/research/sam-sheet/upload")
async def sam_sheet_upload(
    request: Request,
    file: UploadFile = File(...),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    name = file.filename or "sam_export.csv"
    if not name.lower().endswith((".csv", ".xlsx", ".txt")):
        return RedirectResponse("/settings/research", status_code=303)
    from m3.research import sam_sheet as sheet

    try:
        # Stream to disk in chunks — real SAM.gov exports run ~235 MB,
        # far beyond the normal 15 MB upload ceiling.
        saved = sheet.save_upload_stream(file.file, name)
        from fastapi.concurrency import run_in_threadpool

        preview = await run_in_threadpool(sheet.preview_from_saved, saved)
    except Exception as exc:
        return TEMPLATES.TemplateResponse(
            "sam_sheet_preview.html",
            _ctx(request, user, "settings", parse_error=str(exc), filename=name),
            status_code=400,
        )
    detected = sheet.detect_mapping(preview["headers"], preview["samples"])
    return TEMPLATES.TemplateResponse(
        "sam_sheet_preview.html",
        _ctx(
            request,
            user,
            "settings",
            filename=name,
            stored_file=saved.name,
            headers=preview["headers"],
            mapping=detected,
            fields=sheet.TARGET_FIELDS,
            warnings=sheet.mapping_warnings(detected),
            row_count=preview["row_count"],
        ),
    )


@app.post("/settings/research/sam-sheet/import")
async def sam_sheet_import(
    request: Request,
    stored_file: str = Form(...),
    max_new: int = Form(0),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    from m3.research import sam_sheet as sheet

    inbox = sheet.sheet_store_dir() / "inbox"
    path = inbox / Path(stored_file).name
    if not path.exists():
        return RedirectResponse("/settings/research", status_code=303)
    form = await request.form()
    # Index-based fields: hidden header_<i> + select map_<i> (headers may
    # contain characters that make unsafe form-field names).
    override: dict[str, str] = {}
    i = 0
    while f"header_{i}" in form:
        override[str(form[f"header_{i}"])] = str(form.get(f"map_{i}") or "")
        i += 1
    override = {h: f for h, f in override.items() if f}
    if override:
        sheet.save_mapping_profile(override)
    # Never-stop: queue on the Railway volume and return immediately.
    # Closing the tab / laptop must not kill screening — the in-app worker finishes it.
    try:
        sheet.enqueue_sheet_import(
            path.name,
            mapping_override=override or None,
            max_new=(max(1, int(max_new)) if int(max_new or 0) > 0 else None),
        )
    except Exception:
        return RedirectResponse("/settings/research?sam_sheet=err", status_code=303)
    return RedirectResponse("/settings/research?sam_sheet=queued", status_code=303)


@app.get("/settings/research/sam-sheet/status")
def sam_sheet_import_status(user: User | None = Depends(current_user)):
    if not user or not is_primary_owner(user):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    from m3.research.sam_sheet import load_import_status, load_last_import

    return JSONResponse(
        {
            "ok": True,
            "import": load_import_status(),
            "last_import": load_last_import(),
        }
    )


@app.post("/settings/research")
def settings_research_update(
    paid_research_enabled: str = Form("0"),
    daily_budget_usd: str = Form("1"),
    monthly_budget_usd: str = Form("30"),
    per_job_budget_usd: str = Form("0.5"),
    per_user_daily_budget_usd: str = Form("1"),
    max_research_depth: str = Form("2"),
    default_model: str = Form("gpt-4o-mini"),
    capable_model: str = Form("gpt-5-mini"),
    search_context_size: str = Form("low"),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)

    def _f(v: str, default: float) -> float:
        try:
            return float(v)
        except Exception:
            return default

    update_owner_policy(
        db,
        actor_id=user.id,
        paid_research_enabled=paid_research_enabled == "1",
        daily_budget_usd=max(0.0, _f(daily_budget_usd, 1.0)),
        monthly_budget_usd=max(0.0, _f(monthly_budget_usd, 30.0)),
        per_job_budget_usd=max(0.0, _f(per_job_budget_usd, 0.5)),
        per_user_daily_budget_usd=max(0.0, _f(per_user_daily_budget_usd, 1.0)),
        max_research_depth=max(1, int(_f(max_research_depth, 2))),
        default_model=(default_model or "gpt-4o-mini").strip(),
        capable_model=(capable_model or "gpt-5-mini").strip(),
        search_context_size=(search_context_size or "low").strip() if search_context_size in {"low", "medium", "high"} else "low",
    )
    record_audit(
        db,
        action="research.budget_update",
        entity_type="research_budget_policy",
        entity_id="policy",
        actor_user_id=user.id,
        actor_label=user.email,
        after=spending_snapshot(db, user_id=user.id),
    )
    db.commit()
    return RedirectResponse("/settings/research?saved=1", status_code=303)


@app.get("/settings/cleanup", response_class=HTMLResponse)
def settings_cleanup(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    preview = build_cleanup_preview(db)
    return TEMPLATES.TemplateResponse(
        "cleanup.html",
        _ctx(request, user, "settings", preview=preview, settings_tab="cleanup"),
    )


@app.post("/settings/cleanup/apply")
async def settings_cleanup_apply(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not is_primary_owner(user):
        return RedirectResponse("/settings", status_code=303)
    form = await request.form()
    if form.get("confirm") != "1":
        return RedirectResponse("/settings/cleanup", status_code=303)
    preview = build_cleanup_preview(db)
    allowed_opps = {r["id"] for r in preview["opportunities"]}
    allowed_sups = {r["id"] for r in preview["suppliers"]}
    allowed_users = {r["id"] for r in preview["users"]}
    removed = {"opportunities": 0, "suppliers": 0, "users": 0}
    for oid in form.getlist("opp_ids"):
        if str(oid) not in allowed_opps:
            continue
        opp = db.get(Opportunity, uuid.UUID(str(oid)))
        if not opp:
            continue
        opp.status = "archived"
        opp.data_origin = "acceptance_harness"
        db.add(opp)
        record_audit(
            db,
            action="cleanup.opportunity_archive",
            entity_type="opportunity",
            entity_id=str(opp.id),
            actor_user_id=user.id,
            actor_label=user.email,
            after={"status": "archived", "data_origin": "acceptance_harness", "title": opp.title[:120]},
        )
        removed["opportunities"] += 1
    for sid in form.getlist("supplier_ids"):
        if str(sid) not in allowed_sups:
            continue
        sup = db.get(Supplier, uuid.UUID(str(sid)))
        if not sup:
            continue
        # Soft-remove: mark origin + deactivate relationship rather than hard-delete catalogs blindly
        before = {"name": sup.name, "relationship_status": sup.relationship_status}
        sup.data_origin = "acceptance_harness"
        sup.relationship_status = "inactive"
        sup.follow_up_on = None
        db.add(sup)
        record_audit(
            db,
            action="cleanup.supplier_deactivate",
            entity_type="supplier",
            entity_id=str(sup.id),
            actor_user_id=user.id,
            actor_label=user.email,
            before=before,
            after={"relationship_status": "inactive", "data_origin": "acceptance_harness"},
        )
        removed["suppliers"] += 1
    for uid in form.getlist("user_ids"):
        if str(uid) not in allowed_users:
            continue
        target = db.get(User, uuid.UUID(str(uid)))
        if not target or target.is_primary_owner:
            continue
        # Match team Remove: hide from Settings (team_status filter), invalidate sessions.
        target.is_active = False
        target.team_status = "archived"
        target.pending_email = None
        db.add(target)
        bump_session_version(db, target, actor=user, reason="cleanup_test_account")
        record_audit(
            db,
            action="cleanup.user_deactivate",
            entity_type="user",
            entity_id=str(target.id),
            actor_user_id=user.id,
            actor_label=user.email,
            after={"email": target.email, "is_active": False, "team_status": "archived"},
        )
        removed["users"] += 1
    db.commit()
    return TEMPLATES.TemplateResponse(
        "cleanup.html",
        _ctx(
            request,
            user,
            "settings",
            preview=build_cleanup_preview(db),
            settings_tab="cleanup",
            flash={
                "message": f"Cleanup applied: {removed['opportunities']} opportunities archived, "
                f"{removed['suppliers']} suppliers deactivated, {removed['users']} users deactivated.",
                "kind": "ok",
            },
        ),
    )


@app.get("/settings/audit", response_class=HTMLResponse)
def audit_page(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if not user or not (is_primary_owner(user) or has_perm(user.role, user.extra_permissions, "audit.read")):
        return RedirectResponse("/", status_code=303)
    actor = (request.query_params.get("actor") or "").strip()
    action = (request.query_params.get("action") or "").strip()
    q = db.query(AuditEvent).order_by(AuditEvent.at.desc())
    if actor:
        q = q.filter(AuditEvent.actor_label.ilike(f"%{actor}%"))
    if action:
        q = q.filter(AuditEvent.action.ilike(f"%{action}%"))
    raw_events = q.limit(200).all()
    actor_ids = {e.actor_user_id for e in raw_events if e.actor_user_id}
    users_by_id = {}
    if actor_ids:
        for u in db.query(User).filter(User.id.in_(list(actor_ids))).all():
            users_by_id[u.id] = u
    events = enrich_activity_events(raw_events, users_by_id)
    return TEMPLATES.TemplateResponse(
        "audit.html", _ctx(request, user, "settings", events=events, actor=actor, action=action)
    )
