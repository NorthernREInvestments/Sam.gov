"""Solicitation change-order / amendment watch + 30-day closed retention.

Goal
----
1. Catch government change orders / addenda / revisions the day they go live
   on a tracked solicitation (even after the original close date).
2. If a solicitation closes and no change appears, drop it from working files
   after 30 days — unless M3 bid on it (bid records are retained separately).

Not a historical warehouse. Does not activate the scheduler by itself.
Paid evidence (NextBid paid responses, etc.) is never hard-deleted here.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from m3.models import Opportunity, PackageDocument, SolicitationPackage
from m3.research.deadline_retention import has_business_activity, retention_state

CLOSED_RETENTION_DAYS = 30
CHANGE_WATCH_OBJECTIVE = "solicitation_change_watch"

# Opportunity.status values that mean "we are/were in a bid path"
BID_PROTECTED_STATUSES = frozenset({"pursuing"})

# Listing diffs that update tracking metadata but do not invalidate a completed
# research package. Deadline extensions/corrections are routine SAM noise —
# they must not sticky-block Worth Reviewing behind needs_owner_review.
NON_MATERIAL_LISTING_REASONS = frozenset({"deadline_changed"})


def listing_change_reasons_are_material(reasons: list[Any] | None) -> bool:
    """True when listing diffs include a real package/amendment risk."""
    cleaned = [str(r).strip() for r in (reasons or []) if str(r).strip()]
    if not cleaned:
        return True
    return not set(cleaned).issubset(NON_MATERIAL_LISTING_REASONS)


def _utc() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso() -> str:
    return _utc().isoformat()


def _parse_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(s)
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def package_doc_fingerprint(docs: list[dict[str, Any]] | list[PackageDocument]) -> dict[str, Any]:
    """Stable fingerprint of package document identity (URLs + hashes + amendments)."""
    rows: list[tuple[str, str, bool]] = []
    for d in docs or []:
        if isinstance(d, PackageDocument):
            url = (d.source_url or "").strip()
            ch = (d.content_hash or "").strip()
            is_am = bool(d.is_amendment)
        else:
            url = str(d.get("source_url") or d.get("url") or "").strip()
            ch = str(d.get("content_hash") or "").strip()
            is_am = bool(d.get("is_amendment"))
        if not url and not ch:
            continue
        rows.append((url.lower(), ch.lower(), is_am))
    rows.sort()
    url_blob = "\n".join(u for u, _, _ in rows)
    hash_blob = "\n".join(h for _, h, _ in rows if h)
    amend_urls = [u for u, _, a in rows if a]
    return {
        "doc_count": len(rows),
        "amendment_count": len(amend_urls),
        "url_set_hash": hashlib.sha256(url_blob.encode("utf-8")).hexdigest()[:32],
        "content_hash_set": hashlib.sha256(hash_blob.encode("utf-8")).hexdigest()[:32] if hash_blob else "",
        "amendment_url_set_hash": hashlib.sha256(
            "\n".join(amend_urls).encode("utf-8")
        ).hexdigest()[:32]
        if amend_urls
        else "",
        "urls": [u for u, _, _ in rows][:100],
    }


def compare_fingerprints(
    previous: dict[str, Any] | None, current: dict[str, Any] | None
) -> dict[str, Any]:
    """Return change detection result. Missing previous ⇒ baseline only (not a change)."""
    prev = previous or {}
    cur = current or {}
    if not prev.get("url_set_hash") and not prev.get("doc_count"):
        return {
            "changed": False,
            "baseline_only": True,
            "reasons": ["no_prior_fingerprint"],
            "previous": prev,
            "current": cur,
        }
    reasons: list[str] = []
    if prev.get("url_set_hash") != cur.get("url_set_hash"):
        reasons.append("document_url_set_changed")
    if (prev.get("amendment_count") or 0) != (cur.get("amendment_count") or 0):
        reasons.append("amendment_count_changed")
    if prev.get("amendment_url_set_hash") != cur.get("amendment_url_set_hash"):
        reasons.append("amendment_urls_changed")
    if (
        prev.get("content_hash_set")
        and cur.get("content_hash_set")
        and prev.get("content_hash_set") != cur.get("content_hash_set")
    ):
        reasons.append("downloaded_content_hash_changed")
    # New URLs not in previous
    prev_urls = set(prev.get("urls") or [])
    cur_urls = set(cur.get("urls") or [])
    added = sorted(cur_urls - prev_urls)
    removed = sorted(prev_urls - cur_urls)
    if added:
        reasons.append("new_document_urls")
    if removed:
        reasons.append("removed_document_urls")
    return {
        "changed": bool(reasons),
        "baseline_only": False,
        "reasons": reasons,
        "added_urls": added[:50],
        "removed_urls": removed[:50],
        "previous": {
            "doc_count": prev.get("doc_count"),
            "amendment_count": prev.get("amendment_count"),
            "url_set_hash": prev.get("url_set_hash"),
        },
        "current": {
            "doc_count": cur.get("doc_count"),
            "amendment_count": cur.get("amendment_count"),
            "url_set_hash": cur.get("url_set_hash"),
        },
    }


def is_bid_protected(opportunity: Opportunity | dict[str, Any] | None, *, nb_id: str | None = None) -> bool:
    """Contracts we bid on are retained differently — never auto-purged here."""
    if opportunity is None and not nb_id:
        return False
    if isinstance(opportunity, Opportunity):
        status = (opportunity.status or "").lower()
        raw = opportunity.raw_evidence or {}
        external = opportunity.external_key or ""
    else:
        status = str((opportunity or {}).get("status") or "").lower()
        raw = (opportunity or {}).get("raw_evidence") or {}
        external = str((opportunity or {}).get("external_key") or (opportunity or {}).get("nb_id") or "")
    if status in BID_PROTECTED_STATUSES:
        return True
    if raw.get("bid_submitted") or raw.get("we_bid") or raw.get("bid_record"):
        return True
    if nb_id and has_business_activity(str(nb_id)):
        return True
    # external_key often nb_id / source key
    if external and has_business_activity(external):
        return True
    if external.startswith("NB") and has_business_activity(external):
        return True
    return False


def mark_bid_submitted(opportunity: Opportunity, *, note: str | None = None) -> None:
    """Owner/path marks that M3 bid — protects from 30-day purge."""
    raw = dict(opportunity.raw_evidence or {})
    raw["bid_submitted"] = True
    raw["bid_submitted_at"] = _utc_iso()
    if note:
        raw["bid_submitted_note"] = note[:500]
    opportunity.raw_evidence = raw
    if (opportunity.status or "").lower() in {"saved", "archived", "not_interested", ""}:
        opportunity.status = "pursuing"


def close_plus_retention_deadline(
    deadline_at: Any, *, last_change_at: Any = None, days: int = CLOSED_RETENTION_DAYS
) -> datetime | None:
    """Purge eligible after max(close, last_change) + days."""
    close = _parse_dt(deadline_at)
    change = _parse_dt(last_change_at)
    anchors = [d for d in (close, change) if d is not None]
    if not anchors:
        return None
    return max(anchors) + timedelta(days=int(days))


def retention_30d_decision(
    *,
    deadline_at: Any,
    now: datetime | None = None,
    bid_protected: bool = False,
    change_unresolved: bool = False,
    last_change_at: Any = None,
) -> dict[str, Any]:
    """Decide whether working files may leave active inventory after close+30d."""
    now = now or _utc()
    # Still use 48h gate for *actionable queue* removal
    item = {"deadline_at": deadline_at}
    early = retention_state(item, now=now)

    purge_after = close_plus_retention_deadline(deadline_at, last_change_at=last_change_at)
    if bid_protected:
        return {
            "actionable": early.get("actionable"),
            "purge_eligible": False,
            "reason": "bid_protected_retain_separately",
            "purge_after": purge_after.isoformat() if purge_after else None,
            "closed_retention_days": CLOSED_RETENTION_DAYS,
            "early_48h": early,
        }
    if change_unresolved:
        return {
            "actionable": early.get("actionable"),
            "purge_eligible": False,
            "reason": "unresolved_change_detected_keep_until_acknowledged",
            "purge_after": purge_after.isoformat() if purge_after else None,
            "closed_retention_days": CLOSED_RETENTION_DAYS,
            "early_48h": early,
        }
    if not purge_after:
        return {
            "actionable": early.get("actionable"),
            "purge_eligible": False,
            "reason": "deadline_unknown_do_not_auto_purge",
            "purge_after": None,
            "closed_retention_days": CLOSED_RETENTION_DAYS,
            "early_48h": early,
        }
    eligible = now >= purge_after
    return {
        "actionable": early.get("actionable"),
        "purge_eligible": eligible,
        "reason": "past_close_plus_30d_no_change" if eligible else "within_30d_or_still_open",
        "purge_after": purge_after.isoformat(),
        "closed_retention_days": CLOSED_RETENTION_DAYS,
        "early_48h": early,
    }


def apply_change_event_to_package(
    pkg: SolicitationPackage,
    comparison: dict[str, Any],
    *,
    fingerprint: dict[str, Any],
) -> dict[str, Any]:
    """Persist watch state on package.amendment_summary."""
    summary = dict(pkg.amendment_summary or {})
    watch = dict(summary.get("change_watch") or {})
    watch["fingerprint"] = {
        "doc_count": fingerprint.get("doc_count"),
        "amendment_count": fingerprint.get("amendment_count"),
        "url_set_hash": fingerprint.get("url_set_hash"),
        "content_hash_set": fingerprint.get("content_hash_set"),
        "amendment_url_set_hash": fingerprint.get("amendment_url_set_hash"),
        "urls": fingerprint.get("urls") or [],
    }
    watch["last_checked_at"] = _utc_iso()
    if comparison.get("baseline_only"):
        watch.setdefault("baseline_at", _utc_iso())
        summary["change_watch"] = watch
        pkg.amendment_summary = summary
        return {"status": "baseline_recorded", "changed": False}
    if comparison.get("changed"):
        watch["change_detected"] = True
        watch["change_unresolved"] = True
        watch["last_change_at"] = _utc_iso()
        watch["last_change_reasons"] = comparison.get("reasons") or []
        watch["added_urls"] = comparison.get("added_urls") or []
        watch["removed_urls"] = comparison.get("removed_urls") or []
        summary["change_watch"] = watch
        summary["invalidates_prior_approvals"] = True
        pkg.amendment_summary = summary
        return {
            "status": "CHANGE_DETECTED",
            "changed": True,
            "reasons": comparison.get("reasons"),
            "added_urls": comparison.get("added_urls"),
        }
    watch["change_detected"] = bool(watch.get("change_unresolved"))
    summary["change_watch"] = watch
    pkg.amendment_summary = summary
    return {"status": "unchanged", "changed": False}


def acknowledge_change(pkg: SolicitationPackage) -> None:
    """Owner/process acknowledged the change — allows 30d clock to proceed from last_change."""
    summary = dict(pkg.amendment_summary or {})
    watch = dict(summary.get("change_watch") or {})
    watch["change_unresolved"] = False
    watch["acknowledged_at"] = _utc_iso()
    summary["change_watch"] = watch
    pkg.amendment_summary = summary


def acknowledge_listing_change(opportunity: Opportunity) -> None:
    """Owner acknowledged a listing/SAM metadata change in the app."""
    raw = dict(opportunity.raw_evidence or {}) if isinstance(opportunity.raw_evidence, dict) else {}
    watch = dict(raw.get("listing_change_watch") or {})
    watch["change_unresolved"] = False
    watch["change_detected"] = False
    watch["acknowledged_at"] = _utc_iso()
    raw["listing_change_watch"] = watch
    raw["needs_owner_review"] = False
    raw["material_change_detected"] = False
    opportunity.raw_evidence = raw


def listing_metadata_fingerprint(item: dict[str, Any] | None) -> dict[str, Any]:
    """Stable fingerprint of free/SAM listing metadata used to spot new amendments."""
    it = item or {}
    fields = {
        "posted_at": str(it.get("posted_at") or it.get("posted_date") or it.get("postedDate") or ""),
        "modified_at": str(
            it.get("modified_at")
            or it.get("modified_date")
            or it.get("modifiedDate")
            or it.get("last_modified")
            or ""
        ),
        "amendment_number": str(
            it.get("amendment_number")
            or it.get("amendmentNumber")
            or it.get("mod_number")
            or ""
        ),
        "solicitation_status": str(
            it.get("listing_status")
            or it.get("solicitation_status")
            or it.get("status")
            or ""
        ),
        "deadline_at": str(it.get("deadline_at") or it.get("response_deadline") or ""),
        "title": str(it.get("title") or "")[:240],
        "document_urls": sorted(
            str(u).strip().lower()
            for u in (it.get("document_urls") or it.get("resource_links") or [])
            if str(u).strip()
        )[:80],
        "amendment_refs": sorted(
            str(u).strip().lower()
            for u in (it.get("amendment_urls") or it.get("amendment_references") or [])
            if str(u).strip()
        )[:40],
    }
    blob = json.dumps(fields, sort_keys=True, default=str)
    return {
        "listing_hash": hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32],
        "fields": fields,
    }


def compare_listing_metadata(
    previous: dict[str, Any] | None, current: dict[str, Any] | None
) -> dict[str, Any]:
    prev = previous or {}
    cur = current or {}
    if not prev.get("listing_hash"):
        return {
            "changed": False,
            "baseline_only": True,
            "reasons": ["no_prior_listing_fingerprint"],
        }
    if prev.get("listing_hash") == cur.get("listing_hash"):
        return {"changed": False, "baseline_only": False, "reasons": []}
    reasons: list[str] = []
    pf = prev.get("fields") or {}
    cf = cur.get("fields") or {}
    if pf.get("modified_at") != cf.get("modified_at") and cf.get("modified_at"):
        reasons.append("listing_modified_at_changed")
    if pf.get("amendment_number") != cf.get("amendment_number") and cf.get("amendment_number"):
        reasons.append("amendment_number_changed")
    if pf.get("deadline_at") != cf.get("deadline_at"):
        reasons.append("deadline_changed")
    if pf.get("title") != cf.get("title"):
        reasons.append("title_changed")
    prev_docs = set(pf.get("document_urls") or [])
    cur_docs = set(cf.get("document_urls") or [])
    if cur_docs - prev_docs:
        reasons.append("new_listing_document_urls")
    prev_am = set(pf.get("amendment_refs") or [])
    cur_am = set(cf.get("amendment_refs") or [])
    if cur_am - prev_am:
        reasons.append("new_amendment_references")
    if not reasons:
        reasons.append("listing_metadata_hash_changed")
    return {
        "changed": True,
        "baseline_only": False,
        "reasons": reasons,
        "added_document_urls": sorted(cur_docs - prev_docs)[:50],
        "added_amendment_refs": sorted(cur_am - prev_am)[:50],
    }


def _append_owner_change_log(raw: dict[str, Any], *, kind: str, reasons: list[Any]) -> None:
    """In-app change history on the opportunity (raw_evidence), not a separate file."""
    entry = {
        "at": _utc_iso(),
        "kind": kind,
        "reasons": [str(r) for r in (reasons or [])][:12],
    }
    hist = list(raw.get("owner_change_log") or [])
    hist.insert(0, entry)
    raw["owner_change_log"] = hist[:40]


def apply_listing_metadata_change(
    opportunity: Opportunity,
    comparison: dict[str, Any],
    *,
    fingerprint: dict[str, Any],
) -> dict[str, Any]:
    """Flag opportunity for review and invalidate readiness / owner approval on material change."""
    raw = dict(opportunity.raw_evidence or {}) if isinstance(opportunity.raw_evidence, dict) else {}
    watch = dict(raw.get("listing_change_watch") or {})
    watch["fingerprint"] = {
        "listing_hash": fingerprint.get("listing_hash"),
        "fields": fingerprint.get("fields") or {},
    }
    watch["last_checked_at"] = _utc_iso()
    if comparison.get("baseline_only"):
        watch.setdefault("baseline_at", _utc_iso())
        raw["listing_change_watch"] = watch
        opportunity.raw_evidence = raw
        return {"status": "baseline_recorded", "changed": False}
    if comparison.get("changed"):
        reasons = list(comparison.get("reasons") or [])
        watch["last_change_at"] = _utc_iso()
        watch["last_change_reasons"] = reasons
        watch["added_document_urls"] = comparison.get("added_document_urls") or []
        watch["added_amendment_refs"] = comparison.get("added_amendment_refs") or []
        material = listing_change_reasons_are_material(reasons)
        if material:
            watch["change_detected"] = True
            watch["change_unresolved"] = True
            raw["needs_owner_review"] = True
            raw["material_change_detected"] = True
            _append_owner_change_log(raw, kind="listing_metadata", reasons=reasons)
            # Invalidate readiness that assumed a stable package
            if (opportunity.readiness_stage or "") in {
                "commercially_verified",
                "financeable_candidate",
                "bid_ready",
                "owner_approved",
            }:
                opportunity.readiness_stage = "discovered"
            status = "LISTING_CHANGE_DETECTED"
        else:
            # Deadline-only (etc.): refresh fingerprint, keep funnel moving.
            watch["change_detected"] = False
            watch["change_unresolved"] = False
            raw["needs_owner_review"] = False
            raw["material_change_detected"] = False
            _append_owner_change_log(
                raw, kind="listing_metadata_non_material", reasons=reasons
            )
            status = "LISTING_METADATA_UPDATED"
        raw["listing_change_watch"] = watch
        opportunity.raw_evidence = raw
        return {
            "status": status,
            "changed": material,
            "reasons": reasons,
            "material": material,
        }
    watch["change_detected"] = bool(watch.get("change_unresolved"))
    raw["listing_change_watch"] = watch
    opportunity.raw_evidence = raw
    return {"status": "unchanged", "changed": False}


def _record_change_audit(
    db: Session,
    *,
    action: str,
    opportunity: Opportunity,
    result: dict[str, Any],
) -> None:
    """Durable in-DB audit row so owner can see SAM/listing updates in the app."""
    try:
        from m3.audit import record_audit

        record_audit(
            db,
            action=action[:64],
            entity_type="opportunity",
            entity_id=str(opportunity.id),
            actor_label="system:change_watch",
            origin="automated",
            after={
                "status": result.get("status"),
                "reasons": result.get("reasons") or [],
                "solicitation_number": opportunity.solicitation_number,
                "source_key": opportunity.source_key,
                "title": (opportunity.title or "")[:160],
                "external_key": opportunity.external_key,
            },
            meta={"kind": "solicitation_change"},
        )
    except Exception:
        pass


def flag_opportunity_listing_change(
    db: Session,
    opportunity: Opportunity,
    listing: dict[str, Any] | None,
) -> dict[str, Any]:
    """Compare free-source listing metadata; flag + invalidate on material change.

    Does not re-download entire solicitation packages.
    """
    current = listing_metadata_fingerprint(listing)
    raw = dict(opportunity.raw_evidence or {}) if isinstance(opportunity.raw_evidence, dict) else {}
    # Keep live listing fields on the opportunity so later passes compare real updates.
    if isinstance(listing, dict):
        for k in (
            "modified_at",
            "modified_date",
            "modifiedDate",
            "amendment_number",
            "amendmentNumber",
            "document_urls",
            "amendment_urls",
            "amendment_references",
            "posted_at",
            "posted_date",
        ):
            if listing.get(k) not in (None, "", []):
                raw[k] = listing.get(k)
        opportunity.raw_evidence = raw
    previous = (raw.get("listing_change_watch") or {}).get("fingerprint")
    comparison = compare_listing_metadata(previous, current)
    result = apply_listing_metadata_change(opportunity, comparison, fingerprint=current)
    if result.get("changed"):
        _record_change_audit(
            db,
            action="solicitation.listing_change",
            opportunity=opportunity,
            result=result,
        )
        # Invalidate owner-approved package versions for this opportunity
        try:
            from m3.models import BidPackage, BidPackageVersion

            pkgs = (
                db.query(BidPackage)
                .filter(BidPackage.opportunity_id == opportunity.id)
                .all()
            )
            for pkg in pkgs:
                vers = (
                    db.query(BidPackageVersion)
                    .filter(
                        BidPackageVersion.package_id == pkg.id,
                        BidPackageVersion.status == "owner_approved",
                    )
                    .all()
                )
                for ver in vers:
                    ver.status = "draft"
                    ver.approval_invalidated_at = _utc()
                    ver.approval_invalidation_reason = "listing_material_change"
                    db.add(ver)
                summary = dict(pkg.amendment_summary or {})
                summary["invalidates_prior_approvals"] = True
                summary["listing_change"] = result
                pkg.amendment_summary = summary
                if pkg.status == "owner_approved":
                    pkg.status = "ready_for_owner_review"
                db.add(pkg)
        except Exception as exc:  # noqa: BLE001
            result["invalidate_error"] = f"{type(exc).__name__}:{exc}"[:160]
    db.add(opportunity)
    return {
        "opportunity_id": str(opportunity.id),
        "external_key": opportunity.external_key,
        **result,
        "comparison": comparison,
    }


def scan_package_for_changes(
    db: Session,
    pkg: SolicitationPackage,
    *,
    live_docs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compare current package docs (or provided live doc list) to last fingerprint.

    Pass live_docs from a fresh listing/detail discover when available.
    If live_docs is None, fingerprints the stored package only (baseline / self-check).
    """
    stored = package_doc_fingerprint(list(pkg.documents or []))
    summary = dict(pkg.amendment_summary or {})
    watch = dict(summary.get("change_watch") or {})
    previous = watch.get("fingerprint")
    current = package_doc_fingerprint(live_docs) if live_docs is not None else stored
    comparison = compare_fingerprints(previous, current)
    result = apply_change_event_to_package(pkg, comparison, fingerprint=current)
    if result.get("changed"):
        # Material package change → invalidate readiness / owner approval on linked opp
        if pkg.opportunity_id:
            opp = db.query(Opportunity).filter(Opportunity.id == pkg.opportunity_id).one_or_none()
            if opp is not None:
                if (opp.readiness_stage or "") in {
                    "commercially_verified",
                    "financeable_candidate",
                    "bid_ready",
                    "owner_approved",
                }:
                    opp.readiness_stage = "discovered"
                raw = dict(opp.raw_evidence or {}) if isinstance(opp.raw_evidence, dict) else {}
                raw["needs_owner_review"] = True
                raw["material_change_detected"] = True
                _append_owner_change_log(
                    raw, kind="package_documents", reasons=result.get("reasons") or []
                )
                opp.raw_evidence = raw
                db.add(opp)
                _record_change_audit(
                    db,
                    action="solicitation.package_change",
                    opportunity=opp,
                    result=result,
                )
                try:
                    from m3.models import BidPackage, BidPackageVersion

                    for bp in (
                        db.query(BidPackage)
                        .filter(BidPackage.opportunity_id == opp.id)
                        .all()
                    ):
                        for ver in (
                            db.query(BidPackageVersion)
                            .filter(
                                BidPackageVersion.package_id == bp.id,
                                BidPackageVersion.status == "owner_approved",
                            )
                            .all()
                        ):
                            ver.status = "draft"
                            ver.approval_invalidated_at = _utc()
                            ver.approval_invalidation_reason = "package_material_change"
                            db.add(ver)
                        if bp.status == "owner_approved":
                            bp.status = "ready_for_owner_review"
                        db.add(bp)
                except Exception:
                    pass
    pkg.last_verified_at = _utc()
    db.add(pkg)
    return {
        "package_id": str(pkg.id),
        "solicitation_number": pkg.solicitation_number,
        "source_key": pkg.source_key,
        **result,
        "comparison": comparison,
    }


def soft_purge_opportunity(
    db: Session,
    opportunity: Opportunity,
    *,
    reason: str,
) -> dict[str, Any]:
    """Remove from active working set without destroying paid evidence.

    - opportunity.status → archived
    - raw_evidence records purge metadata
    - does NOT delete NextBid paid response archives
    - free package working files may be marked purge_eligible in amendment_summary
    """
    if is_bid_protected(opportunity):
        return {"purged": False, "reason": "bid_protected"}
    raw = dict(opportunity.raw_evidence or {})
    raw["purged_after_close"] = True
    raw["purged_at"] = _utc_iso()
    raw["purge_reason"] = reason
    opportunity.raw_evidence = raw
    opportunity.status = "archived"
    db.add(opportunity)

    pkgs = (
        db.query(SolicitationPackage)
        .filter(SolicitationPackage.opportunity_id == opportunity.id)
        .all()
    )
    for pkg in pkgs:
        summary = dict(pkg.amendment_summary or {})
        summary["purge_eligible"] = True
        summary["purged_at"] = _utc_iso()
        summary["purge_reason"] = reason
        # Preserve fingerprint for identity / re-open if change appears later
        pkg.amendment_summary = summary
        pkg.package_status = "ARCHIVED_AFTER_CLOSE"
        db.add(pkg)
    return {
        "purged": True,
        "opportunity_id": str(opportunity.id),
        "packages_marked": len(pkgs),
        "reason": reason,
        "paid_evidence_deleted": False,
    }


def evaluate_opportunity_retention(db: Session, opportunity: Opportunity) -> dict[str, Any]:
    pkgs = (
        db.query(SolicitationPackage)
        .filter(SolicitationPackage.opportunity_id == opportunity.id)
        .all()
    )
    unresolved = False
    last_change = None
    for pkg in pkgs:
        watch = ((pkg.amendment_summary or {}).get("change_watch") or {})
        if watch.get("change_unresolved"):
            unresolved = True
        lc = watch.get("last_change_at")
        if lc and (last_change is None or str(lc) > str(last_change)):
            last_change = lc
    decision = retention_30d_decision(
        deadline_at=opportunity.deadline_at,
        bid_protected=is_bid_protected(opportunity),
        change_unresolved=unresolved,
        last_change_at=last_change,
    )
    return {
        "opportunity_id": str(opportunity.id),
        "solicitation_number": opportunity.solicitation_number,
        "status": opportunity.status,
        **decision,
    }


def run_closed_retention_pass(
    db: Session, *, dry_run: bool = True, limit: int | None = 500
) -> dict[str, Any]:
    """Soft-purge closed opportunities past 30 days with no unresolved change / no bid."""
    q = db.query(Opportunity).filter(Opportunity.status.notin_(["archived", "not_interested"]))
    if limit is not None:
        q = q.limit(int(limit))
    rows = q.all()
    eligible: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    purged: list[dict[str, Any]] = []
    for opp in rows:
        decision = evaluate_opportunity_retention(db, opp)
        if decision.get("purge_eligible"):
            eligible.append(decision)
            if not dry_run:
                purged.append(
                    soft_purge_opportunity(
                        db, opp, reason=str(decision.get("reason") or "past_close_plus_30d_no_change")
                    )
                )
        else:
            kept.append(
                {
                    "opportunity_id": decision["opportunity_id"],
                    "reason": decision.get("reason"),
                    "purge_after": decision.get("purge_after"),
                }
            )
    if not dry_run and purged:
        db.commit()
    return {
        "ok": True,
        "dry_run": dry_run,
        "scanned": len(rows),
        "purge_eligible": len(eligible),
        "purged": len(purged),
        "kept": len(kept),
        "eligible_sample": eligible[:20],
        "note": (
            "Soft archive only. Bid-protected and unresolved-change records kept. "
            "Paid evidence never deleted. Scheduler not activated."
        ),
    }


def watch_state_public(pkg: SolicitationPackage | None) -> dict[str, Any]:
    if not pkg:
        return {"watching": False}
    watch = ((pkg.amendment_summary or {}).get("change_watch") or {})
    return {
        "watching": bool(watch.get("fingerprint")),
        "change_detected": bool(watch.get("change_detected") or watch.get("change_unresolved")),
        "change_unresolved": bool(watch.get("change_unresolved")),
        "last_checked_at": watch.get("last_checked_at"),
        "last_change_at": watch.get("last_change_at"),
        "last_change_reasons": watch.get("last_change_reasons") or [],
        "added_urls": watch.get("added_urls") or [],
    }


def listing_watch_state_public(opportunity: Opportunity | None) -> dict[str, Any]:
    if opportunity is None:
        return {"watching": False, "change_unresolved": False}
    raw = opportunity.raw_evidence if isinstance(opportunity.raw_evidence, dict) else {}
    watch = dict(raw.get("listing_change_watch") or {})
    return {
        "watching": bool(watch.get("fingerprint")),
        "change_detected": bool(watch.get("change_detected") or watch.get("change_unresolved")),
        "change_unresolved": bool(watch.get("change_unresolved")),
        "last_checked_at": watch.get("last_checked_at"),
        "last_change_at": watch.get("last_change_at"),
        "last_change_reasons": watch.get("last_change_reasons") or [],
        "needs_owner_review": bool(raw.get("needs_owner_review")),
        "owner_change_log": list(raw.get("owner_change_log") or [])[:12],
    }


def opportunity_has_unresolved_gov_change(opportunity: Opportunity) -> bool:
    raw = opportunity.raw_evidence if isinstance(opportunity.raw_evidence, dict) else {}
    listing = raw.get("listing_change_watch") or {}
    if listing.get("change_unresolved") or raw.get("needs_owner_review") or raw.get("material_change_detected"):
        return True
    return False


def unresolved_gov_changes(db: Session, *, limit: int = 40) -> list[dict[str, Any]]:
    """Owner-facing feed of solicitations with unresolved SAM/listing/package changes."""
    rows = (
        db.query(Opportunity)
        .filter(~Opportunity.status.in_(["archived", "not_interested", "lost", "cancelled"]))
        .order_by(Opportunity.updated_at.desc())
        .limit(800)
        .all()
    )
    out: list[dict[str, Any]] = []
    for o in rows:
        raw = o.raw_evidence if isinstance(o.raw_evidence, dict) else {}
        listing = dict(raw.get("listing_change_watch") or {})
        unresolved = bool(listing.get("change_unresolved") or raw.get("needs_owner_review"))
        package_unresolved = False
        last_change_at = listing.get("last_change_at")
        reasons = list(listing.get("last_change_reasons") or [])
        if o.id:
            pkgs = (
                db.query(SolicitationPackage)
                .filter(SolicitationPackage.opportunity_id == o.id)
                .limit(5)
                .all()
            )
            for pkg in pkgs:
                cw = ((pkg.amendment_summary or {}).get("change_watch") or {})
                if cw.get("change_unresolved"):
                    package_unresolved = True
                    unresolved = True
                    reasons = reasons or list(cw.get("last_change_reasons") or [])
                    lc = cw.get("last_change_at")
                    if lc and (not last_change_at or str(lc) > str(last_change_at)):
                        last_change_at = lc
        if not unresolved:
            continue
        out.append(
            {
                "opportunity_id": str(o.id),
                "title": o.display_title or o.title,
                "solicitation_number": o.solicitation_number,
                "source_key": o.source_key,
                "status": o.status,
                "last_change_at": last_change_at,
                "reasons": reasons[:8],
                "listing_unresolved": bool(listing.get("change_unresolved")),
                "package_unresolved": package_unresolved,
            }
        )
        if len(out) >= limit:
            break
    return out
