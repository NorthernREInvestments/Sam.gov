"""Owner admin dashboard metrics for spend, SAM, and research funnel."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session


def research_funnel_snapshot(db: Session) -> dict[str, Any]:
    """Distinguish completed research from partial / pending work."""
    from m3.models import Opportunity, ResearchRun, ResearchSpendEvent

    readiness: dict[str, int] = {}
    try:
        rows = (
            db.query(Opportunity.readiness_stage, func.count(Opportunity.id))
            .group_by(Opportunity.readiness_stage)
            .all()
        )
        for stage, cnt in rows:
            key = str(stage or "unset")
            readiness[key] = int(cnt or 0)
    except Exception:
        readiness = {}

    completed_stages = {
        "quote_worthy",
        "bid_ready",
        "owner_approved",
        "submitted",
        "fully_researched",
    }
    partial_stages = {
        "discovered",
        "screening",
        "document_review",
        "historical_research",
        "supplier_outreach",
        "value_estimate",
        "dual_pass",
        "in_progress",
    }
    completed = sum(readiness.get(s, 0) for s in completed_stages)
    partial = sum(readiness.get(s, 0) for s in partial_stages)
    awaiting_quotes = int(
        readiness.get("quote_worthy", 0)
        + readiness.get("awaiting_supplier_quote", 0)
        + readiness.get("supplier_outreach", 0)
    )

    pending_evals = 0
    completed_evals = 0
    try:
        pending_evals = int(
            db.query(func.count(ResearchRun.id))
            .filter(ResearchRun.status.in_(["queued", "running", "pending"]))
            .scalar()
            or 0
        )
        completed_evals = int(
            db.query(func.count(ResearchRun.id))
            .filter(ResearchRun.status.in_(["completed", "done", "success"]))
            .scalar()
            or 0
        )
    except Exception:
        pass

    today = date.today()
    spent_today = 0.0
    try:
        spent_today = float(
            db.query(func.coalesce(func.sum(ResearchSpendEvent.estimated_cost_usd), 0.0))
            .filter(
                ResearchSpendEvent.spend_date == today,
                ResearchSpendEvent.status.in_(["reserved", "committed"]),
            )
            .scalar()
            or 0.0
        )
    except Exception:
        spent_today = 0.0

    fully_researched = max(completed, readiness.get("quote_worthy", 0) + readiness.get("bid_ready", 0))
    qualified = int(readiness.get("bid_ready", 0) + readiness.get("owner_approved", 0))
    cost_per_full = (spent_today / fully_researched) if fully_researched else None
    cost_per_qualified = (spent_today / qualified) if qualified else None

    return {
        "readiness_counts": readiness,
        "completed_research_opportunities": completed,
        "partially_processed_opportunities": partial,
        "awaiting_supplier_quotes": awaiting_quotes,
        "pending_evaluations": pending_evals,
        "completed_evaluations": completed_evals,
        "cost_per_fully_researched_usd": cost_per_full,
        "cost_per_qualified_usd": cost_per_qualified,
        "today_spend_basis_usd": spent_today,
        "note": (
            "Cost-per metrics use today's committed+reserved OpenAI estimates divided by "
            "opportunity stage counts — not invoice totals."
        ),
        "at": datetime.now(timezone.utc).isoformat(),
    }


def sam_usage_snapshot() -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        from m3.research import sam_budget as sb
        from m3.research import sam_keyed_alloc as alloc

        out["keyed"] = alloc.snapshot()
        out["unkeyed_attachments"] = {
            "used": sb.used_today(sb.KIND_PDF),
            "ceiling": sb.pdf_daily_budget(),
            "remaining": max(0, int(sb.pdf_daily_budget()) - int(sb.used_today(sb.KIND_PDF))),
            "note": "Ceiling capacity only — not a download target.",
        }
        try:
            from m3.research.sam_http_telemetry import exhaustion_report

            out["http_telemetry"] = exhaustion_report()
        except Exception:
            out["http_telemetry"] = None
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}:{exc}"
    return out


def owner_admin_research_panel(db: Session) -> dict[str, Any]:
    from m3.research.budget import spending_snapshot

    return {
        "spend": spending_snapshot(db),
        "funnel": research_funnel_snapshot(db),
        "sam": sam_usage_snapshot(),
    }
