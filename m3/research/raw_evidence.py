"""Atomic key-scoped Opportunity.raw_evidence JSONB helpers (Wave S1).

Prevents concurrent workers (e.g., supplier HTTP I/O vs. dual-pass segment writes)
from clobbering sibling keys inside ``Opportunity.raw_evidence`` when persisting
results after releasing a DB transaction across network I/O.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified


def _safe_refresh_opportunity(db: Session | None, opp: Any) -> None:
    """Refresh ``opp`` from Postgres when attached to an active Session.

    Unit tests often pass mock sessions or lightweight namespace objects;
    refresh is best-effort and never raises on detached/unmapped objects.
    """
    if db is None or opp is None:
        return
    refresh_fn = getattr(db, "refresh", None)
    if not callable(refresh_fn):
        return
    try:
        refresh_fn(opp)
    except Exception:
        # Detached, transient, or test double — preserve in-memory state safely.
        pass


def merge_raw_evidence_keys(
    db: Session | None,
    opp: Any,
    updates: dict[str, Any] | None = None,
    *,
    remove_keys: Iterable[str] = (),
    nested_merges: dict[str, dict[str, Any]] | None = None,
    refresh: bool = True,
) -> dict[str, Any]:
    """Refresh ``opp`` (optional) and apply only scoped top-level/nested JSONB updates.

    Parameters
    ----------
    db:
        Active SQLAlchemy session (or ``None`` in pure unit tests).
    opp:
        ``Opportunity`` ORM instance (or test double with ``raw_evidence``).
    updates:
        Top-level ``raw_evidence`` keys to set/replace.
    remove_keys:
        Top-level keys to remove if present.
    nested_merges:
        Mapping of ``{top_key: {sub_key: value}}`` merged onto the freshly
        loaded dict at ``raw_evidence[top_key]`` so sibling sub-keys written
        concurrently (such as ``dual_pass.segment_ledger``) are preserved.
    refresh:
        When True, calls ``db.refresh(opp)`` before reading ``opp.raw_evidence``
        so sibling keys persisted while this worker performed HTTP I/O survive.
    """
    if refresh:
        _safe_refresh_opportunity(db, opp)

    current = getattr(opp, "raw_evidence", None)
    merged: dict[str, Any] = dict(current) if isinstance(current, dict) else {}

    for key in remove_keys:
        merged.pop(str(key), None)

    if updates:
        for key, value in updates.items():
            merged[str(key)] = value

    if nested_merges:
        for top_key, sub_updates in nested_merges.items():
            if not isinstance(sub_updates, dict):
                continue
            existing_sub = merged.get(top_key)
            sub_copy = dict(existing_sub) if isinstance(existing_sub, dict) else {}
            sub_copy.update(sub_updates)
            merged[str(top_key)] = sub_copy

    opp.raw_evidence = merged
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return merged


def apply_owner_wave_s1_record_cleanup(
    db: Session,
    *,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Owner-approved one-shot record cleanup utility (dry-run by default).

    Encapsulates the two owner rulings confirmed on 2026-12-18 (never runs
    automatically at boot — executed only when explicitly invoked by the owner):
    1. Document ``SPRDL1-27-R-A100`` disqualification (Origin inspection,
       FAR 52.209-3 First Article Testing, JCP/DD 2345 export-controlled TDP),
       preserving all existing research and setting ``next_action='idle'``.
    2. Clear stale ``auto_pipeline.last_error`` ONLY on ``research_complete``
       rows whose ``last_error`` starts with ``supplier_research:`` and whose
       ``supplier_research`` evidence is already present (0 requeues).
    """
    from datetime import datetime, timezone

    from m3.models import Opportunity

    now_iso = datetime.now(timezone.utc).isoformat()
    a100_reasons = [
        "origin_inspection_and_acceptance_base_rfp_p24_es7001",
        "first_article_testing_far_52_209_3_clin_0016",
        "jcp_dd2345_export_controlled_tdp_restricted",
    ]
    a100_found = False
    a100_updated = False
    stale_cleared: list[str] = []

    a100 = (
        db.query(Opportunity)
        .filter(Opportunity.solicitation_number == "SPRDL1-27-R-A100")
        .first()
    )
    if a100 is not None:
        a100_found = True
        raw = dict(a100.raw_evidence) if isinstance(a100.raw_evidence, dict) else {}
        pipe = dict(raw.get("auto_pipeline") or {}) if isinstance(raw.get("auto_pipeline"), dict) else {}
        existing_blockers = list(raw.get("worth_reviewing_blockers") or [])
        merged_blockers = list(dict.fromkeys(existing_blockers + a100_reasons))
        ruling = {
            "owner_ruling": "disqualified",
            "at": now_iso,
            "reasons": a100_reasons,
            "note": (
                "Owner ruling 2026-12-18: Origin inspection, FAR 52.209-3 FAT, and "
                "JCP-restricted TDP conflict with M3 commercial rules. Preserve all "
                "research; do not pay for final segment."
            ),
        }
        pipe["next_action"] = "idle"
        pipe["outstanding"] = []
        if not dry_run:
            merge_raw_evidence_keys(
                db,
                a100,
                {
                    "research_status": "eliminated",
                    "funnel_eliminated": True,
                    "worth_reviewing_commercial": False,
                    "worth_reviewing_blockers": merged_blockers,
                    "owner_disqualification_ruling": ruling,
                    "auto_pipeline": pipe,
                },
                refresh=False,
            )
            db.add(a100)
        a100_updated = True

    rows = (
        db.query(Opportunity)
        .filter(Opportunity.raw_evidence.contains({"research_status": "research_complete"}))
        .all()
    )
    for opp in rows:
        raw = dict(opp.raw_evidence) if isinstance(opp.raw_evidence, dict) else {}
        pipe = raw.get("auto_pipeline") if isinstance(raw.get("auto_pipeline"), dict) else {}
        last_err = str(pipe.get("last_error") or "")
        sr = raw.get("supplier_research") if isinstance(raw.get("supplier_research"), dict) else {}
        if not last_err.startswith("supplier_research:"):
            continue
        if not sr or sr.get("match_count") is None:
            continue
        stale_cleared.append(str(opp.solicitation_number or opp.id))
        if not dry_run:
            new_pipe = dict(pipe)
            new_pipe.pop("last_error", None)
            new_pipe["last_error_cleared_at"] = now_iso
            new_pipe["last_error_cleared_reason"] = "wave_s1_owner_ruling_completed_supplier_evidence"
            merge_raw_evidence_keys(
                db,
                opp,
                {"auto_pipeline": new_pipe},
                refresh=False,
            )
            db.add(opp)

    if not dry_run and (a100_updated or stale_cleared):
        db.commit()

    return {
        "ok": True,
        "dry_run": dry_run,
        "a100_found": a100_found,
        "a100_updated": a100_updated,
        "stale_supplier_errors_matched": len(stale_cleared),
        "stale_supplier_errors_sols": stale_cleared,
    }
