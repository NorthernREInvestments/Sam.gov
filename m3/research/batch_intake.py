"""Step 1 — Upload-Driven Batch Intake, Deduplication, Conservative Screening & Historical Isolation.

Option B simplified orchestration foundation:
- Pluggable source adapter boundary (SAM.gov CSV active now; DIBBS deferred).
- Single authoritative batch state model (``UploadBatch`` + ``UploadBatchItem``).
- Cross-batch / historical Opportunity matching with ZERO reset of valid existing
  documents or completed research.
- Strictly conservative Stage 1 screening: ONLY objective listing exclusions
  (non-solicitation notice type, inactive status, expired, <4 calendar days).
  NAICS, PSC, title keywords, country, and clause mentions NEVER reject in
  Stage 1 — they produce transparent ranking signals and investigation flags.
- Structural historical isolation: active orchestration queries ONLY
  ``UploadBatchItem`` rows inside ``UploadBatch.status == 'active'`` batches.
"""

from __future__ import annotations

import csv
import hashlib
import re
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import desc, or_
from sqlalchemy.orm import Session

from m3.models import (
    Opportunity,
    PackageDocument,
    SolicitationPackage,
    UploadBatch,
    UploadBatchItem,
)
from m3.policy.owner_rules import (
    HOLD_KIND_NEEDS_M3_INVESTIGATION,
    HOLD_KIND_NONE,
    HOLD_KIND_OWNER_ACTION,
    MIN_CALENDAR_DAYS_BEFORE_CLOSE,
    _default_business_date,
    calendar_days_remaining,
    classify_set_aside,
)

SOURCE_SAM_CSV = "sam_csv"
SOURCE_DIBBS_TXT = "dibbs_txt"
SOURCE_DIBBS_ARCHIVE = "dibbs_archive"

# Authoritative progressive stages on UploadBatchItem
STAGE_IMPORTED = "stage0_imported"
STAGE_EXCLUDED = "stage1_excluded"
STAGE_SCREENED = "stage1_screened"
STAGE_DOCS_PENDING = "stage2_docs_pending"
STAGE_DOCS_READY = "stage2_docs_ready"
STAGE_PRELIM_READY = "stage3_prelim_ready"
STAGE_DEEP_RESEARCH = "stage4_deep_research"
STAGE_QUALIFIED = "stage5_qualified"
STAGE_REJECTED_CONFIRMED = "rejected_confirmed"

# Stage 1 deterministic non-solicitation notice types (objective SAM notice categories)
_NON_ACTIONABLE_NOTICE_TYPES_RE = re.compile(
    r"(?i)^(?:"
    r"presolicitation|"
    r"sources\s+sought|"
    r"special\s+notice|"
    r"intent\s+to\s+bundle.*|"
    r"justification.*|"
    r"fair\s+opportunity.*|"
    r"sale\s+of\s+surplus.*"
    r")$"
)
_AWARD_NOTICE_RE = re.compile(r"(?i)^award\s+notice\b")
_INACTIVE_STATUS_RE = re.compile(r"(?i)^(?:inactive|archived|cancelled|canceled|closed|deleted)$")

# Non-destructive prioritization signals (NEVER used to reject in Stage 1)
_MFG_OR_WHOLESALE_NAICS_RE = re.compile(
    r"(?i)(?:manufacturing|merchant\s+wholesalers|wholesale|retailers|supply|equipment|"
    r"instrument|machinery|chemical|pharmaceutical|computer|electronic|hardware|valve|pipe|hose)"
)
_SERVICE_OR_CONSTRUCTION_NAICS_RE = re.compile(
    r"(?i)(?:contractors|services\b|construction|janitorial|custodial|landscaping|"
    r"repair\s+and\s+maintenance|engineering|architectural|hospitals|offices\s+of|"
    r"colleges|hotels|trucking|warehousing|remediation|waste|consulting|employment|"
    r"security\s+guards|travel|food\s+service)"
)
_SERVICE_OR_CONSTRUCTION_PSC_RE = re.compile(
    r"(?i)(?:services?\b|maintenance\s+of|repair\s+or\s+alteration|construction\s+of|"
    r"janitorial|custodial|landscaping|grounds|guard\s+services|lodging|transportation|"
    r"courier|waste|refuse|sewage|utilities|consulting|training|education|medical\s+services|"
    r"support\s*-|it\s+and\s+telecom.*(?:services|labor|support)|operation\s+of|"
    r"lease\s+or\s+rental|architect|engineering\s+services|demolition|paving|roofing)"
)
_DOMESTIC_COUNTRIES = frozenset({"", "USA", "US", "UNITED STATES", "UNITED S", "UNITED STATES OF AMERICA"})

# Purely informational clause-mention indicators (passed to Stage 2/3 verification, NEVER reject)
_CLAUSE_MENTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("origin_inspection_mention", re.compile(r"(?i)\borigin\s+inspection\b|\binspection\s+at\s+origin\b")),
    ("first_article_mention", re.compile(r"(?i)\bfirst\s+article\b|\b52\.209-[34]\b|\bFAT\b")),
    ("jcp_or_export_tdp_mention", re.compile(r"(?i)\bDD\s*2345\b|\bJCP\b|joint\s+certification\s+program|export[\s-]?controlled")),
    ("piee_mention", re.compile(r"(?i)\bPIEE\b|procurement\s+integrated\s+enterprise\s+environment|\bWAWF\b")),
    ("idiq_or_est_qty_mention", re.compile(r"(?i)\bIDIQ\b|\bID/IQ\b|indefinite[\s-]+delivery|indefinite[\s-]+quantity|estimated\s+quantit")),
    ("dealer_license_mention", re.compile(r"(?i)dealer[\s-]?licen|motor\s+vehicle\s+dealer|federal\s+firearms\s+license")),
)


class DeferredSourceError(NotImplementedError):
    """Raised if a deferred source adapter (e.g. DIBBS) is invoked before owner authorization."""


@dataclass
class ParsedBatchRow:
    row_index: int
    external_key: str
    notice_id: str
    solicitation_number: str
    title: str
    buyer_name: str
    sub_tier_name: str
    procurement_aac: str
    notice_type: str
    status_text: str
    set_aside: str
    naics: str
    psc: str
    pop_country: str
    pop_state: str
    pop_city: str
    pop_zip: str
    deadline_raw: str
    deadline_at: datetime | None
    posted_date_raw: str
    last_updated_raw: str
    inactive_date_raw: str
    public_attachment_count: int
    ivl_enabled: str
    poc_name: str
    poc_email: str
    uei: str
    awardee: str
    description: str
    description_sha: str
    row_fingerprint: str
    raw_columns: dict[str, str]
    duplicate_row_indices: list[int]


class SourceBatchAdapter(Protocol):
    source_type: str

    def parse_file(self, path: Path) -> list[ParsedBatchRow]:
        ...


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_id_token(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]+", "", str(value or "").strip().upper())


def _norm_header(h: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(h or "").strip().lower()).strip()


def parse_sam_date(raw: Any) -> datetime | None:
    """Parse SAM.gov CSV date formats reliably into UTC datetimes."""
    s = str(raw or "").strip()
    if not s:
        return None
    # e.g. "Dec 22, 2026" or "Dec 22, 2026 02:00 PM EST"
    m = re.search(r"([A-Z][a-z]{2})\s+(\d{1,2}),\s+(\d{4})", s)
    if m:
        try:
            d = datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%b %d %Y").date()
            return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc)
        except ValueError:
            pass
    # ISO YYYY-MM-DD[T...]
    m2 = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m2:
        try:
            d = date(int(m2.group(1)), int(m2.group(2)), int(m2.group(3)))
            return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc)
        except ValueError:
            pass
    # US MM/DD/YYYY
    m3 = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m3:
        try:
            d = date(int(m3.group(3)), int(m3.group(1)), int(m3.group(2)))
            return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def _safe_int(val: Any, default: int = 0) -> int:
    s = str(val or "").strip()
    if not s:
        return default
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return default


def _compute_row_fingerprint(
    *,
    title: str,
    deadline_at: datetime | None,
    set_aside: str,
    notice_type: str,
    public_attachment_count: int,
    last_updated_raw: str,
    description_sha: str,
) -> str:
    dl = deadline_at.date().isoformat() if deadline_at else ""
    parts = [
        title.strip().lower(),
        dl,
        set_aside.strip().lower(),
        notice_type.strip().lower(),
        str(public_attachment_count),
        last_updated_raw.strip(),
        description_sha,
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:40]


class SamCsvBatchAdapter:
    """Adapter for owner-uploaded SAM.gov CSV exports (handles all 27 standard columns)."""

    source_type = SOURCE_SAM_CSV

    _HEADER_MAP: dict[str, tuple[str, ...]] = {
        "notice_id": ("notice id", "noticeid", "opportunity id"),
        "solicitation_number": ("solicitation number", "solicitation no", "sol number", "sol no", "solicitation"),
        "title": ("opportunity title", "title", "notice title"),
        "buyer_name": ("contracting office", "department ind agency", "department agency", "department", "agency", "office"),
        "sub_tier_name": ("sub tier name", "sub tier"),
        "procurement_aac": ("procurement aac code", "aac code"),
        "notice_type": ("contract opportunity type", "opportunity type", "notice type", "type", "base type"),
        "status_text": ("status", "active"),
        "set_aside": ("current set aside", "set aside", "type of set aside description", "type of set aside"),
        "naics": ("naics", "naics code", "naics codes"),
        "psc": ("psc", "classification code", "psc code", "fsc code", "classification"),
        "pop_country": ("place of performance country", "pop country", "country"),
        "pop_state": ("place of performance state", "pop state", "state"),
        "pop_city": ("place of performance city", "pop city", "place of performance"),
        "pop_zip": ("place of performance zip", "pop zip", "zip"),
        "deadline_raw": ("current response date", "response date", "response deadline", "deadline", "offers due date"),
        "posted_date_raw": ("last published date", "posted date", "publish date", "date posted"),
        "last_updated_raw": ("last updated date", "updated date"),
        "inactive_date_raw": ("inactive date",),
        "public_attachment_count": ("package attachment count public", "attachment count", "public attachment count"),
        "ivl_enabled": ("interested vendor list ivl enabled", "ivl enabled"),
        "poc_name": ("poc name", "primary contact fullname", "contact name"),
        "poc_email": ("poc email", "primary contact email", "contact email"),
        "uei": ("unique entity id", "uei"),
        "awardee": ("legal business name", "awardee", "awardee name"),
        "description": ("description",),
    }

    def _resolve_headers(self, fieldnames: list[str]) -> dict[str, str]:
        norm_to_orig = {_norm_header(h): h for h in fieldnames if h is not None}
        resolved: dict[str, str] = {}
        for canonical, aliases in self._HEADER_MAP.items():
            for alias in aliases:
                if alias in norm_to_orig:
                    resolved[canonical] = norm_to_orig[alias]
                    break
        return resolved

    def parse_file(self, path: Path) -> list[ParsedBatchRow]:
        rows: list[ParsedBatchRow] = []
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            fieldnames = list(reader.fieldnames or [])
            col_map = self._resolve_headers(fieldnames)

            def _get(raw: dict[str, Any], key: str) -> str:
                orig = col_map.get(key)
                if not orig:
                    return ""
                return str(raw.get(orig) or "").strip()

            for idx, raw in enumerate(reader, start=1):
                notice_id = _get(raw, "notice_id")
                sol_num = _get(raw, "solicitation_number") or notice_id
                key_seed = notice_id or sol_num
                ext_key = f"sam_notice:{normalize_id_token(key_seed)}" if key_seed else ""
                title = _get(raw, "title")
                buyer_name = _get(raw, "buyer_name") or _get(raw, "sub_tier_name")
                notice_type = _get(raw, "notice_type")
                status_text = _get(raw, "status_text")
                set_aside = _get(raw, "set_aside")
                naics = _get(raw, "naics")
                psc = _get(raw, "psc")
                pop_country = _get(raw, "pop_country")
                pop_state = _get(raw, "pop_state")
                pop_city = _get(raw, "pop_city")
                pop_zip = _get(raw, "pop_zip")
                deadline_raw = _get(raw, "deadline_raw")
                deadline_at = parse_sam_date(deadline_raw)
                posted_date_raw = _get(raw, "posted_date_raw")
                last_updated_raw = _get(raw, "last_updated_raw")
                inactive_date_raw = _get(raw, "inactive_date_raw")
                att_count = max(0, _safe_int(_get(raw, "public_attachment_count"), 0))
                description = _get(raw, "description")
                desc_sha = hashlib.sha256(description.encode("utf-8")).hexdigest()[:24] if description else ""
                fp = _compute_row_fingerprint(
                    title=title,
                    deadline_at=deadline_at,
                    set_aside=set_aside,
                    notice_type=notice_type,
                    public_attachment_count=att_count,
                    last_updated_raw=last_updated_raw,
                    description_sha=desc_sha,
                )
                # Keep trimmed column provenance (cap long description copy to avoid bloat).
                clean_cols = {
                    str(k).strip(): (str(v).strip()[:400] if str(k).strip().lower() == "description" else str(v).strip())
                    for k, v in raw.items()
                    if k is not None and str(v or "").strip() != ""
                }
                rows.append(
                    ParsedBatchRow(
                        row_index=idx,
                        external_key=ext_key,
                        notice_id=notice_id,
                        solicitation_number=sol_num,
                        title=title,
                        buyer_name=buyer_name[:255],
                        sub_tier_name=_get(raw, "sub_tier_name")[:255],
                        procurement_aac=_get(raw, "procurement_aac")[:64],
                        notice_type=notice_type[:128],
                        status_text=status_text[:64],
                        set_aside=set_aside[:255],
                        naics=naics[:255],
                        psc=psc[:255],
                        pop_country=pop_country[:64],
                        pop_state=pop_state[:64],
                        pop_city=pop_city[:128],
                        pop_zip=pop_zip[:32],
                        deadline_raw=deadline_raw[:128],
                        deadline_at=deadline_at,
                        posted_date_raw=posted_date_raw[:128],
                        last_updated_raw=last_updated_raw[:128],
                        inactive_date_raw=inactive_date_raw[:128],
                        public_attachment_count=att_count,
                        ivl_enabled=_get(raw, "ivl_enabled")[:32],
                        poc_name=_get(raw, "poc_name")[:128],
                        poc_email=_get(raw, "poc_email")[:128],
                        uei=_get(raw, "uei")[:64],
                        awardee=_get(raw, "awardee")[:255],
                        description=description,
                        description_sha=desc_sha,
                        row_fingerprint=fp,
                        raw_columns=clean_cols,
                        duplicate_row_indices=[],
                    )
                )
        return rows


def get_batch_adapter(source_type: str) -> SourceBatchAdapter:
    st = str(source_type or SOURCE_SAM_CSV).strip().lower()
    if st == SOURCE_SAM_CSV:
        return SamCsvBatchAdapter()
    if st in {SOURCE_DIBBS_TXT, SOURCE_DIBBS_ARCHIVE}:
        raise DeferredSourceError(
            "DIBBS batch intake is deferred until after SAM.gov workflow validation and owner authorization."
        )
    raise ValueError(f"Unsupported upload batch source_type: {source_type}")


def dedupe_parsed_rows(
    rows: list[ParsedBatchRow],
) -> tuple[list[ParsedBatchRow], list[ParsedBatchRow], list[ParsedBatchRow], int]:
    """Separate missing-key rows, award-intel rows, and unique solicitation rows.

    Returns ``(unique_rows, award_rows, missing_key_rows, duplicates_collapsed)``.
    Deterministic winner when duplicate Notice IDs appear inside one CSV:
    prefer higher attachment count, then longer description, then later row.
    """
    unique_by_key: dict[str, ParsedBatchRow] = {}
    award_rows: list[ParsedBatchRow] = []
    missing_key_rows: list[ParsedBatchRow] = []
    duplicates_collapsed = 0

    for row in rows:
        if not row.external_key:
            missing_key_rows.append(row)
            continue
        if _AWARD_NOTICE_RE.search(row.notice_type):
            award_rows.append(row)
            continue
        existing = unique_by_key.get(row.external_key)
        if existing is None:
            unique_by_key[row.external_key] = row
            continue
        duplicates_collapsed += 1
        # Keep richest row while preserving all collapsed row indices.
        existing_rank = (existing.public_attachment_count, len(existing.description), existing.row_index)
        new_rank = (row.public_attachment_count, len(row.description), row.row_index)
        if new_rank > existing_rank:
            row.duplicate_row_indices = list(existing.duplicate_row_indices) + [existing.row_index]
            unique_by_key[row.external_key] = row
        else:
            existing.duplicate_row_indices.append(row.row_index)

    return list(unique_by_key.values()), award_rows, missing_key_rows, duplicates_collapsed


def compute_priority_signals(
    row: ParsedBatchRow,
    *,
    reference_date: date | None = None,
    held_set_aside_programs: set[str] | None = None,
) -> dict[str, Any]:
    """Compute transparent, NON-DESTRUCTIVE prioritization signals & investigation flags.

    Hard owner rule: NAICS, PSC, title keywords, country, and clause mentions
    must NEVER trigger unsupported Stage 1 rejection. They rank work and tell
    Stages 2–3 what to verify.
    """
    score = 20
    investigation_flags: list[str] = []

    sa = classify_set_aside(row.set_aside, held_programs=held_set_aside_programs)
    if sa["preferred"]:
        score += 25  # Owner Rule 1: Small Business set-asides receive preference
    elif sa["category"] == "unrestricted_federal":
        score += 5   # Owner Rule 1: Unrestricted federal solicitations are acceptable
    elif sa["category"] == "restricted_program_unheld":
        score -= 10
        investigation_flags.append(f"verify_set_aside_program:{sa['program']}")
    elif sa["requires_verification"]:
        investigation_flags.append("verify_set_aside_from_documents")

    # NAICS + PSC signal (ranking only — zero rejection)
    is_mfg_naics = bool(_MFG_OR_WHOLESALE_NAICS_RE.search(row.naics))
    is_svc_naics = bool(_SERVICE_OR_CONSTRUCTION_NAICS_RE.search(row.naics))
    is_svc_psc = bool(_SERVICE_OR_CONSTRUCTION_PSC_RE.search(row.psc))
    if is_svc_naics and is_svc_psc:
        naics_psc_signal = "service_or_construction_signal"
        score -= 20
        investigation_flags.append("verify_product_vs_service_in_docs")
    elif is_mfg_naics and not is_svc_psc:
        naics_psc_signal = "likely_product_mfg_or_wholesale"
        score += 30
    elif is_svc_naics or is_svc_psc:
        naics_psc_signal = "mixed_or_ambiguous_naics_psc"
        score += 5
        investigation_flags.append("verify_product_vs_service_in_docs")
    else:
        naics_psc_signal = "unspecified_or_other_naics_psc"
        score += 10
        if not row.naics and not row.psc:
            investigation_flags.append("missing_naics_and_psc")

    # Attachments
    if row.public_attachment_count > 0:
        score += 15
    else:
        investigation_flags.append("zero_public_attachments_in_csv")

    # Place of performance country (flag for ship-to verification, never hard-reject)
    country_norm = row.pop_country.strip().upper()
    if country_norm not in _DOMESTIC_COUNTRIES:
        country_signal = f"non_us_pop_country:{country_norm}"
        score -= 15
        investigation_flags.append(f"verify_ship_to_destination:{country_norm}")
    else:
        country_signal = "domestic_or_unspecified"

    # Deadline urgency window
    days_left = calendar_days_remaining(row.deadline_at, reference_date=reference_date)
    if days_left is None:
        investigation_flags.append("verify_deadline_in_documents")
    elif 4 <= days_left <= 10:
        score += 10
    elif 11 <= days_left <= 30:
        score += 5

    # Clause mention flags in CSV title/description (informational only — never reject)
    text_blob = f"{row.title}\n{row.description[:4000]}"
    clause_mentions = [name for name, rx in _CLAUSE_MENTION_PATTERNS if rx.search(text_blob)]
    for cm in clause_mentions:
        investigation_flags.append(f"verify_clause_context:{cm}")

    # Transparent deterministic band assignment (ranking ONLY — never rejects):
    # Band 1: clear product NAICS/PSC signal + domestic/unspecified POP + acceptable set-aside
    # Band 3: lower commercial signal (service/construction NAICS+PSC, non-US POP, or unheld restricted program)
    # Band 2: ambiguous, mixed, or unspecified listings requiring investigation
    if (
        naics_psc_signal == "service_or_construction_signal"
        or country_signal != "domestic_or_unspecified"
        or not sa["acceptable"]
    ):
        band = 3
    elif naics_psc_signal == "likely_product_mfg_or_wholesale":
        band = 1
    else:
        band = 2

    return {
        "priority_band": band,
        "priority_score": score,
        "set_aside": sa,
        "naics_psc_signal": naics_psc_signal,
        "country_signal": country_signal,
        "public_attachment_count": row.public_attachment_count,
        "calendar_days_remaining": days_left,
        "clause_mentions": clause_mentions,
        "investigation_flags": investigation_flags,
    }


def conservative_screen_row(
    row: ParsedBatchRow,
    *,
    reference_date: date | None = None,
    min_lead_days: int = MIN_CALENDAR_DAYS_BEFORE_CLOSE,
    held_set_aside_programs: set[str] | None = None,
) -> dict[str, Any]:
    """Strictly conservative Stage 1 screening aligned with Owner Rules 1–10.

    Objective deterministic Stage 1 exclusions ONLY:
    1. Non-solicitation notice type (Presolicitation / Sources Sought / Special Notice).
    2. Explicitly inactive/archived/cancelled listing status.
    3. Expired response date (< 0 calendar days remaining).
    4. Below minimum calendar-day lead time (< 4 calendar days by Owner Rule 2).

    Everything else stays actionable and is ranked by transparent priority signals.
    """
    signals = compute_priority_signals(
        row,
        reference_date=reference_date,
        held_set_aside_programs=held_set_aside_programs,
    )
    days_left = signals["calendar_days_remaining"]

    if _INACTIVE_STATUS_RE.search(row.status_text):
        return {
            "stage1_result": "excluded",
            "stage1_reason": f"inactive_status:{row.status_text.lower()}",
            "stage": STAGE_EXCLUDED,
            "hold_kind": HOLD_KIND_NONE,
            "hold_reason": None,
            "signals": signals,
        }

    if _NON_ACTIONABLE_NOTICE_TYPES_RE.search(row.notice_type):
        return {
            "stage1_result": "excluded",
            "stage1_reason": f"non_actionable_notice_type:{row.notice_type}",
            "stage": STAGE_EXCLUDED,
            "hold_kind": HOLD_KIND_NONE,
            "hold_reason": None,
            "signals": signals,
        }

    if days_left is not None and days_left < 0:
        dl_iso = row.deadline_at.date().isoformat() if row.deadline_at else "unknown"
        return {
            "stage1_result": "excluded",
            "stage1_reason": f"expired_past_deadline:{dl_iso}",
            "stage": STAGE_EXCLUDED,
            "hold_kind": HOLD_KIND_NONE,
            "hold_reason": None,
            "signals": signals,
        }

    if days_left is not None and days_left < int(min_lead_days):
        return {
            "stage1_result": "excluded",
            "stage1_reason": f"closes_within_{int(min_lead_days)}_calendar_days",
            "stage": STAGE_EXCLUDED,
            "hold_kind": HOLD_KIND_NONE,
            "hold_reason": None,
            "signals": signals,
        }

    # Actionable — determine whether M3 has automated investigation work to do.
    hold_kind = HOLD_KIND_NEEDS_M3_INVESTIGATION
    hold_reason = (
        "public_attachments_awaiting_acquisition"
        if row.public_attachment_count > 0
        else "missing_public_attachments_check_sam_listing"
    )
    return {
        "stage1_result": "actionable",
        "stage1_reason": "passed_conservative_stage1",
        "stage": STAGE_DOCS_PENDING,
        "hold_kind": hold_kind,
        "hold_reason": hold_reason,
        "signals": signals,
    }


def inspect_existing_opportunity_evidence(
    db: Session,
    opp: Opportunity,
    *,
    doc_counts_by_opp: dict[uuid.UUID, int] | None = None,
) -> dict[str, Any]:
    """Inventory valid existing documents & research on an Opportunity without mutating it."""
    raw = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    pkg_ret = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
    doc_cap = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    supp = raw.get("supplier_research") if isinstance(raw.get("supplier_research"), dict) else {}

    pkg_doc_count = (
        doc_counts_by_opp.get(opp.id, 0)
        if doc_counts_by_opp is not None
        else int(pkg_ret.get("downloaded_count") or 0)
    )
    downloaded_count = max(pkg_doc_count, int(pkg_ret.get("downloaded_count") or 0))
    has_docs = downloaded_count > 0
    has_extracted_text = bool(doc_cap.get("extracted_text") or raw.get("package_text") or dual.get("segments_total"))
    dual_complete = bool(dual.get("complete"))
    has_historical = bool(hist and (hist.get("awards") or hist.get("at") or hist.get("outcome")))
    has_supplier = bool(supp and (supp.get("match_count") is not None or supp.get("at")))
    readiness = str(getattr(opp, "readiness_stage", None) or "")
    research_status = str(raw.get("research_status") or "")

    return {
        "opportunity_id": str(opp.id),
        "has_docs": has_docs,
        "doc_count": downloaded_count,
        "has_extracted_text": has_extracted_text,
        "dual_pass_complete": dual_complete,
        "has_historical_research": has_historical,
        "has_supplier_research": has_supplier,
        "readiness_stage": readiness or None,
        "prior_research_status": research_status or None,
        "prior_deadline_at": opp.deadline_at.date().isoformat() if opp.deadline_at else None,
        "prior_title": (opp.title or "")[:160],
    }


def detect_amendment_changes(
    row: ParsedBatchRow,
    existing_opp: Opportunity | None,
    prior_batch_item: UploadBatchItem | None,
) -> dict[str, Any]:
    """Identify objective amendment deltas against a prior batch item or existing Opportunity."""
    changes: dict[str, Any] = {}
    if prior_batch_item is not None:
        if prior_batch_item.row_fingerprint and prior_batch_item.row_fingerprint == row.row_fingerprint:
            return {}
        old_dl = prior_batch_item.deadline_at.date().isoformat() if prior_batch_item.deadline_at else None
        new_dl = row.deadline_at.date().isoformat() if row.deadline_at else None
        if old_dl != new_dl:
            changes["deadline_at"] = {"old": old_dl, "new": new_dl}
        if int(prior_batch_item.public_attachment_count or 0) != row.public_attachment_count:
            changes["public_attachment_count"] = {
                "old": int(prior_batch_item.public_attachment_count or 0),
                "new": row.public_attachment_count,
            }
        if (prior_batch_item.title or "").strip() != row.title.strip():
            changes["title"] = {"old": (prior_batch_item.title or "")[:120], "new": row.title[:120]}
        if (prior_batch_item.set_aside or "").strip() != row.set_aside.strip():
            changes["set_aside"] = {"old": prior_batch_item.set_aside, "new": row.set_aside}
        if not changes and prior_batch_item.row_fingerprint != row.row_fingerprint:
            changes["description_or_updated_date"] = {"changed": True}
        return changes

    if existing_opp is not None:
        old_dl = existing_opp.deadline_at.date().isoformat() if existing_opp.deadline_at else None
        new_dl = row.deadline_at.date().isoformat() if row.deadline_at else None
        if old_dl and new_dl and old_dl != new_dl:
            changes["deadline_at"] = {"old": old_dl, "new": new_dl}
        if existing_opp.title and row.title and existing_opp.title.strip().lower() != row.title.strip().lower():
            changes["title"] = {"old": existing_opp.title[:120], "new": row.title[:120]}
        if existing_opp.set_aside and row.set_aside and existing_opp.set_aside.strip().lower() != row.set_aside.strip().lower():
            changes["set_aside"] = {"old": existing_opp.set_aside, "new": row.set_aside}
    return changes


def _stage_with_reused_evidence(
    screen: dict[str, Any],
    import_disposition: str,
    existing_evidence: dict[str, Any],
    *,
    prior_active_item: UploadBatchItem | None = None,
    row_fingerprint: str = "",
) -> tuple[str, str, str | None, dict[str, Any]]:
    """Advance initial stage when unchanged valid research already exists — never reset.

    Also prevents overlapping active batches from independently reprocessing the
    same unchanged solicitation (matching ``row_fingerprint``).
    """
    overlap_meta: dict[str, Any] = {}
    if screen["stage1_result"] == "excluded":
        return STAGE_EXCLUDED, HOLD_KIND_NONE, None, overlap_meta

    if import_disposition == "amended":
        # Amended notice keeps existing unchanged docs/evidence, but must re-check attachments.
        return (
            STAGE_DOCS_PENDING,
            HOLD_KIND_NEEDS_M3_INVESTIGATION,
            "amendment_detected_check_new_attachments",
            overlap_meta,
        )

    # Cross-batch overlap coordination: if an active prior batch already processed
    # (or confirmed an owner access hold on) this exact unchanged solicitation,
    # inherit its stage/hold instead of queueing redundant downloads/extraction.
    if (
        import_disposition == "unchanged_reused"
        and prior_active_item is not None
        and row_fingerprint
        and prior_active_item.row_fingerprint == row_fingerprint
    ):
        prior_stage = str(prior_active_item.stage or "")
        prior_hold = str(prior_active_item.hold_kind or HOLD_KIND_NONE)
        if prior_stage in {STAGE_DOCS_READY, STAGE_PRELIM_READY, STAGE_DEEP_RESEARCH, STAGE_QUALIFIED}:
            overlap_meta = {
                "reused_from_overlapping_batch_id": str(prior_active_item.batch_id),
                "reused_from_item_id": str(prior_active_item.id),
                "inherited_stage": prior_stage,
                "reason": "unchanged_solicitation_already_processed_in_active_batch",
            }
            return prior_stage, prior_hold, prior_active_item.hold_reason, overlap_meta
        if prior_hold == HOLD_KIND_OWNER_ACTION:
            overlap_meta = {
                "reused_from_overlapping_batch_id": str(prior_active_item.batch_id),
                "reused_from_item_id": str(prior_active_item.id),
                "inherited_stage": prior_stage or STAGE_DOCS_PENDING,
                "reason": "unchanged_solicitation_owner_hold_inherited",
            }
            return prior_stage or STAGE_DOCS_PENDING, HOLD_KIND_OWNER_ACTION, prior_active_item.hold_reason, overlap_meta

    if import_disposition == "unchanged_reused" and existing_evidence:
        readiness = str(existing_evidence.get("readiness_stage") or "")
        if readiness in {"quote_worthy", "commercially_verified", "financeable_candidate", "bid_ready", "owner_approved", "submitted", "awarded"}:
            return STAGE_QUALIFIED, HOLD_KIND_NONE, None, overlap_meta
        if existing_evidence.get("dual_pass_complete"):
            return STAGE_DEEP_RESEARCH, HOLD_KIND_NONE, None, overlap_meta
        if existing_evidence.get("has_docs") and existing_evidence.get("has_extracted_text"):
            return STAGE_DOCS_READY, HOLD_KIND_NONE, None, overlap_meta

    return screen["stage"], screen["hold_kind"], screen["hold_reason"], overlap_meta


def _load_existing_opportunity_index(
    db: Session,
    unique_rows: list[ParsedBatchRow],
) -> tuple[dict[str, Opportunity], dict[uuid.UUID, int]]:
    """Bulk-load matching historical Opportunity rows and durable PackageDocument counts."""
    if not unique_rows:
        return {}, {}

    sol_candidates = sorted({r.solicitation_number for r in unique_rows if r.solicitation_number})
    ext_candidates = sorted({r.external_key for r in unique_rows if r.external_key})
    nid_candidates = sorted({r.notice_id for r in unique_rows if r.notice_id})

    matched_opps: list[Opportunity] = []
    # Chunk IN queries so large 2,000+ row batches stay fast on Postgres and SQLite.
    chunk_size = 400
    all_sol_tokens = sorted(set(sol_candidates + nid_candidates))
    for i in range(0, max(len(all_sol_tokens), len(ext_candidates)), chunk_size):
        s_chunk = all_sol_tokens[i : i + chunk_size]
        e_chunk = ext_candidates[i : i + chunk_size]
        clauses = []
        if s_chunk:
            clauses.append(Opportunity.solicitation_number.in_(s_chunk))
        if e_chunk:
            clauses.append(Opportunity.external_key.in_(e_chunk))
        if clauses:
            matched_opps.extend(db.query(Opportunity).filter(or_(*clauses)).all())

    by_key: dict[str, Opportunity] = {}
    opp_ids: list[uuid.UUID] = []
    for opp in matched_opps:
        opp_ids.append(opp.id)
        if opp.external_key:
            by_key.setdefault(str(opp.external_key), opp)
        if opp.solicitation_number:
            by_key.setdefault(f"sam_notice:{normalize_id_token(opp.solicitation_number)}", opp)
            by_key.setdefault(str(opp.solicitation_number).strip(), opp)

    doc_counts: dict[uuid.UUID, int] = {}
    if opp_ids:
        for i in range(0, len(opp_ids), chunk_size):
            id_chunk = opp_ids[i : i + chunk_size]
            pkgs = (
                db.query(SolicitationPackage.id, SolicitationPackage.opportunity_id)
                .filter(SolicitationPackage.opportunity_id.in_(id_chunk))
                .all()
            )
            pkg_to_opp = {pid: oid for pid, oid in pkgs if oid is not None}
            if pkg_to_opp:
                docs = (
                    db.query(PackageDocument.package_id)
                    .filter(PackageDocument.package_id.in_(list(pkg_to_opp.keys())))
                    .filter(PackageDocument.download_status == "downloaded")
                    .all()
                )
                for (pid,) in docs:
                    oid = pkg_to_opp.get(pid)
                    if oid is not None:
                        doc_counts[oid] = doc_counts.get(oid, 0) + 1

    return by_key, doc_counts


def _load_prior_batch_items(
    db: Session,
    ext_keys: list[str],
) -> dict[str, UploadBatchItem]:
    """Load most recent active non-shadow UploadBatchItem per external_key for amendment & overlap tracking."""
    if not ext_keys:
        return {}
    prior: dict[str, UploadBatchItem] = {}
    chunk_size = 400
    for i in range(0, len(ext_keys), chunk_size):
        chunk = ext_keys[i : i + chunk_size]
        rows = (
            db.query(UploadBatchItem)
            .join(UploadBatch, UploadBatch.id == UploadBatchItem.batch_id)
            .filter(UploadBatch.is_shadow.is_(False))
            .filter(UploadBatch.status != "archived")
            .filter(UploadBatchItem.external_key.in_(chunk))
            .order_by(desc(UploadBatchItem.created_at))
            .all()
        )
        for item in rows:
            prior.setdefault(item.external_key, item)
    return prior


def ingest_upload_batch(
    db: Session,
    path: Path,
    *,
    source_type: str = SOURCE_SAM_CSV,
    filename: str | None = None,
    reference_date: date | None = None,
    min_lead_days: int = MIN_CALENDAR_DAYS_BEFORE_CLOSE,
    is_shadow: bool = False,
    persist_new_opportunities: bool = True,
    allow_duplicate_file: bool = False,
    priority_weight: int = 100,
    uploaded_by: uuid.UUID | None = None,
    held_set_aside_programs: set[str] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Ingest, deduplicate, screen conservatively, and persist an owner upload batch.

    - Preserves all historical Opportunity records and never resets existing valid
      documents or completed research.
    - When ``is_shadow=True``, creates an isolated ``status='shadow'`` batch and
      never creates or modifies ``Opportunity`` rows.
    """
    adapter = get_batch_adapter(source_type)
    sha = file_sha256(path)
    fname = filename or path.name

    if not is_shadow and not allow_duplicate_file:
        existing_batch = (
            db.query(UploadBatch)
            .filter(UploadBatch.file_sha256 == sha)
            .filter(UploadBatch.is_shadow.is_(False))
            .filter(UploadBatch.status != "archived")
            .order_by(desc(UploadBatch.created_at))
            .first()
        )
        if existing_batch is not None:
            return {
                "ok": True,
                "duplicate_file_skipped": True,
                "batch_id": str(existing_batch.id),
                "filename": existing_batch.filename,
                "file_sha256": sha,
                "counts": dict(existing_batch.counts_json or {}),
                "note": "Identical upload batch already ingested — prevented duplicate processing.",
            }

    ref_date = reference_date or _default_business_date()
    parsed = adapter.parse_file(path)
    unique_rows, award_rows, missing_key_rows, dupes_collapsed = dedupe_parsed_rows(parsed)

    opp_index, doc_counts = _load_existing_opportunity_index(db, unique_rows)
    prior_items = _load_prior_batch_items(db, [r.external_key for r in unique_rows])

    batch = UploadBatch(
        source_type=adapter.source_type,
        filename=fname[:255],
        file_sha256=sha,
        status="shadow" if is_shadow else "active",
        is_shadow=is_shadow,
        priority_weight=int(priority_weight),
        reference_date=ref_date,
        uploaded_by=uploaded_by,
        counts_json={},
        meta_json={
            "min_lead_days": int(min_lead_days),
            "reference_date": ref_date.isoformat(),
            "persist_new_opportunities": bool(persist_new_opportunities and not is_shadow),
        },
    )
    db.add(batch)
    db.flush()

    disposition_counts: Counter[str] = Counter()
    stage_counts: Counter[str] = Counter()
    stage1_reason_counts: Counter[str] = Counter()
    band_counts: Counter[int] = Counter()
    set_aside_counts: Counter[str] = Counter()
    reusable_docs = 0
    reusable_dual_complete = 0
    overlapping_unchanged_reused = 0
    actionable_attachments = 0
    actionable_with_attachments = 0
    now_utc = datetime.now(timezone.utc)

    for row in unique_rows:
        existing_opp = (
            opp_index.get(row.external_key)
            or opp_index.get(row.solicitation_number)
            or opp_index.get(row.notice_id)
        )
        prior_item = prior_items.get(row.external_key)
        existing_ev = (
            inspect_existing_opportunity_evidence(db, existing_opp, doc_counts_by_opp=doc_counts)
            if existing_opp is not None
            else {}
        )

        amendment_changes: dict[str, Any] = {}
        if existing_opp is None and prior_item is None:
            import_disp = "new"
        else:
            amendment_changes = detect_amendment_changes(row, existing_opp, prior_item)
            import_disp = "amended" if amendment_changes else "unchanged_reused"

        if existing_ev.get("has_docs"):
            reusable_docs += 1
        if existing_ev.get("dual_pass_complete"):
            reusable_dual_complete += 1

        screen = conservative_screen_row(
            row,
            reference_date=ref_date,
            min_lead_days=min_lead_days,
            held_set_aside_programs=held_set_aside_programs,
        )
        stage, hold_kind, hold_reason, overlap_meta = _stage_with_reused_evidence(
            screen,
            import_disp,
            existing_ev,
            prior_active_item=prior_item,
            row_fingerprint=row.row_fingerprint,
        )
        if overlap_meta:
            overlapping_unchanged_reused += 1
            existing_ev = {**existing_ev, "overlapping_batch_reuse": overlap_meta}
        signals = screen["signals"]

        # Create a clean Opportunity record for brand-new actionable rows only when
        # live persistence is enabled (never in shadow mode; never injecting into legacy auto_pipeline).
        linked_opp_id = existing_opp.id if existing_opp is not None else None
        if (
            linked_opp_id is None
            and persist_new_opportunities
            and not is_shadow
            and screen["stage1_result"] == "actionable"
        ):
            new_opp = Opportunity(
                external_key=row.external_key,
                solicitation_number=row.solicitation_number[:255] if row.solicitation_number else None,
                title=(row.title or row.solicitation_number or "Untitled")[:500],
                display_title=(row.title or row.solicitation_number or "Untitled")[:500],
                buyer_name=row.buyer_name[:255] or "Federal",
                source_key="sam_gov",
                procurement_type=row.notice_type[:64] or None,
                deadline_at=row.deadline_at,
                set_aside=row.set_aside[:64] or None,
                geo_state=row.pop_state[:8] or None,
                geo_location=", ".join(p for p in (row.pop_city, row.pop_state, row.pop_country) if p)[:255] or None,
                status="saved",
                raw_evidence={
                    "notice_id": row.notice_id,
                    "batch_origin": {
                        "batch_id": str(batch.id),
                        "filename": fname,
                        "ingested_at": now_utc.isoformat(),
                    },
                    "naics": row.naics,
                    "psc": row.psc,
                    "set_aside_full": row.set_aside,
                    "pop_country": row.pop_country,
                    "public_attachment_count": row.public_attachment_count,
                },
            )
            db.add(new_opp)
            db.flush()
            linked_opp_id = new_opp.id

        item = UploadBatchItem(
            batch_id=batch.id,
            opportunity_id=linked_opp_id,
            external_key=row.external_key,
            notice_id=row.notice_id[:255] if row.notice_id else None,
            solicitation_number=row.solicitation_number[:255] if row.solicitation_number else None,
            title=row.title,
            buyer_name=row.buyer_name,
            notice_type=row.notice_type,
            set_aside=row.set_aside,
            naics=row.naics,
            psc=row.psc,
            pop_country=row.pop_country,
            deadline_at=row.deadline_at,
            public_attachment_count=row.public_attachment_count,
            import_disposition=import_disp,
            stage=stage,
            stage1_result=screen["stage1_result"],
            stage1_reason=screen["stage1_reason"],
            hold_kind=hold_kind,
            hold_reason=hold_reason,
            priority_band=int(signals["priority_band"]),
            priority_score=int(signals["priority_score"]),
            priority_signals_json=signals,
            existing_evidence_json=existing_ev,
            amendment_changes_json=amendment_changes,
            row_fingerprint=row.row_fingerprint,
            duplicate_rows_collapsed=len(row.duplicate_row_indices),
            row_payload_json={
                "row_index": row.row_index,
                "duplicate_row_indices": row.duplicate_row_indices,
                "sub_tier_name": row.sub_tier_name,
                "procurement_aac": row.procurement_aac,
                "pop_state": row.pop_state,
                "pop_city": row.pop_city,
                "pop_zip": row.pop_zip,
                "posted_date_raw": row.posted_date_raw,
                "last_updated_raw": row.last_updated_raw,
                "inactive_date_raw": row.inactive_date_raw,
                "poc_name": row.poc_name,
                "poc_email": row.poc_email,
                "description_sha": row.description_sha,
                "description_excerpt": (row.description or "")[:1500],
            },
            last_progressed_at=now_utc if stage != STAGE_EXCLUDED else None,
        )
        db.add(item)

        disposition_counts[import_disp] += 1
        stage_counts[stage] += 1
        stage1_reason_counts[f"{screen['stage1_result']}:{screen['stage1_reason']}"] += 1
        if screen["stage1_result"] == "actionable":
            band_counts[int(signals["priority_band"])] += 1
            set_aside_counts[str((signals.get("set_aside") or {}).get("category") or "unknown")] += 1
            actionable_attachments += row.public_attachment_count
            if row.public_attachment_count > 0:
                actionable_with_attachments += 1

    counts = {
        "total_rows_in_file": len(parsed),
        "unique_solicitations": len(unique_rows),
        "duplicates_collapsed_in_file": dupes_collapsed,
        "award_intel_rows": len(award_rows),
        "missing_key_rows": len(missing_key_rows),
        "missing_key_samples": [
            {"row_index": r.row_index, "title": r.title[:100], "notice_type": r.notice_type}
            for r in missing_key_rows[:10]
        ],
        "import_dispositions": dict(disposition_counts),
        "stages": dict(stage_counts),
        "stage1_breakdown": dict(stage1_reason_counts),
        "actionable_total": sum(band_counts.values()),
        "actionable_by_priority_band": {f"band_{k}": v for k, v in sorted(band_counts.items())},
        "actionable_by_set_aside": dict(set_aside_counts),
        "actionable_with_public_attachments": actionable_with_attachments,
        "actionable_public_attachments_total": actionable_attachments,
        "reusable_existing_docs_count": reusable_docs,
        "reusable_existing_dual_pass_complete_count": reusable_dual_complete,
        "overlapping_unchanged_reused": overlapping_unchanged_reused,
    }
    batch.counts_json = counts
    db.add(batch)
    if commit:
        db.commit()
    else:
        db.flush()

    return {
        "ok": True,
        "duplicate_file_skipped": False,
        "batch_id": str(batch.id),
        "source_type": batch.source_type,
        "filename": batch.filename,
        "file_sha256": sha,
        "status": batch.status,
        "is_shadow": batch.is_shadow,
        "reference_date": ref_date.isoformat(),
        "counts": counts,
    }


def query_active_batch_items(
    db: Session,
    *,
    stages: tuple[str, ...] | None = None,
    batch_id: uuid.UUID | None = None,
    limit: int = 100,
) -> list[UploadBatchItem]:
    """Authoritative active-work query — isolates historical backlog by construction.

    Returns ONLY ``UploadBatchItem`` rows inside ``UploadBatch.status == 'active'``
    (non-shadow) batches, ordered by batch priority weight -> priority_band ->
    priority_score desc -> nearest deadline. Unrelated historical ``Opportunity``
    rows are never scanned or pulled into active work.
    """
    q = (
        db.query(UploadBatchItem)
        .join(UploadBatch, UploadBatch.id == UploadBatchItem.batch_id)
        .filter(UploadBatch.status == "active")
        .filter(UploadBatch.is_shadow.is_(False))
        .filter(UploadBatchItem.stage != STAGE_EXCLUDED)
        .filter(UploadBatchItem.stage != STAGE_REJECTED_CONFIRMED)
        .filter(UploadBatchItem.hold_kind != HOLD_KIND_OWNER_ACTION)
    )
    if batch_id is not None:
        q = q.filter(UploadBatchItem.batch_id == batch_id)
    if stages:
        q = q.filter(UploadBatchItem.stage.in_(list(stages)))
    return (
        q.order_by(
            desc(UploadBatch.priority_weight),
            UploadBatchItem.priority_band.asc(),
            desc(UploadBatchItem.priority_score),
            UploadBatchItem.deadline_at.asc().nulls_last(),
        )
        .limit(max(1, int(limit)))
        .all()
    )


def summarize_batch(db: Session, batch_id: uuid.UUID) -> dict[str, Any] | None:
    """Return live batch-level tracking metrics (Section 11)."""
    batch = db.query(UploadBatch).filter(UploadBatch.id == batch_id).first()
    if batch is None:
        return None
    items = db.query(UploadBatchItem).filter(UploadBatchItem.batch_id == batch_id).all()
    stage_c = Counter(i.stage for i in items)
    hold_c = Counter(i.hold_kind for i in items)
    disp_c = Counter(i.import_disposition for i in items)
    band_c = Counter(i.priority_band for i in items if i.stage != STAGE_EXCLUDED)
    return {
        "batch_id": str(batch.id),
        "filename": batch.filename,
        "source_type": batch.source_type,
        "status": batch.status,
        "is_shadow": batch.is_shadow,
        "reference_date": batch.reference_date.isoformat() if batch.reference_date else None,
        "total_items": len(items),
        "import_counts": dict(batch.counts_json or {}),
        "live_stages": dict(stage_c),
        "live_holds": dict(hold_c),
        "live_dispositions": dict(disp_c),
        "live_priority_bands": {f"band_{k}": v for k, v in sorted(band_c.items())},
    }
