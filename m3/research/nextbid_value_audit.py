"""Offline NextBid subscription value audit — ZERO metered API calls.

Compares cached NextBid inventory against free SAM / DLA / state-local evidence.
Primary metric: unique actionable opportunities only NextBid provides.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from m3.config import get_settings
from m3.research.nextbid_controller import acquisition_locked


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_inventory_rows() -> list[dict[str, Any]]:
    """Best-effort offline inventory load from known keep paths."""
    root = get_settings().data_root()
    candidates = [
        root / "nextbid_inventory" / "inventory.json",
        root / "nextbid_inventory" / "opportunities.jsonl",
        root / "nextbid" / "inventory.json",
        root / "TEMP" / "fresh_inventory_reset" / "inventory.json",
    ]
    # Also accept checkpoint-style lists
    for path in candidates:
        if not path.is_file():
            continue
        try:
            if path.suffix.lower() == ".jsonl":
                rows: list[dict[str, Any]] = []
                with path.open(encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            rows.append(obj)
                if rows:
                    return rows
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict)]
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                return [x for x in data["items"] if isinstance(x, dict)]
            if isinstance(data, dict) and isinstance(data.get("opportunities"), list):
                return [x for x in data["opportunities"] if isinstance(x, dict)]
        except Exception:
            continue
    return []


def _norm_key(item: dict[str, Any]) -> str:
    for k in ("external_key", "nb_id", "id", "solicitation_number", "notice_id"):
        v = item.get(k)
        if v is not None and str(v).strip():
            return str(v).strip().lower()
    title = str(item.get("title") or "").strip().lower()
    buyer = str(item.get("buyer_name") or item.get("buyer") or "").strip().lower()
    return f"{title}|{buyer}"[:240]


def _actionable_offline(item: dict[str, Any]) -> bool:
    status = str(item.get("solicitation_status") or item.get("status") or "").lower()
    if status in {"closed", "cancelled", "canceled", "expired", "awarded", "historical_award"}:
        return False
    req = str(item.get("requirement_class") or "").lower()
    if req in {"service", "construction", "a_e", "professional_services"}:
        return False
    return True


def run_offline_value_audit(
    db: Session | None = None,
    *,
    free_source_keys: set[str] | None = None,
    free_external_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Produce subscription value evidence without spending NextBid credits."""
    _ = db
    locked = True
    try:
        locked = bool(acquisition_locked())
    except Exception:
        locked = True

    rows = _load_inventory_rows()
    free_keys = free_external_keys or set()
    free_sources = free_source_keys or {
        "sam_gov",
        "dla_dibbs_public_rfq",
    }

    nb_keys = {_norm_key(r) for r in rows if _norm_key(r)}
    actionable = [r for r in rows if _actionable_offline(r)]
    actionable_keys = {_norm_key(r) for r in actionable}

    unique_vs_free = sorted(actionable_keys - {k.lower() for k in free_keys})
    overlap = sorted(actionable_keys & {k.lower() for k in free_keys})

    platforms = Counter(
        str(r.get("source") or r.get("platform") or r.get("source_key") or "unknown")
        for r in actionable
    )

    evidence_sufficient = bool(rows) and len(actionable) >= 10
    recommendation = "insufficient_evidence"
    additional_testing: dict[str, Any] | None = None

    if not rows:
        recommendation = "insufficient_evidence"
        additional_testing = {
            "why": "No offline NextBid inventory file found under data_root.",
            "needed": [
                "Locate prior paid inventory/checkpoint JSON and place under data/nextbid_inventory/inventory.json",
                "Or owner-authorize a bounded listing-only replay from existing paid response store",
            ],
            "expected_api_usage": "0 metered calls if reusing paid store; listing-only live would need explicit unlock + call ceiling",
        }
    elif evidence_sufficient and len(unique_vs_free) > max(5, len(overlap) // 2):
        recommendation = "retain_pending_owner_review"
    elif evidence_sufficient and len(unique_vs_free) <= 5:
        recommendation = "weak_unique_value_pending_owner_review"
    else:
        recommendation = "insufficient_evidence"
        additional_testing = {
            "why": "Inventory present but too thin or free-source overlap set incomplete for definitive call.",
            "needed": [
                "Export free-source keeper external_keys for overlap comparison",
                "Re-run offline baseline audit (nextbid_baseline_audit) with OpenAI disabled",
                "If still inconclusive: owner-authorized search-only sample ≤50 calls after unlock",
            ],
            "expected_api_usage": "0 now; optional ≤50 search credits only with explicit unlock",
        }

    report = {
        "ok": True,
        "generated_at": _utc(),
        "nextbid_emergency_lock": locked,
        "metered_calls_used": 0,
        "inventory_rows": len(rows),
        "actionable_rows": len(actionable),
        "unique_actionable_vs_provided_free_keys": len(unique_vs_free),
        "overlap_with_provided_free_keys": len(overlap),
        "platforms_among_actionable": dict(platforms.most_common(20)),
        "free_sources_considered": sorted(free_sources),
        "primary_metric": "unique_actionable_opportunities_beyond_free_sources",
        "recommendation": recommendation,
        "do_not_auto_unlock": True,
        "do_not_auto_cancel_subscription": True,
        "additional_testing_required": additional_testing,
        "sample_unique_keys": unique_vs_free[:25],
        "limitations": [
            "Free overlap depends on free_external_keys passed by caller; empty set overstates uniqueness.",
            "Actionability is offline heuristic — not full readiness/financing evaluation.",
            "SAM/DLA live populations not queried in this offline audit.",
        ],
    }

    out = get_settings().data_root() / "audits"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"nextbid_value_audit_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    report["report_path"] = str(path)
    return report
