"""Federal intake — SAM CSV/API + NextBid + FedSift into one canonical pipeline.

Primary discovery: daily SAM CSV uploads (every row screened + dispositioned).
Supplemental: NextBid (gaps vs SAM/DB) and FedSift (read-only discovery + research).

All unique opportunities share one downstream:
  Deduplication → Canonical record → Preliminary screening → Worth Investigating →
  In Pipeline → Complete Research Audit → Ready for Quote → Sam quotes →
  Ready for Underwriting → lender brief (download-only) → Awaiting Lender →
  yay → Ready to Bid

Deduplicate BEFORE paid API calls / attachment downloads / OpenAI whenever possible.
FedSift scores, NAICS profiles, and automated assessments are never qualification
authority — M3 evaluates the official solicitation independently.

This module never unlocks NextBid spend or raises budgets.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm.attributes import flag_modified

from m3.config import get_settings

CANONICAL_DOWNSTREAM = (
    "disposition → Stage A/B → advanced queue → Stage C → Quote Ready → "
    "Sam quotes → Ready for Underwriting → lender brief → Awaiting Lender → "
    "lender yay → Ready to Bid"
)

FEDERAL_SOURCES = frozenset({"sam_csv", "sam_gov", "sam", "nextbid", "fedsift"})

# Official government solicitation (SAM) controls when sources disagree.
CONTROLLING_SOURCE_ORDER = (
    "sam_csv",
    "sam_gov",
    "sam",
    "nextbid",
    "fedsift",
)

# When NextBid/FedSift/SAM listing lacks attachment bytes, pull via SAM.gov API
# (PDF-budgeted, targeted per opportunity — never a bulk archive mirror).
SAM_ATTACHMENT_FALLBACK_SOURCES = frozenset(
    {"sam_csv", "sam_gov", "sam", "nextbid", "fedsift"}
)

_SOL_NORM_RE = re.compile(r"[^A-Z0-9]+")
_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def _norm_sol(value: Any) -> str:
    return _SOL_NORM_RE.sub("", str(value or "").upper())


def _norm_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def federal_intake_status() -> dict[str, Any]:
    settings = get_settings()
    fedsift: dict[str, Any] = {}
    try:
        from m3.research.fedsift_client import fedsift_status

        fedsift = fedsift_status()
    except Exception as exc:
        fedsift = {"enabled": False, "error": f"{type(exc).__name__}:{exc}"[:120]}

    nextbid: dict[str, Any] = {}
    try:
        from m3.research.nextbid_safeguards import nextbid_safeguard_snapshot

        nextbid = nextbid_safeguard_snapshot()
    except Exception as exc:
        nextbid = {"unlocked": False, "error": f"{type(exc).__name__}:{exc}"[:120]}

    return {
        "at": _utc(),
        "federal_only_mode": bool(getattr(settings, "federal_only_mode", True)),
        "canonical_pipeline": CANONICAL_DOWNSTREAM,
        "objective": (
            "Maximize federal coverage without duplicate discovery records or "
            "unnecessary research spend; one qualification standard for all sources."
        ),
        "unison": {
            "shared_opportunity_model": True,
            "shared_workflow_stages": True,
            "shared_quote_ready_underwriting_lender": True,
            "source_refs_merge_never_overwrite": True,
            "dedupe_before_paid_calls": True,
            "controlling_reference": "official_government_solicitation",
            "nextbid_and_fedsift_use_stamp_canonical_pipeline": True,
            "sam_api_attachment_fallback_when_source_lacks_docs": True,
            "fedsift_not_qualification_authority": True,
        },
        "attachment_policy": {
            "prefer_source_attachments": True,
            "if_nextbid_or_fedsift_lack_attachments": "use_sam_gov_api",
            "budget": "SAM_PDF_DOWNLOAD_BUDGET",
            "resolve": "solnum → hex noticeId via notice_resolve (cache-first)",
            "never_bulk_mirror": True,
        },
        "sources": {
            "sam_csv_import": {
                "enabled": True,
                "role": "primary_discovery",
                "note": (
                    "Daily SAM CSV uploads: preliminary screen + disposition every row; "
                    "retain original source + which upload introduced the opportunity."
                ),
            },
            "sam_opportunities_api": {
                "enabled": bool(getattr(settings, "sam_federal_discovery_enabled", False))
                or bool((getattr(settings, "sam_gov_api_key", "") or "").strip()),
                "role": "discovery_and_docs_and_attachment_fallback",
                "hist_api_default_off": not bool(getattr(settings, "hist_sam_api_enabled", False)),
            },
            "nextbid": {
                "enabled": bool(nextbid.get("unlocked")),
                "role": "supplemental_discovery_gaps_only",
                "purpose": "Find federal opportunities missing from SAM uploads / M3 DB",
                "dedupe_keys": ["sam_notice_id", "solicitation_number", "agency", "external_key"],
                "on_match": "merge_evidence_do_not_create_duplicate",
                "on_new": "admit_then_normal_screening",
                "safeguards": nextbid.get("safeguards"),
                "resume_requires_owner_authorization": True,
                "enters_canonical_via": "admit_or_merge_federal_notice",
                "attachment_fallback": "sam_gov_api_when_missing",
                "detail": nextbid,
            },
            "fedsift": {
                "enabled": bool(fedsift.get("enabled")),
                "role": "supplemental_discovery_and_research_read_only",
                "uses": [
                    "additional_federal_discovery",
                    "historical_award_research",
                    "prior_winner_identification",
                    "competition_research",
                    "supplemental_pricing_intelligence",
                    "gap_vs_other_sources",
                ],
                "not_qualification_authority": True,
                "ignore_for_gates": [
                    "naics_profile",
                    "opportunity_scores",
                    "automated_assessments",
                    "fedsift_ai_research",
                ],
                "production_authorized": bool(fedsift.get("production_authorized")),
                "enters_canonical_via": "admit_or_merge_federal_notice",
                "attachment_fallback": "sam_gov_api_when_missing",
                "auth": "bearer_personal_access_token",
                "rate_limits": fedsift.get("rate_limits"),
                "detail": fedsift,
            },
            "state_local": {
                "enabled": bool(getattr(settings, "state_local_discovery_enabled", False)),
                "parked": bool(getattr(settings, "federal_only_mode", True)),
                "role": "parked_preserve_code",
            },
        },
        "locks_preserved": {
            "nextbid_locked": not bool(nextbid.get("unlocked")),
            # FedSift may be owner-unlocked; NextBid emergency stop still required.
            "fedsift_off": not bool(fedsift.get("enabled")),
            "openai_live_ceilings_unchanged": True,
            "planning_budget_not_live_authorization": {
                "daily_target_usd": 3,
                "monthly_target_usd": [75, 100],
                "monthly_hard_ceiling_usd": 100,
                "note": "Planning figures only — do not change live spend without owner approval.",
            },
        },
    }


def _federal_source_keys_on(opp: Any) -> set[str]:
    keys: set[str] = set()
    sk = str(getattr(opp, "source_key", None) or "").strip().lower()
    if sk:
        keys.add(sk)
    raw = getattr(opp, "raw_evidence", None)
    if not isinstance(raw, dict):
        return keys
    pipe = raw.get("federal_pipeline") if isinstance(raw.get("federal_pipeline"), dict) else {}
    for s in pipe.get("sources") or []:
        if isinstance(s, str) and s.strip():
            keys.add(s.strip().lower())
    refs = raw.get("source_refs") if isinstance(raw.get("source_refs"), list) else []
    for r in refs:
        if isinstance(r, dict) and r.get("source"):
            keys.add(str(r.get("source")).strip().lower())
    return keys


def should_attempt_sam_attachment_fallback(
    opp: Any,
    *,
    has_real_package_bytes: bool,
) -> bool:
    """True when a federal row has no durable attachment bytes yet.

    NextBid/FedSift may discover a notice without files; SAM.gov API is the
    attachment backfill channel (budgeted). Skip when bytes already on volume.
    """
    if has_real_package_bytes:
        return False
    keys = _federal_source_keys_on(opp)
    return bool(keys & SAM_ATTACHMENT_FALLBACK_SOURCES)


def resolve_notice_id_for_sam_attachments(
    opp: Any,
    *,
    allow_network: bool = False,
) -> dict[str, Any]:
    """Resolve 32-hex noticeId for SAM resource list/download (cache-first)."""
    from m3.research.notice_resolve import (
        extract_hex_from_opportunity,
        resolve_for_opportunity,
    )

    existing = extract_hex_from_opportunity(opp)
    if existing:
        return {
            "ok": True,
            "notice_id": existing,
            "source": "opportunity_evidence",
            "network": False,
        }

    resolved = resolve_for_opportunity(opp, allow_network=allow_network)
    hx = str(resolved.get("hex_notice_id") or "").strip().lower()
    if resolved.get("ok") and hx:
        return {
            "ok": True,
            "notice_id": hx,
            "source": resolved.get("source") or "notice_resolve",
            "network": bool(resolved.get("network")),
            "resolve": resolved,
        }
    return {
        "ok": False,
        "notice_id": "",
        "pending": bool(resolved.get("pending")),
        "error": resolved.get("error") or "hex_unresolved",
        "resolve": resolved,
    }


def record_sam_attachment_fallback(
    opp: Any,
    *,
    primary_source: str,
    notice_id: str,
    result: dict[str, Any],
    reason: str = "source_lacked_attachments",
) -> dict[str, Any]:
    """Persist that SAM.gov API was used to backfill attachments for another source."""
    raw = dict(opp.raw_evidence) if isinstance(getattr(opp, "raw_evidence", None), dict) else {}
    saved_n = len(result.get("saved_documents") or [])
    entry = {
        "at": _utc(),
        "primary_source": str(primary_source or "")[:32],
        "reason": str(reason)[:120],
        "notice_id": str(notice_id or "")[:64],
        "saved": saved_n,
        "failed": len(result.get("failed_documents") or []),
        "no_attachments": bool(result.get("no_attachments")),
        "skipped": result.get("skipped"),
        "error": (result.get("error") or (result.get("failed_documents") or [{}])[0].get("error"))
        if not saved_n
        else None,
    }
    if isinstance(entry.get("error"), str):
        entry["error"] = entry["error"][:200]
    raw["sam_attachment_fallback"] = entry
    pipe = dict(raw.get("federal_pipeline") or {}) if isinstance(raw.get("federal_pipeline"), dict) else {}
    pipe["attachment_fallback"] = "sam_gov_api"
    pipe["attachment_fallback_at"] = entry["at"]
    raw["federal_pipeline"] = pipe
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return entry



def identity_keys_for_notice(notice: dict[str, Any]) -> dict[str, str]:
    """Extract cross-source identity keys used for dedupe-before-create."""
    notice = notice if isinstance(notice, dict) else {}
    sol = str(notice.get("solicitation_number") or "").strip()
    nid = str(notice.get("notice_id") or notice.get("nb_id") or notice.get("sam_notice_id") or "").strip()
    if nid and not _HEX32_RE.match(nid.replace("-", "")) and len(nid) == 36:
        nid = nid.replace("-", "")
    ek = str(notice.get("external_key") or "").strip()
    agency = str(notice.get("buyer_name") or notice.get("agency") or "").strip()
    return {
        "external_key": ek,
        "notice_id": nid,
        "solicitation_number": sol,
        "solicitation_norm": _norm_sol(sol),
        "agency": agency,
    }


def find_canonical_federal_opportunity(
    db: Any,
    notice: dict[str, Any] | None = None,
    *,
    solicitation_number: str | None = None,
    notice_id: str | None = None,
    external_key: str | None = None,
) -> tuple[Any | None, str | None]:
    """Locate an existing canonical row before creating a duplicate.

    Match order (cheap → broader):
      1) exact external_key
      2) sam:/nextbid:/fedsift: + notice_id or solicitation_number
      3) Opportunity.solicitation_number (exact, then normalized)
      4) raw_evidence notice_id / sam_notice_id / sam_hex_notice_id

    Returns ``(opportunity_or_None, match_reason)``.
    """
    from m3.models import Opportunity

    notice = notice if isinstance(notice, dict) else {}
    ids = identity_keys_for_notice(
        {
            **notice,
            "external_key": external_key or notice.get("external_key"),
            "notice_id": notice_id or notice.get("notice_id") or notice.get("nb_id"),
            "solicitation_number": solicitation_number or notice.get("solicitation_number"),
        }
    )
    ek = ids["external_key"]
    nid = ids["notice_id"]
    sol = ids["solicitation_number"]
    sol_norm = ids["solicitation_norm"]

    if ek:
        row = db.query(Opportunity).filter_by(external_key=ek).one_or_none()
        if row is not None:
            return row, "external_key"

    candidate_keys: list[str] = []
    for token in (nid, sol):
        if not token:
            continue
        for prefix in ("sam:", "nextbid:", "fedsift:"):
            candidate_keys.append(f"{prefix}{token}")
    # De-dupe while preserving order
    seen_k: set[str] = set()
    for key in candidate_keys:
        if key in seen_k:
            continue
        seen_k.add(key)
        row = db.query(Opportunity).filter_by(external_key=key).one_or_none()
        if row is not None:
            return row, "cross_source_external_key"

    if sol:
        rows = (
            db.query(Opportunity)
            .filter(Opportunity.solicitation_number == sol)
            .order_by(Opportunity.created_at.asc())
            .limit(8)
            .all()
        )
        if rows:
            preferred = _prefer_controlling_row(rows)
            return preferred, "solicitation_number"

    if sol_norm and len(sol_norm) >= 6:
        # Broader scan capped — avoid full-table when possible.
        rows = (
            db.query(Opportunity)
            .filter(Opportunity.solicitation_number.isnot(None))
            .order_by(Opportunity.created_at.desc())
            .limit(400)
            .all()
        )
        matched = [r for r in rows if _norm_sol(getattr(r, "solicitation_number", None)) == sol_norm]
        if matched:
            return _prefer_controlling_row(matched), "solicitation_norm"

    if nid:
        # Evidence-field match (notice stored on SAM/CSV rows).
        rows = (
            db.query(Opportunity)
            .filter(Opportunity.source_key.in_(tuple(FEDERAL_SOURCES)))
            .order_by(Opportunity.created_at.desc())
            .limit(500)
            .all()
        )
        nid_l = nid.lower().replace("-", "")
        for row in rows:
            raw = getattr(row, "raw_evidence", None)
            if not isinstance(raw, dict):
                continue
            for key in ("notice_id", "sam_notice_id", "sam_hex_notice_id", "sam_notice_id_hex"):
                val = str(raw.get(key) or "").strip().lower().replace("-", "")
                if val and val == nid_l:
                    return row, f"evidence_{key}"
            refs = raw.get("source_refs") if isinstance(raw.get("source_refs"), list) else []
            for ref in refs:
                if not isinstance(ref, dict):
                    continue
                for key in ("notice_id", "nb_id"):
                    val = str(ref.get(key) or "").strip().lower().replace("-", "")
                    if val and val == nid_l:
                        return row, "source_ref_notice_id"

    return None, None


def _prefer_controlling_row(rows: list[Any]) -> Any:
    """When multiple rows match, prefer SAM provenance (controlling solicitation)."""
    if not rows:
        raise ValueError("rows required")
    if len(rows) == 1:
        return rows[0]

    def rank(row: Any) -> tuple[int, str]:
        keys = _federal_source_keys_on(row)
        best = 99
        for i, src in enumerate(CONTROLLING_SOURCE_ORDER):
            if src in keys or str(getattr(row, "source_key", "") or "").lower() == src:
                best = min(best, i)
        return (best, str(getattr(row, "created_at", "") or ""))

    return sorted(rows, key=rank)[0]


def flag_source_field_conflicts(
    opp: Any,
    notice: dict[str, Any],
    *,
    source_key: str,
) -> list[dict[str, Any]]:
    """When sources disagree, flag conflicts; keep official SAM fields as controlling."""
    notice = notice if isinstance(notice, dict) else {}
    source_key = str(source_key or "").strip().lower()
    comparisons: list[tuple[str, Any, Any]] = [
        ("title", getattr(opp, "title", None), notice.get("title")),
        ("buyer_name", getattr(opp, "buyer_name", None), notice.get("buyer_name")),
        ("set_aside", getattr(opp, "set_aside", None), notice.get("set_aside")),
        (
            "solicitation_number",
            getattr(opp, "solicitation_number", None),
            notice.get("solicitation_number"),
        ),
        ("official_url", getattr(opp, "official_url", None), notice.get("official_url")),
    ]
    conflicts: list[dict[str, Any]] = []
    for field, existing, incoming in comparisons:
        if existing in (None, "") or incoming in (None, ""):
            continue
        if _norm_text(existing) == _norm_text(incoming):
            continue
        conflicts.append(
            {
                "field": field,
                "existing": str(existing)[:240],
                "incoming": str(incoming)[:240],
                "incoming_source": source_key,
                "controlling": "official_government_solicitation",
                "at": _utc(),
            }
        )
    if not conflicts:
        return []

    raw = dict(opp.raw_evidence) if isinstance(getattr(opp, "raw_evidence", None), dict) else {}
    prior = list(raw.get("source_conflicts") or []) if isinstance(raw.get("source_conflicts"), list) else []
    # Append unique-ish conflicts
    seen = {
        (c.get("field"), c.get("incoming_source"), c.get("incoming"))
        for c in prior
        if isinstance(c, dict)
    }
    for c in conflicts:
        key = (c.get("field"), c.get("incoming_source"), c.get("incoming"))
        if key not in seen:
            prior.append(c)
            seen.add(key)
    raw["source_conflicts"] = prior[-40:]
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return conflicts


def record_sam_upload_intro(
    opp: Any,
    *,
    filename: str | None,
    file_sha256: str | None = None,
    only_if_absent: bool = True,
) -> dict[str, Any] | None:
    """Retain which daily SAM upload introduced this opportunity."""
    raw = dict(opp.raw_evidence) if isinstance(getattr(opp, "raw_evidence", None), dict) else {}
    if only_if_absent and isinstance(raw.get("sam_upload_intro"), dict):
        return raw.get("sam_upload_intro")  # type: ignore[return-value]
    if not (filename or file_sha256):
        return None
    entry = {
        "filename": str(filename or "")[:240] or None,
        "file_sha256": str(file_sha256 or "")[:80] or None,
        "introduced_at": _utc(),
        "source": "sam_csv",
    }
    raw["sam_upload_intro"] = entry
    # Also keep a short history of later sightings without overwriting intro.
    seen = list(raw.get("sam_upload_seen") or []) if isinstance(raw.get("sam_upload_seen"), list) else []
    seen.append({**entry, "seen_at": entry["introduced_at"]})
    raw["sam_upload_seen"] = seen[-20:]
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return entry


def admit_or_merge_federal_notice(
    db: Any,
    notice: dict[str, Any],
    *,
    owner: Any,
    source_key: str | None = None,
    enqueue: bool = True,
    actor: str = "federal_admit",
) -> dict[str, Any]:
    """Dedupe-first admit: merge into existing canonical row or create once.

    Call this for NextBid / FedSift (and any supplemental federal source) so
    duplicate discovery never creates a second opportunity record.
    """
    from m3.research.auto_pipeline import enqueue_auto_pipeline
    from m3.services import save_opportunity

    notice = notice if isinstance(notice, dict) else {}
    source = str(source_key or notice.get("source_key") or "unknown").strip().lower() or "unknown"
    existing, match_reason = find_canonical_federal_opportunity(db, notice)

    if existing is None:
        # Do not create past-due / short-lead / out-of-scope seats.
        from m3.research.free_source_step_pipeline import past_deadline_scrap_reason
        from m3.research.product_discovery_config import excluded_scope_reason

        past = past_deadline_scrap_reason(notice)
        if past:
            return {
                "ok": False,
                "action": "rejected",
                "reason": past,
                "created": False,
                "opportunity_id": None,
            }
        scope = excluded_scope_reason(
            str(notice.get("title") or ""),
            notice.get("notice_type") or notice.get("opp_kind"),
        )
        if scope:
            return {
                "ok": False,
                "action": "rejected",
                "reason": scope,
                "created": False,
                "opportunity_id": None,
            }

    if existing is not None:
        conflicts = flag_source_field_conflicts(existing, notice, source_key=source)
        stamped = stamp_canonical_pipeline(
            existing,
            source_key=source,
            notice=notice,
            actor=actor,
        )
        # Merge supplemental evidence blobs without wiping research.
        raw = dict(existing.raw_evidence) if isinstance(getattr(existing, "raw_evidence", None), dict) else {}
        if source == "fedsift":
            raw["fedsift"] = {
                **(raw.get("fedsift") if isinstance(raw.get("fedsift"), dict) else {}),
                "last_seen_at": _utc(),
                "notice_id": notice.get("notice_id"),
                "title": notice.get("title"),
                "advisory_only": True,
                "not_qualification_authority": True,
            }
            if isinstance(notice.get("fedsift_advisory"), dict):
                raw["fedsift"]["advisory"] = notice.get("fedsift_advisory")
        elif source == "nextbid":
            raw["nextbid"] = {
                **(raw.get("nextbid") if isinstance(raw.get("nextbid"), dict) else {}),
                "last_seen_at": _utc(),
                "nb_id": notice.get("nb_id") or notice.get("notice_id"),
                "title": notice.get("title"),
            }
        raw["last_federal_merge"] = {
            "at": _utc(),
            "source": source,
            "match_reason": match_reason,
            "conflicts": len(conflicts),
        }
        existing.raw_evidence = raw
        try:
            flag_modified(existing, "raw_evidence")
        except Exception:
            pass
        db.add(existing)
        db.commit()
        return {
            "ok": True,
            "action": "merged",
            "match_reason": match_reason,
            "opportunity_id": str(getattr(existing, "id", "") or ""),
            "conflicts": conflicts,
            "pipeline": stamped,
            "created": False,
        }

    item = prepare_save_item_from_notice(notice)
    item["source_key"] = source
    opp = save_opportunity(db, item, owner, data_origin="operator")
    stamped = stamp_canonical_pipeline(opp, source_key=source, notice=notice, actor=actor)
    upload = notice.get("sam_upload") if isinstance(notice.get("sam_upload"), dict) else {}
    if source in {"sam_csv", "sam", "sam_gov"} and upload:
        record_sam_upload_intro(
            opp,
            filename=upload.get("filename"),
            file_sha256=upload.get("file_sha256"),
        )
    if source == "fedsift":
        raw = dict(opp.raw_evidence) if isinstance(getattr(opp, "raw_evidence", None), dict) else {}
        raw["fedsift"] = {
            "last_seen_at": _utc(),
            "notice_id": notice.get("notice_id"),
            "title": notice.get("title"),
            "advisory_only": True,
            "not_qualification_authority": True,
            "advisory": notice.get("fedsift_advisory")
            if isinstance(notice.get("fedsift_advisory"), dict)
            else {},
        }
        opp.raw_evidence = raw
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
    enqueued = False
    if enqueue:
        enqueue_auto_pipeline(opp, reason=f"{source}_discover_admit")
        enqueued = True
    db.add(opp)
    db.commit()
    return {
        "ok": True,
        "action": "created",
        "match_reason": None,
        "opportunity_id": str(getattr(opp, "id", "") or ""),
        "conflicts": [],
        "pipeline": stamped,
        "created": True,
        "enqueued": enqueued,
    }


def normalize_nextbid_notice(raw: dict[str, Any]) -> dict[str, Any]:
    """Map a NextBid-shaped notice into M3 opportunity-ish fields (no network)."""
    nb = str(raw.get("nb_id") or raw.get("nbId") or raw.get("id") or "").strip()
    sol = str(raw.get("solicitation_number") or raw.get("solicitationNumber") or "").strip()
    title = str(raw.get("title") or raw.get("name") or "Untitled").strip()
    return {
        "external_key": f"nextbid:{nb or sol}",
        "source_key": "nextbid",
        "source_name": "NextBid",
        "solicitation_number": sol or None,
        "notice_id": nb or None,
        "nb_id": nb or None,
        "title": title,
        "deadline_at": raw.get("deadline_at") or raw.get("response_deadline") or raw.get("due_date"),
        "buyer_name": raw.get("agency") or raw.get("agency_department") or raw.get("buyer_name"),
        "set_aside": raw.get("set_aside") or raw.get("setAside"),
        "official_url": raw.get("source_url") or raw.get("url"),
        "jurisdiction": "federal",
        "source_refs": [
            {
                "source": "nextbid",
                "nb_id": nb or None,
                "solicitation_number": sol or None,
                "fetched_at": _utc(),
                "paid_store_ok": True,
            }
        ],
        "raw_nextbid": {k: raw.get(k) for k in list(raw)[:40]},
    }


def merge_normalized_into_canonical(notice: dict[str, Any]) -> dict[str, Any]:
    """Describe how a FedSift/NextBid/SAM notice enters the canonical path (no DB write)."""
    source = str(notice.get("source_key") or notice.get("source") or "").strip().lower()
    return {
        "ok": True,
        "source": source or None,
        "solicitation_number": notice.get("solicitation_number"),
        "notice_id": notice.get("notice_id") or notice.get("nb_id"),
        "downstream": CANONICAL_DOWNSTREAM,
        "requires": [
            "canonical_dedupe_before_create",
            "dedupe_before_paid_calls",
            "source_refs_merge",
            "stamp_canonical_pipeline",
            "disposition_or_keep_flag",
            "stage_a_screen",
            "same_research_completion_standard",
        ],
        "forbidden": [
            "overwrite_existing_provenance",
            "bulk_mirror_external_db",
            "bypass_federal_only",
            "parallel_workflow_fork",
            "skip_to_ready_to_bid_without_lender",
            "fedsift_score_as_qualification_gate",
            "fedsift_auto_compliance_or_ai_research",
            "fabricate_unknown_historical_pricing",
        ],
        "notice": notice,
    }


def _merge_source_ref(raw: dict[str, Any], entry: dict[str, Any]) -> list[dict[str, Any]]:
    refs = list(raw.get("source_refs") or []) if isinstance(raw.get("source_refs"), list) else []
    key = (
        entry.get("source"),
        entry.get("notice_id") or entry.get("nb_id"),
        entry.get("solicitation_number"),
    )
    existing = {
        (r.get("source"), r.get("notice_id") or r.get("nb_id"), r.get("solicitation_number"))
        for r in refs
        if isinstance(r, dict)
    }
    if key not in existing:
        refs.append(entry)
    return refs[:40]


def stamp_canonical_pipeline(
    opp: Any,
    *,
    source_key: str,
    notice: dict[str, Any] | None = None,
    actor: str = "federal_intake",
) -> dict[str, Any]:
    """Stamp an opportunity so every federal source shares one downstream workflow.

    - Merges ``source_refs`` (never overwrites other provenance)
    - Records ``federal_pipeline`` unison metadata
    - Seeds ``workflow.stage`` to worth_investigating only when unset
    - Never advances past the current stage; never unlocks NextBid/FedSift
    """
    from m3.research.workflow import STAGE_WORTH_INVESTIGATING, set_workflow_stage

    source_key = str(source_key or "unknown").strip().lower() or "unknown"
    notice = notice if isinstance(notice, dict) else {}
    raw = dict(opp.raw_evidence) if isinstance(getattr(opp, "raw_evidence", None), dict) else {}

    ref = {
        "source": source_key,
        "notice_id": notice.get("notice_id") or notice.get("nb_id"),
        "nb_id": notice.get("nb_id"),
        "solicitation_number": notice.get("solicitation_number")
        or getattr(opp, "solicitation_number", None),
        "fetched_at": _utc(),
        "actor": str(actor)[:64],
    }
    raw["source_refs"] = _merge_source_ref(raw, ref)

    pipe = dict(raw.get("federal_pipeline") or {}) if isinstance(raw.get("federal_pipeline"), dict) else {}
    sources = list(pipe.get("sources") or [])
    if source_key not in sources:
        sources.append(source_key)
    pipe.update(
        {
            "sources": sources[:12],
            "downstream": CANONICAL_DOWNSTREAM,
            "last_source": source_key,
            "last_stamped_at": _utc(),
            "last_actor": str(actor)[:64],
            "shared_quote_underwriting_lender": True,
            "dedupe_before_paid": True,
            "controlling_reference": "official_government_solicitation",
            "fedsift_not_qualification_authority": True,
        }
    )
    raw["federal_pipeline"] = pipe
    raw["jurisdiction"] = raw.get("jurisdiction") or notice.get("jurisdiction") or "federal"
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass

    # Preserve original source_key on the row; accumulate via federal_pipeline.
    if not getattr(opp, "source_key", None):
        try:
            opp.source_key = source_key
        except Exception:
            pass

    # SAM upload intro when provided on notice (first write wins).
    upload = notice.get("sam_upload") if isinstance(notice.get("sam_upload"), dict) else None
    if upload and source_key in {"sam_csv", "sam", "sam_gov"}:
        record_sam_upload_intro(
            opp,
            filename=upload.get("filename"),
            file_sha256=upload.get("file_sha256"),
            only_if_absent=True,
        )

    # Flag conflicts without overwriting controlling SAM fields.
    conflicts = flag_source_field_conflicts(opp, notice, source_key=source_key)

    wf = (
        (opp.raw_evidence or {}).get("workflow")
        if isinstance(getattr(opp, "raw_evidence", None), dict)
        else {}
    )
    stage = str((wf or {}).get("stage") or "").strip()
    seeded = False
    if not stage:
        set_workflow_stage(
            opp,
            STAGE_WORTH_INVESTIGATING,
            reason=f"federal_intake_admit:{source_key}",
            actor=actor,
            force=True,
        )
        seeded = True

    return {
        "ok": True,
        "source_key": source_key,
        "sources": sources,
        "workflow_seeded": seeded,
        "conflicts_flagged": len(conflicts),
        "stage": (getattr(opp, "raw_evidence", {}) or {}).get("workflow", {}).get("stage")
        if isinstance(getattr(opp, "raw_evidence", None), dict)
        else stage,
        "downstream": CANONICAL_DOWNSTREAM,
    }


def prepare_save_item_from_notice(notice: dict[str, Any]) -> dict[str, Any]:
    """Shape a normalized notice for ``save_opportunity`` (caller persists)."""
    source = str(notice.get("source_key") or "unknown").strip().lower()
    return {
        "external_key": notice.get("external_key") or f"{source}:{notice.get('notice_id') or notice.get('solicitation_number')}",
        "title": notice.get("title"),
        "solicitation_number": notice.get("solicitation_number"),
        "buyer_name": notice.get("buyer_name"),
        "deadline_at": notice.get("deadline_at"),
        "official_url": notice.get("official_url"),
        "source_key": source,
        "set_aside": notice.get("set_aside"),
        "requirement_class": notice.get("requirement_class") or "unknown_mixed",
        "estimated_value_unknown": True,
        "documents_available": notice.get("documents_available") or "unknown",
        "evidence": {
            "federal_intake_admit": True,
            "jurisdiction": "federal",
            "source_name": notice.get("source_name") or source,
            "nb_id": notice.get("nb_id"),
            "notice_id": notice.get("notice_id"),
            "source_refs": notice.get("source_refs") or [],
        },
    }
