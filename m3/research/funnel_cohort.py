"""Ordered multi-wave funnel — furthest-along first, finish or hard-eliminate.

Owner rule: capacity ≈ workers×6 (144) working seats. Multiple stage funnels
may run in parallel (finish / commercial / docs), but **in order**: deepest
wave first, then the next, until catch-up. Each contract is worked start→finish
(Worth or hard kill) — soft idle is not done. Virgin doc backlog waits while
mid-ladder and dual waves still have unfinished seats.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from m3.models import Opportunity

FUNNEL_MEMBER_KEY = "funnel_member"
PIPELINE_KEY = "auto_pipeline"
ACTION_DONE = "idle"
ACTION_BLOCKED_HUMAN = "human_required"
_ACTIVE_STATUSES = ("saved", "pursuing", "researching")

# Doc terminals that mean "not a buy we can finish" — hard eliminate.
_HARD_DOC_KILL = frozenset(
    {
        "researched_no_firm_product_qty",
        "skipped_not_product_or_out_of_scope",
    }
)

# Soft-stop steps we reopen when a member was parked on idle without Worth.
_REOPEN_STRIP = (
    "dual_pass_review",
    "worth_reviewing_gate",
    "quote_worthy_eval",
    "sourcing_queue",
)


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _raw(opp: Opportunity) -> dict[str, Any]:
    return dict(opp.raw_evidence or {}) if isinstance(opp.raw_evidence, dict) else {}


def funnel_capacity() -> int:
    """Active funnel width — defaults to doc worker depth × 6 (≈144 at 24 workers)."""
    raw = (os.getenv("M3_FUNNEL_COHORT_SIZE") or "").strip()
    if raw:
        try:
            return max(12, min(500, int(float(raw))))
        except ValueError:
            pass
    try:
        from m3.research.auto_pipeline import doc_capture_worker_count

        workers = int(doc_capture_worker_count())
    except Exception:
        workers = 24
    # ≥150% of prior workers×6 width (cap raised so 90–150 workers are not clipped).
    return max(12, min(900, int(workers * 9)))


def is_funnel_member(opp: Opportunity) -> bool:
    raw = _raw(opp)
    fm = raw.get(FUNNEL_MEMBER_KEY)
    return bool(isinstance(fm, dict) and fm.get("active"))


def _next_action(opp: Opportunity) -> str:
    raw = _raw(opp)
    pipe = raw.get(PIPELINE_KEY) if isinstance(raw.get(PIPELINE_KEY), dict) else {}
    return str((pipe or {}).get("next_action") or "")


def is_funnel_finished(opp: Opportunity) -> bool:
    """True finish = Worth (commercial / owner pursuit). Idle alone does not count."""
    raw = _raw(opp)
    return bool(raw.get("worth_reviewing_commercial") or raw.get("owner_pursuit_review"))


def is_hard_eliminated(opp: Opportunity) -> bool:
    """Real kill only — not soft 'idle because we stopped looking'."""
    raw = _raw(opp)
    if raw.get("parked"):
        return True
    status = (opp.status or "").lower()
    if status not in _ACTIVE_STATUSES:
        return True
    req = (getattr(opp, "requirement_class", None) or "").lower()
    if req in {"services", "service", "construction"}:
        return True
    dl = getattr(opp, "deadline_at", None)
    if dl is not None:
        if dl.tzinfo is None:
            dl = dl.replace(tzinfo=timezone.utc)
        if dl < datetime.now(timezone.utc):
            return True
    dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    if str(dc.get("status") or "") in _HARD_DOC_KILL:
        return True
    # Research fully exhausted and permanently non-viable (not incomplete).
    if raw.get("research_complete") and not is_funnel_finished(opp):
        blockers = raw.get("worth_reviewing_blockers") or []
        hard = {
            "not_product",
            "services",
            "construction",
            "insurance_required",
            "bonding_required",
            "fulfillment_obligation",
            "out_of_scope",
        }
        text = " ".join(str(b) for b in blockers).lower()
        if any(h in text for h in hard):
            return True
        # Explicit eliminate stamp from commercial gate.
        if raw.get("funnel_eliminated"):
            return True
    return False


_TERMINAL_RELEASE_RESEARCH_STATUSES = frozenset(
    {
        "research_complete",
        "eliminated",
        "blocked_documents",
        "blocked_notice_unresolved",
    }
)
_EXHAUSTED_PRICING_STATUSES = frozenset(
    {
        "pricing_channels_exhausted",
        "pricing_barren",
    }
)


def is_funnel_settled_or_blocked(opp: Opportunity) -> tuple[bool, str | None, bool]:
    """Return (should_release, reason, reopen_eligible) for non-actionable seats.

    Terminal/blocked/exhausted records must not occupy active funnel capacity.
    Blocked and exhausted records retain all documents, research evidence, and
    blocking reasons with ``reopen_eligible=True`` so controlled reopening can
    re-admit them when new documents or pricing information arrive.
    """
    raw = _raw(opp)
    rs = str(raw.get("research_status") or "").strip().lower()
    if rs == "research_complete":
        return True, "research_complete", False
    if rs == "eliminated":
        return True, "research_status:eliminated", False
    if rs in {"blocked_documents", "blocked_notice_unresolved"}:
        return True, f"research_status:{rs}", True
    na = _next_action(opp)
    if rs in _EXHAUSTED_PRICING_STATUSES and na in {ACTION_DONE, "", ACTION_BLOCKED_HUMAN}:
        return True, f"research_status:{rs}", True
    dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    if dc.get("portal_exhausted") or str(dc.get("status") or "") == "external_portal_fetch_failed":
        return True, "doc_portal_exhausted", True
    return False, None, False


def occupies_funnel_slot(opp: Opportunity) -> bool:
    """Slot stays occupied only while actionable work remains — never for terminal/blocked."""
    if not is_funnel_member(opp):
        return False
    if is_funnel_finished(opp) or is_hard_eliminated(opp):
        return False
    settled, _, _ = is_funnel_settled_or_blocked(opp)
    if settled:
        return False
    return True


def funnel_wave(opp: Opportunity) -> int:
    """Ordered wave: 1=finish (dual/worth), 2=commercial, 3=docs. Lower runs first."""
    d = progress_depth(opp)
    if d <= 2:
        return 1
    if d <= 7:
        return 2
    return 3


def admit_to_funnel(opp: Opportunity, *, reason: str = "cohort_admit") -> bool:
    """Stamp opportunity into the active funnel. Returns True if newly admitted."""
    raw = _raw(opp)
    fm = dict(raw.get(FUNNEL_MEMBER_KEY) or {}) if isinstance(raw.get(FUNNEL_MEMBER_KEY), dict) else {}
    if fm.get("active"):
        return False
    wave = funnel_wave(opp)
    fm.update(
        {
            "active": True,
            "admitted_at": fm.get("admitted_at") or _utc(),
            "admit_reason": reason,
            "wave": wave,
            "released_at": None,
            "release_reason": None,
        }
    )
    raw[FUNNEL_MEMBER_KEY] = fm
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return True


def release_from_funnel(
    opp: Opportunity,
    *,
    reason: str = "finished",
    reopen_eligible: bool | None = None,
) -> bool:
    """Clear active membership so the next backlog row can take the seat.

    Preserves all documents, research evidence, and blocking reasons on the
    opportunity; records ``reopen_eligible`` for controlled future re-admission.
    """
    raw = _raw(opp)
    fm = raw.get(FUNNEL_MEMBER_KEY)
    if not isinstance(fm, dict) or not fm.get("active"):
        return False
    fm = dict(fm)
    fm["active"] = False
    fm["released_at"] = _utc()
    fm["release_reason"] = reason
    if reopen_eligible is not None:
        fm["reopen_eligible"] = bool(reopen_eligible)
    raw[FUNNEL_MEMBER_KEY] = fm
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return True


def maybe_release_if_terminal(opp: Opportunity) -> bool:
    """Release on Worth finish, hard eliminate, or settled/blocked non-actionable state."""
    if not is_funnel_member(opp):
        return False
    if is_funnel_finished(opp):
        return release_from_funnel(opp, reason="worth_finished", reopen_eligible=False)
    if is_hard_eliminated(opp):
        raw = _raw(opp)
        if raw.get("parked"):
            why = "parked"
        elif (opp.status or "").lower() not in _ACTIVE_STATUSES:
            why = f"status:{(opp.status or 'none')}"
        else:
            why = "hard_eliminated"
        return release_from_funnel(opp, reason=why, reopen_eligible=False)
    settled, why, reopen_eligible = is_funnel_settled_or_blocked(opp)
    if settled:
        return release_from_funnel(
            opp,
            reason=why or "settled_or_blocked",
            reopen_eligible=reopen_eligible,
        )
    return False


def reopen_incomplete_member(opp: Opportunity) -> bool:
    """Incomplete idle is not allowed — put the member back on the ladder.

    Only fires when next_action is idle/blocked/empty. Mid-ladder rows are left
    alone so we do not thrash completions every drain cycle.

    Released ``blocked_*`` records with ``reopen_eligible=True`` may also reopen
    cleanly when genuine new evidence arrived after the blocked stamp.
    """
    if is_funnel_finished(opp) or is_hard_eliminated(opp):
        return False

    raw = _raw(opp)
    rs = str(raw.get("research_status") or "").strip().lower()
    if rs.startswith("blocked"):
        fm_now = raw.get(FUNNEL_MEMBER_KEY) if isinstance(raw.get(FUNNEL_MEMBER_KEY), dict) else {}
        if fm_now.get("reopen_eligible", True):
            try:
                from m3.research.auto_pipeline import (
                    _has_new_evidence_since_status,
                    reopen_for_new_evidence,
                )

                has_new, new_why = _has_new_evidence_since_status(raw)
                if has_new:
                    res = reopen_for_new_evidence(opp, reason=new_why or "new_evidence")
                    return bool(res.get("reopened"))
            except Exception:
                pass
        return False

    if not is_funnel_member(opp):
        return False

    from m3.research.auto_pipeline import (
        ACTION_COMPETITIVE,
        ACTION_DUAL_PASS,
        ACTION_HISTORICAL,
        ACTION_SUPPLIER,
        ACTION_VALUE,
        ACTION_WORTH_GATE,
        decide_next_action,
        enqueue_auto_pipeline,
        pipeline_state,
        save_pipeline_state,
    )

    state = pipeline_state(opp)
    na = str(state.get("next_action") or "")
    if na not in {ACTION_DONE, ACTION_BLOCKED_HUMAN, ""}:
        return False

    # Exhausted / terminal seats must stay settled — reopening them onto
    # historical_pricing created a retire→idle→reopen→hist bounce (2026-12-15).
    if rs in {
        "eliminated",
        "research_complete",
        "pricing_barren",
        "pricing_channels_exhausted",
    }:
        return False
    try:
        from m3.research.auto_pipeline import (
            _hist_barren_no_new_channel,
            _pricing_requeue_exhausted,
        )

        pricing_exhausted = _pricing_requeue_exhausted(raw) or _hist_barren_no_new_channel(
            raw
        )
    except Exception:
        pricing_exhausted = bool(raw.get("value_pricing_requeue_exhausted"))

    if not isinstance(raw.get(PIPELINE_KEY), dict):
        enqueue_auto_pipeline(opp, reason="funnel_reopen_incomplete")
        return True

    completed = [a for a in (state.get("completed") or []) if a not in _REOPEN_STRIP]

    thin_channels: list[str] = []
    hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    if int(hist.get("usable_unit_prices") or 0) <= 0 and not pricing_exhausted:
        thin_channels.append(ACTION_HISTORICAL)
    comp = raw.get("competitive_intel") if isinstance(raw.get("competitive_intel"), dict) else {}
    if not (comp.get("prior_winners") or comp.get("independent_reseller_signal")):
        thin_channels.append(ACTION_COMPETITIVE)
    supp = raw.get("supplier_research") if isinstance(raw.get("supplier_research"), dict) else {}
    if int(supp.get("match_count") or 0) <= 0 and not (supp.get("matches") or []):
        thin_channels.append(ACTION_SUPPLIER)
    val = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
    if val.get("amount") is None and not val.get("sources_exhausted"):
        thin_channels.append(ACTION_VALUE)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    if not dual.get("review_complete") or not raw.get("worth_reviewing_commercial"):
        thin_channels.extend([ACTION_DUAL_PASS, ACTION_WORTH_GATE])

    strip = set(thin_channels) | set(_REOPEN_STRIP)
    completed = [a for a in completed if a not in strip]

    if isinstance(dual, dict) and (
        dual.get("queued_for_budget")
        or (isinstance(dual.get("coverage"), dict) and dual["coverage"].get("budget_paused"))
    ):
        dual = dict(dual)
        dual.pop("queued_for_budget", None)
        cov = dict(dual.get("coverage") or {}) if isinstance(dual.get("coverage"), dict) else {}
        cov.pop("budget_paused", None)
        dual["coverage"] = cov
        raw["dual_pass"] = dual
        raw["queued_for_openai_resume"] = True
        opp.raw_evidence = raw

    state["completed"] = completed
    state["blocked_reason"] = None
    state["outstanding"] = [a for a in (state.get("outstanding") or []) if a not in strip]
    save_pipeline_state(opp, state)

    state = pipeline_state(opp)
    nxt = decide_next_action(opp)
    if nxt in {ACTION_DONE, ACTION_BLOCKED_HUMAN}:
        if "doc_capture" not in completed:
            nxt = "doc_capture"
        elif thin_channels:
            nxt = thin_channels[0]
        elif pricing_exhausted:
            # Do not bounce exhausted pricing back onto hist.
            return False
        else:
            nxt = ACTION_HISTORICAL
    if nxt == ACTION_HISTORICAL and pricing_exhausted:
        return False
    state["next_action"] = nxt
    outstanding = [a for a in (state.get("outstanding") or []) if a != nxt]
    outstanding.insert(0, nxt)
    state["outstanding"] = outstanding
    raw = _raw(opp)
    fm = dict(raw.get(FUNNEL_MEMBER_KEY) or {})
    fm["reopened_at"] = _utc()
    fm["reopen_to"] = nxt
    raw[FUNNEL_MEMBER_KEY] = fm
    raw[PIPELINE_KEY] = {**state, "updated_at": _utc()}
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return True


# Ladder depth: lower = further along = fill the 144 first (catch-up order).
_STAGE_DEPTH: dict[str, int] = {
    "dual_pass_review": 0,
    "quote_worthy_eval": 1,
    "sourcing_queue": 1,
    "worth_reviewing_gate": 2,
    "prelim_financial": 3,
    "supplier_research": 4,
    "competitive_intel": 5,
    "historical_pricing": 6,
    "value_research": 7,
    "package_retrieval": 8,
    "doc_capture": 9,
    "idle": 4,  # incomplete idle ranked by completed-set below
    "human_required": 10,
}

# Query order for catch-up admission (furthest stages first).
_ADMIT_STAGE_ORDER: tuple[str, ...] = (
    "dual_pass_review",
    "quote_worthy_eval",
    "worth_reviewing_gate",
    "prelim_financial",
    "supplier_research",
    "competitive_intel",
    "historical_pricing",
    "value_research",
    "package_retrieval",
    "doc_capture",
    "idle",
)


def progress_depth(opp: Opportunity) -> int:
    """How far along the ladder (0 = furthest / nearest finish)."""
    raw = _raw(opp)
    na = _next_action(opp)
    pipe = raw.get(PIPELINE_KEY) if isinstance(raw.get(PIPELINE_KEY), dict) else {}
    completed = set(pipe.get("completed") or []) if pipe else set()

    # Explicit finish-line / docs-ready dual outranks raw next_action.
    if raw.get("finish_line_priority") or raw.get("worth_reviewing_commercial"):
        return 0
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    pages = 0
    try:
        cov = dual.get("coverage") if isinstance(dual.get("coverage"), dict) else {}
        pages = int(
            cov.get("pages_analyzed")
            or cov.get("pages_total")
            or dual.get("pages_total")
            or 0
        )
    except Exception:
        pages = 0
    if na == "dual_pass_review" or "dual_pass_review" in completed:
        return 0 if pages > 0 or raw.get("high_value_priority") else 1

    if na in _STAGE_DEPTH:
        depth = int(_STAGE_DEPTH[na])
    else:
        depth = 10

    # Incomplete idle: rank by how many ladder steps already completed.
    if na in {ACTION_DONE, ""}:
        ladder = (
            "doc_capture",
            "package_retrieval",
            "value_research",
            "historical_pricing",
            "competitive_intel",
            "supplier_research",
            "prelim_financial",
            "worth_reviewing_gate",
            "dual_pass_review",
        )
        done_n = sum(1 for a in ladder if a in completed)
        # More done → closer to finish → lower depth.
        depth = max(0, 9 - done_n)

    # Evidence can pull a row forward even if next_action lags.
    if depth > 4 and int((raw.get("supplier_research") or {}).get("match_count") or 0) > 0:
        depth = min(depth, 4)
    hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    if depth > 6 and int(hist.get("usable_unit_prices") or 0) > 0:
        depth = min(depth, 6)
    return depth


def _seed_priority(opp: Opportunity) -> tuple:
    """Furthest-along first, then product, then soonest deadline."""
    raw = _raw(opp)
    depth = progress_depth(opp)
    finish_boost = 0 if (
        raw.get("finish_line_priority")
        or raw.get("high_value_priority")
        or raw.get("worth_reviewing_commercial")
    ) else 1
    req = (opp.requirement_class or "").lower()
    product = 1 if req in {"services", "service", "construction"} else 0
    dl = getattr(opp, "deadline_at", None)
    if dl is not None:
        if dl.tzinfo is None:
            dl = dl.replace(tzinfo=timezone.utc)
        dl_rank = (dl - datetime.now(timezone.utc)).total_seconds()
    else:
        dl_rank = 1e12
    # Negate completed count so more progress sorts earlier within same depth.
    pipe = raw.get(PIPELINE_KEY) if isinstance(raw.get(PIPELINE_KEY), dict) else {}
    done_n = len(pipe.get("completed") or []) if pipe else 0
    return (depth, finish_boost, product, -done_n, dl_rank)


def _collect_catchup_candidates(db: Session, *, capacity: int, exclude_ids: set[str]) -> list[Opportunity]:
    """Pull furthest-along stages first so the admit pool is not deadline-starved."""
    per_stage = max(capacity, 48)
    seen: set[str] = set(exclude_ids)
    out: list[Opportunity] = []

    # Finish-line / high-value explicitly — these are nearest to Worth.
    for flag in ("finish_line_priority", "high_value_priority", "queued_for_openai_resume"):
        rows = (
            db.query(Opportunity)
            .filter(Opportunity.status.in_(list(_ACTIVE_STATUSES)))
            .filter(Opportunity.raw_evidence.contains({flag: True}))
            .order_by(Opportunity.deadline_at.asc().nulls_last())
            .limit(per_stage)
            .all()
        )
        for o in rows:
            oid = str(o.id)
            if oid in seen:
                continue
            seen.add(oid)
            out.append(o)

    for action in _ADMIT_STAGE_ORDER:
        rows = (
            db.query(Opportunity)
            .filter(Opportunity.status.in_(list(_ACTIVE_STATUSES)))
            .filter(
                Opportunity.raw_evidence.contains(
                    {PIPELINE_KEY: {"next_action": action}}
                )
            )
            .order_by(Opportunity.deadline_at.asc().nulls_last())
            .limit(per_stage)
            .all()
        )
        for o in rows:
            oid = str(o.id)
            if oid in seen:
                continue
            seen.add(oid)
            out.append(o)
        # Enough furthest-along inventory already — no need to keep scanning virgin docs.
        furthest = [o for o in out if progress_depth(o) <= 7]
        if len(furthest) >= capacity * 2:
            break

    # Include virgin active opportunities whose auto_pipeline has not yet been
    # initialized (raw_evidence IS NULL or missing auto_pipeline key) so they
    # are not permanently invisible to cohort admission.
    if len(out) < capacity * 2:
        from sqlalchemy import or_

        uninit_rows = (
            db.query(Opportunity)
            .filter(Opportunity.status.in_(list(_ACTIVE_STATUSES)))
            .filter(
                or_(
                    Opportunity.raw_evidence.is_(None),
                    ~Opportunity.raw_evidence.has_key(PIPELINE_KEY),
                )
            )
            .order_by(Opportunity.deadline_at.asc().nulls_last())
            .limit(per_stage)
            .all()
        )
        for o in uninit_rows:
            oid = str(o.id)
            if oid in seen:
                continue
            seen.add(oid)
            out.append(o)

    return out


_FUNNEL_ADVISORY_LOCK_KEY = 930501


def _acquire_funnel_lock(db: Session) -> None:
    """Serialize concurrent funnel cohort mutations across workers/processes."""
    try:
        bind = db.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            from sqlalchemy import text

            db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _FUNNEL_ADVISORY_LOCK_KEY})
    except Exception:
        pass


def _cohort_beat(detail: str) -> None:
    try:
        from m3.research.drain_watchdog import beat as _wd_beat

        _wd_beat("funnel_cohort", detail[:120])
    except Exception:
        pass


def sync_funnel_cohort(db: Session, *, capacity: int | None = None, commit: bool = True) -> dict[str, Any]:
    """Release Worth/kills/blocked/settled; reopen incomplete idle; fill free seats furthest-along first."""
    cap = int(capacity) if capacity is not None else funnel_capacity()
    _cohort_beat("lock_acquire")
    _acquire_funnel_lock(db)
    released = 0
    admitted = 0
    reopened = 0

    # Scan ALL active funnel members (no cap*3 truncation) so overcapacity
    # backlogs (e.g. 1,500+ stale seats) release completely in a single pass.
    stamped = (
        db.query(Opportunity)
        .filter(Opportunity.raw_evidence.contains({FUNNEL_MEMBER_KEY: {"active": True}}))
        .all()
    )
    _cohort_beat(f"scan_stamped total={len(stamped)}")
    active_ids: list[str] = []
    for idx_s, opp in enumerate(stamped):
        if idx_s > 0 and idx_s % 50 == 0:
            _cohort_beat(f"scan_stamped {idx_s}/{len(stamped)}")
        if maybe_release_if_terminal(opp):
            released += 1
            db.add(opp)
            continue
        if occupies_funnel_slot(opp):
            if reopen_incomplete_member(opp):
                reopened += 1
                db.add(opp)
            active_ids.append(str(opp.id))

    free = max(0, cap - len(active_ids))
    if free > 0:
        _cohort_beat(f"collect_candidates free={free}")
        candidates = _collect_catchup_candidates(
            db, capacity=cap, exclude_ids=set(active_ids)
        )
        _cohort_beat(f"filter_candidates total={len(candidates)}")
        pool: list[Opportunity] = []
        for idx_c, opp in enumerate(candidates):
            if idx_c > 0 and idx_c % 50 == 0:
                _cohort_beat(f"filter_candidates {idx_c}/{len(candidates)}")
            if str(opp.id) in active_ids:
                continue
            if is_funnel_member(opp):
                continue
            if is_funnel_finished(opp) or is_hard_eliminated(opp):
                continue
            settled, _, _ = is_funnel_settled_or_blocked(opp)
            if settled:
                continue
            raw = _raw(opp)
            if raw.get("parked"):
                continue
            # Dead portal fetches must not re-occupy seats until another doc path works.
            dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
            if dc.get("portal_exhausted") or str(dc.get("status") or "") == "external_portal_fetch_failed":
                continue
            req = (opp.requirement_class or "").lower()
            if req in {"services", "service", "construction"}:
                continue
            # Title shape beats stale product_supply tags (custodial/roof/MAPS).
            try:
                from m3.research.auto_pipeline import service_shape_hit

                blob = f"{opp.title or ''} {getattr(opp, 'display_title', None) or ''}"
                if service_shape_hit(blob):
                    continue
            except Exception:
                pass
            pool.append(opp)

        for opp in sorted(pool, key=_seed_priority):
            if admitted >= free:
                break
            reason = "cohort_catchup" if active_ids else "cohort_wave_furthest"
            if admit_to_funnel(opp, reason=reason):
                raw = _raw(opp)
                if not isinstance(raw.get(PIPELINE_KEY), dict):
                    from m3.research.auto_pipeline import enqueue_auto_pipeline

                    enqueue_auto_pipeline(opp, reason="funnel_cohort_admit")
                if reopen_incomplete_member(opp):
                    reopened += 1
                admitted += 1
                active_ids.append(str(opp.id))
                db.add(opp)

    if commit and (released or admitted or reopened):
        try:
            db.commit()
        except Exception:
            db.rollback()
            raise

    return {
        "ok": True,
        "capacity": cap,
        "active": len(active_ids),
        "free_slots": max(0, cap - len(active_ids)),
        "released": released,
        "admitted": admitted,
        "reopened": reopened,
        "active_ids_sample": active_ids[:24],
    }


def funnel_member_id_set(db: Session, *, limit: int = 500) -> set[str]:
    rows = (
        db.query(Opportunity.id)
        .filter(Opportunity.raw_evidence.contains({FUNNEL_MEMBER_KEY: {"active": True}}))
        .limit(max(1, int(limit)))
        .all()
    )
    out: set[str] = set()
    for row in rows:
        oid = row[0] if not isinstance(row, Opportunity) else row.id
        out.add(str(oid))
    return out


def cohort_gate_allows(opp: Opportunity, *, cohort_full: bool, member_ids: set[str] | None = None) -> bool:
    """Ordered multi-funnel gate.

    Members / Worth / finish-line always allowed. When seats are full, finish
    (wave 1) and commercial (wave 2) funnels may still run so mid-ladder work
    gets done; only virgin doc backlog (wave 3 outsiders) waits.
    """
    if not cohort_full:
        return True
    if member_ids is not None and str(opp.id) in member_ids:
        return True
    if is_funnel_member(opp):
        return True
    raw = _raw(opp)
    if raw.get("worth_reviewing_commercial") or raw.get("owner_pursuit_review"):
        return True
    if raw.get("finish_line_priority"):
        return True
    # Parallel ordered funnels: keep finishing deeper waves; hold shallow backlog.
    try:
        if funnel_wave(opp) <= 2:
            return True
    except Exception:
        pass
    return False
