"""Primary-owner company-wide business settings (auditable).

Temporary search filters live elsewhere and must never write here.
"""

from __future__ import annotations

import json
import os
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from m3.config import get_settings
from m3.policy.qualification import (
    AFTER_FINANCING_PROFIT_FLOOR_USD,
    BID_READY_PRETAX_PROFIT_FLOOR_USD,
    GROSS_MARGIN_MIN_BEFORE_FINANCING,
    INITIAL_MIN_COMMITTED_AWARD_USD,
    RANK_PREFER_VALUE_HIGH_USD,
    RANK_PREFER_VALUE_USD,
)


DEFAULT_ESTIMATED_FINANCING_PCT = Decimal("0.06")


def _settings_path() -> Path:
    return get_settings().data_root() / "owner_settings" / "company_policy.json"


def _audit_path() -> Path:
    return get_settings().data_root() / "owner_settings" / "audit_log.jsonl"


def default_owner_settings() -> dict[str, Any]:
    return {
        "min_committed_award_usd": float(INITIAL_MIN_COMMITTED_AWARD_USD),
        "min_committed_award_exclusive": False,  # $10k and up, inclusive (owner, 2026-12-03)
        "max_committed_award_usd": None,  # no top limit
        "gross_margin_min_before_financing": float(GROSS_MARGIN_MIN_BEFORE_FINANCING),
        "estimated_financing_pct_of_revenue": float(DEFAULT_ESTIMATED_FINANCING_PCT),
        "after_financing_profit_floor_usd": float(AFTER_FINANCING_PROFIT_FLOOR_USD),
        # Bid Ready hard floor (owner 2026-12-12); ranking prefs are not reject floors.
        "bid_ready_pretax_profit_floor_usd": float(BID_READY_PRETAX_PROFIT_FLOOR_USD),
        "rank_prefer_value_usd": float(RANK_PREFER_VALUE_USD),
        "rank_prefer_value_high_usd": float(RANK_PREFER_VALUE_HIGH_USD),
        "openai_daily_budget_usd": float(os.getenv("RESEARCH_DAILY_BUDGET_USD") or "1.50"),
        "openai_per_job_budget_usd": float(os.getenv("RESEARCH_PER_JOB_BUDGET_USD") or "0.50"),
        "openai_paid_web_search_authorized": False,
        # Narrow owner grant: paid web search for product list prices on
        # value-blocked opportunities only (owner, 2026-12-09).
        "openai_web_price_lookup_authorized": False,
        "default_search": {
            # Federal-only until financing unlocks state/local (code preserved).
            "jurisdictions": ["federal"],
            "product_only": True,
            "firm_quantities_required": True,
            "prioritize_short_fulfillment": True,
            "prioritize_low_competition": True,
        },
        "source_preferences": {
            "sam_gov": True,
            "dla_public": False,  # pending activation
            "free_state_local": False,  # parked — re-enable with financing
            "nextbid": False,  # emergency lock
            "fedsift": True,  # owner-unlocked when FEDSIFT_ENABLED + token on Railway
        },
        "updated_at": None,
        "updated_by": None,
    }


def load_owner_settings() -> dict[str, Any]:
    path = _settings_path()
    base = default_owner_settings()
    if not path.is_file():
        return base
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            merged = deepcopy(base)
            for k, v in data.items():
                if k in {"default_search", "source_preferences"} and isinstance(v, dict):
                    merged[k] = {**merged.get(k, {}), **v}
                else:
                    merged[k] = v
            # Owner policy (2026-12-03): threshold is $10k and up, no top
            # limit — a stale saved file must not resurrect the old
            # exclusive rule or a maximum.
            merged["min_committed_award_exclusive"] = False
            merged["max_committed_award_usd"] = None
            return merged
    except Exception:
        pass
    return base


def estimated_financing_pct() -> Decimal:
    raw = load_owner_settings().get("estimated_financing_pct_of_revenue")
    try:
        return Decimal(str(raw))
    except Exception:
        return DEFAULT_ESTIMATED_FINANCING_PCT


def estimated_financing_expense(revenue: Any) -> dict[str, Any]:
    """Canonical preliminary TradeCap expense = pct × revenue."""
    try:
        rev = Decimal(str(revenue))
    except Exception:
        return {
            "ok": False,
            "unknown": True,
            "expense": None,
            "pct": float(estimated_financing_pct()),
            "assumption": "estimated_financing_pct_of_revenue",
            "guaranteed_lender_pricing": False,
        }
    pct = estimated_financing_pct()
    expense = (rev * pct).quantize(Decimal("0.01"))
    return {
        "ok": True,
        "unknown": False,
        "expense": float(expense),
        "revenue": float(rev),
        "pct": float(pct),
        "assumption": "estimated_financing_pct_of_revenue",
        "guaranteed_lender_pricing": False,
        "note": "Preliminary planning assumption — replace with documented terms after award.",
    }


def save_owner_settings(
    updates: dict[str, Any],
    *,
    actor_id: str | None,
    actor_label: str | None = None,
) -> dict[str, Any]:
    """Primary-owner permanent policy write + audit trail."""
    current = load_owner_settings()
    before = deepcopy(current)
    allowed = set(default_owner_settings().keys()) - {"updated_at", "updated_by"}
    for k, v in (updates or {}).items():
        if k not in allowed:
            continue
        if k in {"default_search", "source_preferences"} and isinstance(v, dict):
            current[k] = {**(current.get(k) or {}), **v}
        else:
            current[k] = v
    current["updated_at"] = datetime.now(timezone.utc).isoformat()
    current["updated_by"] = actor_id
    path = _settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(current, indent=2, default=str), encoding="utf-8")
    _audit_path().parent.mkdir(parents=True, exist_ok=True)
    with _audit_path().open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "at": current["updated_at"],
                    "actor_id": actor_id,
                    "actor_label": actor_label,
                    "before": before,
                    "after": current,
                },
                default=str,
            )
            + "\n"
        )
    return current
