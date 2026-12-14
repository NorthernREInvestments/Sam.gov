"""Export solicitation discovery / research outcomes for blind benchmark compare.

Does not seed or alter opportunities. Owner compares offline against the
withheld 50-contract register.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from m3.models import Opportunity


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _raw(opp: Opportunity) -> dict[str, Any]:
    return dict(opp.raw_evidence or {}) if isinstance(opp.raw_evidence, dict) else {}


def export_discovery_outcomes(
    db: Session,
    *,
    path: Path | str | None = None,
    limit: int = 20000,
) -> dict[str, Any]:
    """Write solicitation numbers, statuses, and research outcomes to JSON."""
    rows = (
        db.query(Opportunity)
        .order_by(Opportunity.created_at.asc().nulls_last())
        .limit(max(1, int(limit)))
        .all()
    )
    out_rows: list[dict[str, Any]] = []
    for opp in rows:
        raw = _raw(opp)
        pipe = raw.get("auto_pipeline") if isinstance(raw.get("auto_pipeline"), dict) else {}
        hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
        value = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
        cmp_ = (
            raw.get("commercial_market_pricing")
            if isinstance(raw.get("commercial_market_pricing"), dict)
            else {}
        )
        disp = raw.get("disposition") if isinstance(raw.get("disposition"), dict) else {}
        title_screen = raw.get("title_screen") if isinstance(raw.get("title_screen"), dict) else {}
        out_rows.append(
            {
                "id": str(opp.id),
                "solicitation_number": opp.solicitation_number,
                "title": (opp.display_title or opp.title or "")[:160],
                "status": opp.status,
                "readiness_stage": opp.readiness_stage,
                "deadline_at": opp.deadline_at.isoformat() if opp.deadline_at else None,
                "created_at": opp.created_at.isoformat() if opp.created_at else None,
                "next_action": pipe.get("next_action"),
                "completed_steps": list(pipe.get("completed") or [])[:20],
                "worth_reviewing": bool(raw.get("worth_reviewing_commercial")),
                "quote_ready": bool(raw.get("quote_ready") or raw.get("go_supplier_ready")),
                "value_class": value.get("class"),
                "value_amount": value.get("amount"),
                "published_pricing_status": raw.get("published_pricing_status"),
                "written_supplier_quote_required": bool(raw.get("written_supplier_quote_required")),
                "hist_usable_unit_prices": hist.get("usable_unit_prices"),
                "hist_opendata_sources_ok": hist.get("opendata_sources_ok"),
                "commercial_prices_found": cmp_.get("benchmark_prices_found"),
                "commercial_unavailable": bool(cmp_.get("commercial_pricing_unavailable")),
                "disposition_result": disp.get("result") or title_screen.get("result"),
                "disposition_reason": disp.get("reason") or title_screen.get("reason"),
                "archived_reason": raw.get("archived_reason"),
                "source": raw.get("discovery_source")
                or raw.get("source")
                or getattr(opp, "source", None)
                or getattr(opp, "discovery_source", None),
            }
        )
    payload = {
        "exported_at": _utc(),
        "label": "m3_independent_discovery_export",
        "count": len(out_rows),
        "note": (
            "Blind export for owner comparison to withheld 50-contract benchmark. "
            "Do not seed or edit these rows to improve score."
        ),
        "rows": out_rows,
    }
    if path is None:
        try:
            from m3.config import get_settings

            root = get_settings().data_root() / "sam_sheet" / "benchmarks"
        except Exception:
            root = Path("data") / "sam_sheet" / "benchmarks"
        root.mkdir(parents=True, exist_ok=True)
        path = root / f"discovery_export_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return {"ok": True, "path": str(path), "count": len(out_rows), "exported_at": payload["exported_at"]}
