"""Dynamic allocation of the 100 keyed SAM Opportunities API calls.

Buckets share one ceiling (search_daily_budget). Discovery must not consume
the entire allotment every day — leave capacity for amendments, historical
lookups, noticedesc, and an emergency reserve.

Unused capacity may be reallocated flexibly without exceeding the keyed
ceiling. Discovery's remaining quota is protected from other buckets so
discovery coverage is not sacrificed.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings
from m3.research import sam_budget as budget

# Fractions of the keyed ceiling (must sum ≤ 1.0).
DEFAULT_SHARE = {
    "discovery": 0.40,  # nationwide day-sweep / sheet gap-fill
    "amendments": 0.15,  # notice refresh / deadline changes
    "historical": 0.30,  # targeted solnum + noticedesc after free sources
    "reserve": 0.15,  # emergency / owner manual
}

BUCKETS = tuple(DEFAULT_SHARE.keys())


def _state_path() -> Path:
    p = get_settings().data_root() / "sam_ledger" / "keyed_allocation.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _shares() -> dict[str, float]:
    out = dict(DEFAULT_SHARE)
    raw = (os.getenv("SAM_KEYED_ALLOC_JSON") or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if k in out:
                        out[k] = max(0.0, float(v))
        except Exception:
            pass
    total = sum(out.values()) or 1.0
    if abs(total - 1.0) > 0.01:
        out = {k: v / total for k, v in out.items()}
    return out


def _load() -> dict[str, Any]:
    path = _state_path()
    day = budget.budget_day_key()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("day") == day:
                return data
        except Exception:
            pass
    shares = _shares()
    ceiling = int(budget.search_daily_budget() or 0)
    quotas = {k: int(ceiling * shares[k]) for k in BUCKETS}
    # Assign remainder to reserve so sum == ceiling.
    assigned = sum(quotas.values())
    if ceiling > assigned:
        quotas["reserve"] = quotas.get("reserve", 0) + (ceiling - assigned)
    return {
        "day": day,
        "ceiling": ceiling,
        "shares": shares,
        "quotas": quotas,
        "used": {k: 0 for k in BUCKETS},
        "flex_borrowed": {k: 0 for k in BUCKETS},
        "at": datetime.now(timezone.utc).isoformat(),
    }


def _save(data: dict[str, Any]) -> None:
    path = _state_path()
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def _unused(data: dict[str, Any], bucket: str) -> int:
    q = int((data.get("quotas") or {}).get(bucket) or 0)
    u = int((data.get("used") or {}).get(bucket) or 0)
    return max(0, q - u)


def _donor_unused(data: dict[str, Any], *, for_bucket: str) -> int:
    """Unused capacity other buckets can donate.

    Non-discovery work cannot borrow discovery's remaining allocation
    (preserves discovery coverage). Discovery may borrow others' unused.
    """
    total = 0
    for b in BUCKETS:
        if b == for_bucket:
            continue
        if for_bucket != "discovery" and b == "discovery":
            continue
        total += _unused(data, b)
    return total


def snapshot() -> dict[str, Any]:
    data = _load()
    used_ledger = budget.used_today(budget.KIND_SEARCH)
    ceiling = int(data.get("ceiling") or budget.search_daily_budget() or 0)
    bucket_used = {k: int((data.get("used") or {}).get(k) or 0) for k in BUCKETS}
    quotas = {k: int((data.get("quotas") or {}).get(k) or 0) for k in BUCKETS}
    return {
        **data,
        "ledger_used": used_ledger,
        "ledger_remaining": max(0, ceiling - used_ledger),
        "bucket_remaining": {
            k: max(0, quotas[k] - bucket_used[k]) for k in BUCKETS
        },
        "flexible_pool_non_discovery": _donor_unused(data, for_bucket="historical"),
        "flexible_pool_for_discovery": _donor_unused(data, for_bucket="discovery"),
        "note": (
            "Buckets are soft operating allocations within the keyed ceiling of 100. "
            "Unused capacity reallocates safely; discovery quota is protected from "
            "other buckets."
        ),
    }


def can_use(bucket: str, units: int = 1) -> bool:
    bucket = bucket if bucket in BUCKETS else "reserve"
    units = max(1, int(units or 1))
    if not budget.can_spend(
        budget.KIND_SEARCH, units, ceiling=budget.search_daily_budget()
    ):
        return False
    data = _load()
    ceiling = int(data.get("ceiling") or budget.search_daily_budget() or 0)
    total_used = sum(int((data.get("used") or {}).get(k) or 0) for k in BUCKETS)
    if total_used + units > ceiling:
        return False
    quota = int((data.get("quotas") or {}).get(bucket) or 0)
    used = int((data.get("used") or {}).get(bucket) or 0)
    if used + units <= quota:
        return True
    # Flexible reallocation from other buckets' unused capacity.
    need = used + units - quota
    return need <= _donor_unused(data, for_bucket=bucket)


def record_use(bucket: str, units: int = 1, *, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Record bucket consumption after a keyed call was metered in sam_budget."""
    bucket = bucket if bucket in BUCKETS else "reserve"
    units = max(1, int(units or 1))
    data = _load()
    used = data.setdefault("used", {k: 0 for k in BUCKETS})
    flex = data.setdefault("flex_borrowed", {k: 0 for k in BUCKETS})
    quota = int((data.get("quotas") or {}).get(bucket) or 0)
    cur = int(used.get(bucket) or 0)
    spill = 0
    if cur + units > quota:
        spill = (cur + units) - quota
        flex[bucket] = int(flex.get(bucket) or 0) + spill
    used[bucket] = cur + units
    data["used"] = used
    data["flex_borrowed"] = flex
    data["last"] = {
        "at": datetime.now(timezone.utc).isoformat(),
        "bucket": bucket,
        "units": units,
        "flex_spill": spill,
        "meta": meta or {},
    }
    _save(data)
    return snapshot()


def discovery_call_cap(*, max_calls: int | None = None) -> int:
    """Max keyed discovery calls for bulk sweeps.

    Bulk discovery uses only the discovery bucket remaining (not flexible
    borrow), so morning sweeps cannot consume hist/amendments/reserve.
    Individual discovery calls may still flex via can_use() when needed.
    """
    snap = snapshot()
    remain_own = int((snap.get("bucket_remaining") or {}).get("discovery") or 0)
    remain_ledger = int(snap.get("ledger_remaining") or 0)
    cap = min(remain_own, remain_ledger)
    if max_calls is not None:
        cap = min(cap, max(0, int(max_calls)))
    return max(0, cap)
