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
import json
import os
import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import asc, desc
from sqlalchemy.orm import Session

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
    evaluate_commercial_qualification,
    is_tangible_food_or_medical_product,
)
from m3.research import documents as doc_extract
from m3.research.batch_documents import (
    STAGE_DOCS_PENDING,
    STAGE_DOCS_READY,
    acquire_documents_for_batch_item,
    sam_keyed_calls_remaining_today,
    sam_keyed_calls_used_today,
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
    filter_suppliers_excluding_prior_winners,
)
from m3.research.historical_multi_angle import run_multi_angle_historical
from m3.research.raw_evidence import merge_raw_evidence_keys
from m3.research.supplier_site_search import search_suppliers_for_lines

STEP4_VERSION = "step4_comp_v1_20261218"
DEFAULT_COMPREHENSIVE_MODEL = os.getenv("M3_STEP4_MODEL") or DEFAULT_PRELIM_MODEL
TARGET_SUPPLIER_COUNT = 2
MAX_INVESTIGATION_PASSES = 2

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
- Amendments supersede base solicitation terms — always note which amendment(s) were reviewed and apply the latest amended quantities, specs, and delivery dates.

CRITICAL OWNER BUSINESS RULES:
- Physical food/dairy/bread/meat/medical supplies/pharmaceuticals are PHYSICAL PRODUCTS (is_tangible_product=true), NOT services or construction.
- Verify mandatory Origin inspection (FAR 52.246-2/52.246-4 Government Source Inspection at Origin) and First Article Testing (FAT) ONLY when actually mandated for this contract in context — NEVER from a bare FAR clause checklist!
- Distinguish genuinely MANDATORY PIEE proposal submission / portal-only solicitation retrieval from informational PIEE/WAWF invoicing clauses (DFARS 252.232-7006 WAWF invoicing is informational, NOT a mandatory PIEE submission hold!).
- Distinguish FIRM GUARANTEED quantities from IDIQ estimated ceilings / min-max ranges (only firm fixed quantities or explicit guaranteed minimums count as firm guaranteed).

Respond ONLY with valid JSON matching this exact schema:
{
  "solicitation_and_amendments_reviewed": true,
  "amendments_noted": ["Base", "Amend 0001"],
  "is_tangible_product": true,
  "confirmed_pure_service_or_construction": false,
  "product_summary": "concise exact commercial product description",
  "line_items": [
    {
      "clin": "0001",
      "description": "exact product description",
      "manufacturer": "OEM name or null",
      "part_number": "exact MPN / model or null",
      "nsn": "13-digit NSN or null",
      "specifications": "key specs/size/material/brand-name-or-equal note",
      "quantity": 100,
      "uom": "EA",
      "firm_guaranteed": true,
      "brand_name_or_equal": "brand_name_only|brand_name_or_equal|open_spec|unclear",
      "authorized_reseller_required": false
    }
  ],
  "quantity_verification": {
    "firm_guaranteed_quantity": true,
    "contract_type": "firm_fixed_price|idiq_with_guaranteed_min|idiq_estimated_only|unclear",
    "total_firm_units": 100,
    "primary_uom": "EA",
    "evidence_quote": "exact short quote from solicitation"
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
    max_total_chars: int = 36000,
) -> dict[str, Any]:
    """Load ALL extracted pages across solicitation + amendment PackageDocuments.

    Amendments are listed first with explicit version headers so amended specs,
    quantities, shipping addresses, and delivery dates take precedence.
    """
    if opp is None:
        return {
            "documents": [],
            "amendments_reviewed": [],
            "extracted_doc_count": 0,
            "total_doc_count": 0,
            "unacquired_public_count": 0,
            "deferred_dibbs_only": False,
            "mandatory_piee_docs": [],
            "informational_piee_docs": [],
            "jcp_docs": [],
            "text_blocks": [],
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
    mandatory_piee_docs: list[str] = []
    informational_piee_docs: list[str] = []
    jcp_docs: list[str] = []
    dibbs_links = 0
    public_files_seen = 0
    unacquired_public = 0
    remaining_chars = int(max_total_chars)

    fp_parts: list[str] = [STEP4_VERSION, str(opp.id)]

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
        if d.download_status != "downloaded" or d.extraction_status != "extracted":
            unacquired_public += 1
            continue

        fp_parts.append(f"{d.content_hash or d.id}:{d.version_label or 'Base'}")
        doc_rec = {
            "id": str(d.id),
            "filename": d.original_filename,
            "document_type": d.document_type,
            "is_amendment": bool(d.is_amendment),
            "version_label": d.version_label or "Base",
            "content_hash": d.content_hash,
            "storage_path": d.storage_path,
            "page_count": (d.meta or {}).get("page_count") if isinstance(d.meta, dict) else None,
        }
        extracted_docs.append(doc_rec)
        if d.is_amendment:
            amendments_reviewed.append(f"{d.version_label or 'Amendment'}: {d.original_filename}")

        full_text = ""
        if d.content_hash:
            cached = doc_extract.load_extracted_document_cache(
                d.content_hash, version=doc_extract.EXTRACTION_VERSION
            )
            if cached and isinstance(cached.get("pages"), dict):
                pages_dict = cached["pages"]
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

        if full_text and remaining_chars > 300:
            take = full_text[:remaining_chars]
            remaining_chars -= len(take)
            text_blocks.append(
                {
                    "filename": d.original_filename,
                    "version_label": d.version_label or "Base",
                    "is_amendment": bool(d.is_amendment),
                    "truncated": len(full_text) > len(take),
                    "text": take,
                }
            )

    deferred_dibbs_only = bool(dibbs_links > 0 and public_files_seen == 0 and len(extracted_docs) == 0)
    doc_fp = hashlib.sha256("|".join(fp_parts).encode("utf-8")).hexdigest()[:32]

    return {
        "documents": extracted_docs,
        "amendments_reviewed": amendments_reviewed,
        "extracted_doc_count": len(extracted_docs),
        "total_doc_count": len(docs),
        "unacquired_public_count": unacquired_public,
        "deferred_dibbs_only": deferred_dibbs_only,
        "mandatory_piee_docs": mandatory_piee_docs,
        "informational_piee_docs": informational_piee_docs,
        "jcp_docs": jcp_docs,
        "text_blocks": text_blocks,
        "doc_fingerprint": doc_fp,
    }


def _call_openai_comprehensive(
    *,
    metadata: dict[str, Any],
    text_blocks: list[dict[str, Any]],
    unresolved_questions: list[str],
    model: str = DEFAULT_COMPREHENSIVE_MODEL,
) -> dict[str, Any]:
    """Single structured OpenAI call for complete solicitation + amendment extraction."""
    from openai import OpenAI

    from m3.config import get_settings

    s = get_settings()
    api_key = (s.openai_api_key or "").strip()
    if not api_key:
        return {"ok": False, "error": "openai_api_key_missing"}

    client = OpenAI(api_key=api_key, timeout=60.0, max_retries=2)

    user_payload = {
        "solicitation_metadata": metadata,
        "prior_unresolved_questions_to_resolve": unresolved_questions[:10],
        "extracted_documents_newest_amendments_first": text_blocks,
    }
    user_content = json.dumps(user_payload, ensure_ascii=False)
    try:
        resp = client.chat.completions.create(
            model=model,
            temperature=0.0,
            max_tokens=1600,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": _STEP4_SYSTEM_PROMPT},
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

    # Compliance & owner-rule guardrails
    comp = r.get("compliance_and_disqualifiers") if isinstance(r.get("compliance_and_disqualifiers"), dict) else {}
    is_tangible = r.get("is_tangible_product")
    confirmed_pure_svc = bool(comp.get("confirmed_pure_service_or_construction") or r.get("confirmed_pure_service_or_construction"))

    # Owner Step 4 Rule 7: Food & medical products are NEVER services or construction!
    if confirmed_pure_svc and is_tangible_food_or_medical_product(
        metadata.get("title"),
        metadata.get("description_excerpt"),
        str(r.get("product_summary") or ""),
    ):
        confirmed_pure_svc = False
        is_tangible = True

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
    mandatory_piee = bool(comp.get("mandatory_piee_submission"))
    if piee_ctx == "informational_wawf_invoicing":
        mandatory_piee = False
    if pkg_info.get("mandatory_piee_docs") and pkg_info.get("extracted_doc_count", 0) == 0:
        mandatory_piee = True
    jcp_required = bool(comp.get("jcp_or_export_controlled")) or bool(pkg_info.get("jcp_docs"))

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
    if not verified_qty_uom and not any("quant" in q.lower() or "uom" in q.lower() for q in unresolved):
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
            "verified_prohibited_dealer_license": bool(comp.get("verified_prohibited_dealer_license")),
            "confirmed_unheld_set_aside": confirmed_unheld_sa,
            "set_aside_verified_text": str(comp.get("set_aside_verified_text") or metadata.get("set_aside") or "").strip() or None,
            "jcp_or_export_controlled": jcp_required,
            "mandatory_piee_submission": mandatory_piee,
            "piee_reference_context": piee_ctx,
            "informational_piee_docs": list(pkg_info.get("informational_piee_docs") or []),
            "evidence_notes": [str(n)[:240] for n in (comp.get("evidence_notes") or []) if str(n or "").strip()],
        },
        "named_oems_or_distributors": named_oems,
        "unresolved_questions": unresolved,
        "confidence": max(0.0, min(1.0, float(r.get("confidence") or 0.7))),
        "reviewed_at": _utc_now().isoformat(),
    }


def _reuse_existing_dual_pass_as_review(
    opp: Opportunity,
    pkg_info: dict[str, Any],
) -> dict[str, Any] | None:
    """Reuse already-completed paid dual_pass OR step4_comprehensive matching doc_fingerprint at $0."""
    raw = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
    existing_s4 = raw.get("step4_comprehensive")
    if (
        isinstance(existing_s4, dict)
        and existing_s4.get("version") == STEP4_VERSION
        and existing_s4.get("doc_fingerprint") == pkg_info.get("doc_fingerprint")
        and existing_s4.get("solicitation_and_amendments_reviewed") is True
    ):
        return {**existing_s4, "reused": True, "reused_source": "step4_comprehensive_cache"}

    dual = raw.get("dual_pass")
    if isinstance(dual, dict) and (dual.get("complete") or dual.get("review_complete")):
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
            # Only reuse dual_pass directly when it already captured line items + shipping ZIP
            # so incomplete legacy dual_pass payloads still get full Step 4 extraction.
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
            norm["reused"] = True
            norm["reused_source"] = "existing_dual_pass"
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
) -> dict[str, Any]:
    """Run/reuse free historical award research + commercial pricing benchmarks."""
    raw = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
    lines = list(review.get("line_items") or [])
    primary_line = lines[0] if lines else {}

    mpn = primary_line.get("part_number") or raw.get("mpn")
    nsn = primary_line.get("nsn") or raw.get("nsn")
    mfr = primary_line.get("manufacturer") or raw.get("manufacturer")
    product_title = review.get("product_summary") or opp.display_title or opp.title or ""

    # 1. Historical award & pricing research (preserve existing evidence!)
    existing_hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    hist_awards: list[dict[str, Any]] = []
    hist_unit_prices: list[float] = []
    hist_award_totals: list[float] = []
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
        hist_awards.append(a)
        mc = str(a.get("match_class") or a.get("match_type") or "").strip().upper()
        rel = str(a.get("relevance") or "").strip().upper()
        is_context_only = (mc in _CONTEXT_ONLY_CLASSES) or (rel in _CONTEXT_ONLY_CLASSES)
        if is_context_only:
            hist_context_only_count += 1
        else:
            hist_exact_match_count += 1

        up = a.get("unit_price") or a.get("verified_unit_price")
        detail = a.get("award_detail") if isinstance(a.get("award_detail"), dict) else {}
        tot = (
            a.get("total_award_value")
            or a.get("award_amount")
            or a.get("Award Amount")
            or a.get("total_amount")
            or a.get("amount")
            or detail.get("total_obligation")
        )
        if up not in (None, ""):
            try:
                if float(up) > 0:
                    hist_unit_prices.append(float(up))
            except Exception:
                pass
        if tot not in (None, ""):
            try:
                v_tot = float(tot)
                if v_tot > 0:
                    if is_context_only:
                        hist_context_award_totals.append(v_tot)
                    else:
                        hist_award_totals.append(v_tot)
            except Exception:
                pass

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
    for ln in lines[:6]:
        part = str(ln.get("part_number") or "").strip()
        if not part or part.lower() in seen_mpns:
            continue
        seen_mpns.add(part.lower())
        for b in load_cached_benchmarks(part):
            if isinstance(b, dict) and b.get("unit_price") not in (None, ""):
                commercial_hits.append(b)
        cat_rows = (
            db.query(CatalogProduct)
            .filter(CatalogProduct.mpn.ilike(f"%{part}%"))
            .limit(8)
            .all()
        )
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
            active_suppliers = (
                db.query(Supplier)
                .filter(Supplier.record_status == "active")
                .limit(20)
                .all()
            )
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
    hist_award_totals.sort()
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
        "historical_unit_prices_usd": hist_unit_prices[:12],
        "historical_median_unit_price_usd": _median(hist_unit_prices),
        "historical_award_totals_usd": hist_award_totals[:12],
        "historical_median_award_total_usd": _median(hist_award_totals),
        "historical_context_award_totals_usd": hist_context_award_totals[:12],
        "commercial_benchmark_count": len(commercial_hits),
        "commercial_benchmarks": commercial_hits[:12],
        "commercial_median_unit_price_usd": _median(comm_unit_prices),
        "prior_award_winners_excluded_from_rfq": sorted(prior_winners) if isinstance(prior_winners, (set, list)) else [],
        "pricing_benchmark_available": bool(hist_unit_prices or comm_unit_prices or hist_award_totals),
    }


def _identify_verified_suppliers(
    db: Session,
    opp: Opportunity,
    review: dict[str, Any],
    pricing: dict[str, Any],
    *,
    target_count: int = TARGET_SUPPLIER_COUNT,
) -> dict[str, Any]:
    """Identify >= 2 legitimate non-prior-winner suppliers with zero contact fabrication."""
    matches = match_suppliers_for_opportunity(db, opp, limit=25)
    winners = set(pricing.get("prior_award_winners_excluded_from_rfq") or [])
    filtered = filter_suppliers_excluding_prior_winners(matches, winners)
    clean_matches = [m for m in (filtered.get("suppliers") or []) if isinstance(m, dict)]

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

    verified_list: list[dict[str, Any]] = []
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

        verified_list.append(
            {
                "supplier_id": sid,
                "name": name,
                "source": "m3_supplier_database",
                "match_score": int(m.get("score") or 0),
                "website": website,
                "catalog_url": catalog_url,
                "contact_name": contact_name,
                "contact_email": email,
                "contact_phone": phone,
                "known_payment_terms": payment_terms_known,
                "has_direct_contact": bool(email or phone or website or catalog_url),
                "contact_lookup_needed": not bool(email or phone),
            }
        )
        # Link DB supplier to opportunity for ops visibility
        if s_obj is not None:
            try:
                link_org_to_opportunity(
                    db,
                    opportunity_id=opp.id,
                    org_id=s_obj.id,
                    link_role="supplier",
                    notes=f"Step 4 matched supplier (score={m.get('score')})",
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
        verified_list.append(
            {
                "supplier_id": None,
                "name": name,
                "source": f"solicitation_named_{_clean_contact_val(o.get('role')) or 'oem'}",
                "match_score": 5,
                "website": oem_web,
                "catalog_url": None,
                "contact_name": None,
                "contact_email": oem_email,
                "contact_phone": oem_phone,
                "known_payment_terms": [],
                "has_direct_contact": bool(oem_email or oem_phone or oem_web),
                "contact_lookup_needed": not bool(oem_email or oem_phone),
            }
        )

    # Sort best DB-matched & direct-contact suppliers first
    verified_list.sort(
        key=lambda x: (
            0 if x["source"] == "m3_supplier_database" else 1,
            0 if x["contact_email"] else 1,
            -(x["match_score"] or 0),
        )
    )

    return {
        "verified_suppliers": verified_list[: max(6, target_count * 2)],
        "verified_supplier_count": len(verified_list),
        "target_supplier_count": int(target_count),
        "meets_target_supplier_count": len(verified_list) >= int(target_count),
        "prior_winners_excluded_count": int(filtered.get("excluded_count") or 0),
    }


def _compute_preliminary_profitability(
    review: dict[str, Any],
    pricing: dict[str, Any],
) -> dict[str, Any]:
    """Preliminary profitability benchmark under Owner Rules 8, 9, 10 (NO hard 20% margin rule!)."""
    qv = review.get("quantity_verification") or {}
    units = qv.get("total_firm_units")
    hist_unit = pricing.get("historical_median_unit_price_usd")
    comm_unit = pricing.get("commercial_median_unit_price_usd")
    hist_total = pricing.get("historical_median_award_total_usd")

    est_revenue: float | None = None
    revenue_basis: str | None = None
    if hist_unit and units:
        est_revenue = round(float(hist_unit) * float(units), 2)
        revenue_basis = "historical_median_unit_price_x_firm_qty"
    elif comm_unit and units:
        # Published retail/distributor benchmark as conservative commercial reference
        est_revenue = round(float(comm_unit) * float(units), 2)
        revenue_basis = "commercial_benchmark_unit_price_x_firm_qty"
    elif hist_total:
        est_revenue = round(float(hist_total), 2)
        revenue_basis = "historical_median_total_award"

    est_supplier_cost: float | None = None
    cost_basis: str | None = None
    if comm_unit and units and hist_unit:
        est_supplier_cost = round(float(comm_unit) * float(units), 2)
        cost_basis = "commercial_published_benchmark_before_reseller_discount"
    elif est_revenue is not None:
        # Conservative preliminary modeling placeholder ONLY labeled clearly as unquoted benchmark
        est_supplier_cost = round(est_revenue * 0.78, 2)
        cost_basis = "preliminary_unquoted_benchmark_placeholder_requires_firm_rfq"

    est_freight: float | None = round(est_revenue * 0.04, 2) if est_revenue is not None else None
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
        "estimated_benchmark_only": True,
        "firm_supplier_quote_required_for_bid_ready": True,
        "estimated_award_revenue_usd": est_revenue,
        "revenue_basis": revenue_basis,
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
        "zero_owner_cash_note": "Verify $0 owner cash before government payment via lender direct-pay (Track A) or Net-30/45/60 supplier credit (Track B) once firm quotes return.",
    }


def _build_supplier_rfq_packets(
    *,
    item: UploadBatchItem,
    opp: Opportunity,
    review: dict[str, Any],
    pkg_info: dict[str, Any],
    supplier_info: dict[str, Any],
) -> dict[str, Any]:
    """Prepare verified supplier RFQ draft packets (STRICTLY DRAFT ONLY — NEVER AUTO-SENT)."""
    ship = review.get("shipping_destination") or {}
    dlv = review.get("delivery_timeline") or {}
    lines = list(review.get("line_items") or [])
    suppliers = list(supplier_info.get("verified_suppliers") or [])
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
    if not lines or not review.get("exact_product_identified"):
        shared_missing.append("exact_specifications_and_part_numbers")
    qv = review.get("quantity_verification") or {}
    if not qv.get("verified_quantity_uom"):
        shared_missing.append("verified_firm_quantities_and_uom")
    if not ship.get("complete_address_found") or not ship.get("zip_code"):
        shared_missing.append("complete_shipping_address_with_zip_code")
    if not dlv.get("verified"):
        shared_missing.append("required_delivery_timeline")
    if len(suppliers) < TARGET_SUPPLIER_COUNT:
        shared_missing.append(
            f"minimum_{TARGET_SUPPLIER_COUNT}_verified_suppliers_found_{len(suppliers)}"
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

    packets: list[dict[str, Any]] = []
    for sup in suppliers[: max(4, TARGET_SUPPLIER_COUNT)]:
        rfq_ref = f"M3-RFQ-{_slug(item.notice_id or opp.solicitation_number or 'OPP')}-{_slug(sup['name'])}"
        packet_missing = list(shared_missing)
        if not sup.get("has_direct_contact"):
            packet_missing.append("supplier_contact_info_missing")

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
                    "website": sup.get("website"),
                    "catalog_url": sup.get("catalog_url"),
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
    scored: list[tuple[tuple[Any, ...], UploadBatchItem, PreliminaryAssessment]] = []
    for it in items:
        if it.opportunity_id is None:
            continue
        pa = latest_pa.get(it.opportunity_id)
        if pa is None or pa.tier not in allowed_tiers:
            continue
        # Respect bounded investigation attempts so unresolvable items do not loop forever
        payload_inv = (it.row_payload_json or {}).get("step4_investigation_passes") or 0
        if it.stage == STAGE4_NEEDS_INVESTIGATION and int(payload_inv) >= MAX_INVESTIGATION_PASSES:
            continue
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
    comprehensive_ai_fn: Callable[..., dict[str, Any]] | None = None,
    prelim_ai_fn: Callable[..., dict[str, Any]] | None = None,
    historical_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    list_resources_fn: Callable[..., dict[str, Any]] | None = None,
    download_resource_fn: Callable[..., dict[str, Any]] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Single-writer Step 4 orchestrator: targeted investigation -> comprehensive
    research -> authoritative 3-stage commercial qualification -> verified RFQ drafts.

    Resumable across daily budget boundaries with zero duplicate paid research and
    zero automatic supplier email sending or bid submission.
    """
    batch = db.query(UploadBatch).filter(UploadBatch.id == batch_id).one_or_none()
    if batch is None:
        return {"ok": False, "error": "batch_not_found"}

    spend_date = as_of_date or _default_business_date()
    candidates = _select_step4_candidates(
        db,
        batch_id,
        limit=max_items,
        include_investigations=include_investigations,
        include_medium_priority=include_medium_priority,
    )

    stats: dict[str, Any] = {
        "ok": True,
        "batch_id": str(batch_id),
        "spend_date": spend_date.isoformat(),
        "candidates_selected": len(candidates),
        "deadline_expired_skipped": 0,
        "deferred_dibbs_routed": 0,
        "investigations_attempted": 0,
        "investigations_resolved_to_comprehensive": 0,
        "comprehensive_completed": 0,
        "comprehensive_reused_zero_cost": 0,
        "rfq_ready_count": 0,
        "rfq_packets_prepared": 0,
        "hold_owner_action_count": 0,
        "disqualified_count": 0,
        "needs_investigation_remaining": 0,
        "run_openai_cost_usd": 0.0,
        "run_openai_input_tokens": 0,
        "run_openai_output_tokens": 0,
        "stopped_reason": None,
        "errors": 0,
    }

    ai_fn = comprehensive_ai_fn or _call_openai_comprehensive

    for item, pa in candidates:
        opp = (
            db.query(Opportunity).filter(Opportunity.id == item.opportunity_id).one_or_none()
            if item.opportunity_id
            else None
        )
        if opp is None:
            continue

        # 1. LIVE DEADLINE RECHECK BEFORE SPENDING ANY API OR OPENAI CALL (Owner Rule 2)
        days_left = calendar_days_remaining(item.deadline_at or opp.due_date, reference_date=spend_date)
        if days_left is not None and days_left < MIN_CALENDAR_DAYS_BEFORE_CLOSE:
            item.stage = STAGE4_DISQUALIFIED
            item.hold_reason = f"deadline_expired_under_{MIN_CALENDAR_DAYS_BEFORE_CLOSE}_days:{days_left}d"
            db.add(item)
            qual = evaluate_commercial_qualification(
                deadline_at=item.deadline_at or opp.due_date,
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
            if commit:
                db.commit()
            continue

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
                continue

            # If public attachments remain unacquired/unextracted, run targeted Step 2 acquisition first!
            needs_docs = (
                pkg_info["extracted_doc_count"] == 0
                or pkg_info["unacquired_public_count"] > 0
                or (int(item.public_attachment_count or 0) > pkg_info["extracted_doc_count"])
            )
            if needs_docs and allow_live_doc_acquisition:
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
                continue

            if (pkg_info["mandatory_piee_docs"] or pkg_info["jcp_docs"]) and pkg_info["extracted_doc_count"] == 0:
                item.stage = STAGE4_HOLD_OWNER_ACTION
                item.hold_reason = "jcp_dd2345_export_controlled" if pkg_info["jcp_docs"] else "piee_mandatory_access_required"
                db.add(item)
                stats["hold_owner_action_count"] += 1
                if commit:
                    db.commit()
                continue

            # If still 0 extracted docs after targeted acquisition, record remaining blocker cleanly
            if pkg_info["extracted_doc_count"] == 0:
                item.stage = STAGE4_NEEDS_INVESTIGATION
                item.hold_reason = "no_extracted_solicitation_documents_available"
                db.add(item)
                stats["needs_investigation_remaining"] += 1
                if commit:
                    db.commit()
                continue

            # We now have extracted documents — if the prior Step 3 assessment ran before docs existed,
            # refresh Step 3 v4 preliminary qualification with the new document evidence!
            if int((pa_payload.get("extracted_docs_count") or 0)) == 0 and item.stage != STAGE_DOCS_READY:
                item.stage = STAGE_DOCS_READY
                db.add(item)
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
                    commit=False,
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
                    break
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

            # If refreshed Step 3 reclassified to REJECT / HOLD / LOW, respect immediately
            if current_tier == TIER_REJECT_CONFIRMED_DISQUALIFIER:
                item.stage = STAGE4_DISQUALIFIED
                item.hold_reason = pa_payload.get("confirmed_disqualifier") or "rejected_in_reassessment"
                db.add(item)
                stats["disqualified_count"] += 1
                if commit:
                    db.commit()
                continue
            if current_tier == TIER_HOLD_OWNER_ACTION:
                item.stage = STAGE4_HOLD_OWNER_ACTION
                item.hold_reason = "owner_action_required_after_doc_review"
                db.add(item)
                stats["hold_owner_action_count"] += 1
                if commit:
                    db.commit()
                continue
            if current_tier == TIER_LOW_PRIORITY:
                item.stage = STAGE4_LOW_PRIORITY_DEFERRED
                item.hold_reason = "low_priority_commercial_fit"
                db.add(item)
                if commit:
                    db.commit()
                continue

            # Otherwise (HIGH, MEDIUM, or NEEDS_M3_INVESTIGATION WITH extracted docs) -> proceed into
            # comprehensive review to resolve the exact unresolved questions!
            stats["investigations_resolved_to_comprehensive"] += 1

        # For HIGH_PRIORITY / MEDIUM_PRIORITY with remaining unacquired public attachments, pull them first
        if (
            current_tier in {TIER_HIGH_PRIORITY, TIER_MEDIUM_PRIORITY}
            and allow_live_doc_acquisition
            and (pkg_info["unacquired_public_count"] > 0 or int(item.public_attachment_count or 0) > pkg_info["extracted_doc_count"])
        ):
            acquire_documents_for_batch_item(
                db,
                item,
                allow_ocr=True,
                list_resources_fn=list_resources_fn,
                download_resource_fn=download_resource_fn,
            )
            pkg_info = _collect_full_package_text(db, opp)

        if pkg_info["extracted_doc_count"] == 0:
            item.stage = STAGE4_NEEDS_INVESTIGATION
            item.hold_reason = "awaiting_extracted_solicitation_documents"
            db.add(item)
            stats["needs_investigation_remaining"] += 1
            if commit:
                db.commit()
            continue

        # 3. COMPLETE SOLICITATION & AMENDMENT REVIEW (Reuse valid paid work at $0!)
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
            # Shared OpenAI budget gate BEFORE calling OpenAI
            est_in = min(14000, max(1200, sum(len(b["text"]) for b in pkg_info["text_blocks"]) // 4 + 900))
            est_cost = estimate_tokens_cost_usd(model, est_in, 1200)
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
                break

            spend_ev = ResearchSpendEvent(
                spend_date=spend_date,
                batch_id=batch_id,
                objective="step4_comprehensive_review",
                model=model,
                status="reserved",
                estimated_cost_usd=est_cost,
                input_tokens=est_in,
                output_tokens=1200,
                meta={"notice_id": item.notice_id, "opportunity_id": str(opp.id), "version": STEP4_VERSION},
            )
            db.add(spend_ev)
            db.flush()

            ai_res = ai_fn(
                metadata=meta,
                text_blocks=pkg_info["text_blocks"],
                unresolved_questions=unresolved_qs,
                model=model,
            )
            if not ai_res.get("ok"):
                spend_ev.status = "released"
                spend_ev.estimated_cost_usd = 0.0
                spend_ev.meta = {**(spend_ev.meta or {}), "release_reason": str(ai_res.get("error") or "step4_ai_error")[:200]}
                db.add(spend_ev)
                stats["errors"] += 1
                if commit:
                    db.commit()
                continue

            in_tok = int(ai_res.get("input_tokens") or 0)
            out_tok = int(ai_res.get("output_tokens") or 0)
            actual_cost = estimate_tokens_cost_usd(model, in_tok, out_tok)
            spend_ev.status = "committed"
            spend_ev.estimated_cost_usd = actual_cost
            spend_ev.input_tokens = in_tok
            spend_ev.output_tokens = out_tok
            spend_ev.response_id = str(ai_res.get("response_id") or "")[:128] or None
            db.add(spend_ev)
            stats["run_openai_cost_usd"] = round(stats["run_openai_cost_usd"] + actual_cost, 6)
            stats["run_openai_input_tokens"] += in_tok
            stats["run_openai_output_tokens"] += out_tok

            review = _normalize_comprehensive_review(
                ai_res.get("data") or {},
                metadata=meta,
                pkg_info=pkg_info,
            )
            review["reused"] = False
            review["openai_cost_usd"] = actual_cost
            review["openai_input_tokens"] = in_tok
            review["openai_output_tokens"] = out_tok

        # 4. HISTORICAL AWARD & COMMERCIAL PRICING RESEARCH (Preserves prior evidence!)
        pricing = _run_historical_and_commercial_pricing(
            db,
            opp,
            review,
            historical_fn=historical_fn,
            allow_live_historical=allow_live_historical,
            allow_live_supplier_site_fetch=allow_live_supplier_site_fetch,
        )

        # 5. MANUFACTURER & SUPPLIER IDENTIFICATION (Target >= 2, excludes prior award winners!)
        supplier_info = _identify_verified_suppliers(
            db,
            opp,
            review,
            pricing,
            target_count=TARGET_SUPPLIER_COUNT,
        )

        # 6. PRELIMINARY PROFITABILITY ANALYSIS (Rule 8/9/10 — NO hard 20% gross margin rule)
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

        qualification = evaluate_commercial_qualification(
            deadline_at=item.deadline_at or opp.due_date,
            reference_date=spend_date,
            set_aside=item.set_aside or opp.set_aside,
            confirmed_unheld_set_aside=bool(comp.get("confirmed_unheld_set_aside")),
            is_tangible_product=bool(review.get("is_tangible_product")),
            confirmed_pure_service_or_construction=bool(review.get("confirmed_pure_service_or_construction")),
            verified_mandatory_origin_inspection=bool(comp.get("verified_mandatory_origin_inspection")),
            verified_mandatory_fat=bool(comp.get("verified_mandatory_fat")),
            verified_prohibited_dealer_license=bool(comp.get("verified_prohibited_dealer_license")),
            mandatory_piee_required=bool(comp.get("mandatory_piee_submission")),
            jcp_or_export_controlled=bool(comp.get("jcp_or_export_controlled")),
            preliminary_tier=current_tier,
            solicitation_and_amendments_reviewed=bool(review.get("solicitation_and_amendments_reviewed")),
            exact_product_identified=bool(review.get("exact_product_identified")),
            firm_guaranteed_quantity=bool(qv.get("firm_guaranteed_quantity")),
            verified_quantity_uom=bool(qv.get("verified_quantity_uom")),
            shipping_address_complete=bool(ship.get("complete_address_found")),
            shipping_zip_code=ship.get("zip_code"),
            delivery_timeline_verified=bool(dlv.get("verified")),
            pricing_benchmark_available=bool(pricing.get("pricing_benchmark_available")),
            estimated_pretax_profit_usd=profit.get("estimated_pretax_profit_usd"),
            verified_supplier_count=int(supplier_info.get("verified_supplier_count") or 0),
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
                "historical_median_unit_price_usd": pricing["historical_median_unit_price_usd"],
                "historical_median_award_total_usd": pricing["historical_median_award_total_usd"],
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

        merge_raw_evidence_keys(db, opp, updates)

        overall = qualification["overall_status"]
        if overall == "disqualified":
            item.stage = STAGE4_DISQUALIFIED
            item.hold_reason = ";".join(qualification["disqualifiers"])[:240]
            stats["disqualified_count"] += 1
        elif overall == "hold_owner_action":
            item.stage = STAGE4_HOLD_OWNER_ACTION
            item.hold_reason = ";".join(qualification["owner_holds"])[:240]
            stats["hold_owner_action_count"] += 1
        elif overall == "rfq_ready":
            item.stage = STAGE4_RFQ_READY
            item.hold_reason = None
            stats["rfq_ready_count"] += 1
        else:
            item.stage = STAGE4_NEEDS_INVESTIGATION
            rfq_missing = qualification["stages"][QUAL_STAGE_RFQ_READINESS]["missing_requirements"]
            item.hold_reason = (";".join(rfq_missing[:3]) or "missing_rfq_evidence")[:240]
            stats["needs_investigation_remaining"] += 1

        db.add(item)
        stats["comprehensive_completed"] += 1
        stats["rfq_packets_prepared"] += int(rfq_bundle.get("packets_prepared") or 0)

        if commit:
            db.commit()

    stats["visibility"] = batch_step4_visibility(db, batch_id, as_of_date=spend_date)
    return stats


def batch_step4_visibility(
    db: Session,
    batch_id: uuid.UUID,
    *,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """Comprehensive Step 4 batch report: completions, 3-stage qualification,
    verified supplier matches, RFQ-ready opportunities, pricing evidence, costs & blockers.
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
    rfq_ready_list: list[dict[str, Any]] = []
    qualified_commercial_list: list[dict[str, Any]] = []
    total_verified_suppliers = 0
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

        if comp and comp.get("solicitation_and_amendments_reviewed"):
            comprehensive_done += 1
        if int(prc.get("historical_award_count") or 0) > 0:
            with_historical_pricing += 1
        if int(prc.get("commercial_benchmark_count") or 0) > 0:
            with_commercial_pricing += 1
        total_verified_suppliers += int(sup.get("verified_supplier_count") or 0)
        total_rfq_packets += int(rfq.get("packets_prepared") or 0)
        total_complete_rfq_packets += int(rfq.get("complete_packets_count") or 0)

        if qual:
            rfq_stage = (qual.get("stages") or {}).get(QUAL_STAGE_RFQ_READINESS) or {}
            for m in (rfq_stage.get("missing_requirements") or []):
                blocker_counts[m] = blocker_counts.get(m, 0) + 1
            for h in (qual.get("owner_holds") or []):
                blocker_counts[f"owner_hold:{h}"] = blocker_counts.get(f"owner_hold:{h}", 0) + 1

            summary_row = {
                "notice_id": it.notice_id,
                "solicitation_number": it.solicitation_number or (opp.solicitation_number if opp else None),
                "title": (opp.title if opp else None),
                "buyer": (opp.buyer_name if opp else None),
                "deadline_at": it.deadline_at.date().isoformat() if it.deadline_at else None,
                "overall_status": qual.get("overall_status"),
                "rfq_ready": bool(rfq_stage.get("rfq_ready")),
                "bid_ready": bool(((qual.get("stages") or {}).get(QUAL_STAGE_FINAL_BID_READINESS) or {}).get("bid_ready")),
                "shipping_zip": (comp.get("shipping_destination") or {}).get("zip_code") if comp else None,
                "firm_qty": (comp.get("quantity_verification") or {}).get("total_firm_units") if comp else None,
                "uom": (comp.get("quantity_verification") or {}).get("primary_uom") if comp else None,
                "verified_supplier_count": int(sup.get("verified_supplier_count") or 0),
                "rfq_packets_prepared": int(rfq.get("packets_prepared") or 0),
                "estimated_award_revenue_usd": prf.get("estimated_award_revenue_usd"),
                "estimated_pretax_profit_usd": prf.get("estimated_pretax_profit_usd"),
                "historical_award_count": int(prc.get("historical_award_count") or 0),
                "commercial_benchmark_count": int(prc.get("commercial_benchmark_count") or 0),
                "missing_for_rfq": list(rfq_stage.get("missing_requirements") or []),
            }
            if qual.get("overall_status") not in {"disqualified", "hold_owner_action"} and comp and comp.get("is_tangible_product"):
                qualified_commercial_list.append(summary_row)
            if rfq_stage.get("rfq_ready"):
                rfq_ready_list.append(summary_row)
        elif it.hold_reason:
            blocker_counts[it.hold_reason] = blocker_counts.get(it.hold_reason, 0) + 1

    spend_snap = get_openai_spend_snapshot(db, as_of_date=spend_date)

    return {
        "ok": True,
        "batch_id": str(batch_id),
        "filename": batch.filename,
        "policy_version": "owner_rules_consolidated_v1_20261218",
        "auto_send_disabled": True,
        "actionable_total": len(actionable),
        "comprehensive_research_completed": comprehensive_done,
        "qualified_commercial_count": len(qualified_commercial_list),
        "rfq_ready_count": len(rfq_ready_list),
        "verified_supplier_matches_total": total_verified_suppliers,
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
