"""Opportunity-specific commercial market pricing (benchmark, not acquisition cost).

Owner readiness bar (2026-12-12):
- Use existing supplier catalogs when available; public manufacturer / distributor /
  retailer pages; comparable product pricing; historical government awards.
- Do NOT build or download massive supplier catalogs.
- Public commercial pricing is a **benchmark**, not M3's acquisition cost.
- Actual acquisition costs come from Samantha's written supplier quotes.
- If pricing is unavailable after reasonable attempts, document the limitation —
  do not auto-reject an otherwise viable opportunity.
- Preserve verified supplier info and relevant product pricing for reuse on
  future opportunities when appropriate (small per-MPN cache, not a warehouse).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings

POLICY_SUMMARY = (
    "Targeted commercial market pricing per opportunity: catalogs if available, "
    "public manufacturer/distributor/retailer pages, comparable products, and "
    "historical awards. Public prices are benchmarks only. Firm acquisition cost "
    "awaits written supplier quotes. Exhausted search → document limitation; "
    "do not auto-reject."
)

CHANNELS = (
    "existing_supplier_catalog",
    "public_manufacturer_website",
    "public_distributor_pricing",
    "commercial_retailer_pricing",
    "comparable_product_pricing",
    "historical_government_award",
)

DEFAULT_SEARCH_LIMITS = {
    "max_mpns_per_opp": 8,
    "max_public_urls_per_opp": 8,
    "max_manufacturer_targets": 2,
    "max_cache_reuse_age_days": 90,
    "no_bulk_catalog_download": True,
}


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm_mpn(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def cache_dir() -> Path:
    p = get_settings().data_root() / "commercial_price_cache"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _cache_path(mpn: str) -> Path:
    safe = _norm_mpn(mpn)[:80] or "unknown"
    return cache_dir() / f"{safe}.json"


def load_cached_benchmarks(mpn: str) -> list[dict[str, Any]]:
    """Reuse previously verified public/catalog benchmarks for this MPN."""
    path = _cache_path(mpn)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    rows = data.get("prices") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, dict) or r.get("unit_price") in (None, ""):
            continue
        entry = dict(r)
        entry["firm_quote"] = False
        entry["benchmark_only"] = True
        entry["not_acquisition_cost"] = True
        entry["reused_from_cache"] = True
        out.append(entry)
    return out[:12]


def persist_benchmark_hit(
    *,
    mpn: str,
    unit_price: Any,
    source: str,
    supplier: str | None = None,
    url: str | None = None,
    channel: str = "public_distributor_pricing",
) -> dict[str, Any] | None:
    """Keep a small per-MPN benchmark for future opportunities (not a catalog dump)."""
    key = _norm_mpn(mpn)
    if not key or unit_price in (None, ""):
        return None
    try:
        price = float(str(unit_price).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None
    path = _cache_path(key)
    prior: dict[str, Any] = {}
    if path.is_file():
        try:
            prior = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            prior = {}
    prices = list(prior.get("prices") or []) if isinstance(prior.get("prices"), list) else []
    entry = {
        "mpn": mpn,
        "unit_price": price,
        "source": str(source or "")[:120],
        "supplier": str(supplier or "")[:120] or None,
        "url": str(url or "")[:300] or None,
        "channel": channel if channel in CHANNELS else "public_distributor_pricing",
        "benchmark_only": True,
        "not_acquisition_cost": True,
        "firm_quote": False,
        "at": _utc(),
    }
    # Dedupe same source+price
    prices = [
        p
        for p in prices
        if not (
            isinstance(p, dict)
            and abs(float(p.get("unit_price") or 0) - price) < 0.01
            and str(p.get("source") or "") == entry["source"]
        )
    ]
    prices.insert(0, entry)
    payload = {
        "mpn": mpn,
        "normalized_mpn": key,
        "updated_at": _utc(),
        "prices": prices[:20],
        "policy": "benchmark_reuse_not_acquisition_cost",
    }
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return entry


def label_as_benchmark(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["benchmark_only"] = True
    out["not_acquisition_cost"] = True
    out["firm_quote"] = bool(out.get("firm_quote")) and False  # public/API never firm
    out["role"] = "commercial_market_benchmark"
    return out


def commercial_research_stamp(
    *,
    attempted: bool,
    prices_found: int,
    channels_tried: list[str] | None = None,
    limitation: str | None = None,
) -> dict[str, Any]:
    unavailable = bool(attempted and prices_found <= 0)
    return {
        "at": _utc(),
        "policy": POLICY_SUMMARY,
        "channels": list(CHANNELS),
        "channels_tried": list(channels_tried or []),
        "search_limits": dict(DEFAULT_SEARCH_LIMITS),
        "attempted": attempted,
        "benchmark_prices_found": int(prices_found),
        "public_pricing_is_benchmark_not_acquisition_cost": True,
        "acquisition_cost_requires_written_supplier_quote": True,
        "no_bulk_catalog_download": True,
        "commercial_pricing_unavailable": unavailable,
        "limitation": (
            limitation
            or (
                "No public/catalog benchmark found after targeted research — "
                "document limitation; do not auto-reject; use Samantha quotes for cost."
                if unavailable
                else None
            )
        ),
        "do_not_auto_reject_when_unavailable": True,
        "exact_commercial_price_not_required_for_research_complete": True,
    }


def merge_cached_into_hits(
    *,
    mpns: list[str],
    existing: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    out = [label_as_benchmark(r) for r in (existing or []) if isinstance(r, dict)]
    seen = {
        (
            _norm_mpn(r.get("mpn") or r.get("query")),
            round(float(r.get("unit_price") or 0), 2),
            str(r.get("source") or ""),
        )
        for r in out
        if r.get("unit_price") not in (None, "")
    }
    for mpn in mpns:
        for hit in load_cached_benchmarks(mpn):
            key = (
                _norm_mpn(hit.get("mpn") or mpn),
                round(float(hit.get("unit_price") or 0), 2),
                str(hit.get("source") or ""),
            )
            if key in seen:
                continue
            seen.add(key)
            out.append(label_as_benchmark(hit))
    return out[:40]
