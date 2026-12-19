"""Option B — Step 3: Preliminary AI Qualification & Progressive Research Prioritization.

Single canonical Step 3 production implementation under ``m3/research/``.
No competing schedulers, no legacy ``auto_pipeline.py`` orchestration, and no
automatic rejection on missing information.

Classifications (exact owner taxonomy):
  - ``HIGH_PRIORITY``
  - ``MEDIUM_PRIORITY``
  - ``LOW_PRIORITY``
  - ``NEEDS_M3_INVESTIGATION``
  - ``HOLD_OWNER_ACTION``
  - ``REJECT_CONFIRMED_DISQUALIFIER``

Every decision records:
  - ``supporting_evidence`` (grounded in metadata and/or extracted attachment contents)
  - ``unresolved_questions`` (explicit unknowns)
  - ``next_research_action`` (concrete next step)

Budget & Idempotency Guarantees:
  - Preferred daily OpenAI ceiling: ``$1.50``
  - Absolute daily OpenAI ceiling: ``$2.00``
  - Monthly OpenAI ceiling: ``$60.00``
  - America/Denver operational spend day
  - Content-fingerprint idempotency (``PreliminaryAssessment.doc_fingerprint`` +
    ``prompt_version``) guarantees zero duplicate paid research across retries,
    daily budget boundaries, and overlapping batches.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import Counter
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import asc, desc, func
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from m3.config import get_settings
from m3.models import (
    Opportunity,
    PackageDocument,
    PreliminaryAssessment,
    ResearchSpendEvent,
    SolicitationPackage,
    UploadBatch,
    UploadBatchItem,
)
from m3.policy.owner_rules import (
    BID_READY_PRETAX_PROFIT_MIN_USD,
    HOLD_KIND_NEEDS_M3_INVESTIGATION,
    HOLD_KIND_NONE,
    HOLD_KIND_OWNER_ACTION,
    MIN_CALENDAR_DAYS_BEFORE_CLOSE,
    OPENAI_ABSOLUTE_DAILY_USD,
    OPENAI_MONTHLY_CEILING_USD,
    OPENAI_PREFERRED_DAILY_USD,
    SAM_KEYED_DAILY_LIMIT,
    _default_business_date,
    calendar_days_remaining,
    classify_piee_reference,
    classify_set_aside,
    is_tangible_food_or_medical_product,
)
from m3.research import documents as doc_extract
from m3.research.batch_intake import (
    STAGE_DEEP_RESEARCH,
    STAGE_DOCS_PENDING,
    STAGE_DOCS_READY,
    STAGE_EXCLUDED,
    STAGE_PRELIM_READY,
    STAGE_QUALIFIED,
    STAGE_REJECTED_CONFIRMED,
)
from m3.research.raw_evidence import merge_raw_evidence_keys

# --- Exact Owner Step 3 Classifications ---------------------------------------
TIER_HIGH_PRIORITY = "HIGH_PRIORITY"
TIER_MEDIUM_PRIORITY = "MEDIUM_PRIORITY"
TIER_LOW_PRIORITY = "LOW_PRIORITY"
TIER_NEEDS_M3_INVESTIGATION = "NEEDS_M3_INVESTIGATION"
TIER_HOLD_OWNER_ACTION = "HOLD_OWNER_ACTION"
TIER_REJECT_CONFIRMED_DISQUALIFIER = "REJECT_CONFIRMED_DISQUALIFIER"

VALID_TIERS = {
    TIER_HIGH_PRIORITY,
    TIER_MEDIUM_PRIORITY,
    TIER_LOW_PRIORITY,
    TIER_NEEDS_M3_INVESTIGATION,
    TIER_HOLD_OWNER_ACTION,
    TIER_REJECT_CONFIRMED_DISQUALIFIER,
}

# Only these objective, evidence-grounded disqualifiers may yield REJECT_CONFIRMED_DISQUALIFIER.
VALID_CONFIRMED_DISQUALIFIERS = {
    "verified_mandatory_origin_inspection",
    "verified_mandatory_fat",
    "verified_prohibited_dealer_license",
    "confirmed_pure_service_or_construction_not_product",
    "confirmed_unheld_restricted_set_aside_only",
    "expired_or_under_4_calendar_days",
}

PROMPT_VERSION = "step3_prelim_v4_20261218"
DEFAULT_PRELIM_MODEL = "gpt-4o-mini"

# Exact token pricing (USD per 1M tokens) for OpenAI spend accounting.
_MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o-mini-2024-07-18": (0.15, 0.60),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "gpt-4o": (2.50, 10.00),
}

_TIER_QUEUE_RANK = {
    TIER_HIGH_PRIORITY: 1,
    TIER_MEDIUM_PRIORITY: 2,
    TIER_NEEDS_M3_INVESTIGATION: 3,
    TIER_LOW_PRIORITY: 4,
    TIER_HOLD_OWNER_ACTION: 8,
    TIER_REJECT_CONFIRMED_DISQUALIFIER: 9,
}

_HIGH_SIGNAL_SNIPPET_RE = re.compile(
    r"(?i)(?:clin\s*\d|quantity|qty\b|unit\s+of\s+issue|firm[\s-]fixed|idiq|indefinite\s+delivery|"
    r"inspection\s+(?:at\s+)?(?:origin|destination)|f\.?o\.?b\.?\s*(?:origin|destination)|"
    r"first\s+article|jcp\b|dd\s*2345|export\s+control|piee\b|authorized\s+(?:reseller|dealer|distributor)|"
    r"dealer\s+license|salient\s+characteristics|brand\s+name|part\s+number|p/n\b|nsn\b|delivery\s+schedule)"
)

_SYSTEM_PROMPT = """You are M3 Supply's Preliminary Federal Procurement Qualification Analyst.
M3 Supply LLC IS A SMALL BUSINESS commercial product reseller (no manufacturing, no warehouse stocking, $0 initial owner cash before government payment via financing or supplier credit).

Evaluate the solicitation metadata and attachment excerpts strictly under M3's 10 locked-in business rules:
1. SET-ASIDE ELIGIBILITY (CRITICAL):
   - M3 Supply LLC IS a Small Business. "Total Small Business Set-Aside (FAR 19.5)" and "Small Business" set-asides ARE ELIGIBLE AND PREFERRED — NEVER a disqualifier!
   - Unrestricted / Full & Open / No Set-Aside federal solicitations are ACCEPTABLE.
   - ONLY exclusive socioeconomic sub-programs that M3 does NOT hold (SDVOSB-only, VOSB-only, 8(a)-only, HUBZone-only, WOSB/EDWOSB-only, ISBEE-only) are unheld restricted set-asides.
2. Minimum 4 calendar days before bid close.
3. Verified mandatory Origin inspection OR First Article Testing (FAT) DISQUALIFIES — ONLY when verified from solicitation context (NEVER bare clause-menu mentions).
4. JCP, DD 2345, export-controlled technical data packages (TDP) -> HOLD_OWNER_ACTION (never reject).
5. Mandatory PIEE submission -> HOLD_OWNER_ACTION until access confirmed (never reject).
6. Normal authorized reseller/distributor requirements are ACCEPTABLE; prohibited special dealer licensing (e.g., motor vehicle dealer license) disqualifies ONLY if verified.
7. Firm, guaranteed purchase quantities are required; IDIQ estimated quantities / ceilings are NOT guaranteed revenue. If quantity or firm guarantee is unclear/missing -> NEEDS_M3_INVESTIGATION (NEVER reject).
8. Standard Bid-Ready profit target is >= $3,000 projected pre-tax profit. Do NOT apply any hard 20% gross margin rule.
9. Contract value is prioritization ONLY; unknown value -> NEEDS_M3_INVESTIGATION, never reject. Preserve Track A (larger financed) and Track B (smaller supplier-credit).
10. Initial contracts require $0 owner cash before government payment (verified later via financing/supplier credit).

CRITICAL CLASSIFICATION RULES:
- IMPORTANT ABOUT PRICING: Federal RFQs almost NEVER state government pricing or budgets (suppliers quote the price). Do NOT downgrade a clear commercial product solicitation with firm quantities to NEEDS_M3_INVESTIGATION solely because no government price/budget is printed! Instead, judge commercial promise from the product type and quantity, list supplier/pricing verification in "unresolved_questions", and classify as HIGH_PRIORITY or MEDIUM_PRIORITY.
- Classify into EXACTLY ONE of:
  - HIGH_PRIORITY (score 80-100): Clear commercial physical product(s) M3 can resell (industrial equipment, hydraulic machinery, jacks, cameras, valves, pumps, hardware, electronics, tactical comms, instruments, tools, drums/packaging, supplies), firm quantities stated in metadata or attachments, strong profit potential (>= $3,000 plausible), no confirmed disqualifier or owner-action blocker.
  - MEDIUM_PRIORITY (score 55-79): Plausible commercial physical product supply opportunity (industrial parts, rebuild kits, wire, racks, benches, controllers, relays, printers, sheeting, assemblies) with good commercial fit, moderate dollar potential, or minor part/quantity/delivery details to verify in deeper research.
  - LOW_PRIORITY (score 20-54): Physical goods with weaker reseller fit for M3 — e.g., perishable food/dairy/bread/meat menus, radiopharmaceuticals/controlled drugs, very low-dollar micro-buys unlikely to approach $3,000 profit, or heavy cold-chain/perishable friction. IMPORTANT: Food, grocery, bakery, dairy, meat, medical supplies, and pharmaceutical products ARE PHYSICAL PRODUCTS, NOT services or construction — NEVER reject them as "confirmed_pure_service_or_construction_not_product"!
  - NEEDS_M3_INVESTIGATION (score 25-75): Missing attachments when scope is genuinely unknown, unreadable/scanned PDFs, unclear IDIQ vs firm guaranteed quantity where no firm quantity is shown, or genuinely ambiguous product vs service mix. MISSING INFORMATION MUST TRIGGER NEEDS_M3_INVESTIGATION, NEVER REJECT.
  - HOLD_OWNER_ACTION (score 0-85): Genuine access restriction (mandatory PIEE-only solicitation login/submission, JCP/DD 2345, export-controlled TDP, explicit controlled SAM access). Informational PIEE/WAWF invoicing references (FAR/DFARS 252.232-7006) are NOT mandatory PIEE submission blockers!
  - REJECT_CONFIRMED_DISQUALIFIER (score 0-10): ONLY when an owner-approved objective disqualifier is EXPLICITLY CONFIRMED in the provided text. When choosing this tier, you MUST set "confirmed_disqualifier" to ONE of these EXACT strings:
    - "confirmed_pure_service_or_construction_not_product" (strictly pure labor, maintenance/repair/testing/calibration service, janitorial, software/IT staffing, construction, training with NO commercial physical product resale — NEVER use this for food, dairy, bread, meat, medical supplies, devices, or pharmaceuticals!)
    - "verified_mandatory_origin_inspection" (Government Source Inspection at Origin verified in context)
    - "verified_mandatory_fat" (mandatory First Article Testing verified in context)
    - "verified_prohibited_dealer_license" (prohibited special dealer license verified in context)
    - "confirmed_unheld_restricted_set_aside_only" (ONLY for exclusive SDVOSB/8(a)/HUBZone/WOSB/ISBEE — NEVER for Total Small Business Set-Aside!)
    - "expired_or_under_4_calendar_days"

Respond ONLY with valid JSON matching this exact schema (use an integer 0-100 for commercial_promise_score matching the tier range above):
{
  "classification": "HIGH_PRIORITY|MEDIUM_PRIORITY|LOW_PRIORITY|NEEDS_M3_INVESTIGATION|HOLD_OWNER_ACTION|REJECT_CONFIRMED_DISQUALIFIER",
  "confidence": 0.85,
  "commercial_promise_score": 72,
  "confirmed_disqualifier": null,
  "supporting_evidence": [
    {"source": "metadata|attachment:<filename>", "fact": "concise factual evidence", "rule_ref": "rule_1..rule_10|scope"}
  ],
  "unresolved_questions": ["specific missing fact to verify"],
  "next_research_action": "deep_research_dual_pass|acquire_or_ocr_attachments|verify_firm_quantity_and_pricing|verify_supplier_and_reseller_terms|owner_confirm_piee_access|owner_confirm_jcp_dd2345|defer_after_high_priority|none_rejected",
  "rule_checks": {
    "is_commercial_product": "yes|no|unclear",
    "firm_guaranteed_quantity": "firm|idiq_or_estimated|unclear",
    "set_aside_status": "small_business_preferred|unrestricted_acceptable|unheld_restricted_confirmed|unclear",
    "origin_inspection_or_fat": "none_detected|verified_mandatory_origin|verified_mandatory_fat|unclear",
    "jcp_or_piee_required": "none_detected|piee_required|jcp_dd2345_required",
    "reseller_or_dealer_license": "standard_or_none|prohibited_dealer_license_verified|unclear",
    "financing_track_hint": "track_a_financed|track_b_supplier_credit|unknown_investigate"
  },
  "rationale": "1-2 sentence concise commercial summary"
}"""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def estimate_tokens_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    in_rate, out_rate = _MODEL_PRICING_PER_1M.get(str(model or "").strip(), (0.15, 0.60))
    return round((max(0, int(input_tokens)) * in_rate + max(0, int(output_tokens)) * out_rate) / 1_000_000.0, 6)


def estimate_conservative_reserve_usd(model: str, prompt_chars: int, max_output_tokens: int = 500) -> float:
    est_in = max(250, int(prompt_chars / 3.5) + 400)
    return max(0.0002, estimate_tokens_cost_usd(model, est_in, max_output_tokens))


def get_openai_spend_snapshot(
    db: Session,
    *,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """Query durable OpenAI spend totals for America/Denver day and month."""
    today = as_of_date or _default_business_date()
    month_start = today.replace(day=1)
    if today.month == 12:
        next_month = today.replace(year=today.year + 1, month=1, day=1)
    else:
        next_month = today.replace(month=today.month + 1, day=1)

    daily_spent = float(
        db.query(func.coalesce(func.sum(ResearchSpendEvent.estimated_cost_usd), 0.0))
        .filter(ResearchSpendEvent.spend_date == today)
        .filter(ResearchSpendEvent.model != "sam_gov_keyed")
        .filter(ResearchSpendEvent.model != "system")
        .filter(ResearchSpendEvent.status.in_(["reserved", "committed"]))
        .scalar()
        or 0.0
    )
    monthly_spent = float(
        db.query(func.coalesce(func.sum(ResearchSpendEvent.estimated_cost_usd), 0.0))
        .filter(ResearchSpendEvent.spend_date >= month_start)
        .filter(ResearchSpendEvent.spend_date < next_month)
        .filter(ResearchSpendEvent.model != "sam_gov_keyed")
        .filter(ResearchSpendEvent.model != "system")
        .filter(ResearchSpendEvent.status.in_(["reserved", "committed"]))
        .scalar()
        or 0.0
    )
    pref = float(OPENAI_PREFERRED_DAILY_USD)
    abs_daily = float(OPENAI_ABSOLUTE_DAILY_USD)
    mo_cap = float(OPENAI_MONTHLY_CEILING_USD)
    return {
        "spend_date": today.isoformat(),
        "daily_spent_usd": round(daily_spent, 6),
        "monthly_spent_usd": round(monthly_spent, 6),
        "preferred_daily_usd": pref,
        "absolute_daily_usd": abs_daily,
        "monthly_ceiling_usd": mo_cap,
        "preferred_remaining_usd": round(max(0.0, pref - daily_spent), 6),
        "absolute_remaining_usd": round(max(0.0, abs_daily - daily_spent), 6),
        "monthly_remaining_usd": round(max(0.0, mo_cap - monthly_spent), 6),
    }


def check_step3_openai_budget(
    db: Session,
    *,
    reserve_usd: float,
    as_of_date: date | None = None,
    respect_preferred_cap: bool = True,
    allow_overflow_to_absolute: bool = False,
) -> tuple[bool, str | None, dict[str, Any]]:
    """Enforce $1.50 preferred daily, $2.00 absolute daily, and $60 monthly ceilings."""
    snap = get_openai_spend_snapshot(db, as_of_date=as_of_date)
    if snap["monthly_spent_usd"] + reserve_usd > snap["monthly_ceiling_usd"]:
        return False, "monthly_ceiling_reached", snap
    if snap["daily_spent_usd"] + reserve_usd > snap["absolute_daily_usd"]:
        return False, "daily_absolute_ceiling_reached", snap
    if respect_preferred_cap and not allow_overflow_to_absolute:
        if snap["daily_spent_usd"] + reserve_usd > snap["preferred_daily_usd"]:
            return False, "daily_preferred_ceiling_reached", snap
    return True, None, snap


def _extract_relevant_text_window(pages: dict[int, str], *, max_chars: int = 2400) -> str:
    """Pull opening context + high-signal procurement excerpts from extracted pages."""
    if not pages:
        return ""
    sorted_pages = sorted(((int(k), str(v or "").strip()) for k, v in pages.items()), key=lambda kv: kv[0])
    chunks: list[str] = []
    used = 0

    # Always include opening of page 1 (covers SF1449/SF18/SOW scope).
    for pno, txt in sorted_pages[:2]:
        if not txt:
            continue
        take = txt[: min(900, max_chars - used)]
        if take:
            chunks.append(f"[p.{pno}] {take}")
            used += len(take) + 10
        if used >= max_chars:
            break

    # Scan remaining pages for high-signal procurement terms (QTY, CLIN, FAT, Origin, JCP, PIEE, IDIQ).
    if used < max_chars:
        for pno, txt in sorted_pages[2:]:
            if not txt:
                continue
            for m in _HIGH_SIGNAL_SNIPPET_RE.finditer(txt):
                start = max(0, m.start() - 120)
                end = min(len(txt), m.end() + 260)
                snip = re.sub(r"\s+", " ", txt[start:end]).strip()
                piece = f"[p.{pno}] ...{snip}..."
                if used + len(piece) > max_chars:
                    break
                chunks.append(piece)
                used += len(piece) + 2
                break  # 1 focused snippet per page to preserve coverage across pages
            if used >= max_chars:
                break

    return "\n".join(chunks)[:max_chars]


def _load_package_docs_for_item(
    db: Session,
    item: UploadBatchItem,
    opp: Opportunity | None,
) -> tuple[SolicitationPackage | None, list[PackageDocument]]:
    pkg: SolicitationPackage | None = None
    if opp is not None:
        pkg = (
            db.query(SolicitationPackage)
            .filter(SolicitationPackage.opportunity_id == opp.id)
            .order_by(desc(SolicitationPackage.updated_at))
            .first()
        )
    if pkg is None and item.external_key:
        pkg = (
            db.query(SolicitationPackage)
            .filter(SolicitationPackage.external_key == item.external_key)
            .order_by(desc(SolicitationPackage.updated_at))
            .first()
        )
    if pkg is None:
        return None, []
    docs = (
        db.query(PackageDocument)
        .filter(PackageDocument.package_id == pkg.id)
        .order_by(desc(PackageDocument.is_amendment), asc(PackageDocument.created_at))
        .all()
    )
    return pkg, docs


def build_preliminary_context(
    db: Session,
    item: UploadBatchItem,
    opp: Opportunity | None,
    *,
    reference_date: date | None = None,
    max_attachment_chars: int = 4200,
) -> dict[str, Any]:
    """Assemble grounded metadata + relevant attachment excerpts + deterministic fingerprint."""
    pkg, docs = _load_package_docs_for_item(db, item, opp)
    days_left = calendar_days_remaining(item.deadline_at, reference_date=reference_date)

    # Order docs: amendments first, then solicitation/spec/Q&A, then other extracted docs.
    def _doc_rank(d: PackageDocument) -> tuple[int, int, str]:
        return (
            0 if d.is_amendment else 1,
            0 if d.document_type in {"solicitation", "specification", "amendment"} else 1,
            str(d.original_filename or ""),
        )

    ordered_docs = sorted(docs, key=_doc_rank)
    attachment_excerpts: list[dict[str, Any]] = []
    access_restricted_docs: list[dict[str, Any]] = []
    failed_or_unextracted_docs: list[dict[str, Any]] = []
    extracted_count = 0
    downloaded_count = 0
    chars_budget = int(max_attachment_chars)

    for d in ordered_docs:
        if d.download_status == "downloaded":
            downloaded_count += 1
        if d.download_status == "access_restricted":
            access_restricted_docs.append(
                {
                    "filename": d.original_filename,
                    "reason": d.failure_reason or "access_restricted",
                    "source_url": d.source_url,
                }
            )
            continue
        if d.download_status in {"failed", "missing"}:
            failed_or_unextracted_docs.append(
                {
                    "filename": d.original_filename,
                    "reason": d.failure_reason or d.download_status,
                }
            )
            continue
        if d.download_status == "downloaded" and d.extraction_status != "extracted":
            failed_or_unextracted_docs.append(
                {
                    "filename": d.original_filename,
                    "reason": d.failure_reason or "extraction_pending_or_ocr_needed",
                }
            )
            continue
        if d.extraction_status == "extracted":
            extracted_count += 1
            if chars_budget > 200:
                snippet = ""
                if d.content_hash:
                    cached = doc_extract.load_extracted_document_cache(
                        d.content_hash, version=doc_extract.EXTRACTION_VERSION
                    )
                    if cached and isinstance(cached.get("pages"), dict):
                        snippet = _extract_relevant_text_window(
                            cached["pages"], max_chars=min(1800, chars_budget)
                        )
                if not snippet and d.extracted_excerpt:
                    snippet = str(d.extracted_excerpt)[: min(1200, chars_budget)]
                if snippet:
                    attachment_excerpts.append(
                        {
                            "filename": d.original_filename,
                            "document_type": d.document_type,
                            "is_amendment": bool(d.is_amendment),
                            "version_label": d.version_label or "Base",
                            "content_hash": d.content_hash,
                            "excerpt": snippet,
                        }
                    )
                    chars_budget -= len(snippet)

    raw = opp.raw_evidence if (opp is not None and isinstance(opp.raw_evidence, dict)) else {}
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    supp = raw.get("supplier_research") if isinstance(raw.get("supplier_research"), dict) else {}

    row_payload = item.row_payload_json if isinstance(item.row_payload_json, dict) else {}
    desc_text = str(
        row_payload.get("description_excerpt")
        or (getattr(opp, "description", None) if opp is not None else "")
        or (raw.get("description") if isinstance(raw, dict) else "")
        or ""
    ).strip()[:1500]
    metadata = {
        "notice_id": item.notice_id or "",
        "solicitation_number": item.solicitation_number or "",
        "title": item.title or "",
        "description_excerpt": desc_text,
        "buyer_name": item.buyer_name or "",
        "sub_tier": row_payload.get("sub_tier_name") or "",
        "notice_type": item.notice_type or "",
        "set_aside": item.set_aside or "",
        "naics": item.naics or "",
        "psc": item.psc or "",
        "pop_country": item.pop_country or "",
        "pop_state": row_payload.get("pop_state") or "",
        "deadline_at": item.deadline_at.date().isoformat() if item.deadline_at else None,
        "calendar_days_remaining": days_left,
        "public_attachment_count_csv": int(item.public_attachment_count or 0),
        "downloaded_docs_count": downloaded_count,
        "extracted_docs_count": extracted_count,
        "access_restricted_docs_count": len(access_restricted_docs),
        "failed_or_unextracted_docs_count": len(failed_or_unextracted_docs),
        "step2_hold_kind": item.hold_kind,
        "step2_hold_reason": item.hold_reason,
        "priority_band": int(item.priority_band or 3),
        "priority_score": int(item.priority_score or 0),
        "has_prior_historical_research": bool(hist),
        "has_prior_supplier_research": bool(supp),
        "has_completed_dual_pass": bool(dual.get("complete")),
    }

    fp_parts = {
        "prompt_version": PROMPT_VERSION,
        "row_fingerprint": item.row_fingerprint or "",
        "external_key": item.external_key or "",
        "hold_kind": item.hold_kind or "",
        "hold_reason": item.hold_reason or "",
        "docs": sorted(
            [
                (
                    str(d.content_hash or ""),
                    str(d.download_status or ""),
                    str(d.extraction_status or ""),
                    bool(d.is_amendment),
                )
                for d in ordered_docs
            ]
        ),
    }
    doc_fingerprint = hashlib.sha256(
        json.dumps(fp_parts, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()

    return {
        "doc_fingerprint": doc_fingerprint,
        "metadata": metadata,
        "attachment_excerpts": attachment_excerpts,
        "access_restricted_docs": access_restricted_docs,
        "failed_or_unextracted_docs": failed_or_unextracted_docs,
        "package_id": str(pkg.id) if pkg is not None else None,
        "dual_pass_complete": bool(dual.get("complete")),
        "dual_pass_summary": dual if dual.get("complete") else None,
    }


def find_reusable_preliminary_assessment(
    db: Session,
    *,
    opportunity_id: uuid.UUID,
    doc_fingerprint: str,
    prompt_version: str = PROMPT_VERSION,
) -> PreliminaryAssessment | None:
    """Return existing PreliminaryAssessment for unchanged solicitation/docs (0 paid duplicate calls)."""
    return (
        db.query(PreliminaryAssessment)
        .filter(PreliminaryAssessment.opportunity_id == opportunity_id)
        .filter(PreliminaryAssessment.doc_fingerprint == doc_fingerprint)
        .filter(PreliminaryAssessment.prompt_version == prompt_version)
        .order_by(desc(PreliminaryAssessment.created_at))
        .first()
    )


def validate_and_enforce_owner_rules(
    raw_payload: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any]:
    """Deterministically enforce M3's 10 business rules on every Step 3 decision.

    Guarantees:
      - Classification is always one of the exact 6 valid tiers.
      - Missing information NEVER produces REJECT_CONFIRMED_DISQUALIFIER.
      - Genuine access restrictions (PIEE-only, JCP/DD2345) always route to HOLD_OWNER_ACTION.
      - Every decision has non-empty supporting_evidence, unresolved_questions list, and next_research_action.
    """
    meta = context["metadata"]
    p = dict(raw_payload or {})
    tier = str(p.get("classification") or "").strip().upper()
    if tier not in VALID_TIERS:
        tier = TIER_NEEDS_M3_INVESTIGATION

    evidence = p.get("supporting_evidence")
    if not isinstance(evidence, list):
        evidence = []
    clean_evidence: list[dict[str, str]] = []
    for e in evidence:
        if isinstance(e, dict) and str(e.get("fact") or "").strip():
            clean_evidence.append(
                {
                    "source": str(e.get("source") or "metadata")[:160],
                    "fact": str(e.get("fact") or "").strip()[:400],
                    "rule_ref": str(e.get("rule_ref") or "scope")[:64],
                }
            )
        elif isinstance(e, str) and e.strip():
            clean_evidence.append({"source": "metadata", "fact": e.strip()[:400], "rule_ref": "scope"})

    unresolved = p.get("unresolved_questions")
    if not isinstance(unresolved, list):
        unresolved = []
    clean_unresolved = [str(q).strip()[:300] for q in unresolved if str(q).strip()]

    rule_checks = p.get("rule_checks") if isinstance(p.get("rule_checks"), dict) else {}
    disq = str(p.get("confirmed_disqualifier") or "").strip().lower() or None
    days_left = meta.get("calendar_days_remaining")

    # Rule 2 hard check: expired or < 4 calendar days -> REJECT_CONFIRMED_DISQUALIFIER.
    if days_left is not None and int(days_left) < int(MIN_CALENDAR_DAYS_BEFORE_CLOSE):
        tier = TIER_REJECT_CONFIRMED_DISQUALIFIER
        disq = "expired_or_under_4_calendar_days"
        clean_evidence.append(
            {
                "source": "metadata",
                "fact": f"Response deadline leaves {days_left} calendar days (< {MIN_CALENDAR_DAYS_BEFORE_CLOSE}-day rule).",
                "rule_ref": "rule_2",
            }
        )

    # Rule 4 & 5: genuine access restrictions (PIEE / JCP / DD 2345 / controlled) -> HOLD_OWNER_ACTION.
    jcp_piee = str(rule_checks.get("jcp_or_piee_required") or "").lower()
    if (
        meta.get("step2_hold_kind") == HOLD_KIND_OWNER_ACTION
        and int(meta.get("extracted_docs_count") or 0) == 0
    ) or jcp_piee in {"piee_required", "jcp_dd2345_required"}:
        if tier != TIER_REJECT_CONFIRMED_DISQUALIFIER:
            tier = TIER_HOLD_OWNER_ACTION
            if jcp_piee == "jcp_dd2345_required" or "jcp" in str(meta.get("step2_hold_reason") or "").lower():
                clean_unresolved.append("Owner action required: confirm JCP / DD 2345 / export-controlled TDP access.")
            else:
                clean_unresolved.append("Owner action required: confirm PIEE portal registration/access.")

    # Critical guardrail: NEVER reject without a confirmed valid disqualifier + evidence,
    # NEVER allow false set-aside rejection on Small Business or Unrestricted notices,
    # and NEVER misclassify tangible food or medical products as pure services/construction!
    if tier == TIER_REJECT_CONFIRMED_DISQUALIFIER:
        sa_info = classify_set_aside(meta.get("set_aside"))
        if disq == "confirmed_unheld_restricted_set_aside_only" and sa_info.get("category") in {
            "small_business_set_aside",
            "unrestricted_federal",
        }:
            tier = TIER_NEEDS_M3_INVESTIGATION
            clean_unresolved.append(
                "AI falsely flagged an eligible Small Business/Unrestricted set-aside — routed to M3 investigation."
            )
            disq = None
        elif disq == "confirmed_pure_service_or_construction_not_product" and is_tangible_food_or_medical_product(
            meta.get("title"),
            meta.get("description_excerpt"),
            str(p.get("rationale") or ""),
        ):
            # Food and medical products are physical goods — NOT services or construction.
            # Apply only owner-approved disqualification rules; route weak-fit food/medical goods to LOW_PRIORITY.
            tier = TIER_LOW_PRIORITY
            disq = None
            rule_checks["is_commercial_product"] = "yes"
            p["commercial_promise_score"] = max(int(p.get("commercial_promise_score") or 0), 25)
            clean_evidence.append(
                {
                    "source": "policy_guardrail",
                    "fact": "Physical food/medical goods are NOT services or construction — reclassified to LOW_PRIORITY under owner rules.",
                    "rule_ref": "scope",
                }
            )
            if not clean_unresolved:
                clean_unresolved.append(
                    "Verify whether specialized food/medical licensing, cold-chain, or reseller fit is commercially viable for M3."
                )
        elif disq not in VALID_CONFIRMED_DISQUALIFIERS or not clean_evidence:
            tier = TIER_NEEDS_M3_INVESTIGATION
            clean_unresolved.append(
                "AI proposed rejection without a verified M3 disqualifier — routed to M3 investigation."
            )
            disq = None

    # Critical guardrail: if no documents were extracted AND solicitation still has public attachments
    # or OCR-needed PDFs, do NOT falsely promote to HIGH_PRIORITY without verifying documents first.
    if (
        tier == TIER_HIGH_PRIORITY
        and int(meta.get("extracted_docs_count") or 0) == 0
        and (
            int(meta.get("public_attachment_count_csv") or 0) > 0
            or int(meta.get("failed_or_unextracted_docs_count") or 0) > 0
        )
    ):
        tier = TIER_NEEDS_M3_INVESTIGATION
        clean_unresolved.append(
            "Public solicitation attachments have not yet been extracted/OCR'd — verify quantities, specs, and clauses."
        )

    if not clean_evidence:
        clean_evidence.append(
            {
                "source": "metadata",
                "fact": (
                    f"Notice {meta.get('notice_id')}: '{meta.get('title', '')[:120]}' "
                    f"(Set-Aside: {meta.get('set_aside') or 'unspecified'}, NAICS: {meta.get('naics') or 'n/a'}, "
                    f"extracted docs: {meta.get('extracted_docs_count', 0)})."
                ),
                "rule_ref": "scope",
            }
        )

    # Ensure sensible next_research_action aligned with final tier.
    next_action = str(p.get("next_research_action") or "").strip()
    if tier == TIER_REJECT_CONFIRMED_DISQUALIFIER:
        next_action = "none_rejected"
    elif tier == TIER_HOLD_OWNER_ACTION:
        reason_str = f"{meta.get('step2_hold_reason') or ''} {jcp_piee}".lower()
        next_action = "owner_confirm_jcp_dd2345" if ("jcp" in reason_str or "2345" in reason_str or "export" in reason_str) else "owner_confirm_piee_access"
    elif tier == TIER_NEEDS_M3_INVESTIGATION:
        if int(meta.get("extracted_docs_count") or 0) == 0 and int(meta.get("public_attachment_count_csv") or 0) > 0:
            next_action = "acquire_or_ocr_attachments"
        elif not next_action or next_action in {"none_rejected", "deep_research_dual_pass"}:
            next_action = "verify_firm_quantity_and_pricing"
    elif tier == TIER_HIGH_PRIORITY:
        next_action = "deep_research_dual_pass"
    elif tier == TIER_MEDIUM_PRIORITY:
        next_action = next_action if next_action in {"deep_research_dual_pass", "verify_firm_quantity_and_pricing", "verify_supplier_and_reseller_terms"} else "verify_firm_quantity_and_pricing"
    else:
        next_action = "defer_after_high_priority"

    try:
        confidence = max(0.0, min(1.0, float(p.get("confidence") if p.get("confidence") is not None else 0.7)))
    except (TypeError, ValueError):
        confidence = 0.7

    try:
        promise = max(0, min(100, int(p.get("commercial_promise_score") or 0)))
    except (TypeError, ValueError):
        promise = 75 if tier == TIER_HIGH_PRIORITY else (55 if tier == TIER_MEDIUM_PRIORITY else 30)

    # Deduplicate unresolved questions preserving order.
    dedup_unresolved = list(dict.fromkeys(clean_unresolved))

    return {
        "classification": tier,
        "confidence": round(confidence, 3),
        "commercial_promise_score": promise,
        "confirmed_disqualifier": disq,
        "supporting_evidence": clean_evidence,
        "unresolved_questions": dedup_unresolved,
        "next_research_action": next_action,
        "rule_checks": rule_checks,
        "rationale": str(p.get("rationale") or "").strip()[:500],
        "profit_floor_reference_usd": float(BID_READY_PRETAX_PROFIT_MIN_USD),
        "hard_gross_margin_enforced": False,
        "complete_doc_review": False,
        "final_qualification": False,
    }


def _call_openai_preliminary(
    *,
    system_prompt: str,
    user_prompt: str,
    model: str,
    max_output_tokens: int = 500,
) -> dict[str, Any]:
    """Direct, low-cost OpenAI JSON call for Step 3 preliminary qualification."""
    from openai import OpenAI

    s = get_settings()
    api_key = (s.openai_api_key or "").strip()
    if not api_key:
        return {"ok": False, "error": "openai_api_key_missing", "input_tokens": 0, "output_tokens": 0}

    client = OpenAI(api_key=api_key, timeout=45.0, max_retries=2)
    resp = client.chat.completions.create(
        model=model,
        response_format={"type": "json_object"},
        temperature=0.1,
        max_tokens=int(max_output_tokens),
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    )
    content = (resp.choices[0].message.content or "").strip()
    usage = getattr(resp, "usage", None)
    in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
    out_tok = int(getattr(usage, "completion_tokens", 0) or 0)
    data = json.loads(content)
    return {
        "ok": True,
        "data": data,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "response_id": getattr(resp, "id", None),
        "model": model,
    }


def _deterministic_owner_hold_payload(context: dict[str, Any]) -> dict[str, Any]:
    """$0.00 deterministic HOLD_OWNER_ACTION when attachments are strictly access-restricted."""
    meta = context["metadata"]
    restricted = context.get("access_restricted_docs") or []
    reason = str(meta.get("step2_hold_reason") or "access_restricted")
    is_jcp = "jcp" in reason.lower() or "2345" in reason.lower() or "export" in reason.lower()
    ev = [
        {
            "source": f"attachment:{d.get('filename') or 'restricted'}",
            "fact": f"Access restricted ({d.get('reason')}) at {d.get('source_url') or 'SAM resource'}.",
            "rule_ref": "rule_4" if is_jcp else "rule_5",
        }
        for d in restricted[:5]
    ]
    if not ev:
        ev.append(
            {
                "source": "metadata",
                "fact": f"Step 2 flagged genuine owner-action access restriction: {reason}.",
                "rule_ref": "rule_4" if is_jcp else "rule_5",
            }
        )
    return validate_and_enforce_owner_rules(
        {
            "classification": TIER_HOLD_OWNER_ACTION,
            "confidence": 0.95,
            "commercial_promise_score": 40,
            "supporting_evidence": ev,
            "unresolved_questions": [
                "Owner confirmation of JCP / DD 2345 access required to retrieve controlled technical data."
                if is_jcp
                else "Owner confirmation of PIEE registration/login required to retrieve solicitation package and submit bid."
            ],
            "next_research_action": "owner_confirm_jcp_dd2345" if is_jcp else "owner_confirm_piee_access",
            "rule_checks": {
                "is_commercial_product": "unclear",
                "firm_guaranteed_quantity": "unclear",
                "set_aside_status": "small_business_preferred" if "small" in str(meta.get("set_aside") or "").lower() else "unclear",
                "origin_inspection_or_fat": "unclear",
                "jcp_or_piee_required": "jcp_dd2345_required" if is_jcp else "piee_required",
                "reseller_or_dealer_license": "unclear",
                "financing_track_hint": "unknown_investigate",
            },
            "rationale": f"Zero public downloadable documents; solicitation requires owner access ({reason}).",
        },
        context,
    )


def _apply_preliminary_result_to_item_and_opp(
    db: Session,
    item: UploadBatchItem,
    opp: Opportunity | None,
    assessment: PreliminaryAssessment,
    payload: dict[str, Any],
    *,
    now: datetime,
    reused: bool,
) -> None:
    tier = payload["classification"]
    if tier == TIER_REJECT_CONFIRMED_DISQUALIFIER:
        item.stage = STAGE_REJECTED_CONFIRMED
        item.hold_kind = HOLD_KIND_NONE
        item.hold_reason = payload.get("confirmed_disqualifier") or "confirmed_disqualifier"
    elif tier == TIER_HOLD_OWNER_ACTION:
        item.stage = STAGE_PRELIM_READY
        item.hold_kind = HOLD_KIND_OWNER_ACTION
        item.hold_reason = payload.get("next_research_action") or "owner_action_required"
    elif tier == TIER_NEEDS_M3_INVESTIGATION:
        item.stage = STAGE_PRELIM_READY
        item.hold_kind = HOLD_KIND_NEEDS_M3_INVESTIGATION
        item.hold_reason = payload.get("next_research_action") or "needs_m3_investigation"
    else:
        item.stage = STAGE_PRELIM_READY
        item.hold_kind = HOLD_KIND_NONE
        item.hold_reason = None

    item.last_progressed_at = now
    ev = dict(item.existing_evidence_json or {})
    ev["preliminary_qualification"] = {
        "assessment_id": str(assessment.id),
        "classification": tier,
        "confidence": payload.get("confidence"),
        "commercial_promise_score": payload.get("commercial_promise_score"),
        "next_research_action": payload.get("next_research_action"),
        "unresolved_questions_count": len(payload.get("unresolved_questions") or []),
        "reused": bool(reused),
        "doc_fingerprint": assessment.doc_fingerprint,
        "model": assessment.model,
        "assessed_at": now.isoformat(),
    }
    item.existing_evidence_json = ev
    flag_modified(item, "existing_evidence_json")
    db.add(item)

    if opp is not None:
        merge_raw_evidence_keys(
            db,
            opp,
            {
                "preliminary_qualification": {
                    "assessment_id": str(assessment.id),
                    "classification": tier,
                    "confidence": payload.get("confidence"),
                    "commercial_promise_score": payload.get("commercial_promise_score"),
                    "next_research_action": payload.get("next_research_action"),
                    "supporting_evidence": (payload.get("supporting_evidence") or [])[:6],
                    "unresolved_questions": (payload.get("unresolved_questions") or [])[:6],
                    "rationale": payload.get("rationale"),
                    "complete_doc_review": False,
                    "final_qualification": False,
                    "assessed_at": now.isoformat(),
                }
            },
        )
        db.add(opp)


def select_next_batch_items_for_prelim(
    db: Session,
    batch_id: uuid.UUID,
    *,
    limit: int = 100,
    include_pending_docs: bool = True,
) -> list[UploadBatchItem]:
    """Select unassessed actionable items in progressive commercial priority order.

    Items with extracted documents (``stage2_docs_ready``) ALWAYS come before
    items still awaiting documents (``stage2_docs_pending``), then ordered by
    ``priority_band ASC``, ``priority_score DESC``, ``deadline_at ASC``.
    """
    allowed_stages = [STAGE_DOCS_READY]
    if include_pending_docs:
        allowed_stages.append(STAGE_DOCS_PENDING)

    candidates = (
        db.query(UploadBatchItem)
        .filter(UploadBatchItem.batch_id == batch_id)
        .filter(UploadBatchItem.stage1_result == "actionable")
        .filter(UploadBatchItem.stage.in_(allowed_stages))
        .order_by(
            asc(UploadBatchItem.priority_band),
            desc(UploadBatchItem.priority_score),
            asc(UploadBatchItem.deadline_at).nullslast(),
            desc(UploadBatchItem.public_attachment_count),
            asc(UploadBatchItem.created_at),
        )
        .all()
    )

    # Prioritize docs_ready before docs_pending while preserving priority ordering within each tier.
    docs_ready = [it for it in candidates if it.stage == STAGE_DOCS_READY]
    docs_pending = [it for it in candidates if it.stage != STAGE_DOCS_READY]
    ordered = docs_ready + docs_pending
    return ordered[: int(limit)]


def run_batch_preliminary_qualification(
    db: Session,
    batch_id: uuid.UUID,
    *,
    max_items: int = 100,
    include_pending_docs: bool = True,
    model: str = DEFAULT_PRELIM_MODEL,
    as_of_date: date | None = None,
    respect_preferred_cap: bool = True,
    allow_overflow_for_urgent_band1: bool = False,
    skip_ai_on_unextracted_owner_holds: bool = True,
    max_workers: int = 1,
    ai_call_fn: Callable[..., dict[str, Any]] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Run bounded Step 3 preliminary AI qualification on a batch.

    - Reuses existing ``PreliminaryAssessment`` rows matching ``doc_fingerprint`` +
      ``prompt_version`` (zero duplicate OpenAI spend across days/retries/batches).
    - Records deterministic $0 ``HOLD_OWNER_ACTION`` for genuine access-restricted
      items that have 0 extracted documents.
    - Enforces $1.50 preferred daily, $2.00 absolute daily, and $60 monthly ceilings
      with clean mid-batch pause and cross-day resumption.
    """
    batch = db.query(UploadBatch).filter(UploadBatch.id == batch_id).first()
    if batch is None:
        return {"ok": False, "error": "batch_not_found", "batch_id": str(batch_id)}

    spend_day = as_of_date or _default_business_date()
    ref_date = batch.reference_date or spend_day
    now_dt = _utc_now()
    call_fn = ai_call_fn or _call_openai_preliminary

    items = select_next_batch_items_for_prelim(
        db,
        batch_id,
        limit=max_items,
        include_pending_docs=include_pending_docs,
    )

    opp_ids = [it.opportunity_id for it in items if it.opportunity_id is not None]
    opps_by_id: dict[uuid.UUID, Opportunity] = {}
    for i in range(0, len(opp_ids), 400):
        chunk = opp_ids[i : i + 400]
        for opp in db.query(Opportunity).filter(Opportunity.id.in_(chunk)).all():
            opps_by_id[opp.id] = opp

    assessed_ai = 0
    reused_cached = 0
    deterministic_owner_holds = 0
    errors = 0
    run_cost_usd = 0.0
    run_input_tokens = 0
    run_output_tokens = 0
    stopped_reason: str | None = None
    tier_counts: Counter[str] = Counter()

    workers = max(1, min(int(max_workers or 1), 16))
    pending_ai_jobs: list[tuple[UploadBatchItem, Opportunity, dict[str, Any], str, str, ResearchSpendEvent]] = []

    def _flush_ai_jobs() -> None:
        nonlocal assessed_ai, errors, run_cost_usd, run_input_tokens, run_output_tokens
        if not pending_ai_jobs:
            return
        # Release any open DB transaction BEFORE external OpenAI calls so Postgres
        # does not sit idle-in-transaction across network latency.
        if commit:
            db.commit()
        results: list[dict[str, Any]]
        if workers == 1 or len(pending_ai_jobs) == 1:
            results = []
            for _, _, _, _, uprompt, _ in pending_ai_jobs:
                try:
                    results.append(
                        call_fn(
                            system_prompt=_SYSTEM_PROMPT,
                            user_prompt=uprompt,
                            model=model,
                            max_output_tokens=500,
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    results.append({"ok": False, "error": f"{type(exc).__name__}:{exc}"})
        else:
            from concurrent.futures import ThreadPoolExecutor

            def _invoke(uprompt: str) -> dict[str, Any]:
                try:
                    return call_fn(
                        system_prompt=_SYSTEM_PROMPT,
                        user_prompt=uprompt,
                        model=model,
                        max_output_tokens=500,
                    )
                except Exception as exc:  # noqa: BLE001
                    return {"ok": False, "error": f"{type(exc).__name__}:{exc}"}

            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(_invoke, [j[4] for j in pending_ai_jobs]))

        for (it_j, opp_j, ctx_j, fp_j, _, spend_ev_j), ai_res in zip(pending_ai_jobs, results):
            if not ai_res or not ai_res.get("ok"):
                spend_ev_j.status = "released"
                spend_ev_j.estimated_cost_usd = 0.0
                spend_ev_j.meta = {
                    **(spend_ev_j.meta or {}),
                    "error": str((ai_res or {}).get("error") or "ai_call_failed")[:240],
                }
                db.add(spend_ev_j)
                errors += 1
                continue

            in_tok = int(ai_res.get("input_tokens") or 0)
            out_tok = int(ai_res.get("output_tokens") or 0)
            actual_cost = estimate_tokens_cost_usd(model, in_tok, out_tok)
            spend_ev_j.status = "committed"
            spend_ev_j.estimated_cost_usd = actual_cost
            spend_ev_j.input_tokens = in_tok
            spend_ev_j.output_tokens = out_tok
            spend_ev_j.response_id = str(ai_res.get("response_id") or "")[:128] or None
            db.add(spend_ev_j)

            payload_j = validate_and_enforce_owner_rules(ai_res.get("data") or {}, ctx_j)
            pa_j = PreliminaryAssessment(
                batch_item_id=it_j.id,
                opportunity_id=opp_j.id,
                doc_fingerprint=fp_j,
                prompt_version=PROMPT_VERSION,
                model=model,
                tier=payload_j["classification"],
                confidence=payload_j["confidence"],
                payload_json=payload_j,
                spend_event_id=spend_ev_j.id,
                complete_doc_review=False,
                final_qualification=False,
            )
            db.add(pa_j)
            db.flush()

            _apply_preliminary_result_to_item_and_opp(
                db, it_j, opp_j, pa_j, payload_j, now=now_dt, reused=False
            )
            assessed_ai += 1
            run_cost_usd += actual_cost
            run_input_tokens += in_tok
            run_output_tokens += out_tok
            tier_counts[payload_j["classification"]] += 1

        pending_ai_jobs.clear()
        if commit:
            db.commit()

    for item in items:
        opp = opps_by_id.get(item.opportunity_id) if item.opportunity_id else None
        if opp is None:
            # Ensure Opportunity exists for FK on PreliminaryAssessment.
            opp = Opportunity(
                external_key=item.external_key,
                solicitation_number=item.solicitation_number,
                title=(item.title or item.solicitation_number or "Untitled")[:500],
                display_title=(item.title or item.solicitation_number or "Untitled")[:500],
                buyer_name=(item.buyer_name or "Federal")[:255],
                source_key="sam_gov",
                deadline_at=item.deadline_at,
                set_aside=(item.set_aside or "")[:64] or None,
                status="saved",
                raw_evidence={"notice_id": item.notice_id},
            )
            db.add(opp)
            db.flush()
            item.opportunity_id = opp.id
            opps_by_id[opp.id] = opp

        ctx = build_preliminary_context(db, item, opp, reference_date=ref_date)
        fp = ctx["doc_fingerprint"]

        # 1) Reuse existing PreliminaryAssessment for identical doc_fingerprint (0 paid duplicate calls).
        existing = find_reusable_preliminary_assessment(
            db, opportunity_id=opp.id, doc_fingerprint=fp, prompt_version=PROMPT_VERSION
        )
        if existing is not None:
            payload = dict(existing.payload_json or {})
            payload.setdefault("classification", existing.tier)
            _apply_preliminary_result_to_item_and_opp(
                db, item, opp, existing, payload, now=now_dt, reused=True
            )
            reused_cached += 1
            tier_counts[existing.tier] += 1
            continue

        # 1b) Reuse existing completed Phase 2 dual-pass evidence ($0.00 OpenAI spend)
        # unless an amendment requires fresh evaluation.
        if ctx.get("dual_pass_complete") and item.import_disposition != "amended":
            dp = ctx.get("dual_pass_summary") or {}
            verdict = str(dp.get("verdict") or dp.get("recommendation") or "").upper()
            if "DISQUAL" in verdict or "REJECT" in verdict:
                dp_tier = TIER_NEEDS_M3_INVESTIGATION
            else:
                dp_tier = TIER_HIGH_PRIORITY
            payload = validate_and_enforce_owner_rules(
                {
                    "classification": dp_tier,
                    "confidence": 0.9,
                    "commercial_promise_score": 85 if dp_tier == TIER_HIGH_PRIORITY else 45,
                    "supporting_evidence": [
                        {
                            "source": "prior_dual_pass",
                            "fact": f"Reused existing completed Phase 2 dual-pass analysis (verdict={verdict or 'recorded'}).",
                            "rule_ref": "scope",
                        }
                    ],
                    "unresolved_questions": [],
                    "next_research_action": "deep_research_dual_pass" if dp_tier == TIER_HIGH_PRIORITY else "verify_firm_quantity_and_pricing",
                    "rationale": "Preserved existing completed dual-pass research without duplicate paid AI calls.",
                },
                ctx,
            )
            pa = PreliminaryAssessment(
                batch_item_id=item.id,
                opportunity_id=opp.id,
                doc_fingerprint=fp,
                prompt_version=PROMPT_VERSION,
                model="reused_dual_pass",
                tier=payload["classification"],
                confidence=payload["confidence"],
                payload_json=payload,
                spend_event_id=None,
                complete_doc_review=True,
                final_qualification=False,
            )
            db.add(pa)
            db.flush()
            _apply_preliminary_result_to_item_and_opp(
                db, item, opp, pa, payload, now=now_dt, reused=True
            )
            reused_cached += 1
            tier_counts[payload["classification"]] += 1
            continue

        # 2) Deterministic $0 HOLD_OWNER_ACTION for pure access-restricted items with 0 extracted docs.
        if (
            skip_ai_on_unextracted_owner_holds
            and item.hold_kind == HOLD_KIND_OWNER_ACTION
            and int(ctx["metadata"].get("extracted_docs_count") or 0) == 0
        ):
            payload = _deterministic_owner_hold_payload(ctx)
            pa = PreliminaryAssessment(
                batch_item_id=item.id,
                opportunity_id=opp.id,
                doc_fingerprint=fp,
                prompt_version=PROMPT_VERSION,
                model="deterministic_access_hold",
                tier=payload["classification"],
                confidence=payload["confidence"],
                payload_json=payload,
                spend_event_id=None,
                complete_doc_review=False,
                final_qualification=False,
            )
            db.add(pa)
            db.flush()
            _apply_preliminary_result_to_item_and_opp(
                db, item, opp, pa, payload, now=now_dt, reused=False
            )
            deterministic_owner_holds += 1
            tier_counts[payload["classification"]] += 1
            continue

        # 3) Build compact grounded prompt & reserve budget strictly under $1.50/$2.00/$60 ceilings.
        user_prompt = json.dumps(
            {
                "metadata": ctx["metadata"],
                "attachment_excerpts": ctx["attachment_excerpts"],
                "access_restricted_docs": ctx["access_restricted_docs"][:5],
                "failed_or_unextracted_docs": ctx["failed_or_unextracted_docs"][:5],
            },
            ensure_ascii=False,
        )
        reserve_usd = estimate_conservative_reserve_usd(model, len(_SYSTEM_PROMPT) + len(user_prompt))
        days_left = ctx["metadata"].get("calendar_days_remaining")
        urgent_band1 = bool(
            allow_overflow_for_urgent_band1
            and int(item.priority_band or 3) == 1
            and days_left is not None
            and int(days_left) <= 7
        )
        ok_budget, why_stop, _ = check_step3_openai_budget(
            db,
            reserve_usd=reserve_usd,
            as_of_date=spend_day,
            respect_preferred_cap=respect_preferred_cap,
            allow_overflow_to_absolute=urgent_band1,
        )
        if not ok_budget:
            _flush_ai_jobs()
            # Re-check after actual committed costs replaced conservative reserves.
            ok_budget, why_stop, _ = check_step3_openai_budget(
                db,
                reserve_usd=reserve_usd,
                as_of_date=spend_day,
                respect_preferred_cap=respect_preferred_cap,
                allow_overflow_to_absolute=urgent_band1,
            )
            if not ok_budget:
                stopped_reason = why_stop
                break

        spend_ev = ResearchSpendEvent(
            spend_date=spend_day,
            batch_id=batch.id,
            objective="step3_prelim_qual",
            model=model,
            status="reserved",
            estimated_cost_usd=reserve_usd,
            meta={
                "batch_item_id": str(item.id),
                "opportunity_id": str(opp.id),
                "notice_id": item.notice_id,
                "doc_fingerprint": fp,
            },
        )
        db.add(spend_ev)
        db.flush()
        pending_ai_jobs.append((item, opp, ctx, fp, user_prompt, spend_ev))

        if len(pending_ai_jobs) >= (1 if workers == 1 else workers * 3):
            _flush_ai_jobs()

    _flush_ai_jobs()

    if commit:
        db.commit()
    else:
        db.flush()

    vis = batch_preliminary_visibility(db, batch_id, as_of_date=spend_day)
    return {
        "ok": True,
        "batch_id": str(batch_id),
        "spend_date": spend_day.isoformat(),
        "assessed_ai": assessed_ai,
        "reused_cached": reused_cached,
        "deterministic_owner_holds": deterministic_owner_holds,
        "errors": errors,
        "run_cost_usd": round(run_cost_usd, 6),
        "run_input_tokens": run_input_tokens,
        "run_output_tokens": run_output_tokens,
        "stopped_reason": stopped_reason,
        "run_tier_counts": dict(tier_counts),
        "visibility": vis,
    }


def query_progressive_research_queue(
    db: Session,
    batch_id: uuid.UUID,
    *,
    limit: int = 50,
    include_tiers: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Return Step 3-prioritized progressive research queue for Step 4 deep research.

    Orders strictly: HIGH_PRIORITY → MEDIUM_PRIORITY → NEEDS_M3_INVESTIGATION → LOW_PRIORITY,
    and within each tier by commercial_promise_score DESC, priority_score DESC, deadline ASC.
    Excludes HOLD_OWNER_ACTION and REJECT_CONFIRMED_DISQUALIFIER by default.
    """
    allowed = include_tiers or {
        TIER_HIGH_PRIORITY,
        TIER_MEDIUM_PRIORITY,
        TIER_NEEDS_M3_INVESTIGATION,
        TIER_LOW_PRIORITY,
    }
    items = (
        db.query(UploadBatchItem)
        .filter(UploadBatchItem.batch_id == batch_id)
        .filter(UploadBatchItem.stage == STAGE_PRELIM_READY)
        .all()
    )
    rows: list[tuple[tuple[int, int, int, str], dict[str, Any]]] = []
    for it in items:
        ev = it.existing_evidence_json if isinstance(it.existing_evidence_json, dict) else {}
        pq = ev.get("preliminary_qualification") if isinstance(ev.get("preliminary_qualification"), dict) else {}
        tier = str(pq.get("classification") or "")
        if tier not in allowed:
            continue
        promise = int(pq.get("commercial_promise_score") or 0)
        dl = it.deadline_at.date().isoformat() if it.deadline_at else "9999-12-31"
        sort_key = (_TIER_QUEUE_RANK.get(tier, 99), -promise, -int(it.priority_score or 0), dl)
        rows.append(
            (
                sort_key,
                {
                    "batch_item_id": str(it.id),
                    "opportunity_id": str(it.opportunity_id) if it.opportunity_id else None,
                    "notice_id": it.notice_id,
                    "title": it.title,
                    "classification": tier,
                    "commercial_promise_score": promise,
                    "confidence": pq.get("confidence"),
                    "next_research_action": pq.get("next_research_action"),
                    "priority_band": it.priority_band,
                    "deadline_at": it.deadline_at.date().isoformat() if it.deadline_at else None,
                },
            )
        )
    rows.sort(key=lambda pair: pair[0])
    return [r for _, r in rows[: int(limit)]]


def batch_preliminary_visibility(
    db: Session,
    batch_id: uuid.UUID,
    *,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """Batch-level Step 3 qualification counts, costs, resumption state, and top candidates."""
    batch = db.query(UploadBatch).filter(UploadBatch.id == batch_id).first()
    if batch is None:
        return {"ok": False, "error": "batch_not_found", "batch_id": str(batch_id)}

    items = db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).all()
    tier_counts: Counter[str] = Counter()
    next_action_counts: Counter[str] = Counter()
    reused_count = 0
    assessed_total = 0
    unassessed_actionable = 0
    excluded_stage1 = 0
    top_high: list[dict[str, Any]] = []

    for it in items:
        if it.stage1_result != "actionable" or it.stage == STAGE_EXCLUDED:
            excluded_stage1 += 1
            continue
        ev = it.existing_evidence_json if isinstance(it.existing_evidence_json, dict) else {}
        pq = ev.get("preliminary_qualification") if isinstance(ev.get("preliminary_qualification"), dict) else None
        if not pq or not pq.get("classification"):
            unassessed_actionable += 1
            continue
        assessed_total += 1
        tier = str(pq["classification"])
        tier_counts[tier] += 1
        next_action_counts[str(pq.get("next_research_action") or "unknown")] += 1
        if pq.get("reused"):
            reused_count += 1
        if tier == TIER_HIGH_PRIORITY:
            top_high.append(
                {
                    "notice_id": it.notice_id,
                    "title": (it.title or "")[:120],
                    "buyer": (it.buyer_name or "")[:80],
                    "deadline_at": it.deadline_at.date().isoformat() if it.deadline_at else None,
                    "commercial_promise_score": int(pq.get("commercial_promise_score") or 0),
                    "confidence": pq.get("confidence"),
                    "next_research_action": pq.get("next_research_action"),
                }
            )

    top_high.sort(key=lambda x: (-x["commercial_promise_score"], x["deadline_at"] or "9999-12-31"))

    batch_openai_cost = float(
        db.query(func.coalesce(func.sum(ResearchSpendEvent.estimated_cost_usd), 0.0))
        .filter(ResearchSpendEvent.batch_id == batch_id)
        .filter(ResearchSpendEvent.objective == "step3_prelim_qual")
        .filter(ResearchSpendEvent.status.in_(["reserved", "committed"]))
        .scalar()
        or 0.0
    )
    batch_openai_calls = int(
        db.query(func.count(ResearchSpendEvent.id))
        .filter(ResearchSpendEvent.batch_id == batch_id)
        .filter(ResearchSpendEvent.objective == "step3_prelim_qual")
        .filter(ResearchSpendEvent.status == "committed")
        .scalar()
        or 0
    )
    batch_input_tokens = int(
        db.query(func.coalesce(func.sum(ResearchSpendEvent.input_tokens), 0))
        .filter(ResearchSpendEvent.batch_id == batch_id)
        .filter(ResearchSpendEvent.objective == "step3_prelim_qual")
        .filter(ResearchSpendEvent.status == "committed")
        .scalar()
        or 0
    )
    batch_output_tokens = int(
        db.query(func.coalesce(func.sum(ResearchSpendEvent.output_tokens), 0))
        .filter(ResearchSpendEvent.batch_id == batch_id)
        .filter(ResearchSpendEvent.objective == "step3_prelim_qual")
        .filter(ResearchSpendEvent.status == "committed")
        .scalar()
        or 0
    )

    budget_snap = get_openai_spend_snapshot(db, as_of_date=as_of_date)

    return {
        "ok": True,
        "batch_id": str(batch.id),
        "filename": batch.filename,
        "total_items": len(items),
        "excluded_stage1": excluded_stage1,
        "actionable_total": assessed_total + unassessed_actionable,
        "assessed_total": assessed_total,
        "unassessed_remaining": unassessed_actionable,
        "reused_assessments": reused_count,
        "classifications": {
            TIER_HIGH_PRIORITY: int(tier_counts.get(TIER_HIGH_PRIORITY, 0)),
            TIER_MEDIUM_PRIORITY: int(tier_counts.get(TIER_MEDIUM_PRIORITY, 0)),
            TIER_LOW_PRIORITY: int(tier_counts.get(TIER_LOW_PRIORITY, 0)),
            TIER_NEEDS_M3_INVESTIGATION: int(tier_counts.get(TIER_NEEDS_M3_INVESTIGATION, 0)),
            TIER_HOLD_OWNER_ACTION: int(tier_counts.get(TIER_HOLD_OWNER_ACTION, 0)),
            TIER_REJECT_CONFIRMED_DISQUALIFIER: int(tier_counts.get(TIER_REJECT_CONFIRMED_DISQUALIFIER, 0)),
        },
        "next_research_actions": dict(next_action_counts),
        "top_high_priority": top_high[:20],
        "openai_usage": {
            "batch_calls": batch_openai_calls,
            "batch_input_tokens": batch_input_tokens,
            "batch_output_tokens": batch_output_tokens,
            "batch_cost_usd": round(batch_openai_cost, 6),
            **budget_snap,
            "sam_keyed_daily_limit": int(SAM_KEYED_DAILY_LIMIT),
        },
    }
