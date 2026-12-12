"""Federal intake — SAM CSV/API + NextBid + FedSift into one canonical pipeline.

All sources share the same downstream:
  disposition → Stage A/B → advanced queue → Stage C → Quote Ready →
  Sam quotes → Ready for Underwriting → lender brief → Awaiting Lender →
  yay → Ready to Bid

Supplemental paid/third-party sources stay gated. This module never unlocks spend.
When unlocked later, admits must call ``stamp_canonical_pipeline`` so rows do not
fork into a parallel workflow.
"""

from __future__ import annotations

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

# When NextBid/FedSift/SAM listing lacks attachment bytes, pull via SAM.gov API
# (PDF-budgeted, targeted per opportunity — never a bulk archive mirror).
SAM_ATTACHMENT_FALLBACK_SOURCES = frozenset(
    {"sam_csv", "sam_gov", "sam", "nextbid", "fedsift"}
)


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
        "unison": {
            "shared_opportunity_model": True,
            "shared_workflow_stages": True,
            "shared_quote_ready_underwriting_lender": True,
            "source_refs_merge_never_overwrite": True,
            "nextbid_and_fedsift_use_stamp_canonical_pipeline": True,
            "sam_api_attachment_fallback_when_source_lacks_docs": True,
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
                "role": "primary_active_list",
                "note": "Owner Contract_Notice_Details CSV + daily active imports",
            },
            "sam_opportunities_api": {
                "enabled": bool(getattr(settings, "sam_federal_discovery_enabled", False))
                or bool((getattr(settings, "sam_gov_api_key", "") or "").strip()),
                "role": "discovery_and_docs_and_attachment_fallback",
                "hist_api_default_off": not bool(getattr(settings, "hist_sam_api_enabled", False)),
            },
            "nextbid": {
                "enabled": bool(nextbid.get("unlocked")),
                "role": "supplemental_federal_discovery_docs",
                "safeguards": nextbid.get("safeguards"),
                "resume_requires_owner_authorization": True,
                "enters_canonical_via": "stamp_canonical_pipeline",
                "attachment_fallback": "sam_gov_api_when_missing",
                "detail": nextbid,
            },
            "fedsift": {
                "enabled": bool(fedsift.get("enabled")),
                "role": "supplemental_read_only_federal_mcp",
                "production_authorized": bool(fedsift.get("production_authorized")),
                "enters_canonical_via": "stamp_canonical_pipeline",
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
            "canonical_dedupe",
            "source_refs_merge",
            "stamp_canonical_pipeline",
            "disposition_or_keep_flag",
            "stage_a_screen",
        ],
        "forbidden": [
            "overwrite_existing_provenance",
            "bulk_mirror_external_db",
            "bypass_federal_only",
            "parallel_workflow_fork",
            "skip_to_ready_to_bid_without_lender",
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
        }
    )
    raw["federal_pipeline"] = pipe
    raw["jurisdiction"] = raw.get("jurisdiction") or notice.get("jurisdiction") or "federal"

    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass

    wf = raw.get("workflow") if isinstance(raw.get("workflow"), dict) else {}
    stage = str(wf.get("stage") or "").strip()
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
