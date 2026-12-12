"""Business workflow stages for opportunity navigation (not cosmetic filters).

Owner tabs (2026-12-12):
  Worth Investigating | In Pipeline | Quote Ready | Awaiting Quotes |
  Ready for Underwriting | Awaiting Lender | Ready to Bid | On Hold | Rejected

Flow after quotes:
  Owner underwrites → approve → finance package to lender → lender yay/nay → bid only on yay.

Stages are durable on ``raw_evidence.workflow`` with transition history.
Manual status posts cannot skip checklist / financing gates.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from m3.models import Opportunity

WF_KEY = "workflow"


def _quote_looks_firm(latest: Any) -> bool:
    """True when a stored quote blob has product + shipping + lead time."""
    if not isinstance(latest, dict):
        return False
    product = latest.get("extended_product_total")
    if product is None or product == "":
        return False
    shipping_ok = latest.get("freight_total") is not None or latest.get("freight_cost") is not None or bool(
        latest.get("freight_terms") or latest.get("shipping_method")
    )
    lead_ok = bool(latest.get("lead_time")) or latest.get("lead_time_days") is not None
    return bool(shipping_ok and lead_ok)


STAGE_WORTH_INVESTIGATING = "worth_investigating"
STAGE_IN_PIPELINE = "in_pipeline"
STAGE_READY_FOR_QUOTE = "ready_for_quote"
STAGE_AWAITING_QUOTES = "awaiting_quotes"
STAGE_READY_FOR_FINANCING = "ready_for_financing"  # UI: Ready for Underwriting
STAGE_AWAITING_LENDER = "awaiting_lender"
STAGE_READY_TO_BID = "ready_to_bid"
STAGE_ON_HOLD = "on_hold"
STAGE_REJECTED = "rejected"

TAB_DEFS: list[tuple[str, str]] = [
    (STAGE_WORTH_INVESTIGATING, "Worth Investigating"),
    (STAGE_IN_PIPELINE, "In Pipeline"),
    (STAGE_READY_FOR_QUOTE, "Quote Ready"),
    (STAGE_AWAITING_QUOTES, "Awaiting Quotes"),
    (STAGE_READY_FOR_FINANCING, "Ready for Underwriting"),
    (STAGE_AWAITING_LENDER, "Awaiting Lender"),
    (STAGE_READY_TO_BID, "Ready to Bid"),
    (STAGE_ON_HOLD, "On Hold"),
    (STAGE_REJECTED, "Rejected"),
]

# Human Opportunities rail — Worth stays background-only (no UI tab).
# Awaiting Quotes folds into Quote Ready for display; counts still tracked.
UI_PIPELINE_TABS: list[tuple[str, str]] = [
    (STAGE_IN_PIPELINE, "Research"),
    (STAGE_READY_FOR_QUOTE, "Quote Ready"),
    (STAGE_READY_FOR_FINANCING, "Underwriting"),
    (STAGE_AWAITING_LENDER, "Awaiting Lender"),
    (STAGE_READY_TO_BID, "Ready to Bid"),
]


def ui_pipeline_tabs(counts: dict[str, int] | None = None) -> list[dict[str, Any]]:
    """Build Opportunities stage rail entries (Upload lists added by templates/routes)."""
    counts = counts or {}
    tabs: list[dict[str, Any]] = [
        {
            "key": "upload",
            "label": "Upload lists",
            "count": None,
            "href": "/opportunities/upload",
        }
    ]
    for key, label in UI_PIPELINE_TABS:
        n = int(counts.get(key) or 0)
        if key == STAGE_READY_FOR_QUOTE:
            n += int(counts.get(STAGE_AWAITING_QUOTES) or 0)
        href = {
            STAGE_IN_PIPELINE: "/opportunities?wf=in_pipeline",
            STAGE_READY_FOR_QUOTE: "/ops/quote-ready",
            STAGE_READY_FOR_FINANCING: "/ops/underwriting",
            STAGE_AWAITING_LENDER: "/ops/awaiting-lender",
            STAGE_READY_TO_BID: "/opportunities?wf=ready_to_bid",
        }.get(key, f"/opportunities?wf={key}")
        tabs.append({"key": key, "label": label, "count": n, "href": href})
    return tabs

ACTIVE_WORKFLOW_STAGES = {
    STAGE_WORTH_INVESTIGATING,
    STAGE_IN_PIPELINE,
    STAGE_READY_FOR_QUOTE,
    STAGE_AWAITING_QUOTES,
    STAGE_READY_FOR_FINANCING,
    STAGE_AWAITING_LENDER,
    STAGE_READY_TO_BID,
}


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _raw(opp: Opportunity) -> dict[str, Any]:
    return opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}


def workflow_blob(opp: Opportunity) -> dict[str, Any]:
    raw = _raw(opp)
    wf = raw.get(WF_KEY)
    return dict(wf) if isinstance(wf, dict) else {}


def current_stage(opp: Opportunity) -> str | None:
    st = str(workflow_blob(opp).get("stage") or "").strip()
    return st or None


def derive_workflow_stage(opp: Opportunity) -> tuple[str, str]:
    """Return (stage, reason) from evidence. Does not persist."""
    raw = _raw(opp)
    status = str(opp.status or "").lower()

    # Rejected
    if status in {"archived", "not_interested"}:
        return STAGE_REJECTED, f"status:{status}"
    notes = str(opp.notes or "")
    if notes.upper().startswith("SCRAPPED:") or raw.get("known_disqualifying_obligation"):
        return STAGE_REJECTED, "scrapped_or_disqualified"
    disp = raw.get("disposition") if isinstance(raw.get("disposition"), dict) else {}
    if str(disp.get("result") or "").lower() in {"reject", "rejected", "no-go", "nogo"}:
        return STAGE_REJECTED, f"disposition:{disp.get('result')}"

    # Hold (owner sticky, Stage B specialized inspection, workflow_hold)
    hold = raw.get("owner_worth_hold") if isinstance(raw.get("owner_worth_hold"), dict) else {}
    stage_b_hold = raw.get("stage_b_hold") if isinstance(raw.get("stage_b_hold"), dict) else {}
    if hold.get("reason") or raw.get("workflow_hold") or stage_b_hold.get("reason"):
        return STAGE_ON_HOLD, str(
            hold.get("reason") or stage_b_hold.get("reason") or raw.get("workflow_hold") or "hold"
        )[:200]
    if raw.get("owner_worth_hold") is True:
        return STAGE_ON_HOLD, str(raw.get("owner_worth_hold_reason") or "owner_worth_hold")[:200]
    cl = raw.get("research_checklist") if isinstance(raw.get("research_checklist"), dict) else {}
    items = cl.get("items") if isinstance(cl.get("items"), dict) else {}
    for key, row in items.items():
        if isinstance(row, dict) and str(row.get("status") or "") == "Disqualifying Requirement Found":
            # Disqualifying on checklist → rejected, not hold
            return STAGE_REJECTED, f"checklist_disqualifying:{key}"
    if str(raw.get("hold_reason") or "").strip():
        return STAGE_ON_HOLD, str(raw.get("hold_reason"))[:200]
    if str(disp.get("result") or "").lower() == "hold":
        return STAGE_ON_HOLD, str(disp.get("reason") or "hold")[:200]

    readiness = str(opp.readiness_stage or "").strip().lower()
    quotes = raw.get("supplier_quotes") if isinstance(raw.get("supplier_quotes"), dict) else {}
    fin = raw.get("financing") if isinstance(raw.get("financing"), dict) else {}
    lender = raw.get("lender_decision") if isinstance(raw.get("lender_decision"), dict) else {}
    lender_decision = str(lender.get("decision") or "").lower()
    lender_yay = bool(fin.get("lender_approved")) or lender_decision in {"approved", "yay", "yes"}
    lender_nay = lender_decision in {"declined", "nay", "no"}

    # Ready to Bid ONLY after lender yay — readiness alone must not skip financing.
    if lender_yay or readiness in {"submitted", "awarded"}:
        return STAGE_READY_TO_BID, "lender_approved_ready_to_bid"

    stored_stage = ""
    if isinstance(raw.get(WF_KEY), dict):
        stored_stage = str((raw.get(WF_KEY) or {}).get("stage") or "")
    if (not lender_yay) and (not lender_nay) and (
        stored_stage == STAGE_AWAITING_LENDER
        or fin.get("package_sent")
        or fin.get("awaiting_lender")
        or str(lender.get("status") or "").lower() == "pending"
    ):
        return STAGE_AWAITING_LENDER, "finance_package_with_lender"

    # Firm written quotes only — drafts must not promote into underwriting on sync.
    firm_received = bool(quotes.get("firm_received")) or (
        bool(quotes.get("latest")) and _quote_looks_firm(quotes.get("latest"))
    )
    if firm_received or readiness in {"quotes_received", "profitability_verified"}:
        return STAGE_READY_FOR_FINANCING, "firm_quotes_received"
    if (
        quotes.get("requested")
        or bool(quotes.get("received"))  # draft/incomplete submissions
        or readiness in {"awaiting_quotes", "awaiting_supplier_quotes"}
        or stored_stage == STAGE_AWAITING_QUOTES
    ):
        return STAGE_AWAITING_QUOTES, "quotes_requested_or_incomplete"

    # Ready for quote — mandatory checklist audit
    go = False
    audit = cl.get("last_audit") if isinstance(cl.get("last_audit"), dict) else {}
    if audit.get("go_ready") or audit.get("research_complete_for_go"):
        go = True
    if (
        raw.get("quote_ready")
        or raw.get("go_supplier_ready")
        or readiness in {"quote_worthy", "go_ready_for_quotes", "quote_ready"}
    ):
        go = True
    # Amendment forces re-eval
    lc = raw.get("listing_change_watch") if isinstance(raw.get("listing_change_watch"), dict) else {}
    if go and (lc.get("change_unresolved") or raw.get("amendment_alert") and lc.get("change_unresolved")):
        return STAGE_IN_PIPELINE, "amendment_requires_reevaluation"
    if go:
        return STAGE_READY_FOR_QUOTE, "completion_audit_passed"

    # In pipeline — advanced research admitted / dual pass / docs in progress
    adv = raw.get("advanced_research") if isinstance(raw.get("advanced_research"), dict) else {}
    if str(adv.get("status") or "").lower() in {"queued", "in_flight", "active"}:
        return STAGE_IN_PIPELINE, "advanced_research_active"
    if status == "researching":
        return STAGE_IN_PIPELINE, "status_researching"
    ap = raw.get("auto_pipeline") if isinstance(raw.get("auto_pipeline"), dict) else {}
    if ap.get("next_action") in {"doc_capture", "dual_pass_review", "package_retrieval"} or ap.get("running"):
        return STAGE_IN_PIPELINE, "pipeline_action_active"
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    if dual and not go:
        # Has started document AI but not GO yet
        if dual.get("ok") or dual.get("line_items") or raw.get("doc_capture"):
            return STAGE_IN_PIPELINE, "research_in_progress"

    # Worth investigating — preliminary keep / not yet deep research
    if (
        raw.get("free_source_keep")
        or raw.get("preliminary_candidate")
        or raw.get("openai_kept")
        or status in {"saved", "pursuing"}
    ):
        return STAGE_WORTH_INVESTIGATING, "preliminary_candidate"

    return STAGE_WORTH_INVESTIGATING, "default_investigating"


def set_workflow_stage(
    opp: Opportunity,
    stage: str,
    *,
    reason: str = "",
    actor: str = "system",
    force: bool = False,
) -> dict[str, Any]:
    """Persist stage with history. Blocks illegal manual bypass unless force (system only)."""
    stage = str(stage or "").strip()
    valid = {k for k, _ in TAB_DEFS}
    if stage not in valid:
        return {"ok": False, "error": "invalid_stage"}

    # Gate: cannot manually enter ready_for_quote without audit
    if not force and stage == STAGE_READY_FOR_QUOTE:
        raw = _raw(opp)
        cl = raw.get("research_checklist") if isinstance(raw.get("research_checklist"), dict) else {}
        audit = cl.get("last_audit") if isinstance(cl.get("last_audit"), dict) else {}
        if not (
            audit.get("go_ready")
            or audit.get("quote_ready")
            or raw.get("quote_ready")
            or raw.get("go_supplier_ready")
        ):
            return {"ok": False, "error": "completion_audit_required"}
    if not force and stage == STAGE_READY_TO_BID:
        raw = _raw(opp)
        fin = raw.get("financing") if isinstance(raw.get("financing"), dict) else {}
        lender = raw.get("lender_decision") if isinstance(raw.get("lender_decision"), dict) else {}
        lender_ok = bool(fin.get("lender_approved")) or str(lender.get("decision") or "").lower() in {
            "approved",
            "yay",
            "yes",
        }
        # Submitted/awarded may already be past financing; otherwise lender yay required.
        if not lender_ok and (opp.readiness_stage or "") not in {"submitted", "awarded"}:
            return {"ok": False, "error": "lender_approval_required"}

    raw = _raw(opp)
    wf = dict(raw.get(WF_KEY) or {}) if isinstance(raw.get(WF_KEY), dict) else {}
    prev = str(wf.get("stage") or "") or None
    if prev == stage:
        return {"ok": True, "unchanged": True, "stage": stage}
    history = list(wf.get("history") or [])
    history.append(
        {
            "from": prev,
            "to": stage,
            "reason": str(reason or "")[:300],
            "actor": str(actor or "system")[:64],
            "at": _utc(),
        }
    )
    wf["stage"] = stage
    wf["reason"] = str(reason or "")[:300]
    wf["updated_at"] = _utc()
    wf["history"] = history[-50:]
    if stage == STAGE_ON_HOLD:
        wf["hold_reason"] = str(reason or wf.get("hold_reason") or "")[:300]
    if stage == STAGE_REJECTED:
        wf["reject_reason"] = str(reason or wf.get("reject_reason") or "")[:300]
    raw[WF_KEY] = wf
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return {"ok": True, "from": prev, "stage": stage, "reason": reason}


def sync_workflow_stage(opp: Opportunity, *, actor: str = "system") -> dict[str, Any]:
    stage, reason = derive_workflow_stage(opp)
    return set_workflow_stage(opp, stage, reason=reason, actor=actor, force=True)


def tab_counts(db: Session) -> dict[str, int]:
    """Fast counts by stored workflow.stage (federal active pool)."""
    counts = {k: 0 for k, _ in TAB_DEFS}
    try:
        rows = db.execute(
            text(
                """
                select coalesce(raw_evidence->'workflow'->>'stage', '') as stage, count(*)::int
                from opportunities
                where status in ('saved','pursuing','researching')
                   or coalesce(raw_evidence->'workflow'->>'stage', '') in ('on_hold','rejected')
                group by 1
                """
            )
        ).fetchall()
        for stage, n in rows:
            key = str(stage or "").strip()
            if key in counts:
                counts[key] = int(n)
            elif not key:
                # Unlabeled actives count as worth investigating until synced
                counts[STAGE_WORTH_INVESTIGATING] += int(n)
    except Exception:
        pass
    return counts


def list_for_stage(
    db: Session,
    stage: str,
    *,
    limit: int = 100,
    sort: str = "deadline",
) -> list[Opportunity]:
    stage = str(stage or STAGE_WORTH_INVESTIGATING).strip()
    q = db.query(Opportunity)
    if stage == STAGE_REJECTED:
        q = q.filter(
            text(
                "(opportunities.status in ('archived','not_interested') "
                "or opportunities.raw_evidence @> '{\"workflow\":{\"stage\":\"rejected\"}}'::jsonb)"
            )
        )
    elif stage == STAGE_ON_HOLD:
        q = q.filter(Opportunity.raw_evidence.contains({"workflow": {"stage": STAGE_ON_HOLD}}))
    elif stage == STAGE_WORTH_INVESTIGATING:
        # Include unlabeled actives (not yet synced) as investigating
        q = q.filter(Opportunity.status.in_(("saved", "pursuing", "researching")))
        q = q.filter(
            text(
                "(opportunities.raw_evidence @> '{\"workflow\":{\"stage\":\"worth_investigating\"}}'::jsonb "
                "or coalesce(opportunities.raw_evidence->'workflow'->>'stage','') = '')"
            )
        )
        # Exclude rows already in other active workflow stages
        for other in (
            STAGE_IN_PIPELINE,
            STAGE_READY_FOR_QUOTE,
            STAGE_AWAITING_QUOTES,
            STAGE_READY_FOR_FINANCING,
            STAGE_AWAITING_LENDER,
            STAGE_READY_TO_BID,
            STAGE_ON_HOLD,
        ):
            q = q.filter(~Opportunity.raw_evidence.contains({"workflow": {"stage": other}}))
    else:
        q = q.filter(Opportunity.status.in_(("saved", "pursuing", "researching")))
        q = q.filter(Opportunity.raw_evidence.contains({"workflow": {"stage": stage}}))

    if sort == "value":
        q = q.order_by(Opportunity.estimated_value_min.desc().nulls_last(), Opportunity.deadline_at.asc().nulls_last())
    elif sort == "completion":
        q = q.order_by(Opportunity.updated_at.desc(), Opportunity.deadline_at.asc().nulls_last())
    else:
        q = q.order_by(Opportunity.deadline_at.asc().nulls_last(), Opportunity.updated_at.desc())
    return q.limit(max(1, min(int(limit), 200))).all()


def ensure_stage_on_opportunity(db: Session, opp_id: str | UUID) -> None:
    try:
        opp = db.get(Opportunity, UUID(str(opp_id)))
    except Exception:
        return
    if opp is None:
        return
    sync_workflow_stage(opp)
    db.add(opp)
