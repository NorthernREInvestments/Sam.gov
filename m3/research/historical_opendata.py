"""Targeted free open-data historical / market pricing (no bulk mirrors).

Live-proven sources only (probed 2026-12-13):
- City of Austin commodity PO line items (Socrata)
- California SCPRS purchase-order datastore (CKAN)
- USAC E-Rate FRN line items (Socrata) — funding costs, not awards

Each call is a small keyword/model query. Results are opportunity-scoped
evidence rows, not a local warehouse of the source datasets.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from m3.research.historical_match import (
    MATCH_EXACT_MPN,
    MATCH_MARKET,
    PRICING_GOV_ESTIMATE,
    PRICING_PO,
    RELEVANCE_CONTEXT,
    RELEVANCE_QUALIFIED,
    normalize_award_record,
)

_UA = "M3Research/1.0 (federal opportunity pricing research; no bulk download)"
_AUSTIN = "https://data.austintexas.gov/resource/3ebq-e9iz.json"
_CA_DATASTORE = "https://publish.data.ca.gov/api/3/action/datastore_search"
_CA_RESOURCE = "bb82edc5-9c78-44e2-8947-68ece26197c5"
_USAC = "https://opendata.usac.org/resource/hbj5-2bpj.json"

_MONEY = re.compile(r"\$?\s*([0-9]+(?:\.[0-9]+)?)")


def _get_json(url: str, *, timeout: float = 20.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _money(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if float(value) > 0 else None
    # Strip thousands separators before parse so $5,833.50 → 5833.50 (not 583).
    m = _MONEY.search(str(value).replace(",", ""))
    if not m:
        return None
    try:
        v = float(m.group(1))
    except Exception:
        return None
    return v if v > 0 else None


def _qty(value: Any) -> float | None:
    try:
        q = float(str(value).replace(",", "").strip())
    except Exception:
        return None
    return q if q > 0 else None


def _keywords(item: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    for k in ("mpn", "nsn", "manufacturer", "product_description", "title"):
        v = str(item.get(k) or "").strip()
        if v and len(v) >= 3:
            keys.append(v[:80])
    for line in item.get("line_items") or []:
        if not isinstance(line, dict):
            continue
        for k in ("mpn", "part_number", "nsn", "manufacturer", "description"):
            v = str(line.get(k) or "").strip()
            if v and len(v) >= 3:
                keys.append(v[:80])
    # Prefer identifiers; drop pure solicitation-looking tokens later in callers.
    out: list[str] = []
    seen: set[str] = set()
    for k in keys:
        low = k.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(k)
    return out[:6]


def search_austin_po_lines(item: dict[str, Any], *, limit: int = 6) -> dict[str, Any]:
    """Austin commodity purchase-order quantity/price detail (Socrata)."""
    keys = _keywords(item)
    if not keys:
        return {"ok": True, "source": "austin_po_lines", "awards": [], "errors": [], "note": "no_keywords"}
    awards: list[dict[str, Any]] = []
    errors: list[str] = []
    attempted: list[str] = []
    for key in keys[:3]:
        attempted.append(key)
        params = {
            "$q": key,
            "$limit": str(max(1, min(limit, 8))),
            "$order": "award_date DESC",
        }
        url = f"{_AUSTIN}?{urllib.parse.urlencode(params)}"
        try:
            rows = _get_json(url)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"austin:{type(exc).__name__}")
            continue
        if not isinstance(rows, list):
            errors.append("austin:bad_payload")
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            unit = _money(row.get("unit_price"))
            qty = _qty(row.get("quantity"))
            if unit is None:
                continue
            desc = str(row.get("commodity_description") or row.get("extended_description") or "")[:240]
            rec = normalize_award_record(
                {
                    "award_id": str(row.get("purchase_order") or "")[:80] or None,
                    "description": desc,
                    "product": desc,
                    "unit_price": unit,
                    "quantity": qty,
                    "quantity_verified": qty is not None,
                    "quantity_source": "austin_po_line" if qty is not None else None,
                    "awardee": row.get("lgl_nm"),
                    "award_date": str(row.get("award_date") or "")[:32] or None,
                    "agency": "City of Austin",
                    "source_url": _AUSTIN,
                    "pricing_type": PRICING_PO,
                    "match_class": MATCH_EXACT_MPN
                    if key.lower() in desc.lower() or key.lower() in str(row.get("commodity") or "").lower()
                    else MATCH_MARKET,
                    "match_reason": f"austin_po_q={key[:40]}",
                    "relevance": RELEVANCE_QUALIFIED if qty is not None else RELEVANCE_CONTEXT,
                    "unit_price_derived": False,
                    "source": "austin_po_lines",
                }
            )
            awards.append(rec)
        if awards:
            break
    return {
        "ok": True,
        "source": "austin_po_lines",
        "awards": awards[:limit],
        "keywords_searched": attempted,
        "errors": errors,
    }


def search_california_po_lines(item: dict[str, Any], *, limit: int = 6) -> dict[str, Any]:
    """California SCPRS PO lines via CKAN datastore_search (no full CSV download)."""
    keys = _keywords(item)
    if not keys:
        return {"ok": True, "source": "california_scprs", "awards": [], "errors": [], "note": "no_keywords"}
    awards: list[dict[str, Any]] = []
    errors: list[str] = []
    attempted: list[str] = []
    for key in keys[:3]:
        attempted.append(key)
        params = {
            "resource_id": _CA_RESOURCE,
            "q": key,
            "limit": max(1, min(limit, 8)),
        }
        url = f"{_CA_DATASTORE}?{urllib.parse.urlencode(params)}"
        try:
            payload = _get_json(url)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"ca:{type(exc).__name__}")
            continue
        if not payload.get("success"):
            errors.append("ca:not_success")
            continue
        rows = ((payload.get("result") or {}).get("records")) or []
        for row in rows:
            if not isinstance(row, dict):
                continue
            unit = _money(row.get("Unit Price"))
            qty = _qty(row.get("Quantity"))
            if unit is None:
                continue
            desc = str(row.get("Item Name") or row.get("Item Description") or "")[:240]
            rec = normalize_award_record(
                {
                    "award_id": str(row.get("Purchase Order Number") or "")[:80] or None,
                    "description": desc,
                    "product": desc,
                    "unit_price": unit,
                    "quantity": qty,
                    "quantity_verified": qty is not None,
                    "quantity_source": "california_scprs_po" if qty is not None else None,
                    "awardee": row.get("Supplier Name"),
                    "award_date": str(row.get("Purchase Date") or row.get("Creation Date") or "")[:32]
                    or None,
                    "agency": row.get("Department Name") or "State of California",
                    "source_url": "https://data.ca.gov/dataset/purchase-order-data",
                    "pricing_type": PRICING_PO,
                    "match_class": MATCH_MARKET,
                    "match_reason": f"ca_scprs_q={key[:40]}",
                    "relevance": RELEVANCE_QUALIFIED if qty is not None else RELEVANCE_CONTEXT,
                    "unit_price_derived": False,
                    "source": "california_scprs",
                    "note": "CA SCPRS historical PO extract (2012–2015 vintage on data.ca.gov)",
                }
            )
            awards.append(rec)
        if awards:
            break
    return {
        "ok": True,
        "source": "california_scprs",
        "awards": awards[:limit],
        "keywords_searched": attempted,
        "errors": errors,
    }


def search_usac_frn_lines(item: dict[str, Any], *, limit: int = 6) -> dict[str, Any]:
    """USAC E-Rate FRN line items — funding/eligible costs, not awarded PO prices."""
    keys = _keywords(item)
    if not keys:
        return {"ok": True, "source": "usac_erate_frn", "awards": [], "errors": [], "note": "no_keywords"}
    awards: list[dict[str, Any]] = []
    errors: list[str] = []
    attempted: list[str] = []
    for key in keys[:3]:
        attempted.append(key)
        # Prefer model/manufacturer tokens; bare multi-word titles often 0-hit.
        token = key
        params = {"$q": token, "$limit": str(max(1, min(limit, 8)))}
        url = f"{_USAC}?{urllib.parse.urlencode(params)}"
        try:
            rows = _get_json(url)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"usac:{type(exc).__name__}")
            continue
        if not isinstance(rows, list):
            errors.append("usac:bad_payload")
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            unit = _money(row.get("one_time_eligible_costs")) or _money(row.get("total_one_time_cost"))
            qty = _qty(row.get("one_time_quantity"))
            if unit is None:
                continue
            # Prefer per-unit when quantity present.
            if qty and qty > 1 and unit > 0:
                # one_time_eligible_costs is usually per-unit already; keep as unit.
                pass
            model = str(row.get("model_of_equipment") or "")[:120]
            mfr = str(row.get("form_471_manufacturer_name") or "")[:120]
            desc = f"{mfr} {model} {row.get('form_471_product_name') or ''}".strip()[:240]
            rec = normalize_award_record(
                {
                    "award_id": str(row.get("funding_request_number") or row.get("form_471_line_item_number") or "")[
                        :80
                    ]
                    or None,
                    "description": desc,
                    "product": desc,
                    "unit_price": unit,
                    "quantity": qty,
                    "quantity_verified": qty is not None,
                    "quantity_source": "usac_frn_one_time_quantity" if qty is not None else None,
                    "awardee": None,
                    "award_date": str(row.get("funding_year") or "")[:32] or None,
                    "agency": row.get("organization_name") or "USAC E-Rate",
                    "source_url": _USAC,
                    "pricing_type": PRICING_GOV_ESTIMATE,
                    "match_class": MATCH_EXACT_MPN
                    if any(t and t.lower() in (model or "").lower() for t in keys[:3])
                    else MATCH_MARKET,
                    "match_reason": f"usac_frn_q={key[:40]}",
                    "relevance": RELEVANCE_CONTEXT,
                    "unit_price_derived": False,
                    "source": "usac_erate_frn",
                    "note": "USAC eligible/funding line cost — not an awarded purchase price",
                }
            )
            awards.append(rec)
        if awards:
            break
    return {
        "ok": True,
        "source": "usac_erate_frn",
        "awards": awards[:limit],
        "keywords_searched": attempted,
        "errors": errors,
        "pricing_note": "funding_eligible_cost_not_awarded_unit_price",
    }


def run_opendata_historical(item: dict[str, Any], *, limit_per_source: int = 5) -> dict[str, Any]:
    """Run Austin + CA + USAC targeted queries; merge normalized evidence rows."""
    results = {
        "austin": search_austin_po_lines(item, limit=limit_per_source),
        "california": search_california_po_lines(item, limit=limit_per_source),
        "usac": search_usac_frn_lines(item, limit=limit_per_source),
    }
    awards: list[dict[str, Any]] = []
    errors: list[str] = []
    sources_ok: list[str] = []
    for name, blob in results.items():
        if blob.get("ok") and blob.get("awards"):
            sources_ok.append(str(blob.get("source") or name))
            awards.extend(list(blob.get("awards") or []))
        errors.extend(list(blob.get("errors") or []))
    # Prefer PO lines with unit+qty over funding-context-only.
    def _rank(a: dict[str, Any]) -> tuple[int, int]:
        src = str(a.get("source") or "")
        po = 1 if "austin" in src or "california" in src or "scprs" in src else 0
        qty = 1 if a.get("quantity") not in (None, "") else 0
        return (po, qty)

    awards.sort(key=_rank, reverse=True)
    return {
        "ok": True,
        "awards": awards[:12],
        "sources_ok": sources_ok,
        "source_results": {
            k: {
                "source": v.get("source"),
                "count": len(v.get("awards") or []),
                "keywords_searched": v.get("keywords_searched"),
                "errors": v.get("errors") or [],
                "note": v.get("note") or v.get("pricing_note"),
            }
            for k, v in results.items()
        },
        "errors": errors,
    }
