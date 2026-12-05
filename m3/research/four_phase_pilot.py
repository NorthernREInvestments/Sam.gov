"""Controlled four-phase pilot + schedule-undercount reassessment (no global flag).

Owner-authorized shortlist only. Does not flip FOUR_PHASE_RESEARCH_ENABLED.
Prefer deterministic understand (allow_openai=False) so paid caches are not
re-bought; OpenAI is optional and must stay inside the existing $1/day ceiling.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from m3.models import Opportunity
from m3.research.auto_pipeline import _extract_package_text
from m3.research.budget import spending_snapshot
from m3.research.case_flow import advance_four_phase
from m3.research.extract_fields import (
    _extract_of336_order_quantities,
    _extract_of336_quoted_brands,
    parse_of336_brand_column_schedule,
    parse_purchasing_schedule,
)

# Calibration set + electricals that exposed the OF336 undercount.
DEFAULT_PILOT_SOLS = (
    "W912CH27RA053",
    "89503227QWA000760",
    "89503227QWA000759",
    "89503427QWA001352",
    "FA486127Q0003",
    "36C24W27Q0015",
    "47QMCA27Q0006",
    "W912NW27QA006",
    "89503427QWA001354",
    "W912CH27QA005",
)

_REASSESSMENT_REASON_OF336 = "of336_brand_qty_column_undercount"
_REASSESSMENT_REASON_BELOW = "confirmed_below_on_incomplete_schedule"


def _raw(opp: Opportunity) -> dict[str, Any]:
    return opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}


def _pick_best_opp(rows: list[Opportunity], db: Session) -> Opportunity | None:
    """Prefer the duplicate row that already has durable package text."""
    if not rows:
        return None
    scored: list[tuple[int, Opportunity]] = []
    for opp in rows:
        raw = _raw(opp)
        pr = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
        text_len = len(str(raw.get("package_text") or ""))
        if text_len < 400:
            text_len = len(str(_extract_package_text(db, opp).get("text") or ""))
        score = text_len + (10_000 if int(pr.get("downloaded_count") or 0) > 0 else 0)
        scored.append((score, opp))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[0][1]


def reset_case_for_pilot_replay(opp: Opportunity, *, keep_model_extract: bool = True) -> None:
    """Clear phase completion so Understand re-reads with current parsers.

    Preserves paid model_extract markers and supplier/historical payloads so
    research does not re-buy OpenAI quantity extracts or NextBid.
    """
    raw = dict(_raw(opp))
    case = dict(raw.get("case") or {}) if isinstance(raw.get("case"), dict) else {}
    preserved_model = case.get("model_extract") if keep_model_extract else None
    for key in (
        "find_done",
        "understand_done",
        "research_done",
        "decide_done",
        "corpus_hash",
        "schedule_verified",
        "understand_blocker",
        "research_blocker",
        "busy",
        "busy_at",
        "closed",
        "rejection_reasons",
        "decide",
        "manual_upload_required",
        "manual_upload_links",
    ):
        case.pop(key, None)
    if preserved_model is not None:
        case["model_extract"] = preserved_model
    case["pilot_replay_at"] = datetime.now(timezone.utc).isoformat()
    raw["case"] = case
    # Force value/decide to recompute from refreshed line items.
    if isinstance(raw.get("value_research"), dict):
        vr = dict(raw["value_research"])
        vr["pilot_stale"] = True
        raw["value_research"] = vr
    opp.raw_evidence = raw


def _summarize_opp(opp: Opportunity, phase_trace: list[str], spend_before: float, spend_after: float) -> dict[str, Any]:
    raw = _raw(opp)
    case = raw.get("case") if isinstance(raw.get("case"), dict) else {}
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    value = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
    hist = raw.get("historical_pricing") if isinstance(raw.get("historical_pricing"), dict) else {}
    supplier = raw.get("supplier_research") if isinstance(raw.get("supplier_research"), dict) else {}
    site = supplier.get("site_search") if isinstance(supplier.get("site_search"), dict) else {}
    decide = case.get("decide") if isinstance(case.get("decide"), dict) else {}
    lines = dual.get("line_items") if isinstance(dual.get("line_items"), list) else []
    return {
        "sol": opp.solicitation_number,
        "id": str(opp.id),
        "phases": phase_trace,
        "line_count": len(lines),
        "lines": [
            {
                "qty": row.get("quantity"),
                "uom": row.get("uom"),
                "mpn": row.get("mpn"),
                "desc": str(row.get("description") or "")[:72],
            }
            for row in lines[:40]
        ],
        "incomplete_rows": len(dual.get("incomplete_rows") or [])
        if isinstance(dual.get("incomplete_rows"), list)
        else 0,
        "schedule_complete": bool(dual.get("verified_local_schedule") or dual.get("line_items_complete")),
        "award": (dual.get("award_basis") or {}).get("type")
        if isinstance(dual.get("award_basis"), dict)
        else None,
        "ship": dual.get("shipping_delivery")
        if isinstance(dual.get("shipping_delivery"), dict)
        else None,
        "understand_blocker": case.get("understand_blocker"),
        "manual_upload": case.get("manual_upload_required"),
        "value_class": value.get("class"),
        "value_amount": value.get("amount"),
        "below_threshold_unconfirmed": bool(value.get("below_threshold_unconfirmed")),
        "hist_usable": int(hist.get("usable_unit_prices") or 0),
        "site_prices_found": int(site.get("prices_found") or 0),
        "site_hits": list(site.get("hits") or [])[:8],
        "site_blockers": list(site.get("blockers") or [])[:8],
        "suppliers_searched": list(case.get("suppliers_searched") or [])[:12],
        "worth": {
            "worth_reviewing": bool(decide.get("worth_reviewing")),
            "research_complete": bool(decide.get("research_complete")),
            "documents_read": bool(decide.get("documents_read")),
            "blockers": list(decide.get("blockers") or []),
        },
        "decide": decide,
        "doc_cost_usd": (case.get("document_cost") or {}).get("actual_usd")
        if isinstance(case.get("document_cost"), dict)
        else None,
        "openai_spend_delta_usd": round(max(0.0, spend_after - spend_before), 6),
        "package_retrieval": {
            k: (raw.get("package_retrieval") or {}).get(k)
            for k in ("ok", "downloaded_count", "durable_local_repair", "error")
        }
        if isinstance(raw.get("package_retrieval"), dict)
        else {},
    }


def run_controlled_pilot(
    db: Session,
    *,
    sols: list[str] | tuple[str, ...] | None = None,
    allow_openai: bool = False,
    max_phase_steps: int = 6,
    persist_path: str | Path | None = None,
) -> dict[str, Any]:
    """Advance four-phase on an explicit shortlist without enabling the global flag."""
    target_sols = list(sols or DEFAULT_PILOT_SOLS)
    snap0 = spending_snapshot(db)
    spent0 = float(snap0.get("today_spent_usd") or 0)
    remaining0 = float(snap0.get("today_remaining_usd") or 0)
    results: list[dict[str, Any]] = []
    openai_used = False

    for sol in target_sols:
        rows = list(
            db.execute(select(Opportunity).where(Opportunity.solicitation_number == sol)).scalars()
        )
        opp = _pick_best_opp(rows, db)
        if opp is None:
            results.append({"sol": sol, "error": "not_found"})
            continue
        reset_case_for_pilot_replay(opp, keep_model_extract=True)
        try:
            from sqlalchemy.orm.attributes import flag_modified

            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)
        db.commit()
        db.refresh(opp)

        # Only spend OpenAI when explicitly allowed AND budget remains.
        use_openai = bool(allow_openai and remaining0 > 0.02 and not openai_used)
        phase_trace: list[str] = []
        spend_before = float(spending_snapshot(db).get("today_spent_usd") or 0)
        for _ in range(max_phase_steps):
            step = advance_four_phase(db, opp, allow_openai=use_openai)
            phase = str(step.get("phase") or step.get("action") or "")
            if phase:
                phase_trace.append(phase)
            try:
                from sqlalchemy.orm.attributes import flag_modified

                flag_modified(opp, "raw_evidence")
            except Exception:
                pass
            db.add(opp)
            db.commit()
            db.refresh(opp)
            if step.get("skipped"):
                break
            if phase == "decide" or step.get("phase_now") == "idle":
                break
            if not step.get("advanced") and step.get("waiting"):
                # Incomplete schedule with OpenAI disabled — stop honestly.
                break
        spend_after = float(spending_snapshot(db).get("today_spent_usd") or 0)
        if spend_after > spend_before + 0.0001:
            openai_used = True
            remaining0 = float(spending_snapshot(db).get("today_remaining_usd") or 0)
        results.append(_summarize_opp(opp, phase_trace, spend_before, spend_after))

    snap1 = spending_snapshot(db)
    payload = {
        "ran_at": datetime.now(timezone.utc).isoformat(),
        "global_flag_enabled": False,
        "allow_openai": allow_openai,
        "openai_budget": {
            "before_spent_usd": spent0,
            "after_spent_usd": float(snap1.get("today_spent_usd") or 0),
            "before_remaining_usd": float(snap0.get("today_remaining_usd") or 0),
            "after_remaining_usd": float(snap1.get("today_remaining_usd") or 0),
            "delta_usd": round(
                float(snap1.get("today_spent_usd") or 0) - spent0,
                6,
            ),
        },
        "results": results,
        "worth_count": sum(
            1 for row in results if (row.get("worth") or {}).get("worth_reviewing")
        ),
    }
    if persist_path is not None:
        path = Path(persist_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        payload["persist_path"] = str(path)
    return payload


def _stored_line_count(opp: Opportunity) -> int:
    raw = _raw(opp)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    lines = dual.get("line_items") if isinstance(dual.get("line_items"), list) else []
    return len(lines)


def _value_class(opp: Opportunity) -> str:
    raw = _raw(opp)
    value = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
    return str(value.get("class") or "")


def scan_schedule_undercount_impact(
    db: Session,
    *,
    limit: int = 400,
    mark: bool = True,
) -> dict[str, Any]:
    """Find opps where OF336 brand count exceeds stored lines, or below-$10k on incomplete schedule.

    Marks ``raw_evidence.reassessment`` for targeted replay without re-buying
    paid responses. Does not call OpenAI or NextBid.
    """
    from sqlalchemy import String, cast, or_

    of336_hits: list[dict[str, Any]] = []
    below_incomplete: list[dict[str, Any]] = []
    scan_errors: list[dict[str, Any]] = []
    scanned = 0
    text_with_brands = 0

    # Prefer rows that already carry package_text / dual_pass brand evidence in JSON
    # so we do not PDF-extract the whole catalog. Fall back to recent product rows.
    brand_like = cast(Opportunity.raw_evidence, String).ilike("%BRAND NAME OR EQUAL TO%")
    below_like = cast(Opportunity.raw_evidence, String).ilike("%confirmed_below_threshold%")
    try:
        rows = list(
            db.execute(
                select(Opportunity)
                .where(
                    Opportunity.requirement_class.in_(
                        ("product", "product_supply", "product_verified")
                    ),
                    or_(brand_like, below_like),
                )
                .order_by(Opportunity.updated_at.desc())
                .limit(limit)
            ).scalars()
        )
    except Exception as exc:  # noqa: BLE001
        scan_errors.append({"error": f"candidate_query:{type(exc).__name__}: {exc}"})
        try:
            db.rollback()
        except Exception:
            pass
        rows = []

    for opp in rows:
        scanned += 1
        try:
            raw = _raw(opp)
            text = str(raw.get("package_text") or "")
            # Avoid re-parsing every PDF on the first pass; only extract when the
            # durable package_text is missing but downloads are known to exist.
            if len(text) < 400:
                pr = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
                dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
                prior_lines = dual.get("line_items") if isinstance(dual.get("line_items"), list) else []
                prior_blob = " ".join(
                    str(x.get("description") or "") for x in prior_lines if isinstance(x, dict)
                )
                if int(pr.get("downloaded_count") or 0) > 0 or re.search(
                    r"(?i)brand name or equal", prior_blob
                ):
                    text = str(_extract_package_text(db, opp).get("text") or "")
            # Quoted marker is what the OF336 zipper uses (bare prose is ignored).
            has_quoted = bool(re.search(r"(?i)'BRAND NAME OR EQUAL TO'", text))
            vclass = _value_class(opp)
            if not has_quoted and vclass != "confirmed_below_threshold":
                continue
            if has_quoted:
                text_with_brands += 1
            flat = " ".join(text.split())
            brand_n = len(_extract_of336_quoted_brands(flat)) if has_quoted else 0
            qty_n = len(_extract_of336_order_quantities(flat)) if has_quoted else 0
            zipped = parse_of336_brand_column_schedule(text) if has_quoted else None
            stored = _stored_line_count(opp)
            fresh = parse_purchasing_schedule(text) if text else {"line_items": [], "incomplete_rows": []}
            fresh_n = len(fresh.get("line_items") or [])
            card = {
                "sol": opp.solicitation_number,
                "id": str(opp.id),
                "brand_n": brand_n,
                "order_qty_n": qty_n,
                "of336_zip_n": len(zipped) if zipped else 0,
                "stored_line_n": stored,
                "fresh_line_n": fresh_n,
                "value_class": vclass,
                "value_amount": (raw.get("value_research") or {}).get("amount")
                if isinstance(raw.get("value_research"), dict)
                else None,
                "delta_lines": max(0, (len(zipped) if zipped else fresh_n) - stored),
            }
            hit = False
            reasons: list[str] = []
            if brand_n >= 2 and stored < brand_n and (zipped is not None or fresh_n > stored):
                hit = True
                reasons.append(_REASSESSMENT_REASON_OF336)
                of336_hits.append(card)
            if vclass == "confirmed_below_threshold" and (
                stored < brand_n
                or fresh.get("incomplete_rows")
                or (
                    isinstance(raw.get("dual_pass"), dict)
                    and raw["dual_pass"].get("incomplete_rows")
                )
                or (isinstance(raw.get("value_research"), dict) and raw["value_research"].get("estimate_partial"))
            ):
                hit = True
                reasons.append(_REASSESSMENT_REASON_BELOW)
                below_incomplete.append(card)
            if hit and mark:
                mark_reassessment_eligible(
                    opp,
                    reasons=reasons,
                    detail=card,
                    mode="deterministic_schedule_replay",
                )
                try:
                    from sqlalchemy.orm.attributes import flag_modified

                    flag_modified(opp, "raw_evidence")
                except Exception:
                    pass
                db.add(opp)
        except Exception as exc:  # noqa: BLE001 — scan must continue across flaky DB/PDF rows
            scan_errors.append(
                {
                    "sol": getattr(opp, "solicitation_number", None),
                    "id": str(getattr(opp, "id", "")),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            try:
                db.rollback()
            except Exception:
                pass

    if mark:
        try:
            db.commit()
        except Exception:
            db.rollback()

    return {
        "scanned": scanned,
        "packages_with_quoted_brand": text_with_brands,
        "of336_undercount": of336_hits,
        "of336_undercount_n": len(of336_hits),
        "confirmed_below_incomplete": below_incomplete,
        "confirmed_below_incomplete_n": len(below_incomplete),
        "scan_errors": scan_errors[:40],
        "scan_error_n": len(scan_errors),
        "reassessment_marked": mark,
        "total_unique_affected": len({c["id"] for c in of336_hits + below_incomplete}),
    }


def mark_reassessment_eligible(
    opp: Opportunity,
    *,
    reasons: list[str],
    detail: dict[str, Any] | None = None,
    mode: str = "deterministic_schedule_replay",
) -> None:
    """Queue an opp for cheap schedule/value replay; do not wipe paid research."""
    raw = dict(_raw(opp))
    raw["reassessment"] = {
        "eligible": True,
        "reasons": list(reasons),
        "mode": mode,
        "allow_openai": False,
        "preserve_paid_caches": True,
        "detail": detail or {},
        "marked_at": datetime.now(timezone.utc).isoformat(),
        "status": "queued",
    }
    opp.raw_evidence = raw


DEFAULT_UNDERCOUNT_CHECKPOINT = Path("data/schedule_undercount_checkpoint.json")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _empty_undercount_checkpoint() -> dict[str, Any]:
    return {
        "status": "idle",
        "created_at": _utc_now(),
        "updated_at": _utc_now(),
        "offset": 0,
        "scanned_package_ids": [],
        "downloaded_packages_scanned": 0,
        "packages_with_quoted_brand": 0,
        "of336_undercount": [],
        "of336_undercount_n": 0,
        "scan_errors": [],
        "scan_error_n": 0,
        "batches_completed": 0,
        "last_cause": None,
        "reassessment_marked": False,
    }


def load_undercount_checkpoint(path: str | Path | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else DEFAULT_UNDERCOUNT_CHECKPOINT
    if not target.exists():
        return _empty_undercount_checkpoint()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = _empty_undercount_checkpoint()
        data["last_cause"] = "checkpoint_unreadable_reset"
        return data
    if not isinstance(data, dict):
        return _empty_undercount_checkpoint()
    base = _empty_undercount_checkpoint()
    base.update(data)
    base["scanned_package_ids"] = list(base.get("scanned_package_ids") or [])
    base["of336_undercount"] = list(base.get("of336_undercount") or [])
    base["scan_errors"] = list(base.get("scan_errors") or [])
    return base


def save_undercount_checkpoint(state: dict[str, Any], path: str | Path | None = None) -> Path:
    """Flush scan progress to disk after every batch so kills cannot wipe work."""
    target = Path(path) if path is not None else DEFAULT_UNDERCOUNT_CHECKPOINT
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(state)
    payload["updated_at"] = _utc_now()
    payload["of336_undercount_n"] = len(payload.get("of336_undercount") or [])
    payload["scan_error_n"] = len(payload.get("scan_errors") or [])
    payload["total_unique_affected"] = len(
        {str(c.get("id")) for c in (payload.get("of336_undercount") or []) if c.get("id")}
    )
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    tmp.replace(target)
    return target


def _evaluate_package_undercount(
    db: Session,
    pkg: Any,
    *,
    allow_pdf_extract: bool,
    mark: bool,
) -> tuple[dict[str, Any] | None, bool, dict[str, Any] | None]:
    """Return (hit_card_or_None, saw_quoted_brand, error_or_None)."""
    if not getattr(pkg, "opportunity_id", None):
        return None, False, None
    try:
        opp = db.get(Opportunity, pkg.opportunity_id)
        if opp is None:
            return None, False, None
        raw = _raw(opp)
        text = str(raw.get("package_text") or "")
        if len(text) < 400 and allow_pdf_extract:
            text = str(_extract_package_text(db, opp).get("text") or "")
        if not re.search(r"(?i)'BRAND NAME OR EQUAL TO'", text):
            return None, False, None
        flat = " ".join(text.split())
        brand_n = len(_extract_of336_quoted_brands(flat))
        zipped = parse_of336_brand_column_schedule(text)
        dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
        stored = (
            len(dual.get("line_items") or [])
            if isinstance(dual.get("line_items"), list)
            else 0
        )
        fresh = parse_purchasing_schedule(text)
        fresh_n = len(fresh.get("line_items") or [])
        zip_n = len(zipped) if zipped else 0
        target = max(zip_n, fresh_n)
        if not (brand_n >= 2 and stored < brand_n and target > stored):
            return None, True, None
        card = {
            "sol": opp.solicitation_number,
            "id": str(opp.id),
            "package_id": str(getattr(pkg, "id", "")),
            "brand_n": brand_n,
            "stored_line_n": stored,
            "fresh_line_n": fresh_n,
            "of336_zip_n": zip_n,
            "delta_lines": target - stored,
            "value_class": (raw.get("value_research") or {}).get("class")
            if isinstance(raw.get("value_research"), dict)
            else None,
            "value_amount": (raw.get("value_research") or {}).get("amount")
            if isinstance(raw.get("value_research"), dict)
            else None,
        }
        if mark:
            mark_reassessment_eligible(
                opp,
                reasons=[_REASSESSMENT_REASON_OF336],
                detail=card,
            )
            try:
                from sqlalchemy.orm.attributes import flag_modified

                flag_modified(opp, "raw_evidence")
            except Exception:
                pass
            db.add(opp)
        return card, True, None
    except Exception as exc:  # noqa: BLE001
        return (
            None,
            False,
            {
                "package_id": str(getattr(pkg, "id", "")),
                "opportunity_id": str(getattr(pkg, "opportunity_id", "")),
                "error": f"{type(exc).__name__}: {exc}",
                "at": _utc_now(),
            },
        )


def scan_downloaded_packages_for_undercount(
    *,
    limit: int = 300,
    batch_size: int = 10,
    mark: bool = True,
    checkpoint_path: str | Path | None = None,
    resume: bool = True,
    max_runtime_seconds: int = 90,
    allow_pdf_extract: bool = False,
) -> dict[str, Any]:
    """Package-backed OF336 undercount scan with disk checkpoints.

    Failure modes this exists to contain:
    - Cursor/agent shell abort on long inline commands (progress must already be on disk)
    - Postgres SSL drop on long-lived sessions (one short session per batch)
    - PDF extract storms (default: package_text only; opt-in PDF)

    Status values: ``running`` → ``paused_runtime`` | ``complete`` | ``failed``.
    Re-run with ``resume=True`` to continue from the checkpoint offset.
    """
    import time

    from m3.db import SessionLocal
    from m3.models import SolicitationPackage

    path = Path(checkpoint_path) if checkpoint_path is not None else DEFAULT_UNDERCOUNT_CHECKPOINT
    state = load_undercount_checkpoint(path) if resume else _empty_undercount_checkpoint()
    if not resume:
        state = _empty_undercount_checkpoint()
    state["status"] = "running"
    state["last_cause"] = None
    state["reassessment_marked"] = bool(mark)
    state["allow_pdf_extract"] = bool(allow_pdf_extract)
    state["limit"] = int(limit)
    state["batch_size"] = int(batch_size)
    save_undercount_checkpoint(state, path)

    started = time.monotonic()
    seen = {str(x) for x in (state.get("scanned_package_ids") or [])}
    offset = int(state.get("offset") or 0)
    hits_by_id = {
        str(c.get("id")): c
        for c in (state.get("of336_undercount") or [])
        if isinstance(c, dict) and c.get("id")
    }

    try:
        while int(state.get("downloaded_packages_scanned") or 0) < limit:
            if time.monotonic() - started >= max_runtime_seconds:
                state["status"] = "paused_runtime"
                state["last_cause"] = (
                    f"max_runtime_seconds={max_runtime_seconds}; resume to continue"
                )
                save_undercount_checkpoint(state, path)
                break

            db = SessionLocal()
            batch_ids: list[str] = []
            try:
                pkgs = list(
                    db.execute(
                        select(SolicitationPackage)
                        .where(SolicitationPackage.downloaded_count > 0)
                        .order_by(SolicitationPackage.updated_at.desc())
                        .offset(offset)
                        .limit(batch_size)
                    ).scalars()
                )
                if not pkgs:
                    state["status"] = "complete"
                    state["last_cause"] = "no_more_packages"
                    save_undercount_checkpoint(state, path)
                    break

                offset += len(pkgs)
                state["offset"] = offset

                for pkg in pkgs:
                    pkg_id = str(getattr(pkg, "id", "") or "")
                    if not pkg_id or pkg_id in seen:
                        continue
                    seen.add(pkg_id)
                    batch_ids.append(pkg_id)
                    state["downloaded_packages_scanned"] = int(
                        state.get("downloaded_packages_scanned") or 0
                    ) + 1
                    hit, saw_brand, err = _evaluate_package_undercount(
                        db,
                        pkg,
                        allow_pdf_extract=allow_pdf_extract,
                        mark=mark,
                    )
                    if saw_brand:
                        state["packages_with_quoted_brand"] = int(
                            state.get("packages_with_quoted_brand") or 0
                        ) + 1
                    if hit and hit.get("id"):
                        hits_by_id[str(hit["id"])] = hit
                    if err:
                        errors = list(state.get("scan_errors") or [])
                        errors.append(err)
                        state["scan_errors"] = errors[-200:]

                if mark:
                    db.commit()
            except Exception as exc:  # noqa: BLE001
                try:
                    db.rollback()
                except Exception:
                    pass
                errors = list(state.get("scan_errors") or [])
                errors.append(
                    {
                        "error": f"batch:{type(exc).__name__}: {exc}",
                        "offset": offset,
                        "at": _utc_now(),
                    }
                )
                state["scan_errors"] = errors[-200:]
                state["last_cause"] = f"batch_error:{type(exc).__name__}"
                # Advance offset past a poison batch so resume cannot loop forever.
                save_undercount_checkpoint(state, path)
            finally:
                db.close()

            state["scanned_package_ids"] = sorted(seen)[-5000:]
            state["of336_undercount"] = list(hits_by_id.values())
            state["batches_completed"] = int(state.get("batches_completed") or 0) + 1
            # Checkpoint after EVERY batch before starting the next.
            save_undercount_checkpoint(state, path)

            if int(state.get("downloaded_packages_scanned") or 0) >= limit:
                state["status"] = "complete"
                state["last_cause"] = "hit_limit"
                save_undercount_checkpoint(state, path)
                break
    except Exception as exc:  # noqa: BLE001
        state["status"] = "failed"
        state["last_cause"] = f"fatal:{type(exc).__name__}: {exc}"
        save_undercount_checkpoint(state, path)
        raise

    state["of336_undercount"] = list(hits_by_id.values())
    state["scanned_package_ids"] = sorted(seen)[-5000:]
    if state.get("status") == "running":
        state["status"] = "complete"
        state["last_cause"] = state.get("last_cause") or "finished"
    save_undercount_checkpoint(state, path)

    return {
        "checkpoint_path": str(path),
        "status": state.get("status"),
        "last_cause": state.get("last_cause"),
        "downloaded_packages_scanned": int(state.get("downloaded_packages_scanned") or 0),
        "packages_with_quoted_brand": int(state.get("packages_with_quoted_brand") or 0),
        "of336_undercount": list(state.get("of336_undercount") or []),
        "of336_undercount_n": len(state.get("of336_undercount") or []),
        "scan_errors": list(state.get("scan_errors") or [])[:40],
        "scan_error_n": len(state.get("scan_errors") or []),
        "batches_completed": int(state.get("batches_completed") or 0),
        "reassessment_marked": bool(mark),
        "total_unique_affected": len(hits_by_id),
        "resumable": state.get("status") == "paused_runtime",
    }


def _deadline_still_open(opp: Opportunity) -> bool:
    dl = getattr(opp, "deadline_at", None)
    if dl is None:
        return True
    if dl.tzinfo is None:
        dl = dl.replace(tzinfo=timezone.utc)
    return dl >= datetime.now(timezone.utc)


def _value_amount(opp: Opportunity) -> float | None:
    raw = _raw(opp)
    vr = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
    try:
        if vr.get("amount") is None:
            return None
        return float(vr.get("amount"))
    except Exception:
        return None


def _mark_high_value_priority(opp: Opportunity) -> bool:
    amt = _value_amount(opp)
    if amt is None or amt < 100_000:
        return False
    raw = dict(_raw(opp))
    raw["high_value_priority"] = True
    raw["high_value_priority_at"] = datetime.now(timezone.utc).isoformat()
    opp.raw_evidence = raw
    return True


def queue_open_inventory_reassessment(
    db: Session,
    *,
    include_rejected: bool = True,
    include_undervalued: bool = True,
    enqueue_active: bool = True,
    active_limit: int = 5000,
    rejected_limit: int = 500,
    undervalued_limit: int = 800,
    commit_every: int = 200,
) -> dict[str, Any]:
    """Queue full open-inventory reassessment under corrected four-phase rules.

    Reuses durable package text / paid caches. Reopens still-open archived and
    not_interested product rows. Marks partial / below-threshold / incomplete
    schedule rows for case replay. Enqueues Active product inventory for the
    drain (completion-first). Does not unlock NextBid or paid web search.
    """
    from m3.research.auto_pipeline import enqueue_auto_pipeline
    from sqlalchemy.orm.attributes import flag_modified

    product_classes = ("product", "product_supply", "product_verified")
    stats = {
        "rejected_reopened": 0,
        "undervalued_queued": 0,
        "active_enqueued": 0,
        "high_value_marked": 0,
        "skipped_closed_deadline": 0,
        "skipped_non_product": 0,
    }

    def _touch(opp: Opportunity) -> None:
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)

    def _maybe_commit(n: int) -> None:
        if n > 0 and n % max(1, commit_every) == 0:
            db.commit()

    if include_rejected:
        rejected = list(
            db.execute(
                select(Opportunity)
                .where(
                    Opportunity.status.in_(("archived", "not_interested")),
                    Opportunity.requirement_class.in_(product_classes),
                )
                .order_by(Opportunity.deadline_at.asc().nulls_last())
                .limit(rejected_limit)
            ).scalars()
        )
        for opp in rejected:
            if not _deadline_still_open(opp):
                stats["skipped_closed_deadline"] += 1
                continue
            prior_status = opp.status
            opp.status = "saved"
            mark_reassessment_eligible(
                opp,
                reasons=["owner_open_inventory_reopen_rejected"],
                detail={"prior_status": prior_status},
                mode="four_phase_inventory_reassess",
            )
            reset_case_for_pilot_replay(opp, keep_model_extract=True)
            if _mark_high_value_priority(opp):
                stats["high_value_marked"] += 1
            enqueue_auto_pipeline(opp, reason="open_inventory_reopen_rejected")
            _touch(opp)
            stats["rejected_reopened"] += 1
            _maybe_commit(stats["rejected_reopened"])

    if include_undervalued:
        # Avoid JSONB::text ILIKE (full-table sequential scans hang production).
        # Walk a deadline-ordered Active window and classify in Python.
        candidates = list(
            db.execute(
                select(Opportunity)
                .where(
                    Opportunity.status.in_(("saved", "pursuing", "researching")),
                    Opportunity.requirement_class.in_(product_classes),
                )
                .order_by(Opportunity.deadline_at.asc().nulls_last())
                .limit(max(undervalued_limit * 4, 1200))
            ).scalars()
        )
        for opp in candidates:
            if stats["undervalued_queued"] >= undervalued_limit:
                break
            if not _deadline_still_open(opp):
                stats["skipped_closed_deadline"] += 1
                continue
            raw = _raw(opp)
            reass = raw.get("reassessment") if isinstance(raw.get("reassessment"), dict) else {}
            if reass.get("status") == "queued" and reass.get("eligible"):
                continue
            vr = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
            dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
            incomplete = bool(dual.get("incomplete_rows")) or bool(
                isinstance(dual.get("incomplete_rows"), list) and dual.get("incomplete_rows")
            )
            undervalued_hit = bool(
                vr.get("class") == "confirmed_below_threshold"
                or vr.get("estimate_partial")
                or vr.get("below_threshold_unconfirmed")
                or incomplete
            )
            if not undervalued_hit:
                continue
            reasons = ["owner_open_inventory_undervalued"]
            if vr.get("class") == "confirmed_below_threshold":
                reasons.append(_REASSESSMENT_REASON_BELOW)
            if vr.get("estimate_partial") or vr.get("below_threshold_unconfirmed"):
                reasons.append("partial_or_unconfirmed_value")
            if incomplete:
                reasons.append("incomplete_schedule_rows")
            mark_reassessment_eligible(
                opp,
                reasons=reasons,
                mode="four_phase_inventory_reassess",
            )
            reset_case_for_pilot_replay(opp, keep_model_extract=True)
            if _mark_high_value_priority(opp):
                stats["high_value_marked"] += 1
            enqueue_auto_pipeline(opp, reason="open_inventory_undervalued")
            _touch(opp)
            stats["undervalued_queued"] += 1
            _maybe_commit(stats["undervalued_queued"])

    if enqueue_active:
        # Stream in batches so a 5k enqueue cannot hold one giant result set.
        batch = max(100, min(500, commit_every * 2))
        offset = 0
        while stats["active_enqueued"] < active_limit:
            chunk = list(
                db.execute(
                    select(Opportunity)
                    .where(Opportunity.status.in_(("saved", "pursuing", "researching")))
                    .order_by(Opportunity.deadline_at.asc().nulls_last())
                    .offset(offset)
                    .limit(batch)
                ).scalars()
            )
            if not chunk:
                break
            offset += len(chunk)
            for opp in chunk:
                if stats["active_enqueued"] >= active_limit:
                    break
                req = (opp.requirement_class or "").lower()
                if req in {"services", "service", "construction"}:
                    stats["skipped_non_product"] += 1
                    continue
                if not _deadline_still_open(opp):
                    stats["skipped_closed_deadline"] += 1
                    continue
                if _mark_high_value_priority(opp):
                    stats["high_value_marked"] += 1
                enqueue_auto_pipeline(opp, reason="open_inventory_active")
                _touch(opp)
                stats["active_enqueued"] += 1
                _maybe_commit(stats["active_enqueued"])
            print(
                f"open_inventory_reassess progress active_enqueued={stats['active_enqueued']} "
                f"undervalued={stats['undervalued_queued']} rejected={stats['rejected_reopened']}",
                flush=True,
            )

    db.commit()
    stats["ok"] = True
    stats["four_phase_flag"] = bool(
        __import__("m3.config", fromlist=["get_settings"]).get_settings().four_phase_research_enabled
    )
    return stats


def run_queued_reassessments(
    db: Session,
    *,
    limit: int = 50,
    allow_openai: bool = False,
) -> dict[str, Any]:
    """Replay four-phase for reassessment-queued rows without global flag enable."""
    rows = list(
        db.execute(select(Opportunity).order_by(Opportunity.updated_at.desc()).limit(2000)).scalars()
    )
    queued = [
        opp
        for opp in rows
        if isinstance(_raw(opp).get("reassessment"), dict)
        and _raw(opp)["reassessment"].get("eligible")
        and _raw(opp)["reassessment"].get("status") == "queued"
    ][:limit]
    sols = [str(o.solicitation_number or "") for o in queued if o.solicitation_number]
    pilot = run_controlled_pilot(
        db,
        sols=sols,
        allow_openai=allow_openai,
        persist_path=None,
    )
    # Mark completed.
    by_sol = {r.get("sol"): r for r in pilot.get("results") or []}
    for opp in queued:
        raw = dict(_raw(opp))
        reass = dict(raw.get("reassessment") or {})
        reass["status"] = "replayed"
        reass["replayed_at"] = datetime.now(timezone.utc).isoformat()
        reass["replay_summary"] = {
            k: by_sol.get(opp.solicitation_number, {}).get(k)
            for k in (
                "line_count",
                "value_class",
                "value_amount",
                "worth",
                "openai_spend_delta_usd",
            )
        }
        raw["reassessment"] = reass
        opp.raw_evidence = raw
        db.add(opp)
    db.commit()
    return {"queued": len(queued), "pilot": pilot}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Controlled four-phase pilot / undercount scan")
    parser.add_argument(
        "command",
        choices=("pilot", "undercount-scan", "undercount-resume", "open-inventory-reassess"),
    )
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--batch-size", type=int, default=10)
    parser.add_argument("--max-runtime-seconds", type=int, default=90)
    parser.add_argument("--allow-pdf-extract", action="store_true")
    parser.add_argument("--checkpoint", default=str(DEFAULT_UNDERCOUNT_CHECKPOINT))
    parser.add_argument("--no-mark", action="store_true")
    parser.add_argument("--allow-openai", action="store_true")
    parser.add_argument("--pilot-out", default="data/four_phase_pilot_latest.json")
    parser.add_argument("--active-limit", type=int, default=5000)
    parser.add_argument("--rejected-limit", type=int, default=500)
    parser.add_argument("--undervalued-limit", type=int, default=800)
    args = parser.parse_args()

    if args.command == "pilot":
        db = __import__("m3.db", fromlist=["SessionLocal"]).SessionLocal()
        try:
            out = run_controlled_pilot(
                db,
                allow_openai=bool(args.allow_openai),
                persist_path=args.pilot_out,
            )
        finally:
            db.close()
    elif args.command == "open-inventory-reassess":
        db = __import__("m3.db", fromlist=["SessionLocal"]).SessionLocal()
        try:
            out = queue_open_inventory_reassessment(
                db,
                active_limit=int(args.active_limit),
                rejected_limit=int(args.rejected_limit),
                undervalued_limit=int(args.undervalued_limit),
            )
        finally:
            db.close()
        print(json.dumps(out, indent=2, default=str))
        raise SystemExit(0)
    elif args.command == "undercount-scan":
        out = scan_downloaded_packages_for_undercount(
            limit=args.limit,
            batch_size=args.batch_size,
            mark=not args.no_mark,
            checkpoint_path=args.checkpoint,
            resume=False,
            max_runtime_seconds=args.max_runtime_seconds,
            allow_pdf_extract=bool(args.allow_pdf_extract),
        )
    else:
        out = scan_downloaded_packages_for_undercount(
            limit=args.limit,
            batch_size=args.batch_size,
            mark=not args.no_mark,
            checkpoint_path=args.checkpoint,
            resume=True,
            max_runtime_seconds=args.max_runtime_seconds,
            allow_pdf_extract=bool(args.allow_pdf_extract),
        )
    print(json.dumps({k: out[k] for k in out if k != "of336_undercount"}, indent=2, default=str))
    hits = out.get("of336_undercount") or []
    for row in sorted(hits, key=lambda x: -(x.get("delta_lines") or 0))[:20]:
        print(
            "HIT",
            row.get("sol"),
            "stored",
            row.get("stored_line_n"),
            "->",
            row.get("fresh_line_n"),
            "delta",
            row.get("delta_lines"),
        )
