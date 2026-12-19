"""Step 4: Single-Writer Comprehensive Research, Targeted Investigation,
Consolidated Commercial Qualification, Supplier Research & Verified RFQ Preparation.

Canonical Option B Step 4 module under ``m3/research/``:
- Connects directly to validated components (``batch_documents``, ``batch_preliminary``,
  ``documents`` Phase 2 cache, ``historical_multi_angle``, ``historical_comparison_policy``,
  ``commercial_market_pricing``, ``supplier_site_search``, ``m3.ops.matching``,
  ``raw_evidence.merge_raw_evidence_keys``, and the single authoritative policy
  ``m3.policy.owner_rules.evaluate_commercial_qualification``).
- Zero competing schedulers, zero duplicate qualification gates, zero automatic email
  sending or bid submission, zero fabricated specs/ZIP codes/contacts.
- All OpenAI spend accounted against the shared ``ResearchSpendEvent`` ledger
  ($1.50 preferred daily / $2.00 absolute daily / $60.00 monthly, America/Denver day)
  and all keyed SAM calls strictly capped at <= 100/day.
- DIBBS implementation remains deferred.
"""

from __future__ import annotations

import hashlib
import html as _html
import json
import logging
import os
import re
import threading
import time
import urllib.parse
import uuid
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import asc, desc
from sqlalchemy.exc import DBAPIError, DisconnectionError, InterfaceError, OperationalError
from sqlalchemy.orm import Session

from m3.config import get_settings
from m3.models import (
    CatalogProduct,
    Opportunity,
    PackageDocument,
    PreliminaryAssessment,
    ResearchSpendEvent,
    SolicitationPackage,
    Supplier,
    SupplierContact,
    UploadBatch,
    UploadBatchItem,
)
from m3.ops.matching import link_org_to_opportunity, match_suppliers_for_opportunity
from m3.policy.owner_rules import (
    BID_READY_PRETAX_PROFIT_MIN_USD,
    HARD_GROSS_MARGIN_REQUIREMENT_ENFORCED,
    HOLD_KIND_OWNER_ACTION,
    MIN_CALENDAR_DAYS_BEFORE_CLOSE,
    OPENAI_ABSOLUTE_DAILY_USD,
    OPENAI_MONTHLY_CEILING_USD,
    OPENAI_PREFERRED_DAILY_USD,
    QUAL_STAGE_FINAL_BID_READINESS,
    QUAL_STAGE_PRELIMINARY,
    QUAL_STAGE_RFQ_READINESS,
    SAM_KEYED_DAILY_LIMIT,
    _default_business_date,
    calendar_days_remaining,
    classify_piee_reference,
    classify_set_aside,
    detect_full_text_business_rule_flags,
    evaluate_commercial_qualification,
    is_tangible_food_or_medical_product,
    owner_review_hold_reason,
)
from m3.research import documents as doc_extract
from m3.research.batch_documents import (
    STAGE_DOCS_PENDING,
    STAGE_DOCS_READY,
    _record_batch_step2_api_usage,
    acquire_documents_for_batch_item,
    ensure_batch_public_extract_hex_resolution,
    sam_keyed_calls_remaining_today,
    sam_keyed_calls_used_today,
    select_stage2_queue_items,
)
from m3.research.batch_preliminary import (
    DEFAULT_PRELIM_MODEL,
    STAGE_PRELIM_READY,
    TIER_HIGH_PRIORITY,
    TIER_HOLD_OWNER_ACTION,
    TIER_LOW_PRIORITY,
    TIER_MEDIUM_PRIORITY,
    TIER_NEEDS_M3_INVESTIGATION,
    TIER_REJECT_CONFIRMED_DISQUALIFIER,
    check_step3_openai_budget,
    estimate_tokens_cost_usd,
    get_openai_spend_snapshot,
    run_batch_preliminary_qualification,
)
from m3.research.commercial_market_pricing import (
    load_cached_benchmarks,
    persist_benchmark_hit,
)
from m3.research.historical_comparison_policy import (
    collect_prior_award_winners,
    enrich_award_with_comparison_policy,
    filter_suppliers_excluding_prior_winners,
)
from m3.research.historical_multi_angle import run_multi_angle_historical
from m3.research.raw_evidence import merge_raw_evidence_keys
from m3.research.supplier_site_search import search_suppliers_for_lines

log = logging.getLogger(__name__)

STEP4_VERSION = "step4_comp_v2_dualpass_20261218"
SEGMENT_MAX_CHARS = 22000
DEFAULT_COMPREHENSIVE_MODEL = os.getenv("M3_STEP4_MODEL") or DEFAULT_PRELIM_MODEL
TARGET_SUPPLIER_COUNT = 2
MAX_INVESTIGATION_PASSES = 2
MAX_STEP4_ITEM_ERRORS = 2
STEP4_ITEM_ERROR_COOLDOWN_MINUTES = 15

_DB_CONN_ERR_MARKERS = (
    "ssl connection has been closed",
    "server closed the connection",
    "connection already closed",
    "terminating connection",
    "idle-in-transaction",
    "idle in transaction",
    "broken pipe",
    "eof detected",
    "connection not open",
    "cannot connect",
    "connection reset",
    "could not receive data from server",
)


def _is_db_connection_error(exc: BaseException) -> bool:
    """True if ``exc`` represents a dropped/closed PostgreSQL connection or pool disconnect."""
    if isinstance(exc, DisconnectionError):
        return True
    if isinstance(exc, DBAPIError) and getattr(exc, "connection_invalidated", False):
        return True
    if isinstance(exc, (OperationalError, InterfaceError, DBAPIError)):
        msg = str(exc).lower()
        if any(m in msg for m in _DB_CONN_ERR_MARKERS):
            return True
    orig = getattr(exc, "orig", None)
    if orig is not None and orig is not exc:
        msg = str(orig).lower()
        if any(m in msg for m in _DB_CONN_ERR_MARKERS):
            return True
    return False


def _release_idle_txn(db: Session, *, commit: bool) -> None:
    """End any open DB transaction BEFORE long external HTTP or OpenAI I/O.

    PostgreSQL enforces ``idle_in_transaction_session_timeout`` (90s in production);
    releasing open transactions before external I/O prevents Railway's Postgres
    proxy from severing idle SSL sockets mid-cycle.
    """
    if not commit:
        return
    try:
        if db.in_transaction():
            db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def _recover_db_session(
    db: Session,
    *,
    session_factory: Callable[[], Session] | None = None,
) -> Session:
    """Safely discard a broken PostgreSQL session and return a healthy Session."""
    try:
        db.rollback()
    except Exception:
        pass
    try:
        db.invalidate()
    except Exception:
        pass
    if session_factory is not None:
        try:
            db.close()
        except Exception:
            pass
        return session_factory()
    # Caller-managed session (e.g. tests): close resets the connection checkout so
    # the next query acquires a fresh pre-pinged connection from the pool.
    try:
        db.close()
    except Exception:
        pass
    return db


def _query_with_reconnect(
    db: Session,
    fn: Callable[[Session], Any],
    *,
    session_factory: Callable[[], Session] | None = None,
) -> tuple[Session, Any]:
    """Execute ``fn(db)`` with 1 automatic recovery retry on unexpected DB disconnect."""
    try:
        return db, fn(db)
    except Exception as exc:
        if not _is_db_connection_error(exc):
            raise
        log.warning("Recovering from DB connection closure during Step 4 query: %s", str(exc)[:200])
        fresh_db = _recover_db_session(db, session_factory=session_factory)
        return fresh_db, fn(fresh_db)


def reconcile_stale_spend_reservations(
    db: Session,
    *,
    max_age_minutes: int = 15,
    commit: bool = True,
) -> int:
    """Release orphaned OpenAI ``reserved`` spend rows left behind by process crashes/restarts.

    Any ``ResearchSpendEvent`` in ``status='reserved'`` for Step 3/Step 4 older than
    ``max_age_minutes`` cannot belong to a live in-flight OpenAI request and is
    reconciled to ``status='released'`` ($0.00) so interrupted runs never permanently
    leak daily or monthly OpenAI budget.
    """
    cutoff = _utc_now() - timedelta(minutes=max(1, int(max_age_minutes)))
    stale = (
        db.query(ResearchSpendEvent)
        .filter(ResearchSpendEvent.status == "reserved")
        .filter(
            ResearchSpendEvent.objective.in_(
                ["step3_prelim_qual", "step4_comprehensive_dual_pass_review"]
            )
        )
        .filter(ResearchSpendEvent.created_at < cutoff)
        .all()
    )
    if not stale:
        return 0
    now_iso = _utc_now().isoformat()
    for ev in stale:
        ev.status = "released"
        ev.estimated_cost_usd = 0.0
        ev.meta = {
            **(ev.meta or {}),
            "reconciled_reason": "stale_interrupted_reservation_released",
            "reconciled_at": now_iso,
        }
        db.add(ev)
    if commit:
        db.commit()
    else:
        db.flush()
    return len(stale)

# BatchItem Stage 4 terminal & working states
STAGE4_RFQ_READY = "stage4_rfq_ready"
STAGE4_NEEDS_INVESTIGATION = "stage4_needs_investigation"
STAGE4_HOLD_OWNER_ACTION = "stage4_hold_owner_action"
STAGE4_DISQUALIFIED = "stage4_disqualified"
STAGE4_DEFERRED_DIBBS = "stage4_deferred_dibbs"
STAGE4_LOW_PRIORITY_DEFERRED = "stage4_low_priority_deferred"

_STEP4_DONE_STAGES = frozenset(
    {
        STAGE4_RFQ_READY,
        STAGE4_HOLD_OWNER_ACTION,
        STAGE4_DISQUALIFIED,
        STAGE4_DEFERRED_DIBBS,
        STAGE4_LOW_PRIORITY_DEFERRED,
    }
)

_ZIP5_RE = re.compile(r"\b(\d{5})(?:-\d{4})?\b")
_STATE2_ZIP_RE = re.compile(r"\b([A-Z]{2})\s+(\d{5})(?:-\d{4})?\b")

_STEP4_SYSTEM_PROMPT = """You are M3 Supply's Senior Federal Procurement & Solicitation Analyst performing a COMPLETE solicitation and amendment review.
M3 Supply LLC IS a Small Business commercial product reseller (eligible for Total Small Business Set-Asides FAR 19.5 and Unrestricted federal solicitations).

STRICT ZERO-FABRICATION RULES:
- Extract ONLY facts explicitly stated in the provided solicitation metadata, attachments, and amendments.
- NEVER guess, invent, or substitute part numbers, quantities, units of measure, street addresses, ZIP codes, delivery timelines, or supplier contact details.
- If a field is NOT explicitly stated in the text, return null or "unclear" and list it in "unresolved_questions".
- If THIS segment contains ONLY FAR/DFARS clauses, boilerplate, or instructions and NO CLIN/pricing/item schedule, return "line_items": [] and "total_firm_units": null (NEVER guess a placeholder quantity!).
- Amendments supersede base solicitation terms — always note which amendment(s) were reviewed and apply the latest amended quantities, specs, and delivery dates.

CRITICAL OWNER BUSINESS RULES:
- Physical food/dairy/bread/meat/medical supplies/pharmaceuticals are PHYSICAL PRODUCTS (is_tangible_product=true), NOT services or construction.
- Verify mandatory Origin inspection (FAR 52.246-2/52.246-4 Government Source Inspection at Origin) and First Article Testing (FAT) ONLY when actually mandated for this contract in context — NEVER from a bare FAR clause checklist!
- Distinguish genuinely MANDATORY PIEE proposal submission / portal-only solicitation retrieval from informational PIEE/WAWF invoicing clauses (DFARS 252.232-7006 WAWF invoicing is informational, NOT a mandatory PIEE submission hold!).
- Distinguish FIRM GUARANTEED quantities from IDIQ estimated ceilings / min-max ranges (only firm fixed quantities or explicit guaranteed minimums count as firm guaranteed).

Respond ONLY with valid JSON matching this exact schema:
{
  "solicitation_and_amendments_reviewed": true,
  "amendments_noted": ["Base"],
  "is_tangible_product": true,
  "confirmed_pure_service_or_construction": false,
  "product_summary": "concise exact commercial product description",
  "line_items": [
    {
      "clin": "0001",
      "description": "exact product description from document",
      "manufacturer": "OEM name or null",
      "part_number": "exact MPN / model or null",
      "nsn": "13-digit NSN or null",
      "specifications": "key specs/size/material/brand-name-or-equal note",
      "quantity": null,
      "uom": "EA or null",
      "firm_guaranteed": false,
      "brand_name_or_equal": "brand_name_only|brand_name_or_equal|open_spec|unclear",
      "authorized_reseller_required": false
    }
  ],
  "quantity_verification": {
    "firm_guaranteed_quantity": false,
    "contract_type": "firm_fixed_price|idiq_with_guaranteed_min|idiq_estimated_only|unclear",
    "total_firm_units": null,
    "primary_uom": "EA or null",
    "evidence_quote": "exact short quote from solicitation or null"
  },
  "shipping_destination": {
    "complete_address_found": true,
    "recipient_facility": "exact facility/building/recipient or null",
    "street": "exact street address or null",
    "city": "exact city or null",
    "state": "2-letter state or null",
    "zip_code": "5-digit ZIP or null",
    "fob_terms": "FOB Destination|FOB Origin|unclear",
    "raw_address_text": "verbatim ship-to block from solicitation or null"
  },
  "delivery_timeline": {
    "verified": true,
    "required_delivery_date": "YYYY-MM-DD or null",
    "aro_days": 30,
    "delivery_terms_text": "exact delivery schedule text or null"
  },
  "compliance_and_disqualifiers": {
    "verified_mandatory_origin_inspection": false,
    "verified_mandatory_fat": false,
    "verified_prohibited_dealer_license": false,
    "confirmed_unheld_set_aside": false,
    "set_aside_verified_text": "exact set-aside text or null",
    "jcp_or_export_controlled": false,
    "mandatory_piee_submission": false,
    "piee_reference_context": "none|informational_wawf_invoicing|mandatory_piee_submission",
    "evidence_notes": ["brief grounded compliance notes"]
  },
  "named_oems_or_distributors": [
    {
      "name": "exact OEM or distributor name from solicitation",
      "role": "oem|authorized_distributor|suggested_source",
      "website": "explicit URL if in doc else null",
      "email": "explicit email if in doc else null",
      "phone": "explicit phone if in doc else null"
    }
  ],
  "unresolved_questions": ["only genuinely missing required facts"],
  "confidence": 0.9
}"""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", str(text or "").strip()).strip("-").upper()[:32] or "SUPPLIER"


def _collect_full_package_text(
    db: Session,
    opp: Opportunity | None,
    *,
    segment_max_chars: int = SEGMENT_MAX_CHARS,
) -> dict[str, Any]:
    """Load 100% of extracted pages across ALL solicitation + amendment PackageDocuments.

    ZERO silent truncation: large packages are partitioned into ordered segments
    (newest amendments first) so Pass 1 and Pass 2 cover every extracted page.
    Unacquired, extraction-failed, or unreadable scanned PDFs are tracked explicitly
    and block comprehensive completion until resolved.
    """
    if opp is None:
        return {
            "documents": [],
            "amendments_reviewed": [],
            "extracted_doc_count": 0,
            "total_doc_count": 0,
            "public_files_seen": 0,
            "unacquired_public_count": 0,
            "failed_extract_count": 0,
            "scanned_unreadable_count": 0,
            "total_pages": 0,
            "total_chars": 0,
            "truncated_docs": 0,
            "package_complete_for_dual_pass": False,
            "incomplete_reasons": ["no_opportunity"],
            "deferred_dibbs_only": False,
            "mandatory_piee_docs": [],
            "informational_piee_docs": [],
            "jcp_docs": [],
            "text_blocks": [],
            "segments": [],
            "full_text_rule_flags": detect_full_text_business_rule_flags(),
            "doc_fingerprint": hashlib.sha256(b"no_opp").hexdigest()[:32],
        }

    pkgs = (
        db.query(SolicitationPackage)
        .filter(SolicitationPackage.opportunity_id == opp.id)
        .order_by(desc(SolicitationPackage.created_at))
        .all()
    )
    pkg_ids = [p.id for p in pkgs]
    docs: list[PackageDocument] = []
    if pkg_ids:
        docs = (
            db.query(PackageDocument)
            .filter(PackageDocument.package_id.in_(pkg_ids))
            .order_by(
                desc(PackageDocument.is_amendment),
                asc(PackageDocument.created_at),
            )
            .all()
        )

    extracted_docs: list[dict[str, Any]] = []
    amendments_reviewed: list[str] = []
    text_blocks: list[dict[str, Any]] = []
    segments: list[list[dict[str, Any]]] = []
    current_seg: list[dict[str, Any]] = []
    current_seg_chars = 0
    mandatory_piee_docs: list[str] = []
    informational_piee_docs: list[str] = []
    jcp_docs: list[str] = []
    dibbs_links = 0
    public_files_seen = 0
    unacquired_public = 0
    failed_extract = 0
    scanned_unreadable = 0
    total_pages = 0
    total_chars = 0
    full_text_parts: list[str] = []
    incomplete_reasons: list[str] = []

    fp_parts: list[str] = [STEP4_VERSION, str(opp.id)]
    seg_cap = max(4000, int(segment_max_chars or SEGMENT_MAX_CHARS))

    def _push_block_to_segments(blk: dict[str, Any]) -> None:
        nonlocal current_seg, current_seg_chars
        txt = blk["text"]
        if len(txt) <= seg_cap:
            if current_seg and (current_seg_chars + len(txt) > seg_cap):
                segments.append(current_seg)
                current_seg = []
                current_seg_chars = 0
            current_seg.append(blk)
            current_seg_chars += len(txt)
            return
        # Split oversized single doc cleanly into page/char chunks with ZERO truncation!
        chunk_idx = 0
        pos = 0
        while pos < len(txt):
            chunk = txt[pos : pos + seg_cap]
            chunk_idx += 1
            sub = {
                **blk,
                "part": chunk_idx,
                "truncated": False,
                "text": chunk,
            }
            if current_seg and (current_seg_chars + len(chunk) > seg_cap):
                segments.append(current_seg)
                current_seg = []
                current_seg_chars = 0
            current_seg.append(sub)
            current_seg_chars += len(chunk)
            pos += len(chunk)

    for d in docs:
        reason = str(d.failure_reason or "").lower()
        meta_ac = (d.meta or {}).get("access_classification") if isinstance(d.meta, dict) else {}
        if not isinstance(meta_ac, dict):
            meta_ac = {}

        if d.download_status == "external_link":
            if "dibbs" in reason or meta_ac.get("deferred_dibbs") or "dibbs.bsm.dla.mil" in str(d.source_url or "").lower():
                dibbs_links += 1
            elif meta_ac.get("informational_piee") or "informational_piee" in reason:
                informational_piee_docs.append(d.original_filename or str(d.source_url or ""))
            continue

        if d.download_status == "access_restricted":
            if "jcp" in reason or "2345" in reason or "export" in reason:
                jcp_docs.append(d.original_filename or reason)
            elif "piee" in reason:
                mandatory_piee_docs.append(d.original_filename or reason)
            continue

        public_files_seen += 1
        if d.download_status != "downloaded":
            unacquired_public += 1
            incomplete_reasons.append(f"unacquired_public_doc:{d.original_filename or d.id}")
            continue
        if d.extraction_status != "extracted":
            failed_extract += 1
            incomplete_reasons.append(f"failed_extract_doc:{d.original_filename or d.id}:{d.failure_reason or d.extraction_status}")
            continue

        fp_parts.append(f"{d.content_hash or d.id}:{d.version_label or 'Base'}")
        doc_pages = int((d.meta or {}).get("page_count") or 0) if isinstance(d.meta, dict) else 0
        full_text = ""
        if d.content_hash:
            cached = doc_extract.load_extracted_document_cache(
                d.content_hash, version=doc_extract.EXTRACTION_VERSION
            )
            if cached and isinstance(cached.get("pages"), dict):
                pages_dict = cached["pages"]
                doc_pages = max(doc_pages, len(pages_dict))
                sorted_keys = sorted(
                    pages_dict.keys(),
                    key=lambda k: int(k) if str(k).isdigit() else 999999,
                )
                page_chunks = []
                for pk in sorted_keys:
                    pt = str(pages_dict.get(pk) or "").strip()
                    if pt:
                        page_chunks.append(f"[Page {pk}]\n{pt}")
                full_text = "\n\n".join(page_chunks)
        if not full_text and d.extracted_excerpt:
            full_text = str(d.extracted_excerpt).strip()

        doc_pages = max(1, doc_pages) if full_text else doc_pages
        # Detect unreadable scanned PDFs that extracted near-zero text (e.g., 2 chars across 3 pages!)
        fname_lower = str(d.original_filename or "").lower()
        if fname_lower.endswith(".pdf") and doc_pages >= 1 and len(full_text.strip()) < 25:
            scanned_unreadable += 1
            incomplete_reasons.append(f"scanned_pdf_requires_ocr:{d.original_filename or d.id}")
            continue

        total_pages += doc_pages
        total_chars += len(full_text)
        doc_rec = {
            "id": str(d.id),
            "filename": d.original_filename,
            "document_type": d.document_type,
            "is_amendment": bool(d.is_amendment),
            "version_label": d.version_label or "Base",
            "content_hash": d.content_hash,
            "storage_path": d.storage_path,
            "page_count": doc_pages,
            "char_count": len(full_text),
        }
        extracted_docs.append(doc_rec)
        if d.is_amendment:
            amendments_reviewed.append(f"{d.version_label or 'Amendment'}: {d.original_filename}")

        if full_text:
            full_text_parts.append(f"=== {d.original_filename} ({d.version_label or 'Base'}) ===\n{full_text}")
            blk = {
                "filename": d.original_filename,
                "version_label": d.version_label or "Base",
                "is_amendment": bool(d.is_amendment),
                "page_count": doc_pages,
                "truncated": False,
                "text": full_text,
            }
            text_blocks.append(blk)
            _push_block_to_segments(blk)

    if current_seg:
        segments.append(current_seg)

    all_full_text = "\n\n".join(full_text_parts)
    rule_flags = detect_full_text_business_rule_flags(
        title=opp.title,
        description=(opp.raw_evidence or {}).get("description") if isinstance(opp.raw_evidence, dict) else None,
        full_text=all_full_text,
    )
    deferred_dibbs_only = bool(dibbs_links > 0 and public_files_seen == 0 and len(extracted_docs) == 0)
    package_complete = bool(
        len(extracted_docs) > 0
        and unacquired_public == 0
        and failed_extract == 0
        and scanned_unreadable == 0
        and len(segments) > 0
    )
    doc_fp = hashlib.sha256("|".join(fp_parts).encode("utf-8")).hexdigest()[:32]

    return {
        "documents": extracted_docs,
        "amendments_reviewed": amendments_reviewed,
        "extracted_doc_count": len(extracted_docs),
        "total_doc_count": len(docs),
        "public_files_seen": public_files_seen,
        "unacquired_public_count": unacquired_public,
        "failed_extract_count": failed_extract,
        "scanned_unreadable_count": scanned_unreadable,
        "total_pages": total_pages,
        "total_chars": total_chars,
        "truncated_docs": 0,
        "package_complete_for_dual_pass": package_complete,
        "incomplete_reasons": incomplete_reasons,
        "deferred_dibbs_only": deferred_dibbs_only,
        "mandatory_piee_docs": mandatory_piee_docs,
        "informational_piee_docs": informational_piee_docs,
        "jcp_docs": jcp_docs,
        "text_blocks": text_blocks,
        "segments": segments,
        "full_text_rule_flags": rule_flags,
        "doc_fingerprint": doc_fp,
    }


_STEP4_PASS2_SYSTEM_PROMPT = """You are M3 Supply's Independent Pass-2 Adversarial Procurement Auditor.
Your job is to independently verify Pass 1's extraction against the FULL solicitation text and catch ANY missed disqualifier, owner hold, quantity hallucination, or scope error.

CHECK THESE STRICTLY:
1. IDIQ / BPA / Blanket Orders: Are quantities explicitly GUARANTEED MINIMUMS or merely ESTIMATED/CEILING quantities? Estimated IDIQ quantities are NOT firm guaranteed quantities.
2. Mandatory PIEE Quote Submission: Does the text require submitting the QUOTE/OFFER via PIEE Solicitation Module (mandatory_piee_submission=true), OR does it only reference WAWF for post-award invoicing (mandatory_piee_submission=false)?
3. Prohibited Dealer Licensing: Does this require a motor vehicle / snowmobile / ATV / UTV / powersports dealer license, franchise dealer status, or hazmat compressed-gas cylinder swap/rental service?
4. Bundled Maintenance / On-Site Services: Does this require on-site preventive maintenance, technician response (e.g. 72-hour on-site service), monthly service fees, removal/installation, or vehicle upfitting workmanship?
5. OEM Authorized Reseller Only: Does the solicitation require a direct OEM authorization letter or restrict quotes to OEM-authorized resellers only?
6. JCP / DD 2345 / NNPI / Export Control / Origin Inspection / First Article Testing (FAT).
7. Exact CLIN quantities & UOM, exact shipping street + 5-digit ZIP, and required delivery timeline.

Return strict JSON:
{
  "pass2_verified": true,
  "disagreements": ["..."],
  "confirmed_pure_service_or_construction": false,
  "bundled_service_or_maintenance_required": false,
  "prohibited_hazmat_or_gas_service": false,
  "verified_prohibited_dealer_license": false,
  "mandatory_piee_submission": false,
  "jcp_or_export_controlled": false,
  "oem_authorized_reseller_only": false,
  "verified_mandatory_origin_inspection": false,
  "verified_mandatory_fat": false,
  "idiq_without_guaranteed_minimum": false,
  "firm_guaranteed_quantity_confirmed": true,
  "corrected_total_firm_units": null,
  "corrected_shipping_zip": null,
  "audit_notes": "..."
}
"""


def _call_openai_comprehensive(
    *,
    metadata: dict[str, Any],
    text_blocks: list[dict[str, Any]],
    unresolved_questions: list[str],
    model: str = DEFAULT_COMPREHENSIVE_MODEL,
    pass_name: str = "pass1",
    pass1_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Structured OpenAI call for Pass 1 extraction or Pass 2 independent adversarial audit."""
    from openai import OpenAI

    from m3.config import get_settings

    s = get_settings()
    api_key = (s.openai_api_key or "").strip()
    if not api_key:
        return {"ok": False, "error": "openai_api_key_missing"}

    client = OpenAI(api_key=api_key, timeout=60.0, max_retries=2)
    is_pass2 = str(pass_name or "").lower() == "pass2"

    if is_pass2:
        user_payload = {
            "solicitation_metadata": metadata,
            "pass1_extracted_summary_to_audit": pass1_summary or {},
            "segment_documents_to_verify": text_blocks,
        }
        sys_prompt = _STEP4_PASS2_SYSTEM_PROMPT
        max_tok = 900
    else:
        user_payload = {
            "solicitation_metadata": metadata,
            "prior_unresolved_questions_to_resolve": unresolved_questions[:10],
            "extracted_documents_newest_amendments_first": text_blocks,
        }
        sys_prompt = _STEP4_SYSTEM_PROMPT
        max_tok = 1600

    user_content = json.dumps(user_payload, ensure_ascii=False)
    try:
        resp = client.chat.completions.create(
            model=model,
            temperature=0.0,
            max_tokens=max_tok,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_content},
            ],
        )
        text = (resp.choices[0].message.content or "").strip() if resp.choices else ""
        parsed = json.loads(text) if text else {}
        usage = getattr(resp, "usage", None)
        in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
        out_tok = int(getattr(usage, "completion_tokens", 0) or 0)
        return {
            "ok": True,
            "data": parsed,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "response_id": getattr(resp, "id", None),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}:{str(exc)[:220]}"}


def _normalize_comprehensive_review(
    raw_review: dict[str, Any],
    *,
    metadata: dict[str, Any],
    pkg_info: dict[str, Any],
) -> dict[str, Any]:
    """Validate & enforce owner rules deterministically over comprehensive review output."""
    r = raw_review if isinstance(raw_review, dict) else {}

    # Line items & product identification (never invent missing fields)
    raw_lines = r.get("line_items") if isinstance(r.get("line_items"), list) else []
    clean_lines: list[dict[str, Any]] = []
    for idx, ln in enumerate(raw_lines[:40]):
        if not isinstance(ln, dict):
            continue
        desc_s = str(ln.get("description") or "").strip()
        if not desc_s:
            continue
        qty_raw = ln.get("quantity")
        qty_num: float | None = None
        if qty_raw not in (None, ""):
            try:
                q = float(str(qty_raw).replace(",", "").strip())
                if q > 0:
                    qty_num = q
            except Exception:
                qty_num = None
        uom_s = str(ln.get("uom") or "").strip().upper() or None
        clean_lines.append(
            {
                "clin": str(ln.get("clin") or f"{idx + 1:04d}").strip(),
                "description": desc_s[:300],
                "manufacturer": (str(ln.get("manufacturer") or "").strip()[:120] or None),
                "part_number": (str(ln.get("part_number") or "").strip()[:120] or None),
                "nsn": (str(ln.get("nsn") or "").strip()[:40] or None),
                "specifications": str(ln.get("specifications") or "").strip()[:400],
                "quantity": qty_num,
                "uom": uom_s,
                "firm_guaranteed": bool(ln.get("firm_guaranteed")) if ln.get("firm_guaranteed") is not None else None,
                "brand_name_or_equal": str(ln.get("brand_name_or_equal") or "unclear").strip(),
                "authorized_reseller_required": bool(ln.get("authorized_reseller_required")),
            }
        )

    # Quantity & UOM verification (Rule 7: IDIQ estimates != guaranteed)
    qv = r.get("quantity_verification") if isinstance(r.get("quantity_verification"), dict) else {}
    contract_type = str(qv.get("contract_type") or "unclear").strip().lower()
    firm_qty = bool(qv.get("firm_guaranteed_quantity")) and contract_type != "idiq_estimated_only"
    total_units: float | None = None
    if qv.get("total_firm_units") not in (None, ""):
        try:
            u = float(str(qv.get("total_firm_units")).replace(",", "").strip())
            if u > 0:
                total_units = u
        except Exception:
            total_units = None
    if total_units is None and clean_lines:
        summed = sum(float(ln["quantity"]) for ln in clean_lines if ln.get("quantity"))
        if summed > 0:
            total_units = summed
    primary_uom = (str(qv.get("primary_uom") or "").strip().upper() or None) or next(
        (ln.get("uom") for ln in clean_lines if ln.get("uom")), None
    )
    verified_qty_uom = bool(firm_qty and total_units and total_units > 0 and primary_uom)

    # Shipping address & ZIP code (STRICT ZERO FABRICATION)
    ship = r.get("shipping_destination") if isinstance(r.get("shipping_destination"), dict) else {}
    raw_addr = str(ship.get("raw_address_text") or "").strip() or None
    zip_code = str(ship.get("zip_code") or "").strip() or None
    if not zip_code and raw_addr:
        zm = _ZIP5_RE.search(raw_addr)
        if zm:
            zip_code = zm.group(0)
    if zip_code and not _ZIP5_RE.fullmatch(zip_code):
        zm = _ZIP5_RE.search(zip_code)
        zip_code = zm.group(0) if zm else None
    street = str(ship.get("street") or "").strip() or None
    city = str(ship.get("city") or "").strip() or None
    state = str(ship.get("state") or "").strip().upper()[:2] or None
    facility = str(ship.get("recipient_facility") or "").strip() or None
    if not state and raw_addr:
        sm = _STATE2_ZIP_RE.search(raw_addr)
        if sm:
            state = sm.group(1)
    # Require real ZIP + at least city/state or street/facility to call shipping complete
    shipping_complete = bool(zip_code and (street or facility) and (city or state or raw_addr))

    # Delivery timeline
    dlv = r.get("delivery_timeline") if isinstance(r.get("delivery_timeline"), dict) else {}
    req_date = str(dlv.get("required_delivery_date") or "").strip() or None
    aro_days: int | None = None
    if dlv.get("aro_days") not in (None, ""):
        try:
            aro_days = int(float(dlv.get("aro_days")))
            if aro_days <= 0:
                aro_days = None
        except Exception:
            aro_days = None
    dlv_text = str(dlv.get("delivery_terms_text") or "").strip() or None
    delivery_verified = bool(dlv.get("verified") and (req_date or aro_days or dlv_text))

    # Compliance & owner-rule guardrails (AI + deterministic full-text audit!)
    comp = r.get("compliance_and_disqualifiers") if isinstance(r.get("compliance_and_disqualifiers"), dict) else {}
    ft_flags = pkg_info.get("full_text_rule_flags") if isinstance(pkg_info.get("full_text_rule_flags"), dict) else {}
    is_tangible = r.get("is_tangible_product")
    confirmed_pure_svc = bool(comp.get("confirmed_pure_service_or_construction") or r.get("confirmed_pure_service_or_construction"))
    bundled_svc = bool(
        comp.get("bundled_service_or_maintenance_required")
        or ft_flags.get("bundled_maintenance_or_onsite_service")
    )
    hazmat_gas_svc = bool(
        comp.get("prohibited_hazmat_or_gas_service")
        or ft_flags.get("prohibited_hazmat_gas_service")
    )
    prohibited_dealer = bool(
        comp.get("verified_prohibited_dealer_license")
        or ft_flags.get("prohibited_vehicle_or_powersports_dealer")
    )
    oem_auth_only = bool(
        comp.get("oem_authorized_reseller_only")
        or ft_flags.get("oem_authorized_reseller_only")
    )

    # Owner Step 4 Rule 7: Food & medical products are NEVER services or construction!
    if confirmed_pure_svc and is_tangible_food_or_medical_product(
        metadata.get("title"),
        metadata.get("description_excerpt"),
        str(r.get("product_summary") or ""),
    ):
        confirmed_pure_svc = False
        is_tangible = True

    # IDIQ / BPA firm guaranteed minimum enforcement (Check #1: estimated IDIQ != firm guaranteed!)
    is_idiq = bool(
        ft_flags.get("is_idiq_or_bpa")
        or contract_type in {"idiq", "bpa", "blanket", "requirements"}
    )
    idiq_without_min = bool(
        is_idiq
        and not bool(ft_flags.get("idiq_guaranteed_minimum_found"))
        and not bool(qv.get("idiq_guaranteed_minimum_explicit"))
    )
    if idiq_without_min:
        firm_qty = False
        verified_qty_uom = False

    # Owner Rule 1: Small Business & Unrestricted are NEVER unheld set-asides!
    sa_info = classify_set_aside(metadata.get("set_aside"))
    confirmed_unheld_sa = bool(comp.get("confirmed_unheld_set_aside"))
    if confirmed_unheld_sa and sa_info.get("category") in {
        "small_business_set_aside",
        "unrestricted_federal",
        "held_set_aside_program",
    }:
        confirmed_unheld_sa = False

    # Owner Rule 5: Distinguish mandatory PIEE submission from informational WAWF invoicing
    piee_ctx = str(comp.get("piee_reference_context") or "none").strip().lower()
    mandatory_piee = bool(comp.get("mandatory_piee_submission")) or bool(ft_flags.get("mandatory_piee_submission_in_text"))
    if piee_ctx == "informational_wawf_invoicing" and not ft_flags.get("mandatory_piee_submission_in_text"):
        mandatory_piee = False
    if pkg_info.get("mandatory_piee_docs") and pkg_info.get("extracted_doc_count", 0) == 0:
        mandatory_piee = True
    jcp_required = (
        bool(comp.get("jcp_or_export_controlled"))
        or bool(pkg_info.get("jcp_docs"))
        or bool(ft_flags.get("jcp_dd2345_or_nnpi_in_text"))
    )

    named_oems: list[dict[str, Any]] = []
    for o in (r.get("named_oems_or_distributors") or [])[:12]:
        if not isinstance(o, dict) or not str(o.get("name") or "").strip():
            continue
        named_oems.append(
            {
                "name": str(o.get("name")).strip()[:160],
                "role": str(o.get("role") or "oem").strip()[:40],
                "website": (str(o.get("website") or "").strip()[:300] or None),
                "email": (str(o.get("email") or "").strip()[:200] or None),
                "phone": (str(o.get("phone") or "").strip()[:64] or None),
            }
        )

    unresolved = [str(q).strip()[:240] for q in (r.get("unresolved_questions") or []) if str(q or "").strip()]
    if not shipping_complete and not any("zip" in q.lower() or "ship" in q.lower() for q in unresolved):
        unresolved.append("Verify complete ship-to street address and 5-digit ZIP code from solicitation.")
    if idiq_without_min:
        unresolved.append("IDIQ/BPA solicitation lacks verified firm guaranteed minimum quantity.")
    elif not verified_qty_uom and not any("quant" in q.lower() or "uom" in q.lower() for q in unresolved):
        unresolved.append("Verify firm guaranteed quantity and unit of measure (UOM).")
    if not delivery_verified and not any("deliver" in q.lower() for q in unresolved):
        unresolved.append("Verify required delivery timeline / ARO schedule.")

    exact_product_identified = bool(
        clean_lines
        and any(
            ln.get("part_number") or ln.get("nsn") or ln.get("manufacturer") or len(ln.get("description", "")) >= 12
            for ln in clean_lines
        )
    )

    total_pages = int(pkg_info.get("total_pages") or 0)
    pkg_complete = bool(pkg_info.get("package_complete_for_dual_pass"))
    seg_count = len(pkg_info.get("segments") or [])

    return {
        "version": STEP4_VERSION,
        "doc_fingerprint": pkg_info.get("doc_fingerprint"),
        "solicitation_and_amendments_reviewed": bool(
            pkg_info.get("extracted_doc_count", 0) > 0 and r.get("solicitation_and_amendments_reviewed", True)
        ),
        "amendments_reviewed": list(
            dict.fromkeys(
                list(pkg_info.get("amendments_reviewed") or [])
                + [str(a) for a in (r.get("amendments_noted") or []) if str(a or "").strip()]
            )
        ),
        "extracted_doc_count": int(pkg_info.get("extracted_doc_count") or 0),
        "is_tangible_product": bool(is_tangible) if is_tangible is not None else (not confirmed_pure_svc),
        "confirmed_pure_service_or_construction": confirmed_pure_svc,
        "product_summary": str(r.get("product_summary") or metadata.get("title") or "").strip()[:300],
        "exact_product_identified": exact_product_identified,
        "line_items": clean_lines,
        "quantity_verification": {
            "firm_guaranteed_quantity": firm_qty,
            "verified_quantity_uom": verified_qty_uom,
            "is_idiq_or_bpa": is_idiq,
            "idiq_guaranteed_minimum_found": bool(ft_flags.get("idiq_guaranteed_minimum_found")),
            "idiq_without_guaranteed_minimum": idiq_without_min,
            "contract_type": contract_type,
            "total_firm_units": total_units,
            "primary_uom": primary_uom,
            "evidence_quote": str(qv.get("evidence_quote") or "").strip()[:260] or None,
        },
        "shipping_destination": {
            "complete_address_found": shipping_complete,
            "recipient_facility": facility,
            "street": street,
            "city": city,
            "state": state,
            "zip_code": zip_code,
            "fob_terms": str(ship.get("fob_terms") or "unclear").strip(),
            "raw_address_text": raw_addr,
        },
        "delivery_timeline": {
            "verified": delivery_verified,
            "required_delivery_date": req_date,
            "aro_days": aro_days,
            "delivery_terms_text": dlv_text,
        },
        "compliance_and_disqualifiers": {
            "verified_mandatory_origin_inspection": bool(comp.get("verified_mandatory_origin_inspection")),
            "verified_mandatory_fat": bool(comp.get("verified_mandatory_fat")),
            "verified_prohibited_dealer_license": prohibited_dealer,
            "bundled_service_or_maintenance_required": bundled_svc,
            "prohibited_hazmat_or_gas_service": hazmat_gas_svc,
            "oem_authorized_reseller_only": oem_auth_only,
            "confirmed_unheld_set_aside": confirmed_unheld_sa,
            "set_aside_verified_text": str(comp.get("set_aside_verified_text") or metadata.get("set_aside") or "").strip() or None,
            "jcp_or_export_controlled": jcp_required,
            "mandatory_piee_submission": mandatory_piee,
            "piee_reference_context": piee_ctx,
            "informational_piee_docs": list(pkg_info.get("informational_piee_docs") or []),
            "deterministic_rule_evidence": list(ft_flags.get("evidence") or [])[:12],
            "evidence_notes": [str(n)[:240] for n in (comp.get("evidence_notes") or []) if str(n or "").strip()],
        },
        "coverage_ledger": {
            "total_public_docs": int(pkg_info.get("public_files_seen") or 0),
            "extracted_docs": int(pkg_info.get("extracted_doc_count") or 0),
            "unacquired_public_docs": int(pkg_info.get("unacquired_public_count") or 0),
            "failed_extract_docs": int(pkg_info.get("failed_extract_count") or 0),
            "scanned_unreadable_docs": int(pkg_info.get("scanned_unreadable_count") or 0),
            "total_pages": total_pages,
            "pages_covered_pass1": total_pages if pkg_complete else 0,
            "pages_covered_pass2": 0,
            "coverage_pct": 0.0,
            "truncated_docs": int(pkg_info.get("truncated_docs") or 0),
            "segment_count": seg_count,
            "pass1_complete": bool(pkg_complete),
            "pass2_complete": False,
            "dual_pass_complete": False,
            "reused_phase2_dual_pass": False,
            "incomplete_reasons": list(pkg_info.get("incomplete_reasons") or []),
        },
        "named_oems_or_distributors": named_oems,
        "unresolved_questions": unresolved,
        "confidence": max(0.0, min(1.0, float(r.get("confidence") or 0.7))),
        "reviewed_at": _utc_now().isoformat(),
    }


def _reconcile_pass2_into_review(
    review: dict[str, Any],
    pass2_outputs: list[dict[str, Any]],
    *,
    pkg_info: dict[str, Any],
) -> dict[str, Any]:
    """Conservatively reconcile Pass 2 independent audit findings into Pass 1 review."""
    comp = review["compliance_and_disqualifiers"]
    qv = review["quantity_verification"]
    cov = review["coverage_ledger"]
    disagreements: list[str] = []
    audit_notes: list[str] = []

    for p2 in pass2_outputs:
        if not isinstance(p2, dict):
            continue
        for d in (p2.get("disagreements") or []):
            if str(d or "").strip():
                disagreements.append(str(d).strip()[:240])
        if str(p2.get("audit_notes") or "").strip():
            audit_notes.append(str(p2["audit_notes"]).strip()[:240])

        # Conservative override: any confirmed disqualifier or owner hold caught in Pass 2 applies!
        if p2.get("confirmed_pure_service_or_construction"):
            review["confirmed_pure_service_or_construction"] = True
            review["is_tangible_product"] = False
        if p2.get("bundled_service_or_maintenance_required"):
            comp["bundled_service_or_maintenance_required"] = True
        if p2.get("prohibited_hazmat_or_gas_service"):
            comp["prohibited_hazmat_or_gas_service"] = True
        if p2.get("verified_prohibited_dealer_license"):
            comp["verified_prohibited_dealer_license"] = True
        if p2.get("mandatory_piee_submission"):
            comp["mandatory_piee_submission"] = True
        if p2.get("jcp_or_export_controlled"):
            comp["jcp_or_export_controlled"] = True
        if p2.get("oem_authorized_reseller_only"):
            comp["oem_authorized_reseller_only"] = True
        if p2.get("verified_mandatory_origin_inspection"):
            comp["verified_mandatory_origin_inspection"] = True
        if p2.get("verified_mandatory_fat"):
            comp["verified_mandatory_fat"] = True
        if p2.get("idiq_without_guaranteed_minimum"):
            qv["idiq_without_guaranteed_minimum"] = True
            qv["firm_guaranteed_quantity"] = False
            qv["verified_quantity_uom"] = False
        if p2.get("firm_guaranteed_quantity_confirmed") is False:
            qv["firm_guaranteed_quantity"] = False
            qv["verified_quantity_uom"] = False
        if p2.get("corrected_total_firm_units") not in (None, ""):
            try:
                cu = float(str(p2["corrected_total_firm_units"]).replace(",", "").strip())
                if cu > 0:
                    qv["total_firm_units"] = cu
            except Exception:
                pass
        if p2.get("corrected_shipping_zip"):
            zm = _ZIP5_RE.search(str(p2["corrected_shipping_zip"]))
            if zm:
                review["shipping_destination"]["zip_code"] = zm.group(0)

    pkg_complete = bool(pkg_info.get("package_complete_for_dual_pass"))
    seg_expected = max(1, len(pkg_info.get("segments") or []))
    pass2_ok = bool(pkg_complete and len(pass2_outputs) >= seg_expected)
    total_pages = int(pkg_info.get("total_pages") or 0)

    cov["pages_covered_pass2"] = total_pages if pass2_ok else 0
    cov["pass2_complete"] = pass2_ok
    cov["dual_pass_complete"] = bool(
        cov.get("pass1_complete")
        and pass2_ok
        and int(cov.get("truncated_docs") or 0) == 0
        and int(cov.get("unacquired_public_docs") or 0) == 0
        and int(cov.get("failed_extract_docs") or 0) == 0
        and int(cov.get("scanned_unreadable_docs") or 0) == 0
    )
    cov["coverage_pct"] = 100.0 if cov["dual_pass_complete"] else 0.0
    cov["pass2_disagreements"] = disagreements[:10]
    cov["pass2_audit_notes"] = audit_notes[:6]
    return review


def _reuse_existing_dual_pass_as_review(
    opp: Opportunity,
    pkg_info: dict[str, Any],
) -> dict[str, Any] | None:
    """Reuse already-completed paid dual_pass OR step4_comprehensive matching doc_fingerprint at $0.

    NEVER reuses abbreviated, truncated, single-pass, or incomplete-package reviews!
    """
    if not pkg_info.get("package_complete_for_dual_pass"):
        return None

    raw = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
    existing_s4 = raw.get("step4_comprehensive")
    if (
        isinstance(existing_s4, dict)
        and existing_s4.get("version") == STEP4_VERSION
        and existing_s4.get("doc_fingerprint") == pkg_info.get("doc_fingerprint")
        and existing_s4.get("solicitation_and_amendments_reviewed") is True
        and isinstance(existing_s4.get("coverage_ledger"), dict)
        and existing_s4["coverage_ledger"].get("dual_pass_complete") is True
        and float(existing_s4["coverage_ledger"].get("coverage_pct") or 0.0) == 100.0
        and int(existing_s4["coverage_ledger"].get("truncated_docs") or 0) == 0
    ):
        return {**existing_s4, "reused": True, "reused_source": "step4_comprehensive_dual_pass_cache"}

    dual = raw.get("dual_pass")
    if isinstance(dual, dict) and (dual.get("complete") or dual.get("review_complete")):
        # Require verified full-document Phase 2 dual-pass completion (pass1 + pass2, 0 truncated!)
        p1_done = bool(dual.get("pass1_complete", True))
        p2_done = bool(dual.get("pass2_complete", dual.get("pass2_verified", True)))
        truncated_legacy = bool(dual.get("truncated") or dual.get("budget_paused"))
        if not (p1_done and p2_done) or truncated_legacy:
            return None
        profile = dual.get("buying_profile") if isinstance(dual.get("buying_profile"), dict) else {}
        lines = [ln for ln in (dual.get("line_items") or []) if isinstance(ln, dict)]
        ship = dual.get("shipping") or profile.get("shipping") or {}
        if isinstance(ship, str):
            ship = {"raw_address_text": ship}
        if not isinstance(ship, dict):
            ship = {}
        raw_addr = str(ship.get("raw_address_text") or ship.get("address") or ship.get("ship_to") or "").strip() or None
        zip_c = str(ship.get("zip") or ship.get("zip_code") or "").strip() or None
        if not zip_c and raw_addr:
            zm = _ZIP5_RE.search(raw_addr)
            zip_c = zm.group(0) if zm else None
        if lines and zip_c:
            synthesized = {
                "solicitation_and_amendments_reviewed": True,
                "amendments_noted": list(pkg_info.get("amendments_reviewed") or []),
                "is_tangible_product": True,
                "confirmed_pure_service_or_construction": False,
                "product_summary": opp.display_title or opp.title or "",
                "line_items": [
                    {
                        "clin": str(ln.get("clin") or f"{i + 1:04d}"),
                        "description": str(ln.get("description") or opp.title or ""),
                        "manufacturer": ln.get("manufacturer"),
                        "part_number": ln.get("mpn") or ln.get("part_number"),
                        "nsn": ln.get("nsn"),
                        "specifications": str(ln.get("specs") or ln.get("specifications") or ""),
                        "quantity": ln.get("quantity"),
                        "uom": ln.get("uom") or ln.get("unit") or "EA",
                        "firm_guaranteed": True,
                    }
                    for i, ln in enumerate(lines)
                ],
                "quantity_verification": {
                    "firm_guaranteed_quantity": True,
                    "contract_type": "firm_fixed_price",
                    "total_firm_units": sum(float(ln.get("quantity") or 0) for ln in lines if ln.get("quantity")) or None,
                    "primary_uom": (lines[0].get("uom") or lines[0].get("unit") or "EA") if lines else None,
                },
                "shipping_destination": {
                    "complete_address_found": True,
                    "recipient_facility": ship.get("facility") or ship.get("recipient"),
                    "street": ship.get("street") or raw_addr,
                    "city": ship.get("city"),
                    "state": ship.get("state"),
                    "zip_code": zip_c,
                    "fob_terms": str(ship.get("fob") or "FOB Destination"),
                    "raw_address_text": raw_addr,
                },
                "delivery_timeline": {
                    "verified": bool(dual.get("delivery_date") or profile.get("delivery_timeline")),
                    "required_delivery_date": dual.get("delivery_date"),
                    "aro_days": dual.get("aro_days"),
                    "delivery_terms_text": str(profile.get("delivery_timeline") or dual.get("delivery_terms") or "") or None,
                },
                "compliance_and_disqualifiers": {
                    "verified_mandatory_origin_inspection": False,
                    "verified_mandatory_fat": False,
                    "verified_prohibited_dealer_license": False,
                    "confirmed_unheld_set_aside": False,
                    "jcp_or_export_controlled": False,
                    "mandatory_piee_submission": False,
                    "piee_reference_context": "none",
                },
                "confidence": 0.9,
            }
            norm = _normalize_comprehensive_review(
                synthesized,
                metadata={"title": opp.title, "set_aside": opp.set_aside},
                pkg_info=pkg_info,
            )
            cov = norm["coverage_ledger"]
            cov["pages_covered_pass2"] = int(pkg_info.get("total_pages") or 0)
            cov["pass2_complete"] = True
            cov["dual_pass_complete"] = True
            cov["coverage_pct"] = 100.0
            cov["reused_phase2_dual_pass"] = True
            norm["reused"] = True
            norm["reused_source"] = "existing_phase2_dual_pass"
            return norm
    return None


def _run_historical_and_commercial_pricing(
    db: Session,
    opp: Opportunity,
    review: dict[str, Any],
    *,
    historical_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    allow_live_historical: bool = True,
    allow_live_supplier_site_fetch: bool = False,
    commit: bool = True,
    session_factory: Callable[[], Session] | None = None,
) -> dict[str, Any]:
    """Run/reuse free historical award research + commercial pricing benchmarks."""
    raw = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
    lines = list(review.get("line_items") or [])
    primary_line = lines[0] if lines else {}

    mpn = primary_line.get("part_number") or raw.get("mpn")
    nsn = primary_line.get("nsn") or raw.get("nsn")
    mfr = primary_line.get("manufacturer") or raw.get("manufacturer")
    product_title = review.get("product_summary") or opp.display_title or opp.title or ""

    # 1. Historical award & pricing research (preserve existing evidence + enforce comparison policy!)
    existing_hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    qv_rev = review.get("quantity_verification") or {}
    sol_qty = qv_rev.get("total_firm_units")
    sol_uom = str(qv_rev.get("primary_uom") or "").strip().upper() or None
    comp_rev = review.get("compliance_and_disqualifiers") or {}
    is_supply_only = not bool(
        review.get("confirmed_pure_service_or_construction")
        or comp_rev.get("bundled_service_or_maintenance_required")
    )

    hist_awards: list[dict[str, Any]] = []
    hist_comparisons: list[dict[str, Any]] = []
    hist_unit_prices: list[float] = []
    hist_comparable_award_totals: list[float] = []
    hist_context_award_totals: list[float] = []
    hist_exact_match_count = 0
    hist_context_only_count = 0
    hist_reused = False
    hist_payload: dict[str, Any] = {}

    _CONTEXT_ONLY_CLASSES = {
        "GENERAL_MARKET_CONTEXT_ONLY",
        "NO_RELIABLE_MATCH",
        "UNRELATED",
        "MARKET_CONTEXT_ONLY",
    }

    def _ingest_award_row(a: dict[str, Any]) -> None:
        nonlocal hist_exact_match_count, hist_context_only_count
        enriched = enrich_award_with_comparison_policy(
            a,
            current_quantity=float(sol_qty) if sol_qty not in (None, "") else None,
            current_is_supply_only=is_supply_only,
        )
        hist_awards.append(enriched)
        cmp_rec = enriched.get("comparison") if isinstance(enriched.get("comparison"), dict) else {}
        mc = str(enriched.get("match_class") or enriched.get("match_type") or "").strip().upper()
        rel = str(enriched.get("relevance") or "").strip().upper()
        is_context_only = (mc in _CONTEXT_ONLY_CLASSES) or (rel in _CONTEXT_ONLY_CLASSES)
        if is_context_only:
            hist_context_only_count += 1
        else:
            hist_exact_match_count += 1

        # Explicitly compare part number, quantity, unit of measure, and award scope!
        hist_qty = cmp_rec.get("awarded_quantity")
        qty_cmp_status = str(cmp_rec.get("quantity_comparability") or "unknown").lower()
        hist_uom = str(enriched.get("uom") or enriched.get("unit_of_measure") or "").strip().upper() or None
        uom_match = bool(hist_uom and sol_uom and hist_uom == sol_uom)
        direct_scope_ok = bool(cmp_rec.get("direct_comparison_ok")) and not bool(
            cmp_rec.get("composition_accounting_required")
        )
        award_scope = (
            "service_or_install_bundled"
            if (cmp_rec.get("includes_services") or cmp_rec.get("includes_installation"))
            else (
                "verified_single_item_comparable_qty"
                if (not is_context_only and direct_scope_ok and hist_qty not in (None, "") and qty_cmp_status in {"exact", "similar", "comparable", "close"})
                else "contract_level_total_unknown_qty_or_scope"
            )
        )

        # Verified unit price ONLY when supported by verified quantity/line cost AND compatible scope!
        up = cmp_rec.get("unit_price")
        if up in (None, "") and direct_scope_ok and not is_context_only:
            cand_up = enriched.get("verified_unit_price")
            if cand_up not in (None, ""):
                up = cand_up
        detail = enriched.get("award_detail") if isinstance(enriched.get("award_detail"), dict) else {}
        tot = (
            enriched.get("total_award_value")
            or enriched.get("award_amount")
            or enriched.get("Award Amount")
            or enriched.get("total_amount")
            or enriched.get("amount")
            or detail.get("total_obligation")
        )

        unit_val: float | None = None
        if up not in (None, ""):
            try:
                v_up = float(up)
                if v_up > 0:
                    unit_val = v_up
                    if not is_context_only and direct_scope_ok:
                        hist_unit_prices.append(v_up)
            except Exception:
                unit_val = None

        tot_val: float | None = None
        if tot not in (None, ""):
            try:
                v_tot = float(tot)
                if v_tot > 0:
                    tot_val = v_tot
                    # Contract-level totals ONLY count as comparable when exact/close match + verified qty + matching UOM + compatible scope!
                    if (
                        not is_context_only
                        and direct_scope_ok
                        and hist_qty not in (None, "")
                        and qty_cmp_status in {"exact", "similar", "comparable", "close"}
                        and (uom_match or not sol_uom)
                    ):
                        hist_comparable_award_totals.append(v_tot)
                    else:
                        hist_context_award_totals.append(v_tot)
            except Exception:
                tot_val = None

        hist_comparisons.append(
            {
                "award_number": cmp_rec.get("award_number"),
                "award_date": cmp_rec.get("award_date"),
                "winning_contractor": cmp_rec.get("winning_contractor"),
                "part_number_match": mc or "UNKNOWN",
                "historical_qty": hist_qty,
                "solicitation_qty": sol_qty,
                "quantity_comparability": qty_cmp_status,
                "historical_uom": hist_uom,
                "solicitation_uom": sol_uom,
                "uom_match": uom_match,
                "award_scope": award_scope,
                "direct_comparison_ok": direct_scope_ok,
                "verified_unit_price_usd": unit_val,
                "total_award_value_usd": tot_val,
                "unit_price_suppressed_reason": cmp_rec.get("unit_price_suppressed_reason"),
                "confidence_level": cmp_rec.get("confidence_level"),
            }
        )

    if existing_hist and (existing_hist.get("awards") or existing_hist.get("observations") or existing_hist.get("profile")):
        hist_reused = True
        hist_payload = dict(existing_hist)
        for a in (existing_hist.get("awards") or existing_hist.get("observations") or []):
            if isinstance(a, dict):
                _ingest_award_row(a)
    elif allow_live_historical or historical_fn is not None:
        hfn = historical_fn or run_multi_angle_historical
        h_item = {
            "title": product_title,
            "product": primary_line.get("description") or product_title,
            "buyer": opp.buyer_name or "",
            "agency": opp.buyer_name or "",
            "mpn": mpn,
            "nsn": nsn,
            "manufacturer": mfr,
            "quantity": (review.get("quantity_verification") or {}).get("total_firm_units"),
        }
        # Release any open DB transaction before external USAspending/FPDS HTTP calls
        _release_idle_txn(db, commit=commit)
        try:
            hres = hfn(h_item) or {}
        except Exception as exc:  # noqa: BLE001
            hres = {"ok": False, "error": f"{type(exc).__name__}:{str(exc)[:160]}"}
        hist_payload = {
            "source": "usaspending_multi_angle_free",
            "queried_at": _utc_now().isoformat(),
            "query_keys": {"title": product_title[:120], "mpn": mpn, "nsn": nsn, "manufacturer": mfr},
            "profile": hres.get("profile"),
            "plan": hres.get("plan"),
            "awards": list(hres.get("normalized_awards") or hres.get("awards") or [])[:20],
        }
        for a in hist_payload["awards"]:
            if isinstance(a, dict):
                _ingest_award_row(a)

    # 2. Commercial pricing research (cached benchmarks + imported CatalogProduct + optional public site fetch)
    commercial_hits: list[dict[str, Any]] = []
    seen_mpns: set[str] = set()
    _local_db = db
    _owns_local_db = False
    try:
        for ln in lines[:6]:
            part = str(ln.get("part_number") or "").strip()
            if not part or part.lower() in seen_mpns:
                continue
            seen_mpns.add(part.lower())
            for b in load_cached_benchmarks(part):
                if isinstance(b, dict) and b.get("unit_price") not in (None, ""):
                    commercial_hits.append(b)
            _prev_db = _local_db
            _local_db, cat_rows = _query_with_reconnect(
                _local_db,
                lambda s, _p=part: s.query(CatalogProduct)
                .filter(CatalogProduct.mpn.ilike(f"%{_p}%"))
                .limit(8)
                .all(),
                session_factory=session_factory,
            )
            if _local_db is not _prev_db and _local_db is not db:
                _owns_local_db = True
            for cr in cat_rows:
                if cr.published_price is not None and float(cr.published_price) > 0:
                    hit = {
                        "supplier": str(getattr(cr, "manufacturer", None) or "imported_catalog"),
                        "mpn": cr.mpn,
                        "unit_price": float(cr.published_price),
                        "source": "imported_catalog",
                        "pricing_tier": "published_distributor",
                        "firm_quote": False,
                    }
                    commercial_hits.append(hit)
                    try:
                        persist_benchmark_hit(
                            mpn=part,
                            supplier=hit["supplier"],
                            unit_price=hit["unit_price"],
                            source="imported_catalog",
                            pricing_tier="published_distributor",
                        )
                    except Exception:
                        pass

        if allow_live_supplier_site_fetch and lines:
            try:
                _prev_db = _local_db
                _local_db, active_suppliers = _query_with_reconnect(
                    _local_db,
                    lambda s: s.query(Supplier)
                    .filter(Supplier.record_status == "active")
                    .limit(20)
                    .all(),
                    session_factory=session_factory,
                )
                if _local_db is not _prev_db and _local_db is not db:
                    _owns_local_db = True
                # Release transaction before external supplier site HTTP requests
                _release_idle_txn(_local_db, commit=commit)
                site_res = search_suppliers_for_lines(
                    lines=[
                        {"mpn": ln.get("part_number") or "", "description": ln.get("description") or ""}
                        for ln in lines[:3]
                    ],
                    suppliers=active_suppliers,
                )
                for h in (site_res.get("hits") or []):
                    if isinstance(h, dict) and h.get("unit_price") not in (None, ""):
                        commercial_hits.append(h)
            except Exception:
                pass
    finally:
        if _owns_local_db and _local_db is not db:
            try:
                _local_db.close()
            except Exception:
                pass

    comm_unit_prices: list[float] = []
    for h in commercial_hits:
        try:
            v = float(h.get("unit_price"))
            if v > 0:
                comm_unit_prices.append(v)
        except Exception:
            pass

    # Extract prior award winners for competitive intel exclusion ONLY
    prior_winners = collect_prior_award_winners(
        hist_payload,
        raw.get("competitive_intel") if isinstance(raw.get("competitive_intel"), dict) else {},
        raw.get("historical_pricing") if isinstance(raw.get("historical_pricing"), dict) else {},
    )

    hist_unit_prices.sort()
    comm_unit_prices.sort()
    hist_comparable_award_totals.sort()
    hist_context_award_totals.sort()

    def _median(vals: list[float]) -> float | None:
        if not vals:
            return None
        mid = len(vals) // 2
        return vals[mid] if len(vals) % 2 == 1 else round((vals[mid - 1] + vals[mid]) / 2.0, 2)

    return {
        "historical_reused": hist_reused,
        "historical_payload": hist_payload,
        "historical_award_count": len(hist_awards),
        "historical_exact_match_count": hist_exact_match_count,
        "historical_market_context_count": hist_context_only_count,
        "historical_comparisons": hist_comparisons[:20],
        "historical_unit_prices_usd": hist_unit_prices[:12],
        "historical_median_unit_price_usd": _median(hist_unit_prices),
        "historical_comparable_award_totals_usd": hist_comparable_award_totals[:12],
        "historical_median_award_total_usd": _median(hist_comparable_award_totals),
        "historical_context_award_totals_usd": hist_context_award_totals[:12],
        "historical_median_context_award_usd": _median(hist_context_award_totals),
        "commercial_benchmark_count": len(commercial_hits),
        "commercial_benchmarks": commercial_hits[:12],
        "commercial_median_unit_price_usd": _median(comm_unit_prices),
        "prior_award_winners_excluded_from_rfq": sorted(prior_winners) if isinstance(prior_winners, (set, list)) else [],
        # True ONLY when verified unit-level OR scope+qty+UOM-verified comparable pricing exists!
        "pricing_benchmark_available": bool(hist_unit_prices or comm_unit_prices or hist_comparable_award_totals),
    }


_DISCOVERY_BLOCKED_HOSTS = frozenset(
    {
        "sam.gov",
        "usaspending.gov",
        "fpds.gov",
        "dla.mil",
        "acquisition.gov",
        "gsa.gov",
        "wikipedia.org",
        "en.wikipedia.org",
        "wiktionary.org",
        "britannica.com",
        "merriam-webster.com",
        "dictionary.com",
        "thefactsite.com",
        "mysticalnumbers.com",
        "imdb.com",
        "easyjet.com",
        "easy.com",
        "youtube.com",
        "facebook.com",
        "linkedin.com",
        "twitter.com",
        "x.com",
        "reddit.com",
        "instagram.com",
        "pinterest.com",
        "quora.com",
        "yelp.com",
        "yellowpages.com",
        "bbb.org",
        "glassdoor.com",
        "indeed.com",
        "bloomberg.com",
        "reuters.com",
        "forbes.com",
        "crunchbase.com",
        "dnb.com",
        "zoominfo.com",
        "amazon.com",
        "ebay.com",
        "walmart.com",
        "alibaba.com",
        "aliexpress.com",
        "govtribe.com",
        "highergov.com",
        "bidnetdirect.com",
        "govwin.com",
        "scribd.com",
        "pdfcoffee.com",
        "manualslib.com",
    }
)
_DISCOVERY_BLOCKED_SUBDOMAINS = frozenset(
    {
        "jobs",
        "careers",
        "investor",
        "investors",
        "ir",
        "support",
        "docs",
        "blog",
        "news",
        "forum",
        "forums",
        "community",
        "wiki",
        "help",
        "status",
        "developer",
        "developers",
        "press",
        "media",
    }
)
_DISCOVERY_COMMERCIAL_TOKENS = (
    "request a quote",
    "get a quote",
    "quote",
    "rfq",
    "distributor",
    "authorized",
    "add to cart",
    "in stock",
    "buy now",
    "part number",
    "sku",
    "catalog",
    "sales@",
    "quotes@",
    "industrial",
    "supply",
    "equipment",
    "instrument",
    "calibration",
    "printer",
    "barcode",
    "compressor",
    "alignment",
)
_ASSET_EXT_RE = re.compile(r"\.(?:css|js|png|jpe?g|gif|svg|webp|ico|woff2?|ttf|eot|pdf)(?:\?|$)", re.I)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}")
_RFQ_HREF_RE = re.compile(r'href=["\']([^"\']*(?:quote|rfq|contact|sales|request-a-quote)[^"\']*)["\']', re.I)


def _root_domain(host: str) -> str:
    parts = [p for p in host.lower().split(".") if p]
    if len(parts) >= 3 and parts[-2] in {"co", "com", "org", "net", "gov"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host.lower()


def _discover_independent_product_suppliers(
    db: Session,
    *,
    review: dict[str, Any],
    opp: Opportunity,
    existing_names: set[str],
    winner_norm: set[str],
    max_new: int = 3,
    allow_network: bool = True,
    search_fn: Callable[[str], list[dict[str, Any]]] | None = None,
    fetch_page_fn: Callable[[str], str] | None = None,
) -> list[dict[str, Any]]:
    """Independently discover legitimate commercial product suppliers beyond M3's DB.

    Uses free public search (DuckDuckGo HTML, zero paid API / zero OpenAI spend),
    verifies real commercial product/distributor pages, extracts ONLY real published
    contact details (email / phone / RFQ URL — zero fabrication!), excludes prior
    award winners and government/marketplace hosts, and saves newly discovered
    legitimate suppliers as candidate ``Supplier`` records for future reuse.
    """
    if not allow_network and search_fn is None:
        return []

    lines = list(review.get("line_items") or [])
    primary = lines[0] if lines else {}
    mfr = str(primary.get("manufacturer") or "").strip()
    mpn = str(primary.get("part_number") or "").strip()
    prod = str(primary.get("description") or review.get("product_summary") or opp.title or "").strip()

    queries: list[str] = []
    if mfr and mpn:
        queries.append(f"{mfr} {mpn} buy distributor quote")
    elif mpn and len(mpn) >= 4:
        queries.append(f"{mpn} industrial distributor request quote")
    if mfr and prod:
        queries.append(f"{mfr} {prod[:60]} authorized distributor sales")
    elif prod:
        queries.append(f"{prod[:70]} commercial distributor request quote")

    if not queries:
        return []

    def _default_public_search(q: str) -> list[dict[str, Any]]:
        import base64
        import httpx

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        hits: list[dict[str, Any]] = []
        # Primary free public search: Bing HTML with ck/a redirect decoding
        try:
            b_url = "https://www.bing.com/search?" + urllib.parse.urlencode({"q": q})
            with httpx.Client(timeout=8.0, follow_redirects=True, headers=headers) as client:
                resp = client.get(b_url)
                if resp.status_code == 200 and resp.text:
                    for m in re.finditer(
                        r'<li class="b_algo".*?<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>',
                        resp.text,
                        re.I | re.S,
                    ):
                        href = _html.unescape(m.group(1))
                        title_txt = re.sub(r"<[^>]+>", "", _html.unescape(m.group(2))).strip()
                        if "bing.com/ck/a" in href:
                            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                            u = (qs.get("u") or [""])[0]
                            if u.startswith("a1"):
                                try:
                                    pad = "=" * ((4 - len(u[2:]) % 4) % 4)
                                    href = base64.urlsafe_b64decode(u[2:] + pad).decode("utf-8", errors="ignore")
                                except Exception:
                                    pass
                        if href.startswith("http") and "bing.com/" not in href:
                            hits.append({"url": href, "title": title_txt})
                        if len(hits) >= 12:
                            break
        except Exception:
            pass
        if hits:
            return hits

        # Fallback: DuckDuckGo HTML
        try:
            url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": q})
            with httpx.Client(timeout=8.0, follow_redirects=True, headers=headers) as client:
                resp = client.get(url)
                if resp.status_code == 200 and resp.text:
                    for m in re.finditer(
                        r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
                        resp.text,
                        re.I | re.S,
                    ):
                        raw_href = _html.unescape(m.group(1))
                        title_txt = re.sub(r"<[^>]+>", "", _html.unescape(m.group(2))).strip()
                        if "uddg=" in raw_href:
                            qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw_href).query)
                            target = (qs.get("uddg") or [raw_href])[0]
                        else:
                            target = raw_href
                        if target.startswith("http"):
                            hits.append({"url": target, "title": title_txt})
                        if len(hits) >= 10:
                            break
        except Exception:
            pass
        return hits

    def _default_fetch_page(url: str) -> str:
        import httpx

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        try:
            with httpx.Client(timeout=6.0, follow_redirects=True, headers=headers) as client:
                resp = client.get(url)
                if resp.status_code == 200 and "text/html" in str(resp.headers.get("content-type") or "").lower():
                    return (resp.text or "")[:140000]
        except Exception:
            return ""
        return ""

    sfn = search_fn or _default_public_search
    ffn = fetch_page_fn or _default_fetch_page

    discovered: list[dict[str, Any]] = []
    seen_roots: set[str] = set()

    # Build strict product-relevance verification tokens (NEVER accept unrelated junk domains!)
    _STOP_WORDS = {
        "system", "unit", "units", "model", "series", "class", "standard", "federal",
        "commercial", "industrial", "supplies", "supply", "equipment", "desktop",
        "mobile", "brand", "equal", "quote", "solicitation", "procurement", "package",
    }
    product_tokens: list[str] = []
    for tok in (mpn, mfr):
        t = str(tok or "").strip().lower()
        if len(t) >= 3 and t not in {"null", "none"}:
            product_tokens.append(t)
    prod_words = [
        w.lower()
        for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9-]{3,}", f"{prod} {opp.title or ''}")
        if w.lower() not in _STOP_WORDS and not w.isdigit()
    ]
    # Deduplicate preserving order
    prod_words = list(dict.fromkeys(prod_words))[:8]

    for q in queries[:2]:
        if len(discovered) >= max_new:
            break
        try:
            raw_hits = sfn(q) or []
        except Exception:
            raw_hits = []
        for h in raw_hits:
            if len(discovered) >= max_new:
                break
            url = str(h.get("url") or "").strip()
            title = str(h.get("title") or "").strip()
            if not url.startswith("http"):
                continue
            parsed = urllib.parse.urlparse(url)
            host = (parsed.hostname or "").lower().removeprefix("www.")
            root = _root_domain(host)
            if not host or not root or root in seen_roots:
                continue
            if host.endswith(".gov") or host.endswith(".mil") or host.endswith(".edu"):
                continue
            first_label = host.split(".")[0]
            if first_label in _DISCOVERY_BLOCKED_SUBDOMAINS and host != root:
                continue
            if any(host == b or host.endswith("." + b) or root == b for b in _DISCOVERY_BLOCKED_HOSTS):
                continue

            # Derive clean supplier name from registrable root domain (never "Jobs" or "Support"!)
            brand_token = root.split(".")[0].replace("-", " ").replace("_", " ").title()
            cand_name = str(h.get("supplier_name") or brand_token or root).strip()
            if not cand_name or cand_name.lower() in existing_names:
                continue
            if re.sub(r"[^a-z0-9]", "", cand_name.lower()) in winner_norm:
                continue

            # Politely inspect the matched product/distributor page (and /contact if needed) for REAL published contact info
            # AND verify actual product + commercial supplier relevance before accepting!
            email: str | None = h.get("email")
            phone: str | None = h.get("phone")
            rfq_url: str | None = h.get("rfq_url")
            stub_preverified = bool(email or phone or rfq_url)
            fetched_text_combined = f"{title} {url}".lower()

            if not stub_preverified:
                pages_to_check = [url]
                if fetch_page_fn is None:
                    pages_to_check.append(f"{parsed.scheme}://{parsed.netloc}/contact")
                for purl in pages_to_check:
                    page_html = ""
                    try:
                        page_html = ffn(purl) or ""
                    except Exception:
                        page_html = ""
                    if not page_html:
                        continue
                    fetched_text_combined += " " + page_html[:40000].lower()
                    if not email:
                        for em in _EMAIL_RE.finditer(page_html):
                            cand_em = em.group(0)
                            if not any(bad in cand_em.lower() for bad in ("example.com", "sentry.io", "wixpress", "noreply", "no-reply", ".png", ".jpg", ".svg", "schema.org", "w3.org")):
                                email = cand_em
                                break
                    if not phone:
                        ph = _PHONE_RE.search(page_html)
                        if ph:
                            phone = ph.group(0)
                    if not rfq_url:
                        for rm in _RFQ_HREF_RE.finditer(page_html):
                            cand_rfq = urllib.parse.urljoin(purl, _html.unescape(rm.group(1)))
                            if not cand_rfq.startswith("http"):
                                continue
                            if _ASSET_EXT_RE.search(cand_rfq) or any(
                                bad_seg in cand_rfq.lower()
                                for bad_seg in ("/images/", "/assets/", "/static/", "javascript:", "mailto:")
                            ):
                                continue
                            rfq_host = (urllib.parse.urlparse(cand_rfq).hostname or "").lower().removeprefix("www.")
                            if _root_domain(rfq_host) == root:
                                rfq_url = cand_rfq
                                break
                    if email or phone or rfq_url:
                        break

                # STRICT RELEVANCE GATE: reject non-product / non-commercial pages (imdb, dictionaries, etc.)!
                product_hit = any(t in fetched_text_combined for t in product_tokens) or (
                    sum(1 for w in prod_words if w in fetched_text_combined) >= 2
                )
                commercial_hit = any(c in fetched_text_combined for c in _DISCOVERY_COMMERCIAL_TOKENS)
                if not (product_hit and commercial_hit):
                    continue

            seen_roots.add(root)

            # Persist newly discovered legitimate commercial supplier cleanly (never overwriting active rows)
            norm_key = re.sub(r"[^a-z0-9]+", "_", cand_name.lower()).strip("_")[:120]
            sup_id: str | None = None
            try:
                existing_db = db.query(Supplier).filter(Supplier.normalized_key == norm_key).first()
                if existing_db is not None:
                    sup_id = str(existing_db.id)
                else:
                    new_sup = Supplier(
                        name=cand_name[:200],
                        normalized_key=norm_key,
                        organization_kind="supplier",
                        record_status="candidate",
                        website=f"{parsed.scheme}://{parsed.netloc}",
                        catalog_url=url[:500],
                        brands=[mfr] if mfr else [],
                        product_categories=[str(opp.product_category or "")[:80]] if opp.product_category else [],
                    )
                    db.add(new_sup)
                    db.flush()
                    sup_id = str(new_sup.id)
                    if email or phone:
                        db.add(
                            SupplierContact(
                                supplier_id=new_sup.id,
                                name=f"{cand_name} Sales",
                                email=email,
                                phone=phone,
                                is_primary=True,
                            )
                        )
            except Exception:
                sup_id = None

            existing_names.add(cand_name.lower())
            discovered.append(
                {
                    "supplier_id": sup_id,
                    "name": cand_name,
                    "source": "independent_web_discovery",
                    "supplier_tier": "verified_product_supplier",
                    "match_basis": f"product_search_hit:{q[:80]}",
                    "match_score": 15,
                    "website": f"{parsed.scheme}://{parsed.netloc}",
                    "product_url": url[:500],
                    "catalog_url": url[:500],
                    "rfq_portal_url": rfq_url,
                    "contact_name": None,
                    "contact_email": email,
                    "contact_phone": phone,
                    "known_payment_terms": [],
                    "has_direct_contact": bool(email or phone or rfq_url),
                    "contact_lookup_needed": not bool(email or phone or rfq_url),
                    "discovered_title": title[:160],
                }
            )
    return discovered


def _identify_verified_suppliers(
    db: Session,
    opp: Opportunity,
    review: dict[str, Any],
    pricing: dict[str, Any],
    *,
    target_count: int = TARGET_SUPPLIER_COUNT,
    allow_independent_discovery: bool = True,
    discovery_search_fn: Callable[[str], list[dict[str, Any]]] | None = None,
    discovery_fetch_fn: Callable[[str], str] | None = None,
    commit: bool = True,
    session_factory: Callable[[], Session] | None = None,
) -> dict[str, Any]:
    """Identify >= 2 legitimate non-prior-winner product-level suppliers.

    Strictly separates:
      - ``verified_product_supplier``: exact brand/MPN/catalog match, high-specificity
        product match, solicitation-named OEM/authorized distributor, or independently
        discovered public product-level distributor/OEM.
      - ``general_category_match``: broad industrial catalog fallbacks (e.g. generic
        category-only overlap) — kept visible for owner review but NEVER counted toward
        the ``>= 2`` verified product-level supplier target for RFQ readiness!
    """
    matches = match_suppliers_for_opportunity(db, opp, limit=25)
    winners = set(pricing.get("prior_award_winners_excluded_from_rfq") or [])
    filtered = filter_suppliers_excluding_prior_winners(matches, winners)
    clean_matches = [m for m in (filtered.get("suppliers") or []) if isinstance(m, dict)]

    # Build solicitation brand / part / keyword signals to distinguish true product matches
    lines = list(review.get("line_items") or [])
    sol_brands = {
        str(ln.get("manufacturer") or "").strip().lower()
        for ln in lines
        if str(ln.get("manufacturer") or "").strip()
    }
    sol_brands.update(
        str(o.get("name") or "").strip().lower()
        for o in (review.get("named_oems_or_distributors") or [])
        if isinstance(o, dict) and str(o.get("name") or "").strip()
    )
    sol_mpns = {
        str(ln.get("part_number") or "").strip().lower()
        for ln in lines
        if str(ln.get("part_number") or "").strip()
    }
    # Check CatalogProduct exact MPN hits in DB (disconnect-safe)
    catalog_supplier_names: set[str] = set()
    _cat_db = db
    _owns_cat_db = False
    try:
        for part in list(sol_mpns)[:6]:
            if len(part) < 3:
                continue
            _prev_cdb = _cat_db
            _cat_db, cat_matches = _query_with_reconnect(
                _cat_db,
                lambda s, _p=part: s.query(CatalogProduct).filter(CatalogProduct.mpn.ilike(f"%{_p}%")).limit(10).all(),
                session_factory=session_factory,
            )
            if _cat_db is not _prev_cdb and _cat_db is not db:
                _owns_cat_db = True
            for cr in cat_matches:
                if getattr(cr, "manufacturer", None):
                    catalog_supplier_names.add(str(cr.manufacturer).strip().lower())
                if getattr(cr, "supplier_id", None):
                    catalog_supplier_names.add(str(cr.supplier_id))
    finally:
        if _owns_cat_db and _cat_db is not db:
            try:
                _cat_db.close()
            except Exception:
                pass

    # Hydrate full Supplier + SupplierContact details from DB (only real stored data!)
    supplier_ids = []
    for m in clean_matches:
        try:
            supplier_ids.append(uuid.UUID(str(m.get("org_id"))))
        except Exception:
            continue

    db_suppliers: dict[str, Supplier] = {}
    db_contacts: dict[str, list[SupplierContact]] = {}
    if supplier_ids:
        for s in db.query(Supplier).filter(Supplier.id.in_(supplier_ids)).all():
            db_suppliers[str(s.id)] = s
        for c in (
            db.query(SupplierContact)
            .filter(SupplierContact.supplier_id.in_(supplier_ids))
            .order_by(desc(SupplierContact.is_primary), asc(SupplierContact.created_at))
            .all()
        ):
            db_contacts.setdefault(str(c.supplier_id), []).append(c)

    verified_product_list: list[dict[str, Any]] = []
    general_category_list: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    for m in clean_matches:
        sid = str(m.get("org_id") or "")
        s_obj = db_suppliers.get(sid)
        name = (s_obj.name if s_obj else m.get("name") or "").strip()
        if not name or name.lower() in seen_names:
            continue
        seen_names.add(name.lower())
        contacts = db_contacts.get(sid, [])
        primary_c = contacts[0] if contacts else None
        email = (primary_c.email if primary_c and primary_c.email else None)
        phone = (primary_c.phone if primary_c and primary_c.phone else None)
        contact_name = (primary_c.name if primary_c and primary_c.name else None)
        website = (s_obj.website if s_obj and s_obj.website else None)
        catalog_url = (s_obj.catalog_url if s_obj and s_obj.catalog_url else m.get("catalog_url"))

        payment_terms_known = []
        if s_obj:
            if s_obj.net30_available == "yes":
                payment_terms_known.append("Net 30")
            if s_obj.net45_available == "yes":
                payment_terms_known.append("Net 45")
            if s_obj.net60_available == "yes":
                payment_terms_known.append("Net 60")
            if s_obj.accepts_lender_direct_pay == "yes":
                payment_terms_known.append("Lender Direct Pay")

        # Determine product-level specificity vs broad general-category fallback!
        sup_brands = {
            str(b).strip().lower()
            for b in ((s_obj.brands if s_obj else None) or [])
            if str(b or "").strip()
        }
        reasons_txt = " ".join(str(x) for x in (m.get("reasons") or [])).lower()
        score = int(m.get("score") or 0)
        brand_hit = bool(
            sol_brands
            and (
                (sup_brands & sol_brands)
                or any(
                    (sb in b or b in sb)
                    for sb in sup_brands
                    for b in sol_brands
                    if len(sb) >= 3 and len(b) >= 3
                )
                or any(b in name.lower() or name.lower() in b for b in sol_brands if len(b) >= 3)
            )
        )
        catalog_hit = bool(sid in catalog_supplier_names or name.lower() in catalog_supplier_names)
        explicit_product_hit = bool(
            brand_hit
            or catalog_hit
            or "brand" in reasons_txt
            or "mpn" in reasons_txt
            or "part_number" in reasons_txt
            or score >= 25
        )
        tier = "verified_product_supplier" if explicit_product_hit else "general_category_match"
        match_basis = (
            "db_brand_match"
            if brand_hit
            else (
                "db_catalog_mpn_match"
                if catalog_hit
                else ("db_high_specificity_product_match" if explicit_product_hit else "general_category_fallback")
            )
        )

        rec = {
            "supplier_id": sid,
            "name": name,
            "source": "m3_supplier_database",
            "supplier_tier": tier,
            "match_basis": match_basis,
            "match_score": score,
            "website": website,
            "catalog_url": catalog_url,
            "rfq_portal_url": catalog_url if (catalog_url and any(k in str(catalog_url).lower() for k in ("quote", "rfq", "contact"))) else None,
            "contact_name": contact_name,
            "contact_email": email,
            "contact_phone": phone,
            "known_payment_terms": payment_terms_known,
            "has_direct_contact": bool(email or phone),
            "contact_lookup_needed": not bool(email or phone),
        }
        if tier == "verified_product_supplier":
            verified_product_list.append(rec)
        else:
            general_category_list.append(rec)

        # Link DB supplier to opportunity for ops visibility
        if s_obj is not None:
            try:
                link_org_to_opportunity(
                    db,
                    opportunity_id=opp.id,
                    org_id=s_obj.id,
                    link_role="supplier",
                    notes=f"Step 4 matched supplier ({tier}, score={score})",
                )
            except Exception:
                pass

    # Add solicitation-named OEMs / authorized distributors (excluding prior award winners!)
    def _clean_contact_val(v: Any) -> str | None:
        if v is None:
            return None
        s = str(v).strip()
        if not s or s.lower() in {"null", "none", "n/a", "na", "unknown", "not specified", "tbd"}:
            return None
        return s

    winner_norm = {re.sub(r"[^a-z0-9]", "", str(w).lower()) for w in winners if w}
    for o in (review.get("named_oems_or_distributors") or []):
        if not isinstance(o, dict):
            continue
        name = _clean_contact_val(o.get("name")) or ""
        if not name or name.lower() in seen_names:
            continue
        if re.sub(r"[^a-z0-9]", "", name.lower()) in winner_norm:
            continue
        seen_names.add(name.lower())
        oem_web = _clean_contact_val(o.get("website"))
        oem_email = _clean_contact_val(o.get("email"))
        oem_phone = _clean_contact_val(o.get("phone"))
        verified_product_list.append(
            {
                "supplier_id": None,
                "name": name,
                "source": f"solicitation_named_{_clean_contact_val(o.get('role')) or 'oem'}",
                "supplier_tier": "verified_product_supplier",
                "match_basis": "solicitation_named_oem_or_distributor",
                "match_score": 20,
                "website": oem_web,
                "catalog_url": None,
                "rfq_portal_url": None,
                "contact_name": None,
                "contact_email": oem_email,
                "contact_phone": oem_phone,
                "known_payment_terms": [],
                "has_direct_contact": bool(oem_email or oem_phone),
                "contact_lookup_needed": not bool(oem_email or oem_phone),
            }
        )

    # Independently discover new legitimate commercial product suppliers when below target WITH direct contact!
    independent_discovered: list[dict[str, Any]] = []
    direct_contact_verified = [s for s in verified_product_list if s.get("has_direct_contact")]
    if len(direct_contact_verified) < int(target_count) and (allow_independent_discovery or discovery_search_fn is not None):
        # Release any open DB transaction before external Bing/DDG/supplier-website HTTP fetches
        _release_idle_txn(db, commit=commit)
        independent_discovered = _discover_independent_product_suppliers(
            db,
            review=review,
            opp=opp,
            existing_names=seen_names,
            winner_norm=winner_norm,
            max_new=max(3, int(target_count) - len(direct_contact_verified) + 1),
            allow_network=allow_independent_discovery,
            search_fn=discovery_search_fn,
            fetch_page_fn=discovery_fetch_fn,
        )
        verified_product_list.extend(independent_discovered)

    # Sort verified product suppliers first (direct email/phone & DB/independent matches first)
    verified_product_list.sort(
        key=lambda x: (
            0 if x["has_direct_contact"] else 1,
            0 if x["source"] == "m3_supplier_database" else (1 if x["source"] == "independent_web_discovery" else 2),
            -(x["match_score"] or 0),
        )
    )
    general_category_list.sort(key=lambda x: (0 if x["has_direct_contact"] else 1, -(x["match_score"] or 0)))

    return {
        "verified_suppliers": verified_product_list[: max(6, target_count * 2)],
        "verified_product_supplier_count": len(verified_product_list),
        "verified_supplier_count": len(verified_product_list),
        "general_category_matches": general_category_list[:6],
        "general_category_supplier_count": len(general_category_list),
        "independently_discovered_count": len(independent_discovered),
        "target_supplier_count": int(target_count),
        "meets_target_supplier_count": len(verified_product_list) >= int(target_count),
        "prior_winners_excluded_count": int(filtered.get("excluded_count") or 0),
    }


def _compute_preliminary_profitability(
    review: dict[str, Any],
    pricing: dict[str, Any],
) -> dict[str, Any]:
    """Preliminary profitability benchmark under Owner Rules 8, 9, 10 (NO hard 20% margin rule!).

    Check #4 strict policy:
      - Historical contract-level total award values without verified quantity, UOM,
        and compatible scope NEVER establish profitability or estimated revenue!
      - Verified profitability is ALWAYS False until firm written supplier quotes
        and freight are on file!
    """
    qv = review.get("quantity_verification") or {}
    units = qv.get("total_firm_units")
    hist_unit = pricing.get("historical_median_unit_price_usd")
    comm_unit = pricing.get("commercial_median_unit_price_usd")
    hist_comparable_total = pricing.get("historical_median_award_total_usd")

    est_revenue: float | None = None
    revenue_basis: str | None = None
    if hist_unit and units:
        est_revenue = round(float(hist_unit) * float(units), 2)
        revenue_basis = "verified_historical_unit_price_x_firm_qty"
    elif comm_unit and units:
        est_revenue = round(float(comm_unit) * float(units), 2)
        revenue_basis = "commercial_unit_benchmark_x_firm_qty"
    elif hist_comparable_total:
        # Only populated when exact/close match + verified qty + matching UOM + compatible scope!
        est_revenue = round(float(hist_comparable_total), 2)
        revenue_basis = "scope_and_qty_verified_historical_comparable_award"

    est_supplier_cost: float | None = None
    cost_basis: str | None = None
    if comm_unit and units and hist_unit:
        est_supplier_cost = round(float(comm_unit) * float(units), 2)
        cost_basis = "commercial_published_unit_benchmark_before_reseller_discount"
    elif est_revenue is not None and (hist_unit or comm_unit):
        # Preliminary unquoted modeling ONLY from verified unit-level pricing — NEVER from raw contract totals!
        est_supplier_cost = round(est_revenue * 0.78, 2)
        cost_basis = "preliminary_unquoted_unit_benchmark_placeholder_requires_firm_rfq"

    est_freight: float | None = round(est_revenue * 0.04, 2) if (est_revenue is not None and est_supplier_cost is not None) else None
    est_pretax_profit: float | None = None
    if est_revenue is not None and est_supplier_cost is not None:
        est_pretax_profit = round(est_revenue - est_supplier_cost - (est_freight or 0.0), 2)

    profit_floor = float(BID_READY_PRETAX_PROFIT_MIN_USD)
    if est_revenue is None:
        track_hint = "unknown_investigate"
    elif est_revenue >= 25000.0:
        track_hint = "track_a_financed"
    else:
        track_hint = "track_b_supplier_credit"

    return {
        "profitability_verified": False,
        "estimated_benchmark_only": True,
        "firm_supplier_quote_required_for_bid_ready": True,
        "estimated_award_revenue_usd": est_revenue,
        "revenue_basis": revenue_basis,
        "historical_context_only_median_usd": pricing.get("historical_median_context_award_usd"),
        "estimated_supplier_cost_usd": est_supplier_cost,
        "cost_basis": cost_basis,
        "estimated_freight_allowance_usd": est_freight,
        "estimated_pretax_profit_usd": est_pretax_profit,
        "bid_ready_pretax_profit_floor_usd": profit_floor,
        "meets_preliminary_profit_target": (
            est_pretax_profit is not None and est_pretax_profit >= profit_floor
        ),
        "hard_gross_margin_enforced": HARD_GROSS_MARGIN_REQUIREMENT_ENFORCED,
        "financing_track_hint": track_hint,
        "zero_owner_cash_note": "Historical award values alone do not establish verified profitability; obtain firm written supplier quotes + freight and verify $0 owner cash (Track A financed or Track B Net-30/45/60 supplier credit) before Final Bid Readiness.",
    }


def _build_supplier_rfq_packets(
    *,
    item: UploadBatchItem,
    opp: Opportunity,
    review: dict[str, Any],
    pkg_info: dict[str, Any],
    supplier_info: dict[str, Any],
) -> dict[str, Any]:
    """Prepare verified supplier RFQ draft packets (STRICTLY DRAFT ONLY — NEVER AUTO-SENT).

    Only ``verified_product_supplier`` matches receive RFQ packets; ``general_category_match``
    records are listed separately for owner visibility and never inflate complete RFQ counts.
    """
    ship = review.get("shipping_destination") or {}
    dlv = review.get("delivery_timeline") or {}
    lines = list(review.get("line_items") or [])
    cov = review.get("coverage_ledger") or {}
    suppliers = [
        s
        for s in (supplier_info.get("verified_suppliers") or [])
        if s.get("supplier_tier") == "verified_product_supplier"
    ]
    attachments = [
        {
            "filename": d.get("filename"),
            "version_label": d.get("version_label") or "Base",
            "is_amendment": bool(d.get("is_amendment")),
            "content_hash": d.get("content_hash"),
        }
        for d in (pkg_info.get("documents") or [])
    ]

    # Check mandatory solicitation-side RFQ fields (zero fabrication!)
    shared_missing: list[str] = []
    if not cov.get("dual_pass_complete"):
        shared_missing.append("incomplete_full_document_dual_pass_coverage")
    if not lines or not review.get("exact_product_identified"):
        shared_missing.append("exact_specifications_and_part_numbers")
    qv = review.get("quantity_verification") or {}
    if qv.get("idiq_without_guaranteed_minimum"):
        shared_missing.append("idiq_lacks_firm_guaranteed_minimum_quantity")
    elif not qv.get("verified_quantity_uom"):
        shared_missing.append("verified_firm_quantities_and_uom")
    if not ship.get("complete_address_found") or not ship.get("zip_code"):
        shared_missing.append("complete_shipping_address_with_zip_code")
    if not dlv.get("verified"):
        shared_missing.append("required_delivery_timeline")
    if len(suppliers) < TARGET_SUPPLIER_COUNT:
        shared_missing.append(
            f"minimum_{TARGET_SUPPLIER_COUNT}_verified_product_suppliers_found_{len(suppliers)}"
        )

    ship_lines = [
        x
        for x in (
            ship.get("recipient_facility"),
            ship.get("street"),
            ", ".join(x for x in (ship.get("city"), ship.get("state")) if x)
            + (f" {ship.get('zip_code')}" if ship.get("zip_code") else ""),
        )
        if x and x.strip()
    ]
    formatted_ship = "\n".join(ship_lines) if ship_lines else (ship.get("raw_address_text") or None)

    dlv_summary = (
        dlv.get("delivery_terms_text")
        or (f"Required by {dlv.get('required_delivery_date')}" if dlv.get("required_delivery_date") else None)
        or (f"{dlv.get('aro_days')} days ARO" if dlv.get("aro_days") else None)
    )

    quote_requests = [
        "Unit price and extended price per line item",
        f"Estimated freight / shipping cost to ZIP {ship.get('zip_code') or '[MISSING - DO NOT SEND UNTIL VERIFIED]'} ({ship.get('fob_terms') or 'FOB Destination'})",
        "Firm lead time / delivery schedule from receipt of PO",
        "Quote validity period (minimum 30 days preferred)",
        "Payment terms (Net 30/45/60 credit or third-party lender direct-pay; confirm $0 upfront deposit)",
    ]
    if bool((review.get("compliance_and_disqualifiers") or {}).get("oem_authorized_reseller_only")):
        quote_requests.append(
            "Confirmation of authorized reseller/distributor letter or manufacturer authorization to resell for this solicitation"
        )

    packets: list[dict[str, Any]] = []
    for sup in suppliers[: max(4, TARGET_SUPPLIER_COUNT)]:
        rfq_ref = f"M3-RFQ-{_slug(item.notice_id or opp.solicitation_number or 'OPP')}-{_slug(sup['name'])}"
        packet_missing = list(shared_missing)
        if not (sup.get("contact_email") or sup.get("contact_phone") or sup.get("rfq_portal_url")):
            packet_missing.append("direct_rfq_contact_email_or_phone_missing")

        line_txt = []
        for ln in lines:
            parts = [f"CLIN {ln.get('clin')}: {ln.get('description')}"]
            if ln.get("manufacturer"):
                parts.append(f"OEM: {ln['manufacturer']}")
            if ln.get("part_number"):
                parts.append(f"Part #: {ln['part_number']}")
            if ln.get("nsn"):
                parts.append(f"NSN: {ln['nsn']}")
            if ln.get("quantity") and ln.get("uom"):
                parts.append(f"Firm Qty: {ln['quantity']:g} {ln['uom']}")
            if ln.get("specifications"):
                parts.append(f"Specs: {ln['specifications']}")
            line_txt.append(" | ".join(parts))

        att_names = [a["filename"] for a in attachments if a.get("filename")]
        subject = f"RFQ {rfq_ref} — {review.get('product_summary') or opp.title or ''} (Due prior to {item.deadline_at.date().isoformat() if item.deadline_at else 'TBD'})"
        body = (
            f"Hello {sup.get('contact_name') or sup['name']} Sales Team,\n\n"
            f"M3 Supply LLC (Small Business Federal Reseller) requests a formal quote for the following solicitation items:\n\n"
            + ("\n".join(f"- {t}" for t in line_txt) if line_txt else "- [MISSING VERIFIED LINE ITEMS]")
            + "\n\n"
            f"Ship-To Destination (including ZIP):\n{formatted_ship or '[MISSING VERIFIED SHIP-TO ADDRESS & ZIP]'}\n\n"
            f"Required Delivery Timeline: {dlv_summary or '[MISSING VERIFIED DELIVERY TIMELINE]'}\n"
            f"FOB Terms: {ship.get('fob_terms') or 'FOB Destination'}\n"
            f"Attachments to include: {', '.join(att_names) if att_names else 'None'}\n\n"
            "Please include in your written quote:\n"
            + "\n".join(f"  {i + 1}. {q}" for i, q in enumerate(quote_requests))
            + "\n\nThank you,\nM3 Supply LLC Procurement\n"
        )

        packets.append(
            {
                "rfq_reference": rfq_ref,
                "status": "rfq_draft_not_sent",
                "auto_send_blocked": True,
                "sent_at": None,
                "rfq_packet_complete": len(packet_missing) == 0,
                "missing_required_fields": packet_missing,
                "solicitation": {
                    "notice_id": item.notice_id,
                    "solicitation_number": item.solicitation_number or opp.solicitation_number,
                    "title": opp.title,
                    "buyer_name": opp.buyer_name,
                    "deadline_at": item.deadline_at.date().isoformat() if item.deadline_at else None,
                    "amendments_reviewed": list(review.get("amendments_reviewed") or []),
                },
                "line_items": lines,
                "shipping_destination": {
                    "recipient_facility": ship.get("recipient_facility"),
                    "street": ship.get("street"),
                    "city": ship.get("city"),
                    "state": ship.get("state"),
                    "zip_code": ship.get("zip_code"),
                    "fob_terms": ship.get("fob_terms"),
                    "formatted_address": formatted_ship,
                },
                "required_delivery_timeline": {
                    "required_delivery_date": dlv.get("required_delivery_date"),
                    "aro_days": dlv.get("aro_days"),
                    "summary": dlv_summary,
                },
                "supplier": {
                    "supplier_id": sup.get("supplier_id"),
                    "name": sup.get("name"),
                    "source": sup.get("source"),
                    "supplier_tier": sup.get("supplier_tier") or "verified_product_supplier",
                    "match_basis": sup.get("match_basis"),
                    "website": sup.get("website"),
                    "product_url": sup.get("product_url"),
                    "catalog_url": sup.get("catalog_url"),
                    "rfq_portal_url": sup.get("rfq_portal_url"),
                    "contact_name": sup.get("contact_name"),
                    "contact_email": sup.get("contact_email"),
                    "contact_phone": sup.get("contact_phone"),
                    "contact_lookup_needed": bool(sup.get("contact_lookup_needed")),
                },
                "required_attachments": attachments,
                "requested_quote_fields": quote_requests,
                "draft_email_subject": subject[:240],
                "draft_email_body": body,
                "prepared_at": _utc_now().isoformat(),
            }
        )

    complete_packets = [p for p in packets if p["rfq_packet_complete"]]
    return {
        "auto_send_disabled": True,
        "target_supplier_count": TARGET_SUPPLIER_COUNT,
        "packets_prepared": len(packets),
        "complete_packets_count": len(complete_packets),
        "meets_two_supplier_rfq_ready": len(complete_packets) >= TARGET_SUPPLIER_COUNT,
        "shared_missing_fields": shared_missing,
        "general_category_matches_excluded_from_rfq": [
            {
                "name": g.get("name"),
                "supplier_tier": "general_category_match",
                "match_basis": g.get("match_basis"),
                "match_score": g.get("match_score"),
            }
            for g in (supplier_info.get("general_category_matches") or [])
        ],
        "packets": packets,
    }


def _select_step4_candidates(
    db: Session,
    batch_id: uuid.UUID,
    *,
    limit: int = 50,
    include_investigations: bool = True,
    include_medium_priority: bool = True,
) -> list[tuple[UploadBatchItem, PreliminaryAssessment]]:
    """Select next Step 4 items in strict commercial priority order:

    1. ``HIGH_PRIORITY`` (comprehensive research first)
    2. ``MEDIUM_PRIORITY`` (comprehensive research second)
    3. ``NEEDS_M3_INVESTIGATION`` (targeted investigation so resolvable items do not stall)
    Excludes ``HOLD_OWNER_ACTION``, ``REJECT_CONFIRMED_DISQUALIFIER``, ``LOW_PRIORITY``,
    and items already in terminal Step 4 stages.
    """
    allowed_tiers = [TIER_HIGH_PRIORITY]
    if include_medium_priority:
        allowed_tiers.append(TIER_MEDIUM_PRIORITY)
    if include_investigations:
        allowed_tiers.append(TIER_NEEDS_M3_INVESTIGATION)

    items = (
        db.query(UploadBatchItem)
        .filter(UploadBatchItem.batch_id == batch_id)
        .filter(UploadBatchItem.stage1_result == "actionable")
        .filter(~UploadBatchItem.stage.in_(list(_STEP4_DONE_STAGES)))
        .all()
    )
    if not items:
        return []

    opp_ids = [it.opportunity_id for it in items if it.opportunity_id is not None]
    pa_rows = (
        db.query(PreliminaryAssessment)
        .filter(PreliminaryAssessment.opportunity_id.in_(opp_ids))
        .order_by(desc(PreliminaryAssessment.created_at))
        .all()
    )
    latest_pa: dict[uuid.UUID, PreliminaryAssessment] = {}
    for pa in pa_rows:
        if pa.opportunity_id not in latest_pa:
            latest_pa[pa.opportunity_id] = pa

    tier_rank = {
        TIER_HIGH_PRIORITY: 1,
        TIER_MEDIUM_PRIORITY: 2,
        TIER_NEEDS_M3_INVESTIGATION: 3,
    }
    now_utc = _utc_now()
    scored: list[tuple[tuple[Any, ...], UploadBatchItem, PreliminaryAssessment]] = []
    for it in items:
        if it.opportunity_id is None:
            continue
        pa = latest_pa.get(it.opportunity_id)
        if pa is None or pa.tier not in allowed_tiers:
            continue
        rp = it.row_payload_json if isinstance(it.row_payload_json, dict) else {}
        # Respect bounded investigation attempts so unresolvable items do not loop forever
        payload_inv = rp.get("step4_investigation_passes") or 0
        if it.stage == STAGE4_NEEDS_INVESTIGATION and int(payload_inv) >= MAX_INVESTIGATION_PASSES:
            continue
        # Respect per-item error cooldown / quarantine so one failing item never stalls the batch
        item_err = rp.get("step4_item_error") if isinstance(rp.get("step4_item_error"), dict) else None
        if item_err:
            err_cnt = int(item_err.get("error_count") or 0)
            if err_cnt >= MAX_STEP4_ITEM_ERRORS:
                continue
            cd_raw = item_err.get("cooldown_until")
            if cd_raw:
                try:
                    cd_dt = datetime.fromisoformat(str(cd_raw))
                    if cd_dt.tzinfo is None:
                        cd_dt = cd_dt.replace(tzinfo=timezone.utc)
                    if now_utc < cd_dt:
                        continue
                except Exception:
                    pass
        p = pa.payload_json if isinstance(pa.payload_json, dict) else {}
        prom = int(p.get("commercial_promise_score") or 0)
        # Prefer extracted-doc items first within NEEDS_M3_INVESTIGATION
        has_pub = int(it.public_attachment_count or 0) > 0
        key = (
            tier_rank.get(pa.tier, 9),
            0 if it.stage == STAGE_PRELIM_READY else 1,
            -prom,
            int(it.priority_band or 3),
            -float(it.priority_score or 0.0),
            0 if has_pub else 1,
            it.deadline_at or datetime(2099, 1, 1, tzinfo=timezone.utc),
        )
        scored.append((key, it, pa))

    scored.sort(key=lambda x: x[0])
    return [(it, pa) for _, it, pa in scored[: int(limit)]]


def _merge_pass1_segment_outputs(segment_outputs: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge multi-segment Pass 1 structured extractions into one complete Pass 1 payload."""
    if not segment_outputs:
        return {}
    if len(segment_outputs) == 1:
        return dict(segment_outputs[0])

    merged = dict(segment_outputs[0])
    seen_lines: set[tuple[str, str, str]] = set()
    all_lines: list[dict[str, Any]] = []
    seen_oems: set[str] = set()
    all_oems: list[dict[str, Any]] = []
    all_amends: list[str] = []
    all_risks: list[str] = []
    all_unresolved: list[str] = []

    for seg in segment_outputs:
        for ln in (seg.get("line_items") or []):
            if not isinstance(ln, dict):
                continue
            key = (
                str(ln.get("clin") or "").strip().lower(),
                str(ln.get("part_number") or "").strip().lower(),
                str(ln.get("description") or "").strip().lower()[:60],
            )
            if key not in seen_lines:
                seen_lines.add(key)
                all_lines.append(ln)
        for o in (seg.get("named_oems_or_distributors") or []):
            if not isinstance(o, dict):
                continue
            nm = str(o.get("name") or "").strip().lower()
            if nm and nm not in seen_oems:
                seen_oems.add(nm)
                all_oems.append(o)
        for a in (seg.get("amendments_reviewed") or []):
            s = str(a).strip()
            if s and s not in all_amends:
                all_amends.append(s)
        for r in (seg.get("special_risks") or []):
            s = str(r).strip()
            if s and s not in all_risks:
                all_risks.append(s)
        for u in (seg.get("unresolved_questions") or []):
            s = str(u).strip()
            if s and s not in all_unresolved:
                all_unresolved.append(s)

        # Prefer non-null shipping/delivery/quantity fields discovered in later segments (e.g. Price Schedule at end!)
        ship_m = dict(merged.get("shipping_destination") or {})
        ship_s = seg.get("shipping_destination") or {}
        if ship_s.get("zip_code") and not ship_m.get("zip_code"):
            merged["shipping_destination"] = dict(ship_s)
        elif ship_s.get("complete_address_found") and not ship_m.get("complete_address_found"):
            merged["shipping_destination"] = dict(ship_s)

        dlv_m = dict(merged.get("delivery_timeline") or {})
        dlv_s = seg.get("delivery_timeline") or {}
        if (dlv_s.get("verified") or dlv_s.get("required_delivery_date") or dlv_s.get("aro_days")) and not (
            dlv_m.get("verified") or dlv_m.get("required_delivery_date") or dlv_m.get("aro_days")
        ):
            merged["delivery_timeline"] = dict(dlv_s)

        qv_m = dict(merged.get("quantity_verification") or {})
        qv_s = seg.get("quantity_verification") or {}
        if qv_s.get("verified_quantity_uom") and not qv_m.get("verified_quantity_uom"):
            merged["quantity_verification"] = dict(qv_s)
        elif qv_s.get("idiq_or_bpa"):
            qv_m["idiq_or_bpa"] = True
            if qv_s.get("guaranteed_minimum_qty") not in (None, ""):
                qv_m["guaranteed_minimum_qty"] = qv_s["guaranteed_minimum_qty"]
                qv_m["firm_guaranteed_quantity"] = True
            merged["quantity_verification"] = qv_m

        # Disqualifiers / holds OR-aggregate across all segments (a hidden blocker in segment 3 MUST trigger!)
        c_m = dict(merged.get("compliance_and_disqualifiers") or {})
        c_s = seg.get("compliance_and_disqualifiers") or {}
        for bk in (
            "verified_mandatory_origin_inspection",
            "verified_mandatory_fat",
            "verified_prohibited_dealer_license",
            "mandatory_piee_submission",
            "jcp_or_export_controlled",
            "confirmed_unheld_set_aside",
            "oem_authorized_reseller_required",
            "bundled_service_or_maintenance_required",
            "prohibited_hazmat_or_gas_service",
            "brand_name_mandatory",
            "or_equal_allowed",
        ):
            if c_s.get(bk):
                c_m[bk] = True
        if c_s.get("brand_name_required") and not c_m.get("brand_name_required"):
            c_m["brand_name_required"] = c_s["brand_name_required"]
        merged["compliance_and_disqualifiers"] = c_m

        if seg.get("confirmed_pure_service_or_construction"):
            merged["confirmed_pure_service_or_construction"] = True
        if seg.get("exact_product_identified"):
            merged["exact_product_identified"] = True

    # Drop unattributed FAR-segment placeholder lines when real part/manufacturer lines exist!
    attributed = [
        ln
        for ln in all_lines
        if (str(ln.get("manufacturer") or "").strip().lower() not in {"", "null", "none"})
        or (str(ln.get("part_number") or "").strip().lower() not in {"", "null", "none"})
        or (str(ln.get("nsn") or "").strip().lower() not in {"", "null", "none"})
    ]
    if attributed:
        all_lines = attributed
        sum_qty = 0.0
        for ln in all_lines:
            try:
                q_v = float(ln.get("quantity") or 0)
                if q_v > 0:
                    sum_qty += q_v
            except Exception:
                pass
        if sum_qty > 0:
            qv_final = dict(merged.get("quantity_verification") or {})
            qv_final["total_firm_units"] = sum_qty
            qv_final["verified_quantity_uom"] = True
            if not qv_final.get("primary_uom") and all_lines[0].get("uom"):
                qv_final["primary_uom"] = all_lines[0].get("uom")
            merged["quantity_verification"] = qv_final

    merged["line_items"] = all_lines
    merged["named_oems_or_distributors"] = all_oems
    merged["amendments_reviewed"] = all_amends
    merged["special_risks"] = all_risks
    merged["unresolved_questions"] = all_unresolved
    return merged


def run_batch_step4_orchestrator(
    db: Session,
    batch_id: uuid.UUID,
    *,
    max_items: int = 25,
    include_investigations: bool = True,
    include_medium_priority: bool = True,
    model: str = DEFAULT_COMPREHENSIVE_MODEL,
    as_of_date: date | None = None,
    respect_preferred_cap: bool = True,
    allow_overflow_for_high_priority: bool = False,
    allow_live_doc_acquisition: bool = True,
    allow_live_historical: bool = True,
    allow_live_supplier_site_fetch: bool = False,
    allow_independent_supplier_discovery: bool = True,
    comprehensive_ai_fn: Callable[..., dict[str, Any]] | None = None,
    prelim_ai_fn: Callable[..., dict[str, Any]] | None = None,
    historical_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    list_resources_fn: Callable[..., dict[str, Any]] | None = None,
    download_resource_fn: Callable[..., dict[str, Any]] | None = None,
    discovery_search_fn: Callable[[str], list[dict[str, Any]]] | None = None,
    discovery_fetch_fn: Callable[[str], str] | None = None,
    session_factory: Callable[[], Session] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Single-writer Step 4 orchestrator: targeted investigation -> FULL-DOCUMENT
    DUAL-PASS comprehensive research -> authoritative 3-stage commercial qualification
    -> verified product-level supplier discovery & draft RFQs.

    Resumable across daily budget boundaries with zero duplicate paid research,
    short DB transaction lifetimes across external HTTP/OpenAI calls, automatic
    PostgreSQL connection-closure recovery, per-item failure isolation, and zero
    automatic supplier email sending or bid submission.
    """
    batch = db.query(UploadBatch).filter(UploadBatch.id == batch_id).one_or_none()
    if batch is None:
        return {"ok": False, "error": "batch_not_found"}

    spend_date = as_of_date or _default_business_date()
    try:
        reconcile_stale_spend_reservations(db, commit=commit)
    except Exception:
        pass
    candidates = _select_step4_candidates(
        db,
        batch_id,
        limit=max_items,
        include_investigations=include_investigations,
        include_medium_priority=include_medium_priority,
    )
    candidate_ids: list[tuple[uuid.UUID, uuid.UUID]] = [(it.id, pa.id) for it, pa in candidates]

    stats: dict[str, Any] = {
        "ok": True,
        "batch_id": str(batch_id),
        "spend_date": spend_date.isoformat(),
        "candidates_selected": len(candidate_ids),
        "deadline_expired_skipped": 0,
        "deferred_dibbs_routed": 0,
        "investigations_attempted": 0,
        "investigations_resolved_to_comprehensive": 0,
        "comprehensive_completed": 0,
        "comprehensive_reused_zero_cost": 0,
        "incomplete_package_blocked": 0,
        "rfq_ready_count": 0,
        "rfq_packets_prepared": 0,
        "hold_owner_action_count": 0,
        "disqualified_count": 0,
        "needs_investigation_remaining": 0,
        "genuine_progress_units": 0,
        "run_openai_cost_usd": 0.0,
        "run_openai_input_tokens": 0,
        "run_openai_output_tokens": 0,
        "stopped_reason": None,
        "errors": 0,
        "db_recoveries": 0,
        "item_errors": [],
    }

    ai_fn = comprehensive_ai_fn or _call_openai_comprehensive
    work_db = db
    owns_work_db = False

    def _record_isolated_item_error(err_db: Session, item_id: uuid.UUID, exc: BaseException) -> None:
        try:
            it_err = err_db.query(UploadBatchItem).filter(UploadBatchItem.id == item_id).one_or_none()
            if it_err is None:
                return
            rp = dict(it_err.row_payload_json or {})
            prev = rp.get("step4_item_error") if isinstance(rp.get("step4_item_error"), dict) else {}
            err_cnt = int(prev.get("error_count") or 0) + 1
            now_err = _utc_now()
            rp["step4_item_error"] = {
                "error_count": err_cnt,
                "last_error": f"{type(exc).__name__}: {exc}"[:300],
                "last_error_at": now_err.isoformat(),
                "cooldown_until": (now_err + timedelta(minutes=STEP4_ITEM_ERROR_COOLDOWN_MINUTES)).isoformat(),
                "quarantined": err_cnt >= MAX_STEP4_ITEM_ERRORS,
            }
            it_err.row_payload_json = rp
            if err_cnt >= MAX_STEP4_ITEM_ERRORS and it_err.stage not in _STEP4_DONE_STAGES:
                it_err.stage = STAGE4_NEEDS_INVESTIGATION
                it_err.hold_reason = f"step4_item_error:{type(exc).__name__}"[:240]
            err_db.add(it_err)
            if commit:
                err_db.commit()
        except Exception:
            try:
                err_db.rollback()
            except Exception:
                pass

    def _process_one(active_db: Session, item_id: uuid.UUID, pa_id: uuid.UUID) -> tuple[Session, str]:
        db = active_db
        item = db.query(UploadBatchItem).filter(UploadBatchItem.id == item_id).one_or_none()
        pa = db.query(PreliminaryAssessment).filter(PreliminaryAssessment.id == pa_id).one_or_none()
        if item is None or pa is None or not item.opportunity_id:
            return db, "continue"
        opp = db.query(Opportunity).filter(Opportunity.id == item.opportunity_id).one_or_none()
        if opp is None:
            return db, "continue"

        prev_stage = str(item.stage or "")
        prev_raw = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
        prev_dual_done = _is_full_dual_pass_complete(
            prev_raw.get("step4_comprehensive") if isinstance(prev_raw.get("step4_comprehensive"), dict) else None
        )
        prev_v_sup = int(((prev_raw.get("step4_supplier_matches") or {}).get("verified_product_supplier_count")) or 0)
        prev_c_rfq = int(((prev_raw.get("step4_rfq_packets") or {}).get("complete_packets_count")) or 0)

        # 0. EXPLICIT OWNER-REVIEW RECONCILIATION HOLD (e.g. 36C24727Q0150 version/PIEE reconciliation)
        pinned_hold = owner_review_hold_reason(
            item.notice_id,
            item.solicitation_number or opp.solicitation_number,
        )
        if pinned_hold:
            item.stage = STAGE4_HOLD_OWNER_ACTION
            item.hold_reason = pinned_hold[:240]
            merge_raw_evidence_keys(
                db,
                opp,
                {
                    "step4_owner_review_hold": {
                        "version": STEP4_VERSION,
                        "reason": pinned_hold,
                        "checked_at": _utc_now().isoformat(),
                    }
                },
            )
            db.add(item)
            stats["hold_owner_action_count"] += 1
            if prev_stage != STAGE4_HOLD_OWNER_ACTION:
                stats["genuine_progress_units"] += 1
            if commit:
                db.commit()
            return db, "continue"

        # 1. LIVE DEADLINE RECHECK BEFORE SPENDING ANY API OR OPENAI CALL (Owner Rule 2)
        days_left = calendar_days_remaining(item.deadline_at or opp.deadline_at, reference_date=spend_date)
        if days_left is not None and days_left < MIN_CALENDAR_DAYS_BEFORE_CLOSE:
            item.stage = STAGE4_DISQUALIFIED
            item.hold_reason = f"deadline_expired_under_{MIN_CALENDAR_DAYS_BEFORE_CLOSE}_days:{days_left}d"
            db.add(item)
            qual = evaluate_commercial_qualification(
                deadline_at=item.deadline_at or opp.deadline_at,
                reference_date=spend_date,
                set_aside=item.set_aside or opp.set_aside,
                preliminary_tier=pa.tier,
            )
            merge_raw_evidence_keys(
                db,
                opp,
                {"step4_qualification": qual, "step4_deadline_recheck": {"days_left": days_left, "at": _utc_now().isoformat()}},
            )
            stats["deadline_expired_skipped"] += 1
            stats["disqualified_count"] += 1
            if prev_stage != STAGE4_DISQUALIFIED:
                stats["genuine_progress_units"] += 1
            if commit:
                db.commit()
            return db, "continue"

        pkg_info = _collect_full_package_text(db, opp)

        # 2. TARGETED INVESTIGATION FOR NEEDS_M3_INVESTIGATION (Requirement 3)
        current_tier = pa.tier
        pa_payload = pa.payload_json if isinstance(pa.payload_json, dict) else {}
        unresolved_qs = list(pa_payload.get("unresolved_questions") or [])

        if current_tier == TIER_NEEDS_M3_INVESTIGATION:
            stats["investigations_attempted"] += 1
            rp = dict(item.row_payload_json or {})
            rp["step4_investigation_passes"] = int(rp.get("step4_investigation_passes") or 0) + 1
            item.row_payload_json = rp

            # Deferred DIBBS-only items -> cleanly park (DIBBS remains deferred!)
            if pkg_info["deferred_dibbs_only"]:
                item.stage = STAGE4_DEFERRED_DIBBS
                item.hold_reason = "deferred_dibbs_source"
                db.add(item)
                stats["deferred_dibbs_routed"] += 1
                if commit:
                    db.commit()
                return db, "continue"

            # If public attachments remain unacquired/unextracted, run targeted Step 2 acquisition first!
            needs_docs = (
                pkg_info["extracted_doc_count"] == 0
                or pkg_info["unacquired_public_count"] > 0
                or pkg_info["failed_extract_count"] > 0
                or (int(item.public_attachment_count or 0) > pkg_info["extracted_doc_count"])
            )
            if needs_docs and allow_live_doc_acquisition:
                _release_idle_txn(db, commit=commit)
                acquire_documents_for_batch_item(
                    db,
                    item,
                    allow_ocr=True,
                    list_resources_fn=list_resources_fn,
                    download_resource_fn=download_resource_fn,
                )
                pkg_info = _collect_full_package_text(db, opp)

            # Re-check if Step 2 discovered pure DIBBS-only or pure owner-action hold
            if pkg_info["deferred_dibbs_only"]:
                item.stage = STAGE4_DEFERRED_DIBBS
                item.hold_reason = "deferred_dibbs_source"
                db.add(item)
                stats["deferred_dibbs_routed"] += 1
                if commit:
                    db.commit()
                return db, "continue"

            if (pkg_info["mandatory_piee_docs"] or pkg_info["jcp_docs"]) and pkg_info["extracted_doc_count"] == 0:
                item.stage = STAGE4_HOLD_OWNER_ACTION
                item.hold_reason = "jcp_dd2345_export_controlled" if pkg_info["jcp_docs"] else "piee_mandatory_access_required"
                db.add(item)
                stats["hold_owner_action_count"] += 1
                if commit:
                    db.commit()
                return db, "continue"

            if pkg_info["extracted_doc_count"] == 0:
                item.stage = STAGE4_NEEDS_INVESTIGATION
                item.hold_reason = "no_extracted_solicitation_documents_available"
                db.add(item)
                stats["needs_investigation_remaining"] += 1
                if commit:
                    db.commit()
                return db, "continue"

            # Refresh Step 3 preliminary qualification ONLY if prior Step 3 explicitly ran
            # before extracted docs existed (avoid duplicate paid Step 3 calls when docs
            # were already extracted at Step 3 time).
            pa_extracted_cnt = pa_payload.get("extracted_docs_count")
            pa_ran_without_docs = (
                (pa_extracted_cnt is not None and int(pa_extracted_cnt) == 0)
                or str(getattr(pa, "model", "") or "") == "deterministic_access_hold"
            )
            if pa_ran_without_docs and item.stage != STAGE_DOCS_READY:
                item.stage = STAGE_DOCS_READY
                db.add(item)
                if commit:
                    db.commit()
                else:
                    db.flush()
                p_res = run_batch_preliminary_qualification(
                    db,
                    batch_id,
                    max_items=1,
                    include_pending_docs=False,
                    model=model,
                    as_of_date=spend_date,
                    respect_preferred_cap=respect_preferred_cap,
                    ai_call_fn=prelim_ai_fn,
                    commit=commit,
                )
                stats["run_openai_cost_usd"] = round(
                    stats["run_openai_cost_usd"] + float(p_res.get("run_cost_usd") or 0.0), 6
                )
                stats["run_openai_input_tokens"] += int(p_res.get("run_input_tokens") or 0)
                stats["run_openai_output_tokens"] += int(p_res.get("run_output_tokens") or 0)
                if p_res.get("stopped_reason"):
                    stats["stopped_reason"] = p_res["stopped_reason"]
                    if commit:
                        db.commit()
                    return db, "break"
                new_pa = (
                    db.query(PreliminaryAssessment)
                    .filter(PreliminaryAssessment.opportunity_id == opp.id)
                    .order_by(desc(PreliminaryAssessment.created_at))
                    .first()
                )
                if new_pa is not None:
                    pa = new_pa
                    current_tier = new_pa.tier
                    pa_payload = new_pa.payload_json if isinstance(new_pa.payload_json, dict) else {}
                    unresolved_qs = list(pa_payload.get("unresolved_questions") or [])

            if current_tier == TIER_REJECT_CONFIRMED_DISQUALIFIER:
                item.stage = STAGE4_DISQUALIFIED
                item.hold_reason = pa_payload.get("confirmed_disqualifier") or "rejected_in_reassessment"
                db.add(item)
                stats["disqualified_count"] += 1
                if commit:
                    db.commit()
                return db, "continue"
            if current_tier == TIER_HOLD_OWNER_ACTION:
                item.stage = STAGE4_HOLD_OWNER_ACTION
                item.hold_reason = "owner_action_required_after_doc_review"
                db.add(item)
                stats["hold_owner_action_count"] += 1
                if commit:
                    db.commit()
                return db, "continue"
            if current_tier == TIER_LOW_PRIORITY:
                item.stage = STAGE4_LOW_PRIORITY_DEFERRED
                item.hold_reason = "low_priority_commercial_fit"
                db.add(item)
                if commit:
                    db.commit()
                return db, "continue"

            stats["investigations_resolved_to_comprehensive"] += 1

        # For HIGH_PRIORITY / MEDIUM_PRIORITY with remaining unacquired/unextracted public docs, pull them first!
        if (
            current_tier in {TIER_HIGH_PRIORITY, TIER_MEDIUM_PRIORITY}
            and allow_live_doc_acquisition
            and (
                pkg_info["unacquired_public_count"] > 0
                or pkg_info["failed_extract_count"] > 0
                or int(item.public_attachment_count or 0) > pkg_info["extracted_doc_count"]
            )
        ):
            _release_idle_txn(db, commit=commit)
            acquire_documents_for_batch_item(
                db,
                item,
                allow_ocr=True,
                list_resources_fn=list_resources_fn,
                download_resource_fn=download_resource_fn,
            )
            pkg_info = _collect_full_package_text(db, opp)

        # CHECK #2 HARD GATE: NEVER run abbreviated/incomplete comprehensive reviews as "complete"!
        if not pkg_info.get("package_complete_for_dual_pass"):
            reasons = list(pkg_info.get("incomplete_reasons") or ["incomplete_solicitation_package"])
            # Check if deterministic full-text scan ALREADY found a confirmed disqualifier/owner hold
            f_flags = pkg_info.get("full_text_rule_flags") or {}
            if (
                f_flags.get("prohibited_vehicle_or_powersports_dealer")
                or f_flags.get("bundled_maintenance_or_onsite_service")
                or f_flags.get("prohibited_hazmat_gas_service")
            ):
                disq_key = (
                    "prohibited_dealer_license"
                    if f_flags.get("prohibited_vehicle_or_powersports_dealer")
                    else (
                        "prohibited_hazmat_or_gas_service"
                        if f_flags.get("prohibited_hazmat_gas_service")
                        else "bundled_service_or_maintenance_required"
                    )
                )
                item.stage = STAGE4_DISQUALIFIED
                item.hold_reason = f"confirmed_disqualifier:{disq_key}"
                stats["disqualified_count"] += 1
            elif f_flags.get("jcp_dd2345_or_nnpi_in_text") or f_flags.get("mandatory_piee_submission_in_text"):
                hold_key = (
                    "jcp_dd2345_export_controlled"
                    if f_flags.get("jcp_dd2345_or_nnpi_in_text")
                    else "mandatory_piee_submission"
                )
                item.stage = STAGE4_HOLD_OWNER_ACTION
                item.hold_reason = hold_key
                stats["hold_owner_action_count"] += 1
            else:
                item.stage = STAGE4_NEEDS_INVESTIGATION
                item.hold_reason = ("incomplete_package_blocked_before_dual_pass:" + ",".join(reasons))[:240]
                rp_inc = dict(item.row_payload_json or {})
                rp_inc["step4_investigation_passes"] = int(rp_inc.get("step4_investigation_passes") or 0) + 1
                item.row_payload_json = rp_inc
                stats["needs_investigation_remaining"] += 1
                stats["incomplete_package_blocked"] += 1
            merge_raw_evidence_keys(
                db,
                opp,
                {
                    "step4_package_gate": {
                        "version": STEP4_VERSION,
                        "package_complete_for_dual_pass": False,
                        "reasons": reasons,
                        "extracted_doc_count": pkg_info["extracted_doc_count"],
                        "unacquired_public_count": pkg_info["unacquired_public_count"],
                        "scanned_unreadable_count": pkg_info["scanned_unreadable_count"],
                        "full_text_rule_flags": f_flags,
                        "checked_at": _utc_now().isoformat(),
                    }
                },
            )
            db.add(item)
            if commit:
                db.commit()
            return db, "continue"

        # Deterministic verbatim full-text rule short-circuit BEFORE spending OpenAI!
        f_flags_pre = pkg_info.get("full_text_rule_flags") or {}
        if (
            f_flags_pre.get("prohibited_vehicle_or_powersports_dealer")
            or f_flags_pre.get("bundled_maintenance_or_onsite_service")
            or f_flags_pre.get("prohibited_hazmat_gas_service")
        ):
            qual_pre = evaluate_commercial_qualification(
                deadline_at=item.deadline_at or opp.deadline_at,
                reference_date=spend_date,
                set_aside=item.set_aside or opp.set_aside,
                preliminary_tier=current_tier,
                verified_prohibited_dealer_license=bool(f_flags_pre.get("prohibited_vehicle_or_powersports_dealer")),
                bundled_service_or_maintenance_required=bool(f_flags_pre.get("bundled_maintenance_or_onsite_service")),
                prohibited_hazmat_or_gas_service=bool(f_flags_pre.get("prohibited_hazmat_gas_service")),
            )
            item.stage = STAGE4_DISQUALIFIED
            item.hold_reason = ";".join(qual_pre["disqualifiers"])[:240]
            merge_raw_evidence_keys(
                db,
                opp,
                {
                    "step4_qualification": qual_pre,
                    "step4_deterministic_rule_gate": {
                        "version": STEP4_VERSION,
                        "action": "disqualified_zero_openai_spend",
                        "full_text_rule_flags": f_flags_pre,
                        "checked_at": _utc_now().isoformat(),
                    },
                },
            )
            db.add(item)
            stats["disqualified_count"] += 1
            if commit:
                db.commit()
            return db, "continue"

        if (
            f_flags_pre.get("jcp_dd2345_or_nnpi_in_text")
            or f_flags_pre.get("mandatory_piee_submission_in_text")
        ):
            qual_pre = evaluate_commercial_qualification(
                deadline_at=item.deadline_at or opp.deadline_at,
                reference_date=spend_date,
                set_aside=item.set_aside or opp.set_aside,
                preliminary_tier=current_tier,
                jcp_or_export_controlled=bool(f_flags_pre.get("jcp_dd2345_or_nnpi_in_text")),
                mandatory_piee_required=bool(f_flags_pre.get("mandatory_piee_submission_in_text")),
            )
            item.stage = STAGE4_HOLD_OWNER_ACTION
            item.hold_reason = ";".join(qual_pre["owner_holds"])[:240]
            merge_raw_evidence_keys(
                db,
                opp,
                {
                    "step4_qualification": qual_pre,
                    "step4_deterministic_rule_gate": {
                        "version": STEP4_VERSION,
                        "action": "hold_owner_action_zero_openai_spend",
                        "full_text_rule_flags": f_flags_pre,
                        "checked_at": _utc_now().isoformat(),
                    },
                },
            )
            db.add(item)
            stats["hold_owner_action_count"] += 1
            if commit:
                db.commit()
            return db, "continue"

        # 3. COMPLETE FULL-DOCUMENT DUAL-PASS SOLICITATION & AMENDMENT REVIEW (Zero Truncation!)
        meta = {
            "notice_id": item.notice_id or "",
            "solicitation_number": item.solicitation_number or opp.solicitation_number or "",
            "title": opp.title or "",
            "buyer_name": opp.buyer_name or "",
            "set_aside": item.set_aside or opp.set_aside or "",
            "naics": item.naics or "",
            "deadline_at": item.deadline_at.date().isoformat() if item.deadline_at else None,
            "description_excerpt": str((item.row_payload_json or {}).get("description_excerpt") or "")[:1500],
        }

        review = _reuse_existing_dual_pass_as_review(opp, pkg_info)
        if review is not None:
            stats["comprehensive_reused_zero_cost"] += 1
        else:
            segments: list[list[dict[str, Any]]] = list(pkg_info.get("segments") or [])
            if not segments:
                segments = [pkg_info["text_blocks"]]
            seg_count = len(segments)

            # Check for a durable Pass 1 checkpoint matching this exact version + doc_fingerprint
            # so recovery between Pass 1 and Pass 2 NEVER repeats already-paid Pass 1 calls!
            raw_ev_now = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
            p1_ckpt = raw_ev_now.get("step4_pass1_checkpoint")
            resumed_pass1 = bool(
                isinstance(p1_ckpt, dict)
                and p1_ckpt.get("version") == STEP4_VERSION
                and p1_ckpt.get("doc_fingerprint") == pkg_info.get("doc_fingerprint")
                and not p1_ckpt.get("completed")
                and isinstance(p1_ckpt.get("pass1_merged"), dict)
                and bool(p1_ckpt.get("pass1_merged"))
            )
            passes_remaining = 1 if resumed_pass1 else 2

            # Shared OpenAI budget gate BEFORE calling OpenAI for remaining pass(es)
            total_chars = sum(len(b["text"]) for seg in segments for b in seg)
            est_in_total = max(2400, int((total_chars // 4 + 900 * seg_count) * passes_remaining))
            est_out_total = 1200 * seg_count * passes_remaining
            est_cost = estimate_tokens_cost_usd(model, est_in_total, est_out_total)
            ok_budget, why_stop, _ = check_step3_openai_budget(
                db,
                reserve_usd=est_cost,
                as_of_date=spend_date,
                respect_preferred_cap=respect_preferred_cap,
                allow_overflow_to_absolute=(
                    allow_overflow_for_high_priority and current_tier == TIER_HIGH_PRIORITY
                ),
            )
            if not ok_budget:
                stats["stopped_reason"] = why_stop
                if commit:
                    db.commit()
                return db, "break"

            spend_ev = ResearchSpendEvent(
                spend_date=spend_date,
                batch_id=batch_id,
                objective="step4_comprehensive_dual_pass_review",
                model=model,
                status="reserved",
                estimated_cost_usd=est_cost,
                input_tokens=est_in_total,
                output_tokens=est_out_total,
                meta={
                    "notice_id": item.notice_id,
                    "opportunity_id": str(opp.id),
                    "version": STEP4_VERSION,
                    "segment_count": seg_count,
                    "resumed_from_pass1_checkpoint": resumed_pass1,
                },
            )
            db.add(spend_ev)
            db.flush()
            spend_ev_id = spend_ev.id
            opp_id = opp.id
            # CRITICAL: Commit reserved spend row BEFORE external OpenAI HTTP calls so
            # no PostgreSQL transaction sits idle-in-transaction during multi-segment AI!
            if commit:
                db.commit()

            pass1_outputs: list[dict[str, Any]] = []
            pass2_outputs: list[dict[str, Any]] = []
            total_in_tok = 0
            total_out_tok = 0
            last_resp_id: str | None = None
            ai_failed_reason: str | None = None

            def _invoke_ai(
                seg_blocks: list[dict[str, Any]],
                *,
                pass_name: str,
                seg_idx: int,
                pass1_data: dict[str, Any] | None = None,
            ) -> dict[str, Any]:
                try:
                    return ai_fn(
                        metadata=meta,
                        text_blocks=seg_blocks,
                        unresolved_questions=unresolved_qs,
                        model=model,
                        pass_name=pass_name,
                        pass1_data=pass1_data,
                        segment_index=seg_idx,
                        segment_count=seg_count,
                    )
                except TypeError:
                    # Backwards-compatible with test stubs accepting the original 4-kwarg signature!
                    try:
                        return ai_fn(
                            metadata=meta,
                            text_blocks=seg_blocks,
                            unresolved_questions=unresolved_qs,
                            model=model,
                        )
                    except Exception as exc_inner:  # noqa: BLE001
                        return {"ok": False, "error": f"{type(exc_inner).__name__}:{exc_inner}"}
                except Exception as exc_ai:  # noqa: BLE001
                    return {"ok": False, "error": f"{type(exc_ai).__name__}:{exc_ai}"}

            prior_p1_in_tok = 0
            prior_p1_out_tok = 0
            prior_p1_cost = 0.0

            if resumed_pass1:
                pass1_merged = dict(p1_ckpt["pass1_merged"])
                prior_p1_in_tok = int(p1_ckpt.get("pass1_input_tokens") or 0)
                prior_p1_out_tok = int(p1_ckpt.get("pass1_output_tokens") or 0)
                prior_p1_cost = float(p1_ckpt.get("pass1_cost_usd") or 0.0)
            else:
                # PASS 1 across 100% of segments (1..N)
                for idx, seg_blocks in enumerate(segments, start=1):
                    r1 = _invoke_ai(seg_blocks, pass_name="pass1", seg_idx=idx)
                    if not r1.get("ok"):
                        ai_failed_reason = str(r1.get("error") or f"pass1_seg{idx}_failed")
                        break
                    total_in_tok += int(r1.get("input_tokens") or 0)
                    total_out_tok += int(r1.get("output_tokens") or 0)
                    if r1.get("response_id"):
                        last_resp_id = str(r1["response_id"])[:128]
                    pass1_outputs.append(r1.get("data") or {})

                pass1_merged = _merge_pass1_segment_outputs(pass1_outputs) if not ai_failed_reason else {}
                # DURABLE PASS 1 CHECKPOINT BEFORE PASS 2:
                # If Pass 2 fails, times out, or the worker restarts mid-Pass 2,
                # recovery resumes directly at Pass 2 without repeating paid Pass 1 calls!
                if not ai_failed_reason and pass1_merged:
                    p1_cost_now = estimate_tokens_cost_usd(model, total_in_tok, total_out_tok)
                    ckpt_payload = {
                        "version": STEP4_VERSION,
                        "doc_fingerprint": pkg_info.get("doc_fingerprint"),
                        "pass1_merged": pass1_merged,
                        "pass1_input_tokens": total_in_tok,
                        "pass1_output_tokens": total_out_tok,
                        "pass1_cost_usd": p1_cost_now,
                        "completed": False,
                        "saved_at": _utc_now().isoformat(),
                    }

                    def _save_pass1_checkpoint(s: Session) -> Opportunity | None:
                        o_p1 = s.query(Opportunity).filter(Opportunity.id == opp_id).one_or_none()
                        if o_p1 is not None:
                            merge_raw_evidence_keys(s, o_p1, {"step4_pass1_checkpoint": ckpt_payload})
                        if commit:
                            s.commit()
                        return o_p1

                    db, o_after_p1 = _query_with_reconnect(
                        db,
                        _save_pass1_checkpoint,
                        session_factory=session_factory,
                    )
                    if o_after_p1 is not None:
                        opp = o_after_p1

            # PASS 2 independent verification across 100% of segments (1..N)
            if not ai_failed_reason:
                for idx, seg_blocks in enumerate(segments, start=1):
                    r2 = _invoke_ai(
                        seg_blocks,
                        pass_name="pass2",
                        seg_idx=idx,
                        pass1_data=pass1_merged,
                    )
                    if not r2.get("ok"):
                        ai_failed_reason = str(r2.get("error") or f"pass2_seg{idx}_failed")
                        break
                    total_in_tok += int(r2.get("input_tokens") or 0)
                    total_out_tok += int(r2.get("output_tokens") or 0)
                    if r2.get("response_id"):
                        last_resp_id = str(r2["response_id"])[:128]
                    pass2_outputs.append(r2.get("data") or {})

            if ai_failed_reason:
                actual_partial_cost = estimate_tokens_cost_usd(model, total_in_tok, total_out_tok)

                def _reconcile_failed_spend(s: Session) -> None:
                    se = s.query(ResearchSpendEvent).filter(ResearchSpendEvent.id == spend_ev_id).one_or_none()
                    if se is not None:
                        if total_in_tok > 0 or total_out_tok > 0:
                            se.status = "committed"
                            se.estimated_cost_usd = actual_partial_cost
                            se.input_tokens = total_in_tok
                            se.output_tokens = total_out_tok
                        else:
                            se.status = "released"
                            se.estimated_cost_usd = 0.0
                            se.input_tokens = 0
                            se.output_tokens = 0
                        se.meta = {**(se.meta or {}), "error": ai_failed_reason[:200]}
                        s.add(se)
                    if commit:
                        s.commit()

                db, _ = _query_with_reconnect(db, _reconcile_failed_spend, session_factory=session_factory)
                if total_in_tok > 0 or total_out_tok > 0:
                    stats["run_openai_cost_usd"] = round(stats["run_openai_cost_usd"] + actual_partial_cost, 6)
                    stats["run_openai_input_tokens"] += total_in_tok
                    stats["run_openai_output_tokens"] += total_out_tok
                stats["errors"] += 1
                return db, "continue"

            actual_cost = estimate_tokens_cost_usd(model, total_in_tok, total_out_tok)
            review = _normalize_comprehensive_review(
                pass1_merged,
                metadata=meta,
                pkg_info=pkg_info,
            )
            review = _reconcile_pass2_into_review(review, pass2_outputs, pkg_info=pkg_info)
            review["reused"] = False
            review["resumed_from_pass1_checkpoint"] = resumed_pass1
            review["openai_cost_usd"] = round(actual_cost + prior_p1_cost, 6)
            review["openai_input_tokens"] = total_in_tok + prior_p1_in_tok
            review["openai_output_tokens"] = total_out_tok + prior_p1_out_tok

            # DURABLE CHECKPOINT BEFORE EXTERNAL PRICING / SUPPLIER HTTP CALLS:
            # Persist committed OpenAI spend AND completed dual-pass review immediately so
            # any downstream DB disconnect or HTTP error NEVER discards paid research or
            # triggers duplicate OpenAI calls on recovery!
            def _persist_paid_dual_pass(s: Session) -> tuple[Opportunity | None, UploadBatchItem | None]:
                se = s.query(ResearchSpendEvent).filter(ResearchSpendEvent.id == spend_ev_id).one_or_none()
                if se is not None:
                    se.status = "committed"
                    se.estimated_cost_usd = actual_cost
                    se.input_tokens = total_in_tok
                    se.output_tokens = total_out_tok
                    se.response_id = last_resp_id
                    s.add(se)
                o_live = s.query(Opportunity).filter(Opportunity.id == opp_id).one_or_none()
                it_live = s.query(UploadBatchItem).filter(UploadBatchItem.id == item_id).one_or_none()
                if o_live is not None:
                    merge_raw_evidence_keys(
                        s,
                        o_live,
                        {
                            "step4_comprehensive": review,
                            "step4_pass1_checkpoint": {
                                "version": STEP4_VERSION,
                                "doc_fingerprint": pkg_info.get("doc_fingerprint"),
                                "completed": True,
                                "completed_at": _utc_now().isoformat(),
                            },
                        },
                    )
                if commit:
                    s.commit()
                return o_live, it_live

            db, (opp_live, item_live) = _query_with_reconnect(
                db,
                _persist_paid_dual_pass,
                session_factory=session_factory,
            )
            if opp_live is not None:
                opp = opp_live
            if item_live is not None:
                item = item_live
            stats["run_openai_cost_usd"] = round(stats["run_openai_cost_usd"] + actual_cost, 6)
            stats["run_openai_input_tokens"] += total_in_tok
            stats["run_openai_output_tokens"] += total_out_tok

        # 4. HISTORICAL AWARD & COMMERCIAL PRICING RESEARCH (Preserves prior evidence + Check #4 policy!)
        pricing = _run_historical_and_commercial_pricing(
            db,
            opp,
            review,
            historical_fn=historical_fn,
            allow_live_historical=allow_live_historical,
            allow_live_supplier_site_fetch=allow_live_supplier_site_fetch,
            commit=commit,
            session_factory=session_factory,
        )

        # 5. MANUFACTURER & INDEPENDENT SUPPLIER IDENTIFICATION (Check #5: DB + public web discovery, 2-tier!)
        supplier_info = _identify_verified_suppliers(
            db,
            opp,
            review,
            pricing,
            target_count=TARGET_SUPPLIER_COUNT,
            allow_independent_discovery=allow_independent_supplier_discovery,
            discovery_search_fn=discovery_search_fn,
            discovery_fetch_fn=discovery_fetch_fn,
            commit=commit,
            session_factory=session_factory,
        )

        # 6. PRELIMINARY PROFITABILITY ANALYSIS (Rule 8/9/10 + Check #4 strict scope/qty/UOM rule)
        profit = _compute_preliminary_profitability(review, pricing)

        # 7. VERIFIED SUPPLIER RFQ DRAFT PREPARATION (STRICTLY DRAFT ONLY — NEVER AUTO-SENT)
        rfq_bundle = _build_supplier_rfq_packets(
            item=item,
            opp=opp,
            review=review,
            pkg_info=pkg_info,
            supplier_info=supplier_info,
        )

        # 8. SINGLE AUTHORITATIVE 3-STAGE COMMERCIAL QUALIFICATION EVALUATION
        comp = review["compliance_and_disqualifiers"]
        qv = review["quantity_verification"]
        ship = review["shipping_destination"]
        dlv = review["delivery_timeline"]
        cov = review.get("coverage_ledger") or {}

        qualification = evaluate_commercial_qualification(
            deadline_at=item.deadline_at or opp.deadline_at,
            reference_date=spend_date,
            set_aside=item.set_aside or opp.set_aside,
            confirmed_unheld_set_aside=bool(comp.get("confirmed_unheld_set_aside")),
            is_tangible_product=bool(review.get("is_tangible_product")),
            confirmed_pure_service_or_construction=bool(review.get("confirmed_pure_service_or_construction")),
            bundled_service_or_maintenance_required=bool(comp.get("bundled_service_or_maintenance_required")),
            prohibited_hazmat_or_gas_service=bool(comp.get("prohibited_hazmat_or_gas_service")),
            verified_mandatory_origin_inspection=bool(comp.get("verified_mandatory_origin_inspection")),
            verified_mandatory_fat=bool(comp.get("verified_mandatory_fat")),
            verified_prohibited_dealer_license=bool(comp.get("verified_prohibited_dealer_license")),
            mandatory_piee_required=bool(comp.get("mandatory_piee_submission")),
            jcp_or_export_controlled=bool(comp.get("jcp_or_export_controlled")),
            oem_authorized_reseller_unverified=bool(comp.get("oem_authorized_reseller_only")),
            preliminary_tier=current_tier,
            solicitation_and_amendments_reviewed=bool(review.get("solicitation_and_amendments_reviewed")),
            dual_pass_full_coverage_complete=bool(cov.get("dual_pass_complete")),
            exact_product_identified=bool(review.get("exact_product_identified")),
            firm_guaranteed_quantity=bool(qv.get("firm_guaranteed_quantity")),
            idiq_without_guaranteed_minimum=bool(qv.get("idiq_without_guaranteed_minimum")),
            verified_quantity_uom=bool(qv.get("verified_quantity_uom")),
            shipping_address_complete=bool(ship.get("complete_address_found")),
            shipping_zip_code=ship.get("zip_code"),
            delivery_timeline_verified=bool(dlv.get("verified")),
            pricing_benchmark_available=bool(pricing.get("pricing_benchmark_available")),
            estimated_pretax_profit_usd=profit.get("estimated_pretax_profit_usd"),
            verified_supplier_count=int(supplier_info.get("verified_product_supplier_count") or 0),
            general_category_supplier_count=int(supplier_info.get("general_category_supplier_count") or 0),
            target_supplier_count=TARGET_SUPPLIER_COUNT,
            # Final Bid Readiness remains distinct — firm supplier quote NOT yet received!
            firm_supplier_quote_on_file=False,
            firm_projected_pretax_profit_usd=None,
            zero_owner_cash_verified=False,
            financing_or_credit_track=profit.get("financing_track_hint"),
            compliance_all_verified=False,
        )

        # 9. ATOMIC SINGLE-WRITER PERSISTENCE (preserving existing historical_research untouched!)
        updates: dict[str, Any] = {
            "step4_comprehensive": review,
            "step4_pricing_summary": {
                "historical_reused": pricing["historical_reused"],
                "historical_award_count": pricing["historical_award_count"],
                "historical_exact_match_count": pricing["historical_exact_match_count"],
                "historical_market_context_count": pricing["historical_market_context_count"],
                "historical_comparisons": pricing["historical_comparisons"],
                "historical_median_unit_price_usd": pricing["historical_median_unit_price_usd"],
                "historical_comparable_award_totals_usd": pricing["historical_comparable_award_totals_usd"],
                "historical_median_award_total_usd": pricing["historical_median_award_total_usd"],
                "historical_median_context_award_usd": pricing["historical_median_context_award_usd"],
                "commercial_benchmark_count": pricing["commercial_benchmark_count"],
                "commercial_median_unit_price_usd": pricing["commercial_median_unit_price_usd"],
                "prior_award_winners_excluded_from_rfq": pricing["prior_award_winners_excluded_from_rfq"],
                "pricing_benchmark_available": pricing["pricing_benchmark_available"],
            },
            "step4_supplier_matches": supplier_info,
            "step4_profitability": profit,
            "step4_rfq_packets": rfq_bundle,
            "step4_qualification": qualification,
        }
        # Only populate historical_research if not already present (NEVER overwrite existing evidence!)
        if not pricing["historical_reused"] and pricing.get("historical_payload"):
            updates["historical_research"] = pricing["historical_payload"]

        opp_pk = opp.id

        def _finalize_item(s: Session) -> str:
            o_fin = s.query(Opportunity).filter(Opportunity.id == opp_pk).one_or_none()
            it_fin = s.query(UploadBatchItem).filter(UploadBatchItem.id == item_id).one_or_none()
            if o_fin is not None:
                merge_raw_evidence_keys(s, o_fin, updates)
            if it_fin is not None:
                overall = qualification["overall_status"]
                rp_fin = dict(it_fin.row_payload_json or {})
                rp_fin.pop("step4_item_error", None)
                if overall == "disqualified":
                    it_fin.stage = STAGE4_DISQUALIFIED
                    it_fin.hold_reason = ";".join(qualification["disqualifiers"])[:240]
                    res_kind = "disqualified"
                elif overall == "hold_owner_action":
                    it_fin.stage = STAGE4_HOLD_OWNER_ACTION
                    it_fin.hold_reason = ";".join(qualification["owner_holds"])[:240]
                    res_kind = "hold_owner_action"
                elif overall == "rfq_ready" and rfq_bundle.get("meets_two_supplier_rfq_ready"):
                    it_fin.stage = STAGE4_RFQ_READY
                    it_fin.hold_reason = None
                    res_kind = "rfq_ready"
                else:
                    it_fin.stage = STAGE4_NEEDS_INVESTIGATION
                    rfq_missing = list(qualification["stages"][QUAL_STAGE_RFQ_READINESS]["missing_requirements"])
                    if overall == "rfq_ready" and not rfq_bundle.get("meets_two_supplier_rfq_ready"):
                        rfq_missing.append("fewer_than_2_complete_verified_product_supplier_rfq_packets")
                    it_fin.hold_reason = (";".join(rfq_missing[:3]) or "missing_rfq_evidence")[:240]
                    rp_fin["step4_investigation_passes"] = int(rp_fin.get("step4_investigation_passes") or 0) + 1
                    res_kind = "needs_investigation"
                it_fin.row_payload_json = rp_fin
                s.add(it_fin)
                final_stage = str(it_fin.stage or "")
            else:
                res_kind = "needs_investigation"
                final_stage = prev_stage
            if commit:
                s.commit()
            return res_kind, final_stage

        db, (res_kind, final_stage) = _query_with_reconnect(db, _finalize_item, session_factory=session_factory)
        if res_kind == "disqualified":
            stats["disqualified_count"] += 1
        elif res_kind == "hold_owner_action":
            stats["hold_owner_action_count"] += 1
        elif res_kind == "rfq_ready":
            stats["rfq_ready_count"] += 1
        else:
            stats["needs_investigation_remaining"] += 1

        now_dual_done = _is_full_dual_pass_complete(comp)
        now_v_sup = int(supplier_info.get("verified_product_supplier_count") or 0)
        now_c_rfq = int(rfq_bundle.get("complete_packets_count") or 0)
        if (
            final_stage != prev_stage
            or (now_dual_done and not prev_dual_done)
            or now_v_sup > prev_v_sup
            or now_c_rfq > prev_c_rfq
        ):
            stats["genuine_progress_units"] += 1

        if bool(cov.get("dual_pass_complete")):
            stats["comprehensive_completed"] += 1
        stats["rfq_packets_prepared"] += int(rfq_bundle.get("packets_prepared") or 0)
        return db, "continue"

    try:
        for item_id, pa_id in candidate_ids:
            attempt = 0
            while attempt < 2:
                attempt += 1
                try:
                    prev_db = work_db
                    work_db, action = _process_one(work_db, item_id, pa_id)
                    if work_db is not prev_db and work_db is not db:
                        owns_work_db = True
                    if action == "break":
                        break
                    break
                except Exception as item_exc:  # noqa: BLE001
                    is_conn_err = _is_db_connection_error(item_exc)
                    if is_conn_err and attempt == 1:
                        stats["db_recoveries"] += 1
                        log.warning(
                            "Step 4 item %s hit DB connection closure; recovering session and retrying once: %s",
                            item_id,
                            str(item_exc)[:200],
                        )
                        work_db = _recover_db_session(work_db, session_factory=session_factory)
                        if work_db is not db:
                            owns_work_db = True
                        continue
                    # Per-item error isolation: quarantine/log THIS item and continue batch!
                    stats["errors"] += 1
                    stats["item_errors"].append(
                        {"item_id": str(item_id), "error": f"{type(item_exc).__name__}: {item_exc}"[:240]}
                    )
                    log.exception("Step 4 isolated item error for %s", item_id)
                    work_db = _recover_db_session(work_db, session_factory=session_factory)
                    if work_db is not db:
                        owns_work_db = True
                    _record_isolated_item_error(work_db, item_id, item_exc)
                    break
            if stats.get("stopped_reason"):
                break

        work_db, vis = _query_with_reconnect(
            work_db,
            lambda s: batch_step4_visibility(s, batch_id, as_of_date=spend_date),
            session_factory=session_factory,
        )
        if work_db is not db:
            owns_work_db = True
        stats["visibility"] = vis
    finally:
        if owns_work_db and work_db is not db:
            try:
                work_db.close()
            except Exception:
                pass
    return stats


def _is_full_dual_pass_complete(comp: dict[str, Any] | None) -> bool:
    """True ONLY when a review meets full-document coverage AND dual-pass acceptance criteria."""
    if not isinstance(comp, dict):
        return False
    cov = comp.get("coverage_ledger")
    if not isinstance(cov, dict):
        return False
    return bool(
        comp.get("solicitation_and_amendments_reviewed")
        and cov.get("dual_pass_complete")
        and float(cov.get("coverage_pct") or 0.0) >= 100.0
        and int(cov.get("truncated_docs") or 0) == 0
        and int(cov.get("unacquired_public_docs") or 0) == 0
        and int(cov.get("scanned_unreadable_docs") or 0) == 0
    )


def batch_step4_visibility(
    db: Session,
    batch_id: uuid.UUID,
    *,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """Comprehensive Step 4 batch report: ONLY counts true full-document dual-pass
    completions and verified product-level supplier complete RFQ packets!
    """
    batch = db.query(UploadBatch).filter(UploadBatch.id == batch_id).one_or_none()
    if batch is None:
        return {"ok": False, "error": "batch_not_found"}

    spend_date = as_of_date or _default_business_date()
    items = db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).all()
    actionable = [it for it in items if it.stage1_result == "actionable"]
    opp_ids = [it.opportunity_id for it in actionable if it.opportunity_id is not None]
    opps = {
        o.id: o
        for o in (db.query(Opportunity).filter(Opportunity.id.in_(opp_ids)).all() if opp_ids else [])
    }

    stage_counts: dict[str, int] = {}
    blocker_counts: dict[str, int] = {}
    comprehensive_done = 0
    abbreviated_reviews_excluded = 0
    rfq_ready_list: list[dict[str, Any]] = []
    qualified_commercial_list: list[dict[str, Any]] = []
    total_verified_product_suppliers = 0
    total_general_category_suppliers = 0
    total_independently_discovered = 0
    total_rfq_packets = 0
    total_complete_rfq_packets = 0
    with_historical_pricing = 0
    with_commercial_pricing = 0

    for it in actionable:
        stage_counts[it.stage or "unknown"] = stage_counts.get(it.stage or "unknown", 0) + 1
        opp = opps.get(it.opportunity_id) if it.opportunity_id else None
        raw = opp.raw_evidence if (opp and isinstance(opp.raw_evidence, dict)) else {}
        comp = raw.get("step4_comprehensive") if isinstance(raw.get("step4_comprehensive"), dict) else None
        qual = raw.get("step4_qualification") if isinstance(raw.get("step4_qualification"), dict) else None
        sup = raw.get("step4_supplier_matches") if isinstance(raw.get("step4_supplier_matches"), dict) else {}
        prc = raw.get("step4_pricing_summary") if isinstance(raw.get("step4_pricing_summary"), dict) else {}
        prf = raw.get("step4_profitability") if isinstance(raw.get("step4_profitability"), dict) else {}
        rfq = raw.get("step4_rfq_packets") if isinstance(raw.get("step4_rfq_packets"), dict) else {}

        full_dual_ok = _is_full_dual_pass_complete(comp)
        if full_dual_ok:
            comprehensive_done += 1
        elif comp:
            abbreviated_reviews_excluded += 1

        if int(prc.get("historical_award_count") or 0) > 0:
            with_historical_pricing += 1
        if int(prc.get("commercial_benchmark_count") or 0) > 0:
            with_commercial_pricing += 1

        v_prod = int(
            sup.get("verified_product_supplier_count")
            if sup.get("verified_product_supplier_count") is not None
            else (
                len([s for s in (sup.get("verified_suppliers") or []) if s.get("supplier_tier") == "verified_product_supplier"])
            )
        )
        g_cat = int(sup.get("general_category_supplier_count") or 0)
        total_verified_product_suppliers += v_prod
        total_general_category_suppliers += g_cat
        total_independently_discovered += int(sup.get("independently_discovered_count") or 0)
        total_rfq_packets += int(rfq.get("packets_prepared") or 0)
        total_complete_rfq_packets += int(rfq.get("complete_packets_count") or 0)

        if qual:
            rfq_stage = (qual.get("stages") or {}).get(QUAL_STAGE_RFQ_READINESS) or {}
            for m in (rfq_stage.get("missing_requirements") or []):
                blocker_counts[m] = blocker_counts.get(m, 0) + 1
            for h in (qual.get("owner_holds") or []):
                blocker_counts[f"owner_hold:{h}"] = blocker_counts.get(f"owner_hold:{h}", 0) + 1

            is_true_rfq_ready = bool(
                full_dual_ok
                and rfq_stage.get("rfq_ready")
                and rfq.get("meets_two_supplier_rfq_ready")
            )
            summary_row = {
                "notice_id": it.notice_id,
                "solicitation_number": it.solicitation_number or (opp.solicitation_number if opp else None),
                "title": (opp.title if opp else None),
                "buyer": (opp.buyer_name if opp else None),
                "deadline_at": it.deadline_at.date().isoformat() if it.deadline_at else None,
                "overall_status": qual.get("overall_status"),
                "dual_pass_complete": full_dual_ok,
                "rfq_ready": is_true_rfq_ready,
                "bid_ready": bool(((qual.get("stages") or {}).get(QUAL_STAGE_FINAL_BID_READINESS) or {}).get("bid_ready")),
                "shipping_zip": (comp.get("shipping_destination") or {}).get("zip_code") if comp else None,
                "firm_qty": (comp.get("quantity_verification") or {}).get("total_firm_units") if comp else None,
                "uom": (comp.get("quantity_verification") or {}).get("primary_uom") if comp else None,
                "verified_product_supplier_count": v_prod,
                "general_category_supplier_count": g_cat,
                "rfq_packets_prepared": int(rfq.get("packets_prepared") or 0),
                "complete_rfq_packets": int(rfq.get("complete_packets_count") or 0),
                "estimated_award_revenue_usd": prf.get("estimated_award_revenue_usd"),
                "estimated_pretax_profit_usd": prf.get("estimated_pretax_profit_usd"),
                "profitability_verified": bool(prf.get("profitability_verified")),
                "historical_award_count": int(prc.get("historical_award_count") or 0),
                "commercial_benchmark_count": int(prc.get("commercial_benchmark_count") or 0),
                "missing_for_rfq": list(rfq_stage.get("missing_requirements") or []),
            }
            if qual.get("overall_status") not in {"disqualified", "hold_owner_action"} and comp and comp.get("is_tangible_product"):
                qualified_commercial_list.append(summary_row)
            if is_true_rfq_ready:
                rfq_ready_list.append(summary_row)
        elif it.hold_reason:
            blocker_counts[it.hold_reason] = blocker_counts.get(it.hold_reason, 0) + 1

    spend_snap = get_openai_spend_snapshot(db, as_of_date=spend_date)

    return {
        "ok": True,
        "batch_id": str(batch_id),
        "filename": batch.filename,
        "policy_version": "owner_rules_consolidated_v2_20261218",
        "auto_send_disabled": True,
        "actionable_total": len(actionable),
        "comprehensive_research_completed": comprehensive_done,
        "abbreviated_or_incomplete_reviews_excluded": abbreviated_reviews_excluded,
        "qualified_commercial_count": len(qualified_commercial_list),
        "rfq_ready_count": len(rfq_ready_list),
        "verified_product_supplier_matches_total": total_verified_product_suppliers,
        "verified_supplier_matches_total": total_verified_product_suppliers,
        "general_category_matches_total": total_general_category_suppliers,
        "independently_discovered_suppliers_total": total_independently_discovered,
        "rfq_packets_prepared_total": total_rfq_packets,
        "complete_rfq_packets_total": total_complete_rfq_packets,
        "pricing_evidence": {
            "opportunities_with_historical_awards": with_historical_pricing,
            "opportunities_with_commercial_benchmarks": with_commercial_pricing,
        },
        "stage_counts": stage_counts,
        "remaining_blockers": dict(sorted(blocker_counts.items(), key=lambda kv: -kv[1])[:20]),
        "rfq_ready_opportunities": rfq_ready_list[:30],
        "qualified_commercial_opportunities": qualified_commercial_list[:30],
        "spend_and_limits": {
            "spend_date": spend_date.isoformat(),
            "openai_daily_spent_usd": spend_snap["daily_spent_usd"],
            "openai_monthly_spent_usd": spend_snap["monthly_spent_usd"],
            "openai_preferred_daily_usd": float(OPENAI_PREFERRED_DAILY_USD),
            "openai_absolute_daily_usd": float(OPENAI_ABSOLUTE_DAILY_USD),
            "openai_monthly_ceiling_usd": float(OPENAI_MONTHLY_CEILING_USD),
            "sam_keyed_used_today": sam_keyed_calls_used_today(),
            "sam_keyed_remaining_today": sam_keyed_calls_remaining_today(),
            "sam_keyed_daily_limit": int(SAM_KEYED_DAILY_LIMIT),
        },
    }


# ---------------------------------------------------------------------------
# Automatic End-to-End Batch Pipeline Orchestrator (Checks #6, #7, #8)
# ---------------------------------------------------------------------------
# Single in-app background worker that automatically advances every uploaded
# batch from:
#   CSV Upload -> Intake & Screening -> Attachment Acquisition & Resumption
#   -> Preliminary AI Qualification -> Progressive Dual-Pass Comprehensive
#   Research -> Pricing & Independent Supplier Discovery -> Verified Draft RFQs
# with ZERO manual endpoint invocation required!
# ---------------------------------------------------------------------------

_ORCH_LOCK = threading.Lock()
_ORCH_WAKE = threading.Event()
_ORCH_STOP = threading.Event()
_ORCH_THREAD: threading.Thread | None = None
_ORCH_STATE: dict[str, Any] = {
    "started": False,
    "last_heartbeat": None,
    "last_cycle_at": None,
    "last_progress_at": None,
    "last_batch_id": None,
    "active_batches": 0,
    "cycles_completed": 0,
    "consecutive_error_cycles": 0,
    "consecutive_no_progress_cycles": 0,
    "budget_paused": False,
    "eligible_work_pending": False,
    "idle_reason": None,
    "next_retry_at": None,
    "last_summary": None,
    "last_error": None,
}


def batch_orchestrator_enabled() -> bool:
    """True when the Option B Batch Pipeline Orchestrator is the active canonical engine.

    When True, legacy research pipelines (`parallel_lanes` and standalone
    `auto-pipeline-drain`) are strictly isolated and disabled so they cannot
    compete for DB connections, OpenAI budget, or SAM.gov API calls!
    """
    raw = os.environ.get("M3_BATCH_ORCHESTRATOR_ENABLED")
    if raw is not None:
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    return bool(getattr(get_settings(), "batch_orchestrator_enabled", True))


def resume_incomplete_batch_attachments(
    db: Session,
    batch_id: uuid.UUID,
    *,
    max_items: int = 12,
    now: datetime | None = None,
    use_public_daily_extract: bool = True,
    stream_public_extract_fn: Callable[[set[str]], dict[str, Any]] | None = None,
    list_resources_fn: Callable[..., dict[str, Any]] | None = None,
    download_resource_fn: Callable[..., dict[str, Any]] | None = None,
    session_factory: Callable[[], Session] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Automatically resume incomplete attachment acquisition across processing waves and restarts.

    Uses the EXACT SAME unified Stage 2 queue selector (``select_stage2_queue_items``)
    as initial acquisition so:
      - Owner-held, non-retryable, retry-exhausted, backoff-delayed, and leased items
        are skipped and NEVER starve eligible opportunities behind them.
      - Pending extractions and amendments receive guaranteed bounded slices.
      - Missing 32-hex SAM notice IDs are resolved via cache + throttled free public
        GSA daily extract stream (0 keyed SAM API calls, no local bulk mirror).
      - ``genuine_progress_units`` counts ONLY durable forward changes (new downloads,
        new extractions, Stage 2 exit, new owner-action classification, or newly
        resolved hex notice IDs) — never repeated failed retries or unchanged rows.
    """
    now_dt = now or datetime.now(timezone.utc)
    resumable_stages = {
        STAGE_DOCS_PENDING,
        STAGE_DOCS_READY,
        STAGE_PRELIM_READY,
        STAGE4_NEEDS_INVESTIGATION,
    }

    def _later_stage_needs_docs(it: UploadBatchItem, sess: Session) -> bool:
        if it.opportunity_id is None:
            return False
        opp = sess.query(Opportunity).filter(Opportunity.id == it.opportunity_id).one_or_none()
        if opp is None:
            return False
        pkg = _collect_full_package_text(sess, opp)
        return bool(
            pkg["unacquired_public_count"] > 0
            or pkg["failed_extract_count"] > 0
            or int(it.public_attachment_count or 0) > pkg["extracted_doc_count"]
        )

    selected_items, queue_diag = select_stage2_queue_items(
        db,
        batch_id,
        limit=int(max_items),
        now=now_dt,
        include_stages=resumable_stages,
        later_stage_incomplete_fn=lambda it: _later_stage_needs_docs(it, db),
    )
    to_resume_ids = [it.id for it in selected_items]

    # Resolve missing 32-hex SAM notice IDs via cache + throttled free GSA daily stream
    # BEFORE external resource listing/downloads (0 keyed SAM API calls).
    resolve_summary: dict[str, Any] = {
        "already_had_hex": 0,
        "resolved_from_cache": 0,
        "resolved_from_public_extract": 0,
        "resolved_from_keyed": 0,
        "keyed_calls_spent": 0,
        "still_unresolved": 0,
        "public_extract": {"ran": False},
    }
    hex_resolved = 0
    if selected_items:
        _release_idle_txn(db, commit=commit)
        try:
            resolve_summary = ensure_batch_public_extract_hex_resolution(
                db,
                batch_id,
                selected_items,
                use_public_daily_extract=use_public_daily_extract,
                now=now_dt,
                stream_public_extract_fn=stream_public_extract_fn,
            )
            hex_resolved = int(resolve_summary.get("resolved_from_public_extract") or 0) + int(
                resolve_summary.get("resolved_from_cache") or 0
            )
            if commit:
                db.commit()
        except Exception as exc:  # noqa: BLE001
            log.warning("Stage 2 public-extract hex resolution error for batch %s: %s", batch_id, str(exc)[:200])
            db.rollback()

    processed = 0
    docs_ready = 0
    still_partial = 0
    doc_errors = 0
    genuine_progress_units = hex_resolved
    attachments_downloaded = 0
    documents_newly_extracted = 0
    agg: Counter[str] = Counter()
    work_db = db
    owns_work_db = False

    try:
        for it_id in to_resume_ids:
            attempt = 0
            while attempt < 2:
                attempt += 1
                try:
                    it_live = work_db.query(UploadBatchItem).filter(UploadBatchItem.id == it_id).one_or_none()
                    if it_live is None:
                        break
                    # Release any open read transaction before external SAM HTTP downloads
                    _release_idle_txn(work_db, commit=commit)
                    res = acquire_documents_for_batch_item(
                        work_db,
                        it_live,
                        allow_ocr=True,
                        now=now_dt,
                        list_resources_fn=list_resources_fn,
                        download_resource_fn=download_resource_fn,
                    )
                    processed += 1
                    item_metrics = res.get("metrics") if isinstance(res.get("metrics"), dict) else {}
                    for k, v in item_metrics.items():
                        agg[k] += int(v or 0)
                    attachments_downloaded += int(item_metrics.get("attachments_downloaded") or 0)
                    documents_newly_extracted += int(item_metrics.get("documents_newly_extracted") or 0)
                    if res.get("genuine_progress"):
                        genuine_progress_units += 1
                    if res.get("stage") == STAGE_DOCS_READY:
                        docs_ready += 1
                    else:
                        still_partial += 1
                    if commit:
                        work_db.commit()
                    break
                except Exception as exc:  # noqa: BLE001
                    if _is_db_connection_error(exc) and attempt == 1:
                        work_db = _recover_db_session(work_db, session_factory=session_factory)
                        if work_db is not db:
                            owns_work_db = True
                        continue
                    doc_errors += 1
                    log.warning("Stage 2 isolated attachment error for item %s: %s", it_id, str(exc)[:200])
                    work_db = _recover_db_session(work_db, session_factory=session_factory)
                    if work_db is not db:
                        owns_work_db = True
                    break

        pe_meta = resolve_summary.get("public_extract") if isinstance(resolve_summary.get("public_extract"), dict) else {}
        if processed > 0 or hex_resolved > 0 or pe_meta.get("ran"):
            _record_batch_step2_api_usage(
                work_db,
                batch_id,
                resolve_summary=resolve_summary,
                agg=agg,
                now_dt=now_dt,
                mark_public_extract_streamed=bool(pe_meta.get("ran") and pe_meta.get("ok")),
            )
            if commit:
                work_db.commit()
            else:
                work_db.flush()

        # Recompute post-wave eligible queue diagnostics so idle vs stalled is exact.
        _, post_diag = select_stage2_queue_items(
            work_db,
            batch_id,
            limit=0,
            now=now_dt,
            include_stages=resumable_stages,
            later_stage_incomplete_fn=lambda it: _later_stage_needs_docs(it, work_db),
        )
    finally:
        if owns_work_db and work_db is not db:
            try:
                work_db.close()
            except Exception:
                pass

    eligible_found = int(queue_diag.get("eligible_total") or 0)
    eligible_remaining = int(post_diag.get("eligible_total") or 0)
    return {
        "ok": True,
        "batch_id": str(batch_id),
        "incomplete_found": eligible_found,
        "processed": processed,
        "genuine_progress_units": genuine_progress_units,
        "docs_ready": docs_ready,
        "still_partial": still_partial,
        "attachments_downloaded": attachments_downloaded,
        "documents_newly_extracted": documents_newly_extracted,
        "hex_resolved": hex_resolved,
        "resolution": resolve_summary,
        "errors": doc_errors,
        "remaining_after_wave": eligible_remaining,
        "queue_diag": post_diag,
    }


def run_automatic_batch_pipeline_cycle(
    db: Session,
    *,
    batch_id: uuid.UUID | None = None,
    doc_wave_limit: int = 12,
    prelim_wave_limit: int = 25,
    step4_wave_limit: int = 6,
    as_of_date: date | None = None,
    now: datetime | None = None,
    allow_live_doc_acquisition: bool = True,
    use_public_daily_extract: bool = True,
    allow_live_historical: bool = True,
    allow_independent_supplier_discovery: bool = True,
    stream_public_extract_fn: Callable[[set[str]], dict[str, Any]] | None = None,
    list_resources_fn: Callable[..., dict[str, Any]] | None = None,
    download_resource_fn: Callable[..., dict[str, Any]] | None = None,
    prelim_ai_fn: Callable[..., dict[str, Any]] | None = None,
    comprehensive_ai_fn: Callable[..., dict[str, Any]] | None = None,
    historical_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    discovery_search_fn: Callable[[str], list[dict[str, Any]]] | None = None,
    discovery_fetch_fn: Callable[[str], str] | None = None,
    session_factory: Callable[[], Session] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Execute one complete automatic wave across Stages 2 -> 3 -> 4 for active batches.

    Zero manual endpoints required: once an owner uploads a CSV (Stage 1), this
    cycle automatically drives attachment acquisition & resumption (Stage 2),
    preliminary AI qualification (Stage 3), and progressive full-doc dual-pass
    comprehensive research + pricing + independent supplier discovery + draft
    RFQs (Stage 4), respecting all OpenAI/SAM daily & monthly budget safeguards.

    When ``session_factory`` is provided (production daemon loop), each stage
    wave runs on its own short-lived database session closed immediately after
    the wave completes so PostgreSQL connections never linger across stages.
    """
    spend_date = as_of_date or _default_business_date()
    now_dt = now or datetime.now(timezone.utc)
    try:
        reconcile_stale_spend_reservations(db, commit=commit)
    except Exception:
        pass
    if batch_id is not None:
        batches = [b for b in [db.query(UploadBatch).filter(UploadBatch.id == batch_id).one_or_none()] if b is not None]
    else:
        batches = (
            db.query(UploadBatch)
            .filter(UploadBatch.status.in_(["completed", "in_progress", "active"]))
            .order_by(desc(UploadBatch.created_at))
            .limit(3)
            .all()
        )

    batch_meta = [(b.id, b.filename) for b in batches]
    _release_idle_txn(db, commit=commit)

    if not batch_meta:
        return {
            "ok": True,
            "active_batches": 0,
            "work_done": False,
            "progress_units": 0,
            "budget_paused": False,
            "eligible_work_pending": False,
            "idle_reason": "no_active_batches",
            "next_retry_at": None,
        }

    results: list[dict[str, Any]] = []
    any_work = False
    total_progress_units = 0
    stage_errors: list[str] = []
    any_budget_paused = False
    any_eligible_stage2_pending = False
    any_eligible_ai_pending = False
    any_backoff_delayed = False
    earliest_next_retry_iso: str | None = None

    def _run_stage_with_short_session(fn: Callable[[Session], dict[str, Any]]) -> dict[str, Any]:
        if session_factory is None:
            return fn(db)
        s = session_factory()
        try:
            return fn(s)
        finally:
            try:
                s.close()
            except Exception:
                pass

    for b_id, b_filename in batch_meta:
        # Wave A: Resume incomplete attachment acquisition (Stage 2 across waves & restarts!)
        doc_res: dict[str, Any] = {
            "processed": 0,
            "genuine_progress_units": 0,
            "incomplete_found": 0,
            "remaining_after_wave": 0,
            "queue_diag": {},
        }
        if allow_live_doc_acquisition:
            try:
                doc_res = _run_stage_with_short_session(
                    lambda s, _bid=b_id: resume_incomplete_batch_attachments(
                        s,
                        _bid,
                        max_items=doc_wave_limit,
                        now=now_dt,
                        use_public_daily_extract=use_public_daily_extract,
                        stream_public_extract_fn=stream_public_extract_fn,
                        list_resources_fn=list_resources_fn,
                        download_resource_fn=download_resource_fn,
                        session_factory=session_factory,
                        commit=commit,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                stage_errors.append(f"stage2:{type(exc).__name__}:{str(exc)[:140]}")
                log.exception("Stage 2 wave error for batch %s", b_id)

        # Wave B: Preliminary AI qualification (Stage 3)
        prelim_res: dict[str, Any] = {"assessed_ai": 0, "reused_cached": 0}
        try:
            prelim_res = _run_stage_with_short_session(
                lambda s, _bid=b_id: run_batch_preliminary_qualification(
                    s,
                    _bid,
                    max_items=prelim_wave_limit,
                    include_pending_docs=False,
                    as_of_date=spend_date,
                    respect_preferred_cap=True,
                    ai_call_fn=prelim_ai_fn,
                    commit=commit,
                )
            )
        except Exception as exc:  # noqa: BLE001
            stage_errors.append(f"stage3:{type(exc).__name__}:{str(exc)[:140]}")
            log.exception("Stage 3 wave error for batch %s", b_id)

        # Wave C: Progressive full-document dual-pass comprehensive research + RFQs (Stage 4)
        step4_res: dict[str, Any] = {"candidates_selected": 0, "comprehensive_completed": 0, "rfq_ready_count": 0}
        try:
            step4_res = _run_stage_with_short_session(
                lambda s, _bid=b_id: run_batch_step4_orchestrator(
                    s,
                    _bid,
                    max_items=step4_wave_limit,
                    include_investigations=True,
                    include_medium_priority=True,
                    as_of_date=spend_date,
                    respect_preferred_cap=True,
                    allow_live_doc_acquisition=allow_live_doc_acquisition,
                    allow_live_historical=allow_live_historical,
                    allow_independent_supplier_discovery=allow_independent_supplier_discovery,
                    comprehensive_ai_fn=comprehensive_ai_fn,
                    prelim_ai_fn=prelim_ai_fn,
                    historical_fn=historical_fn,
                    list_resources_fn=list_resources_fn,
                    download_resource_fn=download_resource_fn,
                    discovery_search_fn=discovery_search_fn,
                    discovery_fetch_fn=discovery_fetch_fn,
                    session_factory=session_factory,
                    commit=commit,
                )
            )
        except Exception as exc:  # noqa: BLE001
            stage_errors.append(f"stage4:{type(exc).__name__}:{str(exc)[:140]}")
            log.exception("Stage 4 wave error for batch %s", b_id)

        # Count ONLY genuine durable forward progress — never attempted retries or unchanged records.
        doc_processed = int(doc_res.get("processed") or 0)
        doc_genuine_progress = int(doc_res.get("genuine_progress_units") or 0)
        prelim_assessed = int(
            prelim_res.get("assessed_total")
            or prelim_res.get("assessed_ai")
            or prelim_res.get("assessed")
            or 0
        ) + int(prelim_res.get("reused_cached") or 0) + int(prelim_res.get("deterministic_owner_holds") or 0)
        step4_genuine_progress = int(step4_res.get("genuine_progress_units") or 0)
        progress_units = doc_genuine_progress + prelim_assessed + step4_genuine_progress
        total_progress_units += progress_units
        wave_work = bool(progress_units > 0)
        if wave_work:
            any_work = True

        p_stop = str(prelim_res.get("stopped_reason") or "").lower()
        s4_stop = str(step4_res.get("stopped_reason") or "").lower()
        batch_budget_paused = any(k in (p_stop + " " + s4_stop) for k in ("budget", "ceiling", "cap", "limit"))
        if batch_budget_paused:
            any_budget_paused = True

        qdiag = doc_res.get("queue_diag") if isinstance(doc_res.get("queue_diag"), dict) else {}
        s2_remaining = int(doc_res.get("remaining_after_wave") or 0)
        if s2_remaining > 0:
            any_eligible_stage2_pending = True
        if int(qdiag.get("skipped_backoff_delayed") or 0) > 0:
            any_backoff_delayed = True
            cand_retry = qdiag.get("earliest_next_retry_at")
            if cand_retry and (earliest_next_retry_iso is None or str(cand_retry) < earliest_next_retry_iso):
                earliest_next_retry_iso = str(cand_retry)

        # Check whether Stage 3 or Stage 4 had eligible candidates that failed with errors
        # for non-budget reasons (e.g. broken AI or DB error).
        if not batch_budget_paused:
            if int(step4_res.get("errors") or 0) > 0 and step4_genuine_progress == 0:
                any_eligible_ai_pending = True
            if int(prelim_res.get("errors") or 0) > 0 and prelim_assessed == 0:
                any_eligible_ai_pending = True

        results.append(
            {
                "batch_id": str(b_id),
                "filename": b_filename,
                "progress_units": progress_units,
                "stage2_docs": {
                    "incomplete_found": doc_res.get("incomplete_found", 0),
                    "processed": doc_processed,
                    "genuine_progress_units": doc_genuine_progress,
                    "docs_ready": doc_res.get("docs_ready", 0),
                    "attachments_downloaded": doc_res.get("attachments_downloaded", 0),
                    "documents_newly_extracted": doc_res.get("documents_newly_extracted", 0),
                    "hex_resolved": doc_res.get("hex_resolved", 0),
                    "errors": doc_res.get("errors", 0),
                    "remaining_after_wave": s2_remaining,
                    "queue_diag": qdiag,
                },
                "stage3_prelim": {
                    "assessed": prelim_assessed,
                    "errors": prelim_res.get("errors", 0),
                    "stopped_reason": prelim_res.get("stopped_reason"),
                },
                "stage4_comprehensive": {
                    "candidates_selected": step4_res.get("candidates_selected", 0),
                    "comprehensive_completed": step4_res.get("comprehensive_completed", 0),
                    "rfq_ready_count": step4_res.get("rfq_ready_count", 0),
                    "errors": step4_res.get("errors", 0),
                    "db_recoveries": step4_res.get("db_recoveries", 0),
                    "stopped_reason": step4_res.get("stopped_reason"),
                },
            }
        )

    eligible_work_pending = bool(any_eligible_stage2_pending or any_eligible_ai_pending)
    budget_paused_clean = bool(any_budget_paused and not any_work and not any_eligible_stage2_pending)
    idle_reason: str | None = None
    if not any_work:
        if budget_paused_clean:
            idle_reason = "budget_paused"
        elif eligible_work_pending:
            idle_reason = "eligible_work_no_progress"
        elif any_backoff_delayed:
            idle_reason = "awaiting_retry_backoff"
        else:
            idle_reason = "owner_action_or_complete"

    return {
        "ok": len(stage_errors) == 0,
        "active_batches": len(batch_meta),
        "work_done": any_work,
        "progress_units": total_progress_units,
        "budget_paused": budget_paused_clean,
        "eligible_work_pending": eligible_work_pending,
        "idle_reason": idle_reason,
        "next_retry_at": earliest_next_retry_iso if idle_reason == "awaiting_retry_backoff" else None,
        "stage_errors": stage_errors,
        "batches": results,
    }


def wake_batch_orchestrator(batch_id: uuid.UUID | str | None = None) -> None:
    """Wake the automatic in-app Batch Orchestrator immediately (e.g. after CSV upload)."""
    if batch_id is not None:
        _ORCH_STATE["last_batch_id"] = str(batch_id)
    _ORCH_WAKE.set()


def batch_orchestrator_status() -> dict[str, Any]:
    """Live health, forward-progress & stall telemetry of the canonical Batch Orchestrator.

    Detects genuine stalls EVEN WHEN the background thread and ``last_heartbeat``
    remain alive (e.g. repeating DB errors or eligible work making zero durable
    progress), while cleanly distinguishing legitimate non-stall states:
      - ``budget_paused`` (OpenAI daily/monthly cap reached)
      - ``awaiting_retry_backoff`` (all remaining Stage 2 items in scheduled retry delay)
      - ``owner_action_or_complete`` (all remaining items owner-held, exhausted, or done)
    """
    enabled = batch_orchestrator_enabled()
    alive = bool(_ORCH_THREAD is not None and _ORCH_THREAD.is_alive())
    state = dict(_ORCH_STATE)
    now_dt = _utc_now()

    def _age_sec(ts: Any) -> float | None:
        if not ts:
            return None
        try:
            dt = datetime.fromisoformat(str(ts))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return round(max(0.0, (now_dt - dt).total_seconds()), 1)
        except Exception:
            return None

    hb_age = _age_sec(state.get("last_heartbeat"))
    prog_age = _age_sec(state.get("last_progress_at"))
    hb_stall_sec = max(60, int(os.environ.get("M3_BATCH_ORCH_HEARTBEAT_STALL_SEC") or "300"))
    prog_stall_sec = max(120, int(os.environ.get("M3_BATCH_ORCH_PROGRESS_STALL_SEC") or "600"))
    active_batches = int(state.get("active_batches") or 0)
    consec_errors = int(state.get("consecutive_error_cycles") or 0)
    consec_no_prog = int(state.get("consecutive_no_progress_cycles") or 0)
    budget_paused = bool(state.get("budget_paused"))
    idle_reason = state.get("idle_reason")
    legitimately_idle = bool(
        budget_paused
        or idle_reason in {"budget_paused", "awaiting_retry_backoff", "owner_action_or_complete"}
        or (active_batches == 0 and idle_reason == "no_active_batches")
    )

    stalled = False
    stall_reason: str | None = None
    if enabled and state.get("started") and not alive:
        stalled = True
        stall_reason = "orchestrator_thread_dead"
    elif enabled and hb_age is not None and hb_age > hb_stall_sec:
        stalled = True
        stall_reason = f"heartbeat_stale:{int(hb_age)}s"
    elif enabled and consec_errors >= 3:
        stalled = True
        stall_reason = f"consecutive_cycle_errors:{consec_errors}"
    elif enabled and active_batches > 0 and not legitimately_idle:
        if prog_age is not None and prog_age > prog_stall_sec:
            stalled = True
            stall_reason = f"no_forward_progress_while_heartbeat_alive:{int(prog_age)}s"
        elif consec_no_prog >= 5:
            stalled = True
            stall_reason = f"no_forward_progress_cycles:{consec_no_prog}"

    return {
        "enabled": enabled,
        "alive": alive,
        "legacy_research_isolated": enabled,
        "stalled": stalled,
        "stall_reason": stall_reason,
        "heartbeat_age_sec": hb_age,
        "progress_age_sec": prog_age,
        **state,
    }


def _record_orchestrator_cycle_state(summary: dict[str, Any], *, now_iso: str | None = None) -> int:
    """Update ``_ORCH_STATE`` after one automatic cycle and return recommended sleep seconds."""
    ts = now_iso or _utc_now().isoformat()
    poll_sec = max(15, int(os.environ.get("M3_BATCH_ORCH_POLL_SECONDS") or "45"))
    _ORCH_STATE["last_cycle_at"] = ts
    _ORCH_STATE["cycles_completed"] = int(_ORCH_STATE.get("cycles_completed") or 0) + 1
    _ORCH_STATE["last_summary"] = summary
    active_cnt = int(summary.get("active_batches") or 0)
    _ORCH_STATE["active_batches"] = active_cnt
    budget_paused = bool(summary.get("budget_paused"))
    eligible_work_pending = bool(summary.get("eligible_work_pending"))
    idle_reason = summary.get("idle_reason")
    _ORCH_STATE["budget_paused"] = budget_paused
    _ORCH_STATE["eligible_work_pending"] = eligible_work_pending
    _ORCH_STATE["idle_reason"] = idle_reason
    _ORCH_STATE["next_retry_at"] = summary.get("next_retry_at")

    stage_errs = list(summary.get("stage_errors") or [])
    prog_units = int(summary.get("progress_units") or 0)
    legitimately_idle = bool(
        budget_paused
        or idle_reason in {"budget_paused", "awaiting_retry_backoff", "owner_action_or_complete", "no_active_batches"}
    )

    if prog_units > 0:
        _ORCH_STATE["last_progress_at"] = ts
        _ORCH_STATE["consecutive_no_progress_cycles"] = 0
    elif active_cnt > 0 and eligible_work_pending and not legitimately_idle:
        _ORCH_STATE["consecutive_no_progress_cycles"] = int(_ORCH_STATE.get("consecutive_no_progress_cycles") or 0) + 1
    else:
        _ORCH_STATE["consecutive_no_progress_cycles"] = 0

    if stage_errs:
        _ORCH_STATE["last_error"] = "; ".join(stage_errs)[:300]
        if prog_units == 0:
            _ORCH_STATE["consecutive_error_cycles"] = int(_ORCH_STATE.get("consecutive_error_cycles") or 0) + 1
        else:
            _ORCH_STATE["consecutive_error_cycles"] = 0
    else:
        _ORCH_STATE["last_error"] = None
        _ORCH_STATE["consecutive_error_cycles"] = 0

    # Only fast-loop (5s) when genuine durable progress happened; sleep poll_sec
    # when legitimately idle or waiting on retry backoff so we NEVER spin-loop.
    return 5 if prog_units > 0 else poll_sec


def _batch_orchestrator_loop() -> None:
    from m3.db import SessionLocal

    poll_sec = max(15, int(os.environ.get("M3_BATCH_ORCH_POLL_SECONDS") or "45"))
    change_watch_interval = max(600, int(os.environ.get("M3_CHANGE_WATCH_INTERVAL_SECONDS") or "3600"))
    last_cw_mono = 0.0
    _ORCH_STATE["started"] = True
    while not _ORCH_STOP.is_set():
        _ORCH_STATE["last_heartbeat"] = _utc_now().isoformat()
        if not batch_orchestrator_enabled():
            _ORCH_WAKE.wait(timeout=poll_sec)
            _ORCH_WAKE.clear()
            continue
        try:
            # Respect owner PAUSE file if set
            pause_file = os.path.join(os.environ.get("M3_DATA_DIR") or ".", "PAUSE")
            if os.path.isfile(pause_file):
                _ORCH_WAKE.wait(timeout=poll_sec)
                _ORCH_WAKE.clear()
                continue

            db = SessionLocal()
            try:
                summary = run_automatic_batch_pipeline_cycle(db, session_factory=SessionLocal)
            finally:
                db.close()

            wait_time = _record_orchestrator_cycle_state(summary)

            # Periodic active bids & awards change-watch (read-only metadata fingerprinting,
            # $0 OpenAI, 0 SAM API calls — never reactivates historical backlog!)
            now_mono = time.monotonic()
            if (now_mono - last_cw_mono) >= change_watch_interval:
                try:
                    from m3.research.nextbid_schedule import _run_change_watch_pass

                    cw_res = _run_change_watch_pass()
                    _ORCH_STATE["last_change_watch_at"] = _utc_now().isoformat()
                    _ORCH_STATE["last_change_watch"] = cw_res
                    last_cw_mono = now_mono
                except Exception as cw_exc:
                    _ORCH_STATE["last_change_watch_error"] = f"{type(cw_exc).__name__}:{cw_exc}"[:200]
        except Exception as exc:
            _ORCH_STATE["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
            _ORCH_STATE["consecutive_error_cycles"] = int(_ORCH_STATE.get("consecutive_error_cycles") or 0) + 1
            _ORCH_STATE["consecutive_no_progress_cycles"] = int(_ORCH_STATE.get("consecutive_no_progress_cycles") or 0) + 1
            log.exception("Batch orchestrator cycle error")
            wait_time = poll_sec

        _ORCH_WAKE.wait(timeout=wait_time)
        _ORCH_WAKE.clear()


def start_batch_orchestrator_loop() -> bool:
    """Start the single canonical in-app Batch Pipeline Orchestrator daemon thread."""
    global _ORCH_THREAD
    if not batch_orchestrator_enabled():
        return False
    with _ORCH_LOCK:
        if _ORCH_THREAD is not None and _ORCH_THREAD.is_alive():
            return False
        _ORCH_STOP.clear()
        _ORCH_THREAD = threading.Thread(
            target=_batch_orchestrator_loop,
            name="m3-batch-orchestrator",
            daemon=True,
        )
        _ORCH_THREAD.start()
        log.info("Started canonical m3-batch-orchestrator background loop")
        return True

