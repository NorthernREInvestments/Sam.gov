"""Option B — Step 2: Automatic Attachment Acquisition & Phase 2 Extraction.

Single canonical Step 2 production implementation under ``m3/research/``.
No new schedulers, no legacy ``auto_pipeline.py`` coupling, no bulk historical
mirrors.

Responsibilities:
1. Priority selection of actionable ``UploadBatchItem`` rows (Band 1 → 2 → 3,
   priority_score DESC, nearest valid deadline first).
2. Cross-batch coordination so overlapping active batches never independently
   re-download or re-extract the same unchanged solicitation.
3. Free-first SAM 32-hex notice identifier resolution (stored/cached → free GSA
   public daily Contract Opportunities stream → strictly budget-capped keyed
   SAM API fallback ≤ 100 calls/day).
4. Automatic public solicitation attachment & amendment acquisition, reusing
   existing valid downloaded documents and preserving exact provenance
   (``source_url``, ``content_hash``, ``is_amendment``, ``version_label``,
   ``retrieved_at``).
5. Phase 2 cached document extraction via ``extract_document_pages_cached``
   (reuses SHA-256 + ``EXTRACTION_VERSION`` cache; never re-extracts unchanged
   bytes).
6. Strict separation of genuine access restrictions (401/403, JCP/DD 2345,
   export-controlled TDP, PIEE/controlled login → ``hold_owner_action``,
   zero auto-retries) from resolvable missing info (``needs_m3_investigation``,
   bounded retries ≤ 3 with exponential backoff).
7. Preservation of all historical Opportunity evidence via
   ``merge_raw_evidence_keys`` and batch-level visibility reporting.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import asc, desc, func
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from m3.config import get_settings
from m3.models import (
    Opportunity,
    PackageDocument,
    ResearchSpendEvent,
    SolicitationPackage,
    UploadBatch,
    UploadBatchItem,
)
from m3.policy.owner_rules import (
    HOLD_KIND_NEEDS_M3_INVESTIGATION,
    HOLD_KIND_NONE,
    HOLD_KIND_OWNER_ACTION,
    MAX_DOC_ACQUISITION_RETRIES,
    OPENAI_ABSOLUTE_DAILY_USD,
    OPENAI_MONTHLY_CEILING_USD,
    OPENAI_PREFERRED_DAILY_USD,
    SAM_KEYED_DAILY_LIMIT,
    classify_piee_reference,
)
from m3.research import documents as doc_extract
from m3.research import notice_resolve
from m3.research import sam_budget
from m3.research import sam_documents
from m3.research.batch_intake import (
    STAGE_DEEP_RESEARCH,
    STAGE_DOCS_PENDING,
    STAGE_DOCS_READY,
    STAGE_EXCLUDED,
    STAGE_PRELIM_READY,
    STAGE_QUALIFIED,
)
from m3.research.raw_evidence import merge_raw_evidence_keys

_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_RETRY_BACKOFF_MINUTES = (5, 20, 60)
_INFLIGHT_LEASE_MINUTES = 15

# Amendment / modification provenance detection patterns.
_AMENDMENT_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9])amend(?:ment)?(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])modification(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])mod[\s#._-]*[a-z]?\d+(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])sf[\s_-]?30(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])addend(?:um|a)(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])q\s*&\s*a(?![A-Za-z0-9])|"
    r"questions?\s+and\s+answers?|"
    r"(?<![A-Za-z0-9])[ap]\d{4}(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])rev(?:ision)?[\s_-]*\d+(?![A-Za-z0-9]))"
)
_AMEND_VER_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9])(amend(?:ment)?|modification|mod|rev(?:ision)?|addend(?:um)?|sf[\s_-]?30)"
    r"[\s#._-]*([A-Z]?\d{1,4})(?![A-Za-z0-9])|(?<![A-Za-z0-9])([AP]\d{4})(?![A-Za-z0-9]))"
)

# Genuine access-restriction signals (non-PIEE) -> hold_owner_action (NEVER auto-retried).
# PIEE references are evaluated via classify_piee_reference() to separate genuinely
# mandatory PIEE restrictions from informational/invoicing (WAWF) PIEE links.
_OWNER_ACCESS_RESTRICTED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "jcp_dd2345_export_controlled",
        re.compile(
            r"(?i)(?<![A-Za-z0-9])(?:jcp|dd[\s_-]*2345|dd2345|export[\s_-]*control(?:led)?|itar|ear(?![A-Za-z0-9])|"
            r"distribution[\s_-]+[cdeftx](?![A-Za-z0-9])|restricted[\s_-]+technical[\s_-]+data|"
            r"controlled[\s_-]+technical[\s_-]+data|tdp[\s_-]+restricted|cui[\s_-]+restricted)"
        ),
    ),
    (
        "controlled_sam_access_required",
        re.compile(
            r"(?i)(?:explicit[\s_-]+access|request[\s_-]+access|controlled[\s_-]+unclassified|"
            r"access[\s_-]+level\s*[:=]\s*(?:controlled|restricted|private)|"
            r"authorized[\s_-]+users[\s_-]+only|login[\s_-]+required|cac[\s_-]+required)"
        ),
    ),
)

_DIBBS_LINK_RE = re.compile(r"(?i)dibbs\.bsm\.dla\.mil")

_PROCESSED_OR_LATER_STAGES = {
    STAGE_DOCS_READY,
    STAGE_PRELIM_READY,
    STAGE_DEEP_RESEARCH,
    STAGE_QUALIFIED,
    "rejected_confirmed",
    "stage4_rfq_ready",
    "stage4_disqualified",
    "stage4_hold_owner_action",
    "stage4_needs_investigation",
    "stage4_deferred_dibbs",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _norm_sol(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]+", "", str(value or "").upper())


def _url_hash(url: str) -> str:
    return hashlib.sha256(str(url or "").strip().encode("utf-8")).hexdigest()


def effective_sam_keyed_daily_cap() -> int:
    """Enforce owner's 100 keyed SAM calls/day ceiling strictly."""
    configured = int(sam_budget.search_daily_budget() or 0)
    if configured <= 0:
        return int(SAM_KEYED_DAILY_LIMIT)
    return min(configured, int(SAM_KEYED_DAILY_LIMIT))


def sam_keyed_calls_used_today() -> int:
    return int(sam_budget.used_today(sam_budget.KIND_SEARCH) or 0)


def sam_keyed_calls_remaining_today() -> int:
    cap = effective_sam_keyed_daily_cap()
    return max(0, cap - sam_keyed_calls_used_today())


def detect_amendment_provenance(
    filename: str = "",
    title: str = "",
    description: str = "",
    resource_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract deterministic amendment & version provenance from attachment metadata."""
    meta = resource_meta if isinstance(resource_meta, dict) else {}
    combined = " ".join(
        str(x or "")
        for x in (
            filename,
            title,
            description,
            meta.get("name"),
            meta.get("title"),
            meta.get("type"),
            meta.get("description"),
        )
    ).strip()

    is_amend = bool(_AMENDMENT_RE.search(combined))
    version_label = "Base"
    m = _AMEND_VER_RE.search(combined)
    if m:
        if m.group(3):
            version_label = f"Mod {m.group(3).upper()}"
        else:
            prefix = (m.group(1) or "Amend").strip().lower()
            num = (m.group(2) or "").strip().upper()
            if prefix.startswith("mod"):
                version_label = f"Mod {num}"
            elif prefix.startswith("rev"):
                version_label = f"Rev {num}"
            elif prefix.startswith("addend"):
                version_label = f"Addendum {num}"
            elif prefix.startswith("sf"):
                version_label = f"SF30 {num}"
            else:
                version_label = f"Amend {num}"
        is_amend = True
    elif is_amend:
        if re.search(r"(?i)q\s*&\s*a|questions?\s+and\s+answers?", combined):
            version_label = "Q&A"
        else:
            version_label = "Amendment"

    doc_type = "amendment" if is_amend else "attachment"
    if re.search(r"(?i)(?<![A-Za-z0-9])(?:sf[\s_-]?1449|solicitation|rfq|rfp|ifb)(?![A-Za-z0-9])", combined) and not is_amend:
        doc_type = "solicitation"
    elif re.search(r"(?i)(?<![A-Za-z0-9])(?:drawing|dwg|spec(?:ification)?|sow|pws|statement[\s_-]+of[\s_-]+work)(?![A-Za-z0-9])", combined):
        doc_type = "specification" if not is_amend else "amendment"

    return {
        "is_amendment": is_amend,
        "version_label": version_label[:64],
        "document_type": doc_type,
    }


def classify_resource_access(
    resource_meta: dict[str, Any] | None = None,
    *,
    status_code: int | None = None,
    error_text: str | None = None,
    has_public_solicitation_docs: bool = False,
) -> dict[str, Any]:
    """Distinguish genuine access restrictions from resolvable/transient failures.

    Returns:
      - ``accessible``: True when public & downloadable.
      - ``hold_kind``: ``hold_owner_action`` for genuine access restrictions,
        ``needs_m3_investigation`` for transient/resolvable issues, ``none`` if ok.
      - ``retryable``: False for genuine access restrictions (never retried),
        True for transient network/429/5xx/missing-info issues.
      - ``reason``: machine-readable classification string.
    """
    meta = resource_meta if isinstance(resource_meta, dict) else {}
    # Native SAM v3 boolean restriction flags.
    if str(meta.get("exportControlled") or "").strip().lower() in {"1", "true", "yes"}:
        return {
            "accessible": False,
            "genuine_restriction": True,
            "hold_kind": HOLD_KIND_OWNER_ACTION,
            "retryable": False,
            "reason": "jcp_dd2345_export_controlled",
        }
    if str(meta.get("explicitAccess") or "").strip().lower() in {"1", "true", "yes"}:
        return {
            "accessible": False,
            "genuine_restriction": True,
            "hold_kind": HOLD_KIND_OWNER_ACTION,
            "retryable": False,
            "reason": "controlled_sam_explicit_access_required",
        }

    access_level = str(meta.get("accessLevel") or meta.get("access_level") or "").strip().lower()
    if access_level and access_level not in {"public", "unrestricted", "open"}:
        return {
            "accessible": False,
            "genuine_restriction": True,
            "hold_kind": HOLD_KIND_OWNER_ACTION,
            "retryable": False,
            "reason": f"access_restricted_level:{access_level}",
        }

    if status_code in {401, 403}:
        return {
            "accessible": False,
            "genuine_restriction": True,
            "hold_kind": HOLD_KIND_OWNER_ACTION,
            "retryable": False,
            "reason": f"access_restricted_http_{status_code}",
        }

    text_blob = " ".join(
        str(x or "")
        for x in (
            meta.get("name"),
            meta.get("title"),
            meta.get("description"),
            meta.get("url"),
            meta.get("uri"),
            meta.get("accessLevel"),
            error_text,
        )
    )
    for reason_code, rx in _OWNER_ACCESS_RESTRICTED_PATTERNS:
        if rx.search(text_blob):
            return {
                "accessible": False,
                "genuine_restriction": True,
                "hold_kind": HOLD_KIND_OWNER_ACTION,
                "retryable": False,
                "reason": reason_code,
            }

    # Distinguish genuinely mandatory PIEE restrictions from informational PIEE/WAWF links.
    piee_cls = classify_piee_reference(
        text_blob,
        has_public_solicitation_docs=has_public_solicitation_docs,
    )
    if piee_cls["mentioned"]:
        if piee_cls["mandatory"]:
            return {
                "accessible": False,
                "genuine_restriction": True,
                "hold_kind": HOLD_KIND_OWNER_ACTION,
                "retryable": False,
                "reason": piee_cls["reason"],
            }
        return {
            "accessible": False,
            "genuine_restriction": False,
            "external_link": True,
            "informational_piee": True,
            "hold_kind": HOLD_KIND_NONE,
            "retryable": False,
            "reason": piee_cls["reason"],
        }

    # External links (non-file URLs on SAM v3) are not downloadable SAM file blobs.
    res_type = str(meta.get("type") or "").strip().lower()
    if res_type == "link":
        is_dibbs = bool(_DIBBS_LINK_RE.search(text_blob))
        return {
            "accessible": False,
            "genuine_restriction": False,
            "external_link": True,
            "deferred_dibbs": is_dibbs,
            "hold_kind": HOLD_KIND_NEEDS_M3_INVESTIGATION,
            "retryable": False,
            "reason": "external_link_dibbs_deferred" if is_dibbs else "external_link_not_sam_file",
        }

    if status_code == 404:
        return {
            "accessible": False,
            "genuine_restriction": False,
            "hold_kind": HOLD_KIND_NEEDS_M3_INVESTIGATION,
            "retryable": True,
            "reason": "resource_not_found_404",
        }
    if status_code == 429 or (status_code is not None and status_code >= 500):
        return {
            "accessible": False,
            "genuine_restriction": False,
            "hold_kind": HOLD_KIND_NEEDS_M3_INVESTIGATION,
            "retryable": True,
            "reason": f"transient_http_{status_code}",
        }
    if error_text:
        err_l = str(error_text).lower()
        if "access_restricted" in err_l or "systemic_auth" in err_l or "forbidden" in err_l:
            return {
                "accessible": False,
                "genuine_restriction": True,
                "hold_kind": HOLD_KIND_OWNER_ACTION,
                "retryable": False,
                "reason": f"access_restricted:{str(error_text)[:80]}",
            }
        return {
            "accessible": False,
            "genuine_restriction": False,
            "hold_kind": HOLD_KIND_NEEDS_M3_INVESTIGATION,
            "retryable": True,
            "reason": f"transient_error:{str(error_text)[:80]}",
        }

    return {
        "accessible": True,
        "genuine_restriction": False,
        "hold_kind": HOLD_KIND_NONE,
        "retryable": False,
        "reason": "public_downloadable",
    }


def _extract_hex_from_item_or_opp(item: UploadBatchItem, opp: Opportunity | None) -> str | None:
    if opp is not None:
        hx = notice_resolve.extract_hex_from_opportunity(opp)
        if hx:
            return hx
        url = str(getattr(opp, "official_url", "") or "")
        m = re.search(r"/opp/([0-9a-fA-F]{32})", url)
        if m:
            return m.group(1).lower()
    for cand in (item.notice_id, item.solicitation_number):
        hx = notice_resolve.normalize_hex_notice_id(cand)
        if hx:
            return hx
    ev = item.existing_evidence_json if isinstance(item.existing_evidence_json, dict) else {}
    hx = notice_resolve.normalize_hex_notice_id(ev.get("sam_notice_hex"))
    if hx:
        return hx
    return None


def _persist_hex_safely(
    db: Session,
    item: UploadBatchItem,
    opp: Opportunity | None,
    hex_id: str,
    *,
    source: str,
) -> None:
    hx = notice_resolve.normalize_hex_notice_id(hex_id)
    if not hx:
        return
    if opp is not None:
        merge_raw_evidence_keys(
            db,
            opp,
            {
                "sam_hex_notice_id": hx,
                "sam_notice_hex": hx,
                "sam_notice_id": hx,
                "notice_id": hx,
                "sam_hex_resolved_source": source,
                "sam_hex_resolved_at": _utc_now().isoformat(),
            },
        )
        if not opp.official_url:
            opp.official_url = f"https://sam.gov/opp/{hx}/view"
        db.add(opp)
    ev = dict(item.existing_evidence_json or {})
    ev["sam_notice_hex"] = hx
    ev["sam_hex_resolved_source"] = source
    item.existing_evidence_json = ev
    flag_modified(item, "existing_evidence_json")
    db.add(item)


def _record_sam_spend_event(
    db: Session,
    *,
    batch_id: uuid.UUID,
    opportunity_id: uuid.UUID | None,
    operation: str,
    status: str = "committed",
    meta: dict[str, Any] | None = None,
) -> None:
    from m3.policy.owner_rules import _default_business_date

    ev = ResearchSpendEvent(
        spend_date=_default_business_date(),
        batch_id=batch_id,
        objective=f"sam_gov:{operation}"[:64],
        model="sam_gov_keyed",
        status=status[:32],
        estimated_cost_usd=0.0,
        meta={**(meta or {}), "opportunity_id": str(opportunity_id) if opportunity_id else None},
    )
    db.add(ev)


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _is_pending_extraction_item(item: UploadBatchItem) -> bool:
    hr = str(item.hold_reason or "").strip().lower()
    return hr == "documents_pending_extraction"


def _is_amendment_stage2_item(item: UploadBatchItem) -> bool:
    hr = str(item.hold_reason or "").strip().lower()
    return item.import_disposition == "amended" or hr == "amendment_detected_check_new_attachments"


def evaluate_stage2_item_eligibility(
    item: UploadBatchItem,
    *,
    now: datetime | None = None,
) -> tuple[bool, str, datetime | None]:
    """Single canonical Stage 2 eligibility check shared by acquisition AND resumption.

    Returns ``(eligible, reason, next_retry_at)`` where ``reason`` is one of:
      - ``"eligible"``
      - ``"not_actionable"``
      - ``"owner_action"``
      - ``"non_retryable"``
      - ``"retries_exhausted"``
      - ``"backoff_delayed"``
      - ``"leased"``
    """
    now_dt = now or _utc_now()
    if item.stage1_result != "actionable" or item.opportunity_id is None:
        return False, "not_actionable", None
    if item.hold_kind == HOLD_KIND_OWNER_ACTION:
        return False, "owner_action", None

    ev = item.existing_evidence_json if isinstance(item.existing_evidence_json, dict) else {}
    doc_state = ev.get("doc_acquisition") if isinstance(ev.get("doc_acquisition"), dict) else {}

    if item.stage == STAGE_DOCS_PENDING and doc_state.get("retryable") is False:
        return False, "non_retryable", None

    attempts = int(doc_state.get("attempts") or 0)
    if doc_state.get("retries_exhausted") or attempts >= MAX_DOC_ACQUISITION_RETRIES:
        return False, "retries_exhausted", None

    next_retry_dt = _parse_iso_dt(doc_state.get("next_retry_at"))
    if next_retry_dt is not None and next_retry_dt > now_dt:
        return False, "backoff_delayed", next_retry_dt

    lease_dt = _parse_iso_dt(doc_state.get("processing_lease_until"))
    if lease_dt is not None and lease_dt > now_dt:
        return False, "leased", lease_dt

    return True, "eligible", None


def select_stage2_queue_items(
    db: Session,
    batch_id: uuid.UUID,
    *,
    limit: int = 100,
    now: datetime | None = None,
    include_stages: set[str] | None = None,
    later_stage_incomplete_fn: Callable[[UploadBatchItem], bool] | None = None,
) -> tuple[list[UploadBatchItem], dict[str, Any]]:
    """Unified Stage 2 queue selector for BOTH acquisition and automatic resumption.

    1. Filters out owner-held, non-retryable, retry-exhausted, backoff-delayed,
       and actively leased items using ``evaluate_stage2_item_eligibility``.
    2. Preserves priority ordering (Band 1 → 2 → 3, score DESC, deadline ASC,
       public attachment count DESC).
    3. Guarantees bounded processing slices for already-downloaded pending
       extractions and amendment checks when ``limit >= 3`` so neither category
       can be indefinitely starved by a large fresh-acquisition queue.
    """
    now_dt = now or _utc_now()
    stages = list(include_stages or {STAGE_DOCS_PENDING})
    candidates = (
        db.query(UploadBatchItem)
        .filter(UploadBatchItem.batch_id == batch_id)
        .filter(UploadBatchItem.stage1_result == "actionable")
        .filter(UploadBatchItem.stage.in_(stages))
        .order_by(
            asc(UploadBatchItem.priority_band),
            desc(UploadBatchItem.priority_score),
            asc(UploadBatchItem.deadline_at).nullslast(),
            desc(UploadBatchItem.public_attachment_count),
            asc(UploadBatchItem.created_at),
        )
        .all()
    )

    diag: dict[str, Any] = {
        "candidates_scanned": len(candidates),
        "eligible_total": 0,
        "eligible_pending_extraction": 0,
        "eligible_amendments": 0,
        "eligible_general": 0,
        "skipped_owner_action": 0,
        "skipped_non_retryable": 0,
        "skipped_retries_exhausted": 0,
        "skipped_backoff_delayed": 0,
        "skipped_leased": 0,
        "earliest_next_retry_at": None,
    }
    earliest_retry: datetime | None = None

    eligible_all: list[UploadBatchItem] = []
    pending_extraction_bucket: list[UploadBatchItem] = []
    amendment_bucket: list[UploadBatchItem] = []
    general_bucket: list[UploadBatchItem] = []

    for item in candidates:
        ok, reason, next_dt = evaluate_stage2_item_eligibility(item, now=now_dt)
        if not ok:
            key = f"skipped_{reason}"
            if key in diag:
                diag[key] += 1
            if next_dt is not None and reason in {"backoff_delayed", "leased"}:
                if earliest_retry is None or next_dt < earliest_retry:
                    earliest_retry = next_dt
            continue

        if item.stage != STAGE_DOCS_PENDING:
            if later_stage_incomplete_fn is None or not later_stage_incomplete_fn(item):
                continue

        eligible_all.append(item)
        if _is_pending_extraction_item(item):
            pending_extraction_bucket.append(item)
        elif _is_amendment_stage2_item(item):
            amendment_bucket.append(item)
        else:
            general_bucket.append(item)

    diag["eligible_total"] = len(eligible_all)
    diag["eligible_pending_extraction"] = len(pending_extraction_bucket)
    diag["eligible_amendments"] = len(amendment_bucket)
    diag["eligible_general"] = len(general_bucket)
    diag["earliest_next_retry_at"] = earliest_retry.isoformat() if earliest_retry else None

    lim = max(0, int(limit))
    if lim == 0 or not eligible_all:
        return [], diag
    if lim < 3 or len(eligible_all) <= lim:
        return eligible_all[:lim], diag

    # Guarantee non-starvation slices for pending extractions and amendments
    # while filling remaining slots in strict overall priority order.
    selected: list[UploadBatchItem] = []
    selected_ids: set[uuid.UUID] = set()
    slice_cap = max(1, lim // 6)  # e.g. 2 slots each when lim == 12

    for bucket in (pending_extraction_bucket, amendment_bucket):
        taken = 0
        for item in bucket:
            if len(selected) >= lim or taken >= slice_cap:
                break
            if item.id in selected_ids:
                continue
            selected.append(item)
            selected_ids.add(item.id)
            taken += 1

    for item in eligible_all:
        if len(selected) >= lim:
            break
        if item.id in selected_ids:
            continue
        selected.append(item)
        selected_ids.add(item.id)

    return selected, diag


def select_next_batch_items_for_docs(
    db: Session,
    batch_id: uuid.UUID,
    *,
    limit: int = 100,
    now: datetime | None = None,
) -> list[UploadBatchItem]:
    """Return highest-priority actionable items eligible for Step 2 acquisition.

    Delegates directly to ``select_stage2_queue_items`` so initial acquisition
    and automatic resumption enforce identical eligibility, backoff, exhaustion,
    owner-hold, and anti-starvation rules.
    """
    selected, _ = select_stage2_queue_items(
        db,
        batch_id,
        limit=limit,
        now=now,
        include_stages={STAGE_DOCS_PENDING},
    )
    return selected


def find_overlapping_active_item_state(
    db: Session,
    item: UploadBatchItem,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Prevent overlapping active batches from independently processing unchanged rows.

    Returns a state dict when another non-shadow, non-archived batch already
    processed, owner-held, or currently holds an active processing lease on the
    EXACT same ``(external_key, row_fingerprint)``.
    Amended items (different ``row_fingerprint`` or ``import_disposition == 'amended'``)
    return ``None`` so new amendments are always checked.
    """
    if item.import_disposition == "amended" or not item.row_fingerprint:
        return None
    now_dt = now or _utc_now()
    peers = (
        db.query(UploadBatchItem)
        .join(UploadBatch, UploadBatch.id == UploadBatchItem.batch_id)
        .filter(UploadBatch.is_shadow.is_(False))
        .filter(UploadBatch.status != "archived")
        .filter(UploadBatchItem.batch_id != item.batch_id)
        .filter(UploadBatchItem.external_key == item.external_key)
        .filter(UploadBatchItem.row_fingerprint == item.row_fingerprint)
        .order_by(desc(UploadBatchItem.updated_at))
        .all()
    )
    for peer in peers:
        peer_ev = peer.existing_evidence_json if isinstance(peer.existing_evidence_json, dict) else {}
        peer_doc = peer_ev.get("doc_acquisition") if isinstance(peer_ev.get("doc_acquisition"), dict) else {}
        if peer.stage in _PROCESSED_OR_LATER_STAGES:
            return {
                "kind": "already_processed",
                "peer_batch_id": str(peer.batch_id),
                "peer_item_id": str(peer.id),
                "stage": peer.stage,
                "hold_kind": peer.hold_kind,
                "hold_reason": peer.hold_reason,
                "peer_doc_state": peer_doc,
            }
        if peer.hold_kind == HOLD_KIND_OWNER_ACTION:
            return {
                "kind": "owner_hold",
                "peer_batch_id": str(peer.batch_id),
                "peer_item_id": str(peer.id),
                "stage": peer.stage,
                "hold_kind": HOLD_KIND_OWNER_ACTION,
                "hold_reason": peer.hold_reason,
                "peer_doc_state": peer_doc,
            }
        lease_raw = peer_doc.get("processing_lease_until")
        if lease_raw:
            try:
                lease_dt = datetime.fromisoformat(str(lease_raw).replace("Z", "+00:00"))
                if lease_dt.tzinfo is None:
                    lease_dt = lease_dt.replace(tzinfo=timezone.utc)
                if lease_dt > now_dt:
                    return {
                        "kind": "in_flight_other_batch",
                        "peer_batch_id": str(peer.batch_id),
                        "peer_item_id": str(peer.id),
                        "lease_until": lease_dt.isoformat(),
                    }
            except ValueError:
                pass
    return None


def resolve_batch_notice_identifiers(
    db: Session,
    batch_id: uuid.UUID,
    items: list[UploadBatchItem],
    *,
    use_public_daily_extract: bool = True,
    allow_keyed_fallback: bool = False,
    max_keyed_calls: int = 0,
    stream_public_extract_fn: Callable[[set[str]], dict[str, Any]] | None = None,
    keyed_resolve_fn: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve 32-hex SAM notice IDs using approved FREE sources before keyed API.

    Order:
      0. Already on Opportunity / UploadBatchItem or durable local cache (0 API calls)
      1. Free GSA public daily Contract Opportunities CSV stream (0 keyed API calls)
      2. Optional keyed SAM API fallback strictly bounded by ``<= 100/day`` cap
    """
    opp_ids = [it.opportunity_id for it in items if it.opportunity_id is not None]
    opps_by_id: dict[uuid.UUID, Opportunity] = {}
    if opp_ids:
        for i in range(0, len(opp_ids), 400):
            chunk = opp_ids[i : i + 400]
            for opp in db.query(Opportunity).filter(Opportunity.id.in_(chunk)).all():
                opps_by_id[opp.id] = opp

    already_had_hex = 0
    resolved_from_cache = 0
    resolved_from_public_extract = 0
    resolved_from_keyed = 0
    keyed_calls_spent = 0
    keyed_cap_blocked = 0
    unresolved_items: list[tuple[UploadBatchItem, Opportunity | None, str]] = []

    for item in items:
        opp = opps_by_id.get(item.opportunity_id) if item.opportunity_id else None
        hx = _extract_hex_from_item_or_opp(item, opp)
        if hx:
            already_had_hex += 1
            continue
        sol_norm = _norm_sol(item.solicitation_number or item.notice_id)
        if not sol_norm:
            continue
        cached = notice_resolve.load_cached_resolve(sol_norm)
        if cached and cached.get("found") and notice_resolve.normalize_hex_notice_id(cached.get("hex_notice_id")):
            _persist_hex_safely(
                db,
                item,
                opp,
                str(cached["hex_notice_id"]),
                source=f"cache:{cached.get('source') or 'local'}",
            )
            resolved_from_cache += 1
            continue
        unresolved_items.append((item, opp, sol_norm))

    # Tier 1: Free public daily extract stream (0 keyed SAM API calls, no local bulk mirror).
    still_unresolved: list[tuple[UploadBatchItem, Opportunity | None, str]] = []
    public_extract_meta: dict[str, Any] = {"ran": False}
    if use_public_daily_extract and unresolved_items:
        needed_sols = {sol_norm for _, _, sol_norm in unresolved_items}
        fn = stream_public_extract_fn or notice_resolve.stream_public_daily_sol_to_hex
        res = fn(needed_sols)
        mapped = res.get("mapped") if isinstance(res, dict) and isinstance(res.get("mapped"), dict) else {}
        public_extract_meta = {
            "ran": True,
            "ok": bool(res.get("ok")) if isinstance(res, dict) else False,
            "needed": len(needed_sols),
            "matched": len(mapped),
            "rows_scanned": int(res.get("rows_scanned") or 0) if isinstance(res, dict) else 0,
            "api_credits": 0,
            "error": res.get("error") if isinstance(res, dict) else None,
        }
        for item, opp, sol_norm in unresolved_items:
            hx = notice_resolve.normalize_hex_notice_id(mapped.get(sol_norm))
            if hx:
                _persist_hex_safely(db, item, opp, hx, source="public_daily_extract")
                resolved_from_public_extract += 1
            else:
                still_unresolved.append((item, opp, sol_norm))
    else:
        still_unresolved = unresolved_items

    # Tier 2: Keyed SAM API fallback — STRICTLY gated by <= 100/day ceiling.
    if allow_keyed_fallback and max_keyed_calls > 0 and still_unresolved:
        allowed_here = min(int(max_keyed_calls), sam_keyed_calls_remaining_today())
        keyed_fn = keyed_resolve_fn
        for item, opp, sol_norm in still_unresolved:
            if keyed_calls_spent >= allowed_here or sam_keyed_calls_remaining_today() <= 0:
                keyed_cap_blocked += 1
                continue
            if keyed_fn is not None:
                # Injectable test / custom resolver still obeys daily keyed budget ledger.
                cap = effective_sam_keyed_daily_cap()
                if not sam_budget.can_spend(sam_budget.KIND_SEARCH, 1, ceiling=cap):
                    keyed_cap_blocked += 1
                    continue
                sam_budget.record_spend(
                    sam_budget.KIND_SEARCH,
                    1,
                    meta={"op": "batch_hex_resolve_keyed", "solnum": sol_norm, "batch_id": str(batch_id)},
                )
                r = keyed_fn(sol_norm) or {}
            else:
                r = notice_resolve.resolve_hex_notice_id(
                    item.solicitation_number or item.notice_id or sol_norm,
                    title=item.title or "",
                    allow_live=True,
                )
            keyed_calls_spent += 1
            hx = notice_resolve.normalize_hex_notice_id(r.get("hex_notice_id"))
            _record_sam_spend_event(
                db,
                batch_id=batch_id,
                opportunity_id=item.opportunity_id,
                operation="hex_resolve_keyed",
                status="found" if hx else "not_found",
                meta={"solnum": sol_norm, "found": bool(hx), "source": r.get("source")},
            )
            if hx:
                _persist_hex_safely(db, item, opp, hx, source="keyed_sam_search")
                resolved_from_keyed += 1

    db.flush()
    return {
        "already_had_hex": already_had_hex,
        "resolved_from_cache": resolved_from_cache,
        "resolved_from_public_extract": resolved_from_public_extract,
        "resolved_from_keyed": resolved_from_keyed,
        "keyed_calls_spent": keyed_calls_spent,
        "keyed_cap_blocked": keyed_cap_blocked,
        "sam_keyed_daily_limit": effective_sam_keyed_daily_cap(),
        "sam_keyed_remaining_today": sam_keyed_calls_remaining_today(),
        "public_extract": public_extract_meta,
    }


def _get_or_create_package(
    db: Session,
    item: UploadBatchItem,
    opp: Opportunity | None,
    hex_notice_id: str | None,
) -> SolicitationPackage:
    """Find existing SolicitationPackage for this opportunity/solicitation or create one."""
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
        identity_key = f"sam:{hex_notice_id}" if hex_notice_id else f"batch_opp:{item.external_key}"
        pkg = (
            db.query(SolicitationPackage)
            .filter(SolicitationPackage.identity_key == identity_key)
            .first()
        )
    if pkg is None:
        identity_key = f"sam:{hex_notice_id}" if hex_notice_id else f"batch_opp:{item.external_key}"
        pkg = SolicitationPackage(
            identity_key=identity_key,
            opportunity_id=opp.id if opp is not None else item.opportunity_id,
            external_key=item.external_key,
            solicitation_number=item.solicitation_number,
            title=item.title or "",
            buyer=item.buyer_name or "",
            source_key="sam_gov",
            platform="sam_gov",
            authoritative_url=f"https://sam.gov/opp/{hex_notice_id}/view" if hex_notice_id else None,
            url_kind="detail" if hex_notice_id else "unknown",
            package_status="NOT_ACQUIRED",
            extraction_status="NOT_STARTED",
        )
        db.add(pkg)
        db.flush()
    else:
        if opp is not None and pkg.opportunity_id is None:
            pkg.opportunity_id = opp.id
        if hex_notice_id and not pkg.authoritative_url:
            pkg.authoritative_url = f"https://sam.gov/opp/{hex_notice_id}/view"
            pkg.url_kind = "detail"
    return pkg


def _valid_local_file(path_str: str | None, expected_sha: str | None = None) -> tuple[bool, Path | None, str | None, int]:
    """Check whether a local file exists, is non-empty, and matches content hash."""
    if not path_str:
        return False, None, None, 0
    p = Path(path_str)
    if not p.exists() or not p.is_file():
        return False, None, None, 0
    try:
        data = p.read_bytes()
    except OSError:
        return False, None, None, 0
    if not data:
        return False, None, None, 0
    sha = hashlib.sha256(data).hexdigest()
    if expected_sha and sha != expected_sha:
        return False, p, sha, len(data)
    return True, p, sha, len(data)


def _extract_one_package_doc(
    doc: PackageDocument,
    *,
    allow_ocr: bool = True,
    extract_pages_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Extract a downloaded PackageDocument using Phase 2 content-hash cache.

    Never re-extracts if ``PackageDocument`` already holds a current-version
    extraction for matching ``content_hash`` OR if the on-disk Phase 2 cache
    already has it.
    """
    valid, p, sha, size = _valid_local_file(doc.storage_path, doc.content_hash)
    if not valid or p is None or sha is None:
        doc.extraction_status = "failed"
        doc.failure_reason = "missing_or_empty_local_file"
        return {"ok": False, "cache_hit": False, "extracted": False, "reason": "missing_or_empty_local_file"}

    meta = dict(doc.meta or {})
    if (
        doc.extraction_status == "extracted"
        and doc.content_hash == sha
        and meta.get("extraction_version") == doc_extract.EXTRACTION_VERSION
        and int(meta.get("char_count") or 0) > 0
    ):
        return {
            "ok": True,
            "cache_hit": True,
            "extracted": True,
            "char_count": int(meta.get("char_count") or 0),
            "page_count": int(meta.get("page_count") or 0),
        }

    # Check Phase 2 disk cache before invoking extract_document_pages_cached so
    # visibility accurately distinguishes cache reuse vs fresh extraction.
    cached = doc_extract.load_extracted_document_cache(sha, version=doc_extract.EXTRACTION_VERSION)
    if cached is not None and cached.get("ok"):
        pages = cached.get("pages") if isinstance(cached.get("pages"), dict) else {}
        excerpt = "\n".join(str(v) for _, v in sorted(pages.items())[:2])[:1500]
        doc.extraction_status = "extracted"
        doc.extracted_excerpt = excerpt
        doc.content_hash = sha
        doc.file_size = size
        doc.meta = {
            **meta,
            "extraction_version": doc_extract.EXTRACTION_VERSION,
            "page_count": int(cached.get("page_count") or len(pages)),
            "pages_extracted": int(cached.get("pages_extracted") or len(pages)),
            "char_count": int(cached.get("char_count") or sum(len(str(v)) for v in pages.values())),
            "method": cached.get("method"),
            "extraction_quality": cached.get("extraction_quality"),
            "cache_hit": True,
        }
        return {
            "ok": True,
            "cache_hit": True,
            "extracted": True,
            "char_count": int(doc.meta["char_count"]),
            "page_count": int(doc.meta["page_count"]),
        }

    data = p.read_bytes()
    fn = extract_pages_fn or doc_extract.extract_document_pages_cached
    res = fn(data, filename=doc.original_filename or p.name, allow_ocr=allow_ocr)
    pages = res.get("pages") if isinstance(res.get("pages"), dict) else {}
    char_count = int(res.get("char_count") or sum(len(str(v)) for v in pages.values()))
    ok = bool(res.get("ok") and char_count > 0)
    excerpt = "\n".join(str(v) for _, v in sorted(pages.items())[:2])[:1500]
    doc.content_hash = sha
    doc.file_size = size
    doc.extraction_status = "extracted" if ok else "failed"
    if ok:
        doc.extracted_excerpt = excerpt
        doc.failure_reason = None
    else:
        doc.failure_reason = str(res.get("reason") or "extraction_empty")[:200]
    doc.meta = {
        **meta,
        "extraction_version": str(res.get("extraction_version") or doc_extract.EXTRACTION_VERSION),
        "page_count": int(res.get("page_count") or len(pages)),
        "pages_extracted": int(res.get("pages_extracted") or 0),
        "char_count": char_count,
        "method": res.get("method"),
        "extraction_quality": res.get("extraction_quality"),
        "cache_hit": bool(res.get("cache_hit", False)),
    }
    return {
        "ok": ok,
        "cache_hit": bool(res.get("cache_hit", False)),
        "extracted": ok,
        "char_count": char_count,
        "page_count": int(doc.meta["page_count"]),
        "reason": None if ok else doc.failure_reason,
    }


def _sync_package_summary_and_opportunity(
    db: Session,
    pkg: SolicitationPackage,
    opp: Opportunity | None,
    *,
    access_issues: list[dict[str, Any]],
) -> dict[str, Any]:
    """Recompute SolicitationPackage counts & merge non-destructively onto Opportunity."""
    docs = (
        db.query(PackageDocument)
        .filter(PackageDocument.package_id == pkg.id)
        .order_by(asc(PackageDocument.created_at))
        .all()
    )
    identified = len(docs)
    downloaded = sum(1 for d in docs if d.download_status == "downloaded")
    extracted = sum(1 for d in docs if d.extraction_status == "extracted")
    access_restricted = sum(1 for d in docs if d.download_status == "access_restricted")
    failed = sum(1 for d in docs if d.download_status in {"failed", "missing"})
    amendments = [
        {
            "filename": d.original_filename,
            "version_label": d.version_label,
            "source_url": d.source_url,
            "content_hash": d.content_hash,
            "retrieved_at": d.retrieved_at.isoformat() if d.retrieved_at else None,
        }
        for d in docs
        if d.is_amendment
    ]

    pkg.identified_count = identified
    pkg.downloaded_count = downloaded
    pkg.extracted_count = extracted
    pkg.missing_count = access_restricted + failed
    pkg.storage_bytes = sum(int(d.file_size or 0) for d in docs if d.download_status == "downloaded")
    pkg.access_issues = access_issues[:40]
    pkg.amendment_summary = {
        "amendment_count": len(amendments),
        "versions": [a["version_label"] for a in amendments if a.get("version_label")],
        "documents": amendments[:30],
    }
    pkg.last_verified_at = _utc_now()

    if identified == 0:
        pkg.package_status = "NOT_ACQUIRED"
    elif access_restricted > 0 and downloaded == 0:
        pkg.package_status = "ACCESS_RESTRICTED"
    elif downloaded == identified:
        pkg.package_status = "COMPLETE"
    elif downloaded > 0:
        pkg.package_status = "PARTIAL"
    else:
        pkg.package_status = "FAILED"

    if extracted > 0 and extracted >= downloaded:
        pkg.extraction_status = "EXTRACTED"
    elif extracted > 0:
        pkg.extraction_status = "PARTIAL"
    elif downloaded > 0:
        pkg.extraction_status = "FAILED"
    else:
        pkg.extraction_status = "NOT_STARTED"

    db.add(pkg)

    # Preserve ALL historical evidence on Opportunity — merge only package summary keys.
    if opp is not None:
        excerpts = [d.extracted_excerpt for d in docs if d.extracted_excerpt]
        merge_raw_evidence_keys(
            db,
            opp,
            {
                "package_retrieval": {
                    "package_id": str(pkg.id),
                    "package_status": pkg.package_status,
                    "extraction_status": pkg.extraction_status,
                    "identified_count": identified,
                    "downloaded_count": downloaded,
                    "extracted_count": extracted,
                    "access_restricted_count": access_restricted,
                    "amendment_count": len(amendments),
                    "verified_at": pkg.last_verified_at.isoformat(),
                },
                "doc_capture": {
                    "extracted_count": extracted,
                    "extraction_version": doc_extract.EXTRACTION_VERSION,
                    "extracted_text": bool(extracted > 0),
                    "excerpt_preview": ("\n---\n".join(excerpts))[:1200] if excerpts else "",
                },
            },
        )
        db.add(opp)

    return {
        "package_id": str(pkg.id),
        "identified": identified,
        "downloaded": downloaded,
        "extracted": extracted,
        "access_restricted": access_restricted,
        "failed": failed,
        "amendment_count": len(amendments),
        "package_status": pkg.package_status,
        "extraction_status": pkg.extraction_status,
    }


def acquire_documents_for_batch_item(
    db: Session,
    item: UploadBatchItem,
    *,
    allow_ocr: bool = True,
    now: datetime | None = None,
    list_resources_fn: Callable[[str], dict[str, Any]] | None = None,
    download_resource_fn: Callable[..., dict[str, Any]] | None = None,
    extract_pages_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Acquire public attachments & run Phase 2 cached extraction for one batch item.

    Enforces:
      - Cross-batch overlap dedup for unchanged solicitations
      - Reuse of valid existing downloaded ``PackageDocument`` + local ``sam_keep`` files
      - Reuse of Phase 2 extracted-text cache (SHA-256 + ``EXTRACTION_VERSION``)
      - Exact document & amendment provenance
      - Genuine access restrictions → ``hold_owner_action`` (zero auto-retries)
      - Resolvable missing info / transient failures → ``needs_m3_investigation``
        with bounded retries (≤ ``MAX_DOC_ACQUISITION_RETRIES``)
    """
    now_dt = now or _utc_now()
    ev = dict(item.existing_evidence_json or {})
    doc_state = dict(ev.get("doc_acquisition") or {})

    # 1) Prevent overlapping active batches from re-processing unchanged solicitations.
    overlap = find_overlapping_active_item_state(db, item, now=now_dt)
    if overlap is not None:
        if overlap["kind"] == "in_flight_other_batch":
            doc_state["deferred_in_flight_other_batch"] = overlap
            ev["doc_acquisition"] = doc_state
            item.existing_evidence_json = ev
            flag_modified(item, "existing_evidence_json")
            db.add(item)
            return {
                "ok": True,
                "item_id": str(item.id),
                "skipped_overlapping_batch": True,
                "overlap_kind": "in_flight_other_batch",
            }
        # Mirror completed or owner-held state from the active peer batch.
        item.stage = overlap["stage"]
        item.hold_kind = overlap["hold_kind"]
        item.hold_reason = overlap["hold_reason"]
        item.last_progressed_at = now_dt
        doc_state.update(
            {
                "reused_from_overlapping_batch_id": overlap["peer_batch_id"],
                "reused_from_overlapping_item_id": overlap["peer_item_id"],
                "overlap_kind": overlap["kind"],
                "synced_at": now_dt.isoformat(),
            }
        )
        ev["doc_acquisition"] = doc_state
        item.existing_evidence_json = ev
        flag_modified(item, "existing_evidence_json")
        db.add(item)
        return {
            "ok": True,
            "item_id": str(item.id),
            "skipped_overlapping_batch": True,
            "overlap_kind": overlap["kind"],
            "stage": item.stage,
            "hold_kind": item.hold_kind,
        }

    # Acquire in-flight processing lease so concurrent overlapping batches defer.
    doc_state["processing_lease_until"] = (now_dt + timedelta(minutes=_INFLIGHT_LEASE_MINUTES)).isoformat()
    ev["doc_acquisition"] = doc_state
    item.existing_evidence_json = ev
    flag_modified(item, "existing_evidence_json")
    db.add(item)
    db.flush()

    opp: Opportunity | None = None
    if item.opportunity_id is not None:
        opp = db.query(Opportunity).filter(Opportunity.id == item.opportunity_id).first()

    hex_id = _extract_hex_from_item_or_opp(item, opp)
    pkg = _get_or_create_package(db, item, opp, hex_id)

    # Metrics for this single item run.
    metrics = {
        "attachments_identified": 0,
        "attachments_downloaded": 0,
        "existing_documents_reused": 0,
        "documents_extracted": 0,
        "documents_newly_extracted": 0,
        "extraction_cache_hits": 0,
        "documents_access_restricted": 0,
        "documents_failed": 0,
        "unkeyed_list_calls": 0,
        "unkeyed_list_reused": 0,
        "unkeyed_download_calls": 0,
    }
    access_issues: list[dict[str, Any]] = list(pkg.access_issues or [])
    transient_errors: list[str] = []
    genuine_restriction_reason: str | None = None

    # Load existing durable PackageDocuments on this package first.
    existing_docs = (
        db.query(PackageDocument)
        .filter(PackageDocument.package_id == pkg.id)
        .all()
    )
    docs_by_url_hash: dict[str, PackageDocument] = {d.source_url_hash: d for d in existing_docs}
    docs_by_content_hash: dict[str, PackageDocument] = {
        d.content_hash: d for d in existing_docs if d.content_hash and d.download_status == "downloaded"
    }

    # Count & verify existing valid downloaded documents BEFORE making any remote calls.
    valid_existing_docs: list[PackageDocument] = []
    for d in existing_docs:
        if d.download_status == "downloaded":
            ok_local, _, sha, size = _valid_local_file(d.storage_path, d.content_hash)
            if ok_local:
                d.content_hash = sha
                d.file_size = size
                valid_existing_docs.append(d)
                metrics["existing_documents_reused"] += 1

    # Also adopt any existing local sam_keep files for this hex notice (zero API calls).
    if hex_id:
        for local in sam_documents._existing_local_docs(hex_id):
            sha = str(local.get("sha256") or "")
            name = str(local.get("name") or "attachment.bin")
            data = local.get("data") or b""
            if not sha or not data or sha in docs_by_content_hash:
                continue
            blob = sam_documents.blob_path_for_hash(sha, ext=Path(name).suffix.lstrip(".") or "bin")
            if not blob.exists():
                blob.write_bytes(data)
            src_url = f"sam_keep://{hex_id}/{name}"
            uhash = _url_hash(src_url)
            if uhash in docs_by_url_hash:
                continue
            prov = detect_amendment_provenance(filename=name)
            pdoc = PackageDocument(
                package_id=pkg.id,
                source_url=src_url,
                source_url_hash=uhash,
                original_filename=name[:512],
                document_title=name[:512],
                document_type=prov["document_type"],
                download_status="downloaded",
                extraction_status="pending",
                file_format=Path(name).suffix.lstrip(".").lower()[:32],
                file_size=len(data),
                content_hash=sha,
                storage_path=str(blob),
                is_amendment=prov["is_amendment"],
                version_label=prov["version_label"],
                retrieved_at=now_dt,
                meta={"source": "local_sam_keep_reused"},
            )
            db.add(pdoc)
            db.flush()
            docs_by_url_hash[uhash] = pdoc
            docs_by_content_hash[sha] = pdoc
            valid_existing_docs.append(pdoc)
            metrics["existing_documents_reused"] += 1

    # 2) If hex_id is available, list public attachments (unkeyed) and download only missing/new ones.
    # Reuse existing valid downloaded documents without making redundant remote calls
    # unless an amendment was detected or the CSV indicates additional public attachments.
    skip_remote_list = (
        bool(valid_existing_docs)
        and item.import_disposition != "amended"
        and int(item.public_attachment_count or 0) <= len(valid_existing_docs)
    )
    if skip_remote_list:
        metrics["unkeyed_list_reused"] += 1
        metrics["attachments_identified"] = len(valid_existing_docs)

    if not hex_id and not valid_existing_docs:
        transient_errors.append("sam_hex_notice_id_unresolved")
    elif hex_id and not skip_remote_list:
        lfn = list_resources_fn or sam_documents.list_resources
        try:
            list_res = lfn(hex_id) or {}
        except Exception as exc:  # noqa: BLE001
            list_res = {"ok": False, "status_code": 0, "error": f"{type(exc).__name__}:{exc}"}

        if list_res.get("from_cache"):
            metrics["unkeyed_list_reused"] += 1
        elif not list_res.get("skipped"):
            metrics["unkeyed_list_calls"] += 1

        if not list_res.get("ok"):
            cls = classify_resource_access(
                {},
                status_code=int(list_res.get("status_code") or 0) or None,
                error_text=str(list_res.get("skipped") or list_res.get("error") or list_res.get("reason") or "list_failed"),
            )
            if cls["genuine_restriction"]:
                genuine_restriction_reason = cls["reason"]
                access_issues.append(
                    {
                        "scope": "notice_resources_list",
                        "reason": cls["reason"],
                        "status_code": list_res.get("status_code"),
                        "at": now_dt.isoformat(),
                    }
                )
            else:
                transient_errors.append(cls["reason"])
        else:
            resources = list(list_res.get("resources") or [])
            metrics["attachments_identified"] = len(resources)
            dfn = download_resource_fn or sam_documents.download_resource_file

            # Detect whether this notice also carries public downloadable SAM files
            # so informational PIEE/WAWF links alongside public PDFs do not trigger owner holds.
            has_public_file_resources = any(
                str(res.get("type") or "").strip().lower() != "link"
                and str(res.get("accessLevel") or res.get("access_level") or "public").strip().lower()
                in {"", "public", "unrestricted", "open"}
                and str(res.get("explicitAccess") or "").strip().lower() not in {"1", "true", "yes"}
                and str(res.get("exportControlled") or "").strip().lower() not in {"1", "true", "yes"}
                for res in resources
                if isinstance(res, dict)
            )

            for r in resources:
                if not isinstance(r, dict):
                    continue
                rid = str(r.get("resourceId") or r.get("resource_id") or r.get("id") or "").strip()
                fname = str(r.get("name") or r.get("filename") or r.get("title") or f"{rid or 'attachment'}.bin").strip()
                src_url = str(
                    r.get("url")
                    or r.get("uri")
                    or (sam_documents.SAM_FILE_DOWNLOAD_URL.format(resource_id=rid) if rid else f"sam://{hex_id}/{fname}")
                ).strip()
                uhash = _url_hash(src_url)
                prov = detect_amendment_provenance(
                    filename=fname,
                    title=str(r.get("title") or ""),
                    description=str(r.get("description") or ""),
                    resource_meta=r,
                )

                # Reuse existing durable PackageDocument if already downloaded & verified on disk.
                existing_pdoc = docs_by_url_hash.get(uhash)
                if existing_pdoc is not None and existing_pdoc.download_status == "downloaded":
                    ok_local, _, _, _ = _valid_local_file(existing_pdoc.storage_path, existing_pdoc.content_hash)
                    if ok_local:
                        # Update provenance metadata if newly discovered amendment metadata is richer.
                        if prov["is_amendment"] and not existing_pdoc.is_amendment:
                            existing_pdoc.is_amendment = True
                            existing_pdoc.version_label = prov["version_label"]
                            db.add(existing_pdoc)
                        continue

                # Pre-download classification: catch JCP / DD 2345 / mandatory PIEE / controlled / external links immediately.
                pre_cls = classify_resource_access(
                    r,
                    has_public_solicitation_docs=has_public_file_resources,
                )
                if not pre_cls["accessible"]:
                    pdoc = existing_pdoc or PackageDocument(
                        package_id=pkg.id,
                        source_url=src_url,
                        source_url_hash=uhash,
                        original_filename=fname[:512],
                        document_title=str(r.get("title") or r.get("description") or fname)[:512],
                        document_type="external_link" if pre_cls.get("external_link") else prov["document_type"],
                        source_document_id=rid[:128] if rid else None,
                    )
                    if pre_cls["genuine_restriction"]:
                        pdoc.download_status = "access_restricted"
                    elif pre_cls.get("external_link"):
                        pdoc.download_status = "external_link"
                    else:
                        pdoc.download_status = "failed"
                    pdoc.extraction_status = "skipped"
                    pdoc.failure_reason = pre_cls["reason"][:250]
                    pdoc.is_amendment = prov["is_amendment"]
                    pdoc.version_label = prov["version_label"]
                    pdoc.meta = {**(pdoc.meta or {}), "access_classification": pre_cls, "resource_meta": r}
                    db.add(pdoc)
                    db.flush()
                    docs_by_url_hash[uhash] = pdoc
                    if pre_cls["genuine_restriction"]:
                        metrics["documents_access_restricted"] += 1
                        genuine_restriction_reason = genuine_restriction_reason or pre_cls["reason"]
                        access_issues.append(
                            {
                                "filename": fname,
                                "resource_id": rid,
                                "reason": pre_cls["reason"],
                                "at": now_dt.isoformat(),
                            }
                        )
                    elif not pre_cls.get("external_link"):
                        metrics["documents_failed"] += 1
                        transient_errors.append(pre_cls["reason"])
                    continue

                # Download missing public attachment (deduplicated by content hash & local disk reuse).
                if not rid and download_resource_fn is None:
                    metrics["documents_failed"] += 1
                    transient_errors.append(f"missing_resource_id:{fname}")
                    continue

                try:
                    dl = dfn(notice_id=hex_id, resource_id=rid, filename=fname, attachment_meta=r) or {}
                except Exception as exc:  # noqa: BLE001
                    dl = {"ok": False, "status_code": 0, "error": f"{type(exc).__name__}:{exc}"}

                reused_dl = bool(dl.get("reused"))
                if not reused_dl and not dl.get("skipped"):
                    metrics["unkeyed_download_calls"] += 1

                if not dl.get("ok"):
                    post_cls = classify_resource_access(
                        r,
                        status_code=int(dl.get("status_code") or 0) or None,
                        error_text=str(dl.get("skipped") or dl.get("error") or dl.get("reason") or "download_failed"),
                    )
                    pdoc = existing_pdoc or PackageDocument(
                        package_id=pkg.id,
                        source_url=src_url,
                        source_url_hash=uhash,
                        original_filename=fname[:512],
                        document_title=str(r.get("title") or fname)[:512],
                        document_type=prov["document_type"],
                        source_document_id=rid[:128] if rid else None,
                    )
                    pdoc.download_status = "access_restricted" if post_cls["genuine_restriction"] else "failed"
                    pdoc.extraction_status = "skipped"
                    pdoc.failure_reason = post_cls["reason"][:250]
                    pdoc.is_amendment = prov["is_amendment"]
                    pdoc.version_label = prov["version_label"]
                    pdoc.meta = {
                        **(pdoc.meta or {}),
                        "status_code": dl.get("status_code"),
                        "access_classification": post_cls,
                    }
                    db.add(pdoc)
                    db.flush()
                    docs_by_url_hash[uhash] = pdoc
                    if post_cls["genuine_restriction"]:
                        metrics["documents_access_restricted"] += 1
                        genuine_restriction_reason = genuine_restriction_reason or post_cls["reason"]
                        access_issues.append(
                            {
                                "filename": fname,
                                "resource_id": rid,
                                "status_code": dl.get("status_code"),
                                "reason": post_cls["reason"],
                                "at": now_dt.isoformat(),
                            }
                        )
                    else:
                        metrics["documents_failed"] += 1
                        transient_errors.append(post_cls["reason"])
                    continue

                # Persist downloaded document with exact SHA-256 content_hash & provenance.
                dl_path = str(dl.get("path") or dl.get("blob") or "")
                ok_file, p_obj, sha, size = _valid_local_file(dl_path)
                if not ok_file or p_obj is None or sha is None:
                    metrics["documents_failed"] += 1
                    transient_errors.append(f"empty_downloaded_file:{fname}")
                    continue

                # Prevent duplicate PackageDocument storage if exact same content hash already exists on package.
                if sha in docs_by_content_hash and existing_pdoc is None:
                    metrics["existing_documents_reused"] += 1
                    continue

                pdoc = existing_pdoc or PackageDocument(
                    package_id=pkg.id,
                    source_url=src_url,
                    source_url_hash=uhash,
                )
                pdoc.original_filename = fname[:512]
                pdoc.document_title = str(r.get("title") or fname)[:512]
                pdoc.document_type = prov["document_type"]
                pdoc.source_document_id = rid[:128] if rid else None
                pdoc.download_status = "downloaded"
                pdoc.extraction_status = pdoc.extraction_status if pdoc.content_hash == sha and pdoc.extraction_status == "extracted" else "pending"
                pdoc.file_format = Path(fname).suffix.lstrip(".").lower()[:32]
                pdoc.file_size = size
                pdoc.content_hash = sha
                pdoc.storage_path = str(p_obj)
                pdoc.failure_reason = None
                pdoc.is_amendment = prov["is_amendment"]
                pdoc.version_label = prov["version_label"]
                pdoc.retrieved_at = now_dt
                pdoc.meta = {
                    **(pdoc.meta or {}),
                    "reused_download": reused_dl,
                    "posted_date": r.get("postedDate") or r.get("posted_date"),
                    "batch_id": str(item.batch_id),
                }
                db.add(pdoc)
                db.flush()
                docs_by_url_hash[uhash] = pdoc
                docs_by_content_hash[sha] = pdoc
                if reused_dl:
                    metrics["existing_documents_reused"] += 1
                else:
                    metrics["attachments_downloaded"] += 1

    # 3) Run Phase 2 cached extraction across all downloaded documents on this package.
    all_pkg_docs = (
        db.query(PackageDocument)
        .filter(PackageDocument.package_id == pkg.id)
        .filter(PackageDocument.download_status == "downloaded")
        .all()
    )
    for d in all_pkg_docs:
        ex_res = _extract_one_package_doc(d, allow_ocr=allow_ocr, extract_pages_fn=extract_pages_fn)
        db.add(d)
        if ex_res.get("extracted"):
            metrics["documents_extracted"] += 1
            if ex_res.get("cache_hit"):
                metrics["extraction_cache_hits"] += 1
            else:
                metrics["documents_newly_extracted"] += 1

    pkg_summary = _sync_package_summary_and_opportunity(db, pkg, opp, access_issues=access_issues)

    # 4) Determine item disposition: docs_ready vs hold_owner_action vs bounded retry.
    prev_stage = str(item.stage or "")
    prev_hold_kind = str(item.hold_kind or "")
    prev_cum = (
        dict(doc_state.get("cumulative_metrics"))
        if isinstance(doc_state.get("cumulative_metrics"), dict)
        else dict(doc_state.get("metrics"))
        if isinstance(doc_state.get("metrics"), dict)
        else {}
    )
    cumulative_metrics = {
        "attachments_identified": max(
            int(prev_cum.get("attachments_identified") or 0),
            int(metrics.get("attachments_identified") or 0),
        ),
        "attachments_downloaded": int(prev_cum.get("attachments_downloaded") or 0)
        + int(metrics.get("attachments_downloaded") or 0),
        "existing_documents_reused": max(
            int(prev_cum.get("existing_documents_reused") or 0),
            int(metrics.get("existing_documents_reused") or 0),
        ),
        "documents_extracted": max(
            int(prev_cum.get("documents_extracted") or 0),
            int(metrics.get("documents_extracted") or 0),
        ),
        "documents_newly_extracted": int(prev_cum.get("documents_newly_extracted") or 0)
        + int(metrics.get("documents_newly_extracted") or 0),
        "extraction_cache_hits": max(
            int(prev_cum.get("extraction_cache_hits") or 0),
            int(metrics.get("extraction_cache_hits") or 0),
        ),
        "documents_access_restricted": max(
            int(prev_cum.get("documents_access_restricted") or 0),
            int(metrics.get("documents_access_restricted") or 0),
        ),
        "documents_failed": max(
            int(prev_cum.get("documents_failed") or 0),
            int(metrics.get("documents_failed") or 0),
        ),
        "unkeyed_list_calls": int(prev_cum.get("unkeyed_list_calls") or 0)
        + int(metrics.get("unkeyed_list_calls") or 0),
        "unkeyed_list_reused": int(prev_cum.get("unkeyed_list_reused") or 0)
        + int(metrics.get("unkeyed_list_reused") or 0),
        "unkeyed_download_calls": int(prev_cum.get("unkeyed_download_calls") or 0)
        + int(metrics.get("unkeyed_download_calls") or 0),
    }

    attempts = int(doc_state.get("attempts") or 0) + 1
    doc_state["attempts"] = attempts
    doc_state["last_attempt_at"] = now_dt.isoformat()
    doc_state["processing_lease_until"] = None
    doc_state["package_id"] = str(pkg.id)
    doc_state["metrics"] = metrics
    doc_state["cumulative_metrics"] = cumulative_metrics
    doc_state["last_errors"] = transient_errors[:10]

    new_durable_docs = (
        int(metrics.get("attachments_downloaded") or 0) > 0
        or int(metrics.get("documents_newly_extracted") or 0) > 0
    )
    already_past_stage2 = prev_stage in _PROCESSED_OR_LATER_STAGES and prev_stage != STAGE_DOCS_READY

    if genuine_restriction_reason and pkg_summary["extracted"] == 0:
        # Pure genuine access restriction -> owner-action hold, ZERO auto-retries.
        item.stage = STAGE_DOCS_PENDING
        item.hold_kind = HOLD_KIND_OWNER_ACTION
        item.hold_reason = genuine_restriction_reason
        doc_state["retryable"] = False
        doc_state["next_retry_at"] = None
    elif pkg_summary["extracted"] > 0:
        # Valid extracted documents are ready for Stage 3 preliminary screening.
        # Do NOT demote items that already advanced to Stage 3/4 when a partial-package
        # recheck finds no new attachments; apply bounded retry backoff/exhaustion instead.
        if already_past_stage2 and not new_durable_docs:
            if attempts >= MAX_DOC_ACQUISITION_RETRIES:
                doc_state["retries_exhausted"] = True
                doc_state["next_retry_at"] = None
            else:
                backoff_min = _RETRY_BACKOFF_MINUTES[min(attempts - 1, len(_RETRY_BACKOFF_MINUTES) - 1)]
                doc_state["next_retry_at"] = (now_dt + timedelta(minutes=backoff_min)).isoformat()
        else:
            if not already_past_stage2:
                item.stage = STAGE_DOCS_READY
            if genuine_restriction_reason:
                # Public docs extracted AND restricted attachment noted -> preserve owner-action flag.
                item.hold_kind = HOLD_KIND_OWNER_ACTION
                item.hold_reason = f"partial_docs_ready_plus_{genuine_restriction_reason}"
            else:
                item.hold_kind = HOLD_KIND_NONE
                item.hold_reason = None
            doc_state["retryable"] = False
            doc_state["next_retry_at"] = None
            doc_state["ready_at"] = now_dt.isoformat()
    elif pkg_summary["identified"] == 0 and not transient_errors and hex_id:
        # Public listing succeeded with 0 downloadable attachments -> needs M3 investigation, bounded retries.
        item.stage = STAGE_DOCS_PENDING
        item.hold_kind = HOLD_KIND_NEEDS_M3_INVESTIGATION
        if attempts >= MAX_DOC_ACQUISITION_RETRIES:
            item.hold_reason = "no_public_attachments_retries_exhausted"
            doc_state["retries_exhausted"] = True
            doc_state["next_retry_at"] = None
        else:
            backoff_min = _RETRY_BACKOFF_MINUTES[min(attempts - 1, len(_RETRY_BACKOFF_MINUTES) - 1)]
            item.hold_reason = "no_public_attachments_found"
            doc_state["next_retry_at"] = (now_dt + timedelta(minutes=backoff_min)).isoformat()
    else:
        # Transient / resolvable failure -> bounded retries up to MAX_DOC_ACQUISITION_RETRIES.
        item.stage = STAGE_DOCS_PENDING
        item.hold_kind = HOLD_KIND_NEEDS_M3_INVESTIGATION
        primary_err = transient_errors[0] if transient_errors else "documents_pending_extraction"
        if attempts >= MAX_DOC_ACQUISITION_RETRIES:
            item.hold_reason = f"doc_acquisition_retries_exhausted:{primary_err}"[:200]
            doc_state["retries_exhausted"] = True
            doc_state["next_retry_at"] = None
        else:
            backoff_min = _RETRY_BACKOFF_MINUTES[min(attempts - 1, len(_RETRY_BACKOFF_MINUTES) - 1)]
            item.hold_reason = primary_err[:200]
            doc_state["next_retry_at"] = (now_dt + timedelta(minutes=backoff_min)).isoformat()

    exited_stage2_pending = prev_stage == STAGE_DOCS_PENDING and item.stage == STAGE_DOCS_READY
    newly_owner_held = prev_hold_kind != HOLD_KIND_OWNER_ACTION and item.hold_kind == HOLD_KIND_OWNER_ACTION
    genuine_progress = bool(new_durable_docs or exited_stage2_pending or newly_owner_held)

    if genuine_progress:
        item.last_progressed_at = now_dt
    ev["doc_acquisition"] = doc_state
    item.existing_evidence_json = ev
    flag_modified(item, "existing_evidence_json")
    db.add(item)
    db.flush()

    return {
        "ok": True,
        "item_id": str(item.id),
        "external_key": item.external_key,
        "stage": item.stage,
        "hold_kind": item.hold_kind,
        "hold_reason": item.hold_reason,
        "attempts": attempts,
        "genuine_progress": genuine_progress,
        "exited_stage2_pending": exited_stage2_pending,
        "newly_owner_held": newly_owner_held,
        "metrics": metrics,
        "cumulative_metrics": cumulative_metrics,
        "package": pkg_summary,
    }


def _record_batch_step2_api_usage(
    db: Session,
    batch_id: uuid.UUID,
    *,
    resolve_summary: dict[str, Any] | None = None,
    agg: Counter | dict[str, int] | None = None,
    now_dt: datetime | None = None,
    mark_public_extract_streamed: bool = False,
) -> None:
    """Persist cumulative Step 2 API telemetry onto ``UploadBatch.meta_json``."""
    batch = db.query(UploadBatch).filter(UploadBatch.id == batch_id).first()
    if batch is None:
        return
    now_val = now_dt or _utc_now()
    rs = resolve_summary or {}
    ag = agg or {}
    meta = dict(batch.meta_json or {})
    api_hist = dict(meta.get("step2_api_usage") or {})
    api_hist["sam_free_public_extract_resolved"] = int(api_hist.get("sam_free_public_extract_resolved") or 0) + int(
        rs.get("resolved_from_public_extract") or 0
    )
    api_hist["sam_cache_hex_resolved"] = int(api_hist.get("sam_cache_hex_resolved") or 0) + int(
        rs.get("resolved_from_cache") or 0
    )
    api_hist["sam_unkeyed_list_calls"] = int(api_hist.get("sam_unkeyed_list_calls") or 0) + int(
        ag.get("unkeyed_list_calls") or 0
    )
    api_hist["sam_unkeyed_list_reused"] = int(api_hist.get("sam_unkeyed_list_reused") or 0) + int(
        ag.get("unkeyed_list_reused") or 0
    )
    api_hist["sam_unkeyed_download_calls"] = int(api_hist.get("sam_unkeyed_download_calls") or 0) + int(
        ag.get("unkeyed_download_calls") or 0
    )
    api_hist["sam_keyed_calls_batch"] = int(api_hist.get("sam_keyed_calls_batch") or 0) + int(
        rs.get("keyed_calls_spent") or 0
    )
    if mark_public_extract_streamed:
        api_hist["last_public_extract_stream_at"] = now_val.isoformat()
    api_hist["last_run_at"] = now_val.isoformat()
    meta["step2_api_usage"] = api_hist
    batch.meta_json = meta
    flag_modified(batch, "meta_json")
    db.add(batch)


def ensure_batch_public_extract_hex_resolution(
    db: Session,
    batch_id: uuid.UUID,
    items: list[UploadBatchItem],
    *,
    use_public_daily_extract: bool = True,
    now: datetime | None = None,
    min_refresh_interval_minutes: int = 360,
    stream_public_extract_fn: Callable[[set[str]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve missing 32-hex SAM notice IDs from cache + throttled free GSA daily stream.

    - Always checks durable local resolve cache first (0 network).
    - When unresolved eligible items remain and ``use_public_daily_extract=True``,
      streams the free GSA daily CSV at most once per ``min_refresh_interval_minutes``
      (unless an injectable ``stream_public_extract_fn`` is provided), scanning ALL
      unresolved eligible items in the batch in a single streaming pass so we never
      re-stream the daily extract wave-by-wave and never store a local mirror.
    - Strictly 0 keyed SAM API calls.
    """
    now_dt = now or _utc_now()
    if not items:
        return {
            "already_had_hex": 0,
            "resolved_from_cache": 0,
            "resolved_from_public_extract": 0,
            "resolved_from_keyed": 0,
            "keyed_calls_spent": 0,
            "keyed_cap_blocked": 0,
            "still_unresolved": 0,
            "public_extract": {"ran": False},
        }

    # First pass: resolve from local cache only (0 network).
    cache_res = resolve_batch_notice_identifiers(
        db,
        batch_id,
        items,
        use_public_daily_extract=False,
        allow_keyed_fallback=False,
        max_keyed_calls=0,
    )
    unresolved_after_cache = max(
        0,
        len(items)
        - int(cache_res.get("already_had_hex") or 0)
        - int(cache_res.get("resolved_from_cache") or 0),
    )
    if not use_public_daily_extract or unresolved_after_cache == 0:
        return cache_res

    # Throttle live free GSA daily CSV streaming per batch unless an explicit test fn is injected.
    should_stream = stream_public_extract_fn is not None
    if not should_stream:
        batch = db.query(UploadBatch).filter(UploadBatch.id == batch_id).first()
        api_hist = dict(((batch.meta_json or {}).get("step2_api_usage") or {})) if batch else {}
        last_stream_dt = _parse_iso_dt(api_hist.get("last_public_extract_stream_at"))
        if last_stream_dt is None or (now_dt - last_stream_dt) >= timedelta(minutes=int(min_refresh_interval_minutes)):
            should_stream = True

    if not should_stream:
        return cache_res

    # Stream ONCE across ALL unresolved eligible Stage 2 items in this batch (not just 12!).
    all_eligible, _ = select_stage2_queue_items(
        db,
        batch_id,
        limit=5000,
        now=now_dt,
        include_stages={STAGE_DOCS_PENDING},
    )
    target_by_id = {it.id: it for it in items}
    for it in all_eligible:
        target_by_id.setdefault(it.id, it)

    stream_res = resolve_batch_notice_identifiers(
        db,
        batch_id,
        list(target_by_id.values()),
        use_public_daily_extract=True,
        allow_keyed_fallback=False,
        max_keyed_calls=0,
        stream_public_extract_fn=stream_public_extract_fn,
    )
    stream_res["resolved_from_cache"] = int(cache_res.get("resolved_from_cache") or 0) + int(
        stream_res.get("resolved_from_cache") or 0
    )
    return stream_res


def run_batch_document_acquisition(
    db: Session,
    batch_id: uuid.UUID,
    *,
    max_items: int = 50,
    use_public_daily_extract: bool = True,
    allow_keyed_fallback: bool = False,
    max_keyed_calls: int = 0,
    allow_ocr: bool = True,
    now: datetime | None = None,
    stream_public_extract_fn: Callable[[set[str]], dict[str, Any]] | None = None,
    keyed_resolve_fn: Callable[[str], dict[str, Any]] | None = None,
    list_resources_fn: Callable[[str], dict[str, Any]] | None = None,
    download_resource_fn: Callable[..., dict[str, Any]] | None = None,
    extract_pages_fn: Callable[..., dict[str, Any]] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Execute one bounded Step 2 document acquisition + extraction pass for a batch.

    1. Selects highest-priority eligible ``docs_pending`` items (Band 1 → 2 → 3).
    2. Resolves SAM 32-hex notice IDs using approved FREE sources first (cache →
       free GSA daily extract stream), only touching keyed SAM API when
       explicitly allowed and strictly under ``100`` calls/day.
    3. Acquires public attachments & amendments, reuses existing valid files &
       Phase 2 extracted-text caches, and updates batch visibility telemetry.
    """
    batch = db.query(UploadBatch).filter(UploadBatch.id == batch_id).first()
    if batch is None:
        return {"ok": False, "error": "batch_not_found", "batch_id": str(batch_id)}

    now_dt = now or _utc_now()
    items = select_next_batch_items_for_docs(db, batch_id, limit=max_items, now=now_dt)

    resolve_summary = resolve_batch_notice_identifiers(
        db,
        batch_id,
        items,
        use_public_daily_extract=use_public_daily_extract,
        allow_keyed_fallback=allow_keyed_fallback,
        max_keyed_calls=max_keyed_calls,
        stream_public_extract_fn=stream_public_extract_fn,
        keyed_resolve_fn=keyed_resolve_fn,
    )

    item_results: list[dict[str, Any]] = []
    agg = Counter()
    for item in items:
        r = acquire_documents_for_batch_item(
            db,
            item,
            allow_ocr=allow_ocr,
            now=now_dt,
            list_resources_fn=list_resources_fn,
            download_resource_fn=download_resource_fn,
            extract_pages_fn=extract_pages_fn,
        )
        item_results.append(r)
        if r.get("skipped_overlapping_batch"):
            agg["overlapping_batch_skipped"] += 1
        for k, v in (r.get("metrics") or {}).items():
            agg[k] += int(v or 0)
        if commit:
            db.commit()

    # Persist cumulative Step 2 API telemetry on batch.meta_json so visibility stays accurate across runs.
    pe_meta = resolve_summary.get("public_extract") if isinstance(resolve_summary.get("public_extract"), dict) else {}
    _record_batch_step2_api_usage(
        db,
        batch_id,
        resolve_summary=resolve_summary,
        agg=agg,
        now_dt=now_dt,
        mark_public_extract_streamed=bool(pe_meta.get("ran") and pe_meta.get("ok")),
    )

    if commit:
        db.commit()
    else:
        db.flush()

    visibility = batch_document_visibility(db, batch_id)
    return {
        "ok": True,
        "batch_id": str(batch_id),
        "processed_items": len(item_results),
        "resolution": resolve_summary,
        "run_metrics": dict(agg),
        "visibility": visibility,
    }


def batch_document_visibility(db: Session, batch_id: uuid.UUID) -> dict[str, Any]:
    """Authoritative Step 2 batch-level visibility report covering all 7 required metrics."""
    batch = db.query(UploadBatch).filter(UploadBatch.id == batch_id).first()
    if batch is None:
        return {"ok": False, "error": "batch_not_found", "batch_id": str(batch_id)}

    items = (
        db.query(UploadBatchItem)
        .filter(UploadBatchItem.batch_id == batch_id)
        .all()
    )

    stage_counts: Counter[str] = Counter()
    band_counts: Counter[int] = Counter()
    hold_counts: Counter[str] = Counter()
    retries_exhausted = 0
    overlapping_reused = 0
    csv_public_attachments_total = 0
    opp_ids: set[uuid.UUID] = set()
    ext_keys: set[str] = set()
    item_run_reused_docs = 0
    item_run_downloaded_docs = 0
    item_run_cache_hits = 0
    item_run_newly_extracted = 0
    amendment_items = 0

    for it in items:
        stage_counts[it.stage] += 1
        if it.stage1_result == "actionable":
            band_counts[int(it.priority_band)] += 1
            csv_public_attachments_total += int(it.public_attachment_count or 0)
        if it.import_disposition == "amended":
            amendment_items += 1
        if it.opportunity_id is not None:
            opp_ids.add(it.opportunity_id)
        if it.external_key:
            ext_keys.add(it.external_key)
        if it.stage != STAGE_EXCLUDED:
            hold_counts[str(it.hold_kind or HOLD_KIND_NONE)] += 1

        ev = it.existing_evidence_json if isinstance(it.existing_evidence_json, dict) else {}
        if ev.get("overlapping_batch_reuse"):
            overlapping_reused += 1
        ds = ev.get("doc_acquisition") if isinstance(ev.get("doc_acquisition"), dict) else {}
        if ds.get("reused_from_overlapping_batch_id"):
            overlapping_reused += 1
        if ds.get("retries_exhausted"):
            retries_exhausted += 1
        m = (
            ds.get("cumulative_metrics")
            if isinstance(ds.get("cumulative_metrics"), dict)
            else ds.get("metrics")
            if isinstance(ds.get("metrics"), dict)
            else {}
        )
        item_run_reused_docs += int(m.get("existing_documents_reused") or 0)
        item_run_downloaded_docs += int(m.get("attachments_downloaded") or 0)
        item_run_cache_hits += int(m.get("extraction_cache_hits") or 0)
        item_run_newly_extracted += int(m.get("documents_newly_extracted") or 0)

    # Query linked SolicitationPackages and PackageDocuments in chunks.
    pkg_ids: set[uuid.UUID] = set()
    opp_id_list = list(opp_ids)
    for i in range(0, len(opp_id_list), 400):
        chunk = opp_id_list[i : i + 400]
        for (pid,) in db.query(SolicitationPackage.id).filter(SolicitationPackage.opportunity_id.in_(chunk)).all():
            pkg_ids.add(pid)
    ext_key_list = list(ext_keys)
    for i in range(0, len(ext_key_list), 400):
        chunk = ext_key_list[i : i + 400]
        for (pid,) in db.query(SolicitationPackage.id).filter(SolicitationPackage.external_key.in_(chunk)).all():
            pkg_ids.add(pid)

    pkg_identified = 0
    pkg_downloaded_total = 0
    pkg_downloaded_this_batch = 0
    pkg_extracted_total = 0
    pkg_access_restricted = 0
    pkg_failed = 0
    pkg_amendment_docs = 0
    pkg_cache_reused = 0
    packages_complete = 0
    packages_partial = 0
    packages_extracted = 0

    batch_id_str = str(batch_id)
    pkg_id_list = list(pkg_ids)
    for i in range(0, len(pkg_id_list), 400):
        chunk = pkg_id_list[i : i + 400]
        for pkg_row in db.query(SolicitationPackage).filter(SolicitationPackage.id.in_(chunk)).all():
            pstat = str(pkg_row.package_status or "").upper()
            estat = str(pkg_row.extraction_status or "").upper()
            if pstat == "COMPLETE":
                packages_complete += 1
            elif pstat == "PARTIAL":
                packages_partial += 1
            if estat == "EXTRACTED":
                packages_extracted += 1
        docs = db.query(PackageDocument).filter(PackageDocument.package_id.in_(chunk)).all()
        for d in docs:
            pkg_identified += 1
            d_meta = d.meta if isinstance(d.meta, dict) else {}
            if d.download_status == "downloaded":
                pkg_downloaded_total += 1
                if str(d_meta.get("batch_id") or "") == batch_id_str and not d_meta.get("reused_download"):
                    pkg_downloaded_this_batch += 1
            elif d.download_status == "access_restricted":
                pkg_access_restricted += 1
            elif d.download_status in {"failed", "missing"}:
                pkg_failed += 1
            if d.extraction_status == "extracted":
                pkg_extracted_total += 1
                if d_meta.get("cache_hit"):
                    pkg_cache_reused += 1
            if d.is_amendment:
                pkg_amendment_docs += 1

    # Reconcile batch download count monotonically against both cumulative per-item
    # metrics and durable PackageDocument provenance so re-attempts can NEVER cause
    # attachments_downloaded to decrease.
    reconciled_downloaded = max(item_run_downloaded_docs, pkg_downloaded_this_batch)
    items_past_stage2 = sum(
        cnt
        for st, cnt in stage_counts.items()
        if st not in {STAGE_EXCLUDED, STAGE_DOCS_PENDING}
    )

    # Spend ledger for this batch from ResearchSpendEvent + batch meta.
    keyed_events = (
        db.query(func.count(ResearchSpendEvent.id))
        .filter(ResearchSpendEvent.batch_id == batch_id)
        .filter(ResearchSpendEvent.model == "sam_gov_keyed")
        .scalar()
        or 0
    )
    openai_spend_batch = (
        db.query(func.coalesce(func.sum(ResearchSpendEvent.estimated_cost_usd), 0.0))
        .filter(ResearchSpendEvent.batch_id == batch_id)
        .filter(ResearchSpendEvent.model != "sam_gov_keyed")
        .filter(ResearchSpendEvent.status.in_(["reserved", "committed"]))
        .scalar()
        or 0.0
    )

    api_meta = dict((batch.meta_json or {}).get("step2_api_usage") or {})
    sam_keyed_batch = max(int(keyed_events), int(api_meta.get("sam_keyed_calls_batch") or 0))
    needs_investigation = int(hold_counts.get(HOLD_KIND_NEEDS_M3_INVESTIGATION, 0))
    owner_action_holds = int(hold_counts.get(HOLD_KIND_OWNER_ACTION, 0))

    return {
        "ok": True,
        "batch_id": str(batch.id),
        "filename": batch.filename,
        "status": batch.status,
        "is_shadow": bool(batch.is_shadow),
        "reference_date": batch.reference_date.isoformat() if batch.reference_date else None,
        "total_items": len(items),
        "actionable_items": sum(band_counts.values()),
        # --- 7 Required Owner Batch-Level Visibility Metrics ---
        "attachments_identified": max(pkg_identified, csv_public_attachments_total),
        "attachments_identified_breakdown": {
            "package_identified_documents": pkg_identified,
            "csv_declared_public_attachments": csv_public_attachments_total,
            "amendment_documents_tracked": pkg_amendment_docs,
        },
        "attachments_downloaded": reconciled_downloaded,
        "existing_documents_reused": max(item_run_reused_docs, max(0, pkg_downloaded_total - reconciled_downloaded)),
        "documents_extracted": pkg_extracted_total,
        "documents_extracted_breakdown": {
            "total_extracted": pkg_extracted_total,
            "newly_extracted_this_batch": item_run_newly_extracted,
            "extraction_cache_reused": max(item_run_cache_hits, pkg_cache_reused),
            "extraction_version": doc_extract.EXTRACTION_VERSION,
        },
        "packages_complete": packages_complete,
        "packages_partial": packages_partial,
        "packages_extracted": packages_extracted,
        "items_past_stage2": items_past_stage2,
        "documents_inaccessible": pkg_access_restricted + pkg_failed,
        "documents_inaccessible_breakdown": {
            "access_restricted_owner_action": pkg_access_restricted,
            "failed_or_missing_transient": pkg_failed,
        },
        "opportunities_requiring_investigation": needs_investigation + owner_action_holds,
        "opportunities_requiring_investigation_breakdown": {
            "needs_m3_investigation": needs_investigation,
            "hold_owner_action": owner_action_holds,
            "retries_exhausted": retries_exhausted,
        },
        "actual_api_usage": {
            "sam_free_public_extract_resolved": int(api_meta.get("sam_free_public_extract_resolved") or 0),
            "sam_cache_hex_resolved": int(api_meta.get("sam_cache_hex_resolved") or 0),
            "sam_unkeyed_list_calls": int(api_meta.get("sam_unkeyed_list_calls") or 0),
            "sam_unkeyed_list_reused": int(api_meta.get("sam_unkeyed_list_reused") or 0),
            "sam_unkeyed_download_calls": int(api_meta.get("sam_unkeyed_download_calls") or 0),
            "sam_keyed_calls_batch": sam_keyed_batch,
            "sam_keyed_calls_today": sam_keyed_calls_used_today(),
            "sam_keyed_daily_limit": effective_sam_keyed_daily_cap(),
            "openai_spend_batch_usd": float(openai_spend_batch),
            "openai_preferred_daily_usd": float(OPENAI_PREFERRED_DAILY_USD),
            "openai_absolute_daily_usd": float(OPENAI_ABSOLUTE_DAILY_USD),
            "openai_monthly_ceiling_usd": float(OPENAI_MONTHLY_CEILING_USD),
        },
        # --- Operational Diagnostics ---
        "overlapping_batch_reused_items": overlapping_reused,
        "amendment_items_detected": amendment_items,
        "stages": dict(stage_counts),
        "priority_bands": {f"band_{k}": v for k, v in sorted(band_counts.items())},
    }
