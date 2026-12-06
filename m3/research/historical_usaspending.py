"""On-demand USAspending.gov queries — free API, no historical warehouse.

Contract-level award amounts are NOT product unit prices by themselves.
The award detail's solicitation_identifier points at the ORIGINAL contract;
when that solicitation's quantity is verified (single-product award), the
per-unit price is derived as award total ÷ verified quantity
(`m3.research.historical_match`). Without a verified quantity, results are
leads only — never divided, never invented.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from urllib import error, request

USASPENDING_SPENDING_BY_AWARD = "https://api.usaspending.gov/api/v2/search/spending_by_award/"
USASPENDING_DOCS = "https://api.usaspending.gov/docs/endpoints"
USASPENDING_UI = "https://www.usaspending.gov/"

_CACHE_KIND_SEARCH = "usaspending_search"
_CACHE_KIND_DETAIL = "usaspending_award_detail"
_CACHE_HOURS = 72


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cache_key(*parts: str) -> str:
    raw = "|".join(str(p or "").strip().lower() for p in parts)
    return "usaspending:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


def _try_cache_get(key: str) -> dict[str, Any] | None:
    try:
        from m3.db import SessionLocal
        from m3.research.engine import _cache_get

        db = SessionLocal()
        try:
            hit = _cache_get(db, key)
            return dict(hit) if isinstance(hit, dict) else None
        finally:
            db.close()
    except Exception:
        return None


def _try_cache_put(key: str, kind: str, payload: dict[str, Any]) -> None:
    try:
        from m3.db import SessionLocal
        from m3.research.engine import _cache_put

        db = SessionLocal()
        try:
            _cache_put(db, key, kind, payload, hours=_CACHE_HOURS)
        finally:
            db.close()
    except Exception:
        return


def search_awards_by_keyword(
    keywords: list[str],
    *,
    start_date: str = "2020-01-01",
    end_date: str | None = None,
    limit: int = 10,
    timeout: float = 40.0,
) -> dict[str, Any]:
    """Targeted keyword search against USAspending spending_by_award (free)."""
    end = end_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    kws = [k.strip() for k in keywords if k and str(k).strip()]
    if not kws:
        return {
            "ok": False,
            "items": [],
            "errors": ["no_keywords"],
            "pricing_note": "USAspending returns award totals, not unit prices.",
        }
    cache_key = _cache_key("search", start_date, end, str(limit), *sorted({k.lower() for k in kws}))
    cached = _try_cache_get(cache_key)
    if cached and cached.get("ok") is not None:
        out = dict(cached)
        out["cache_hit"] = True
        return out
    body = {
        "filters": {
            "keywords": kws[:5],
            "time_period": [{"start_date": start_date, "end_date": end}],
            "award_type_codes": ["A", "B", "C", "D"],
        },
        "fields": [
            "Award ID",
            "generated_internal_id",
            "Recipient Name",
            "Award Amount",
            "Description",
            "Awarding Agency",
            "Start Date",
            "End Date",
            "NAICS Code",
            "PSC Code",
        ],
        "page": 1,
        "limit": max(1, min(int(limit), 25)),
        "sort": "Award Amount",
        "order": "desc",
    }
    req = request.Request(
        USASPENDING_SPENDING_BY_AWARD,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
            status = getattr(resp, "status", 200)
    except error.HTTPError as exc:
        return {
            "ok": False,
            "items": [],
            "errors": [f"http_{exc.code}"],
            "endpoint": USASPENDING_SPENDING_BY_AWARD,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "items": [],
            "errors": [f"{type(exc).__name__}:{exc}"],
            "endpoint": USASPENDING_SPENDING_BY_AWARD,
        }

    items: list[dict[str, Any]] = []
    for row in raw.get("results") or []:
        if not isinstance(row, dict):
            continue
        items.append(_normalize_spending_row(row, keywords=kws))
    # Enrich EXACT matches first (need solicitation_id for qty hunt), then other
    # top hits. Free USAspending detail API — previously only items[:5], which
    # left most exact MPN hits without solicitation_id.
    enrich_order: list[dict[str, Any]] = []
    seen_gid: set[str] = set()
    for item in items:
        mc = str(item.get("match_class") or "").upper()
        if mc.startswith("EXACT"):
            gid = str(item.get("generated_internal_id") or "")
            if gid and gid not in seen_gid:
                seen_gid.add(gid)
                enrich_order.append(item)
    for item in items:
        gid = str(item.get("generated_internal_id") or "")
        if not gid or gid in seen_gid:
            continue
        seen_gid.add(gid)
        enrich_order.append(item)
        if len(enrich_order) >= 25:
            break
    for item in enrich_order[:25]:
        enrich_award_with_usaspending_detail(item)
    result = {
        "ok": True,
        "items": items,
        "errors": [],
        "endpoint": USASPENDING_SPENDING_BY_AWARD,
        "docs": USASPENDING_DOCS,
        "verified_at": _utc(),
        "pricing_note": (
            "Award Amount is a contract/obligation total. Per-unit price is derived "
            "only as total ÷ quantity verified from the original solicitation "
            "(single-product awards). Multi-product totals are never divided."
        ),
        "status": status,
        "rows_returned": len(items),
        "cache_hit": False,
    }
    _try_cache_put(cache_key, _CACHE_KIND_SEARCH, result)
    return result


def enrich_award_with_usaspending_detail(item: dict[str, Any]) -> dict[str, Any]:
    """Attach solicitation_id, richer description, bidder count, and free qty.

    Mutates ``item`` and returns it. Safe to call repeatedly — skips when detail
    already present with a solicitation id.
    """
    if not isinstance(item, dict):
        return item
    # Promote cached detail solicitation id if the top-level field was never set.
    detail0 = item.get("award_detail") if isinstance(item.get("award_detail"), dict) else {}
    if not item.get("solicitation_id") and detail0.get("solicitation_identifier"):
        item["solicitation_id"] = detail0.get("solicitation_identifier")
    # Already enriched: still try free qty from carried description if missing.
    if item.get("solicitation_id") and isinstance(item.get("award_detail"), dict):
        if item.get("quantity") in (None, "", "null"):
            desc = str(item.get("description") or "") or str(
                (item.get("award_detail") or {}).get("description") or ""
            )
            if desc:
                try:
                    from m3.research.historical_quantity import (
                        extract_single_quantity_from_text,
                    )

                    found_qty = extract_single_quantity_from_text(desc)
                except Exception:
                    found_qty = None
                if found_qty and found_qty.get("quantity"):
                    item["quantity"] = found_qty["quantity"]
                    item["unit_of_measure"] = found_qty.get("unit_of_measure") or "EA"
                    item["quantity_source"] = "usaspending_award_detail_description"
                    item["quantity_evidence"] = (
                        found_qty.get("quantity_evidence") or desc[:160]
                    )
                    item["quantity_verified"] = True
                    item.setdefault("single_product", True)
                    item["quantity_lookup_status"] = "resolved_from_award_detail"
            if item.get("quantity") in (None, "", "null"):
                item.setdefault(
                    "quantity_lookup_status", "has_solicitation_qty_not_resolved"
                )
        return item
    gid = item.get("generated_internal_id")
    if not gid:
        item["detail_error"] = "missing_generated_internal_id"
        item["quantity_lookup_status"] = "solicitation_id_missing"
        return item
    detail = fetch_award_detail(str(gid))
    if not detail.get("ok"):
        item["detail_error"] = detail.get("error")
        item.setdefault("quantity_lookup_status", "detail_fetch_failed")
        return item
    d = detail.get("data") or {}
    latest = d.get("latest_transaction_contract_data") or {}
    # The solicitation number is the key to the ORIGINAL contract — its
    # documents carry the quantity USAspending never returns.
    if latest.get("solicitation_identifier"):
        item["solicitation_id"] = latest.get("solicitation_identifier")
    if d.get("date_signed"):
        item["award_date_signed"] = d.get("date_signed")
    detail_desc_parts = [
        d.get("description"),
        latest.get("product_or_service_description"),
        latest.get("transaction_description"),
        item.get("description"),
    ]
    detail_desc = " | ".join(
        str(p).strip() for p in detail_desc_parts if p and str(p).strip()
    )
    if detail_desc and (
        not item.get("description")
        or len(detail_desc) > len(str(item.get("description") or ""))
    ):
        item["description"] = detail_desc[:2000]
    item["award_detail"] = {
        "total_obligation": d.get("total_obligation"),
        "base_and_all_options": d.get("base_and_all_options"),
        "solicitation_identifier": latest.get("solicitation_identifier"),
        "number_of_offers_received": latest.get("number_of_offers_received"),
        "extent_competed_description": latest.get("extent_competed_description"),
        "type_of_contract_pricing_description": latest.get(
            "type_of_contract_pricing_description"
        ),
        "naics": latest.get("naics"),
        "psc": latest.get("product_or_service_code"),
        "description": detail_desc[:2000] if detail_desc else None,
        "source_url": f"{USASPENDING_UI}award/{gid}",
        "cache_hit": bool(detail.get("cache_hit")),
    }
    if item.get("quantity") in (None, "", "null") and detail_desc:
        try:
            from m3.research.historical_quantity import extract_single_quantity_from_text

            found_qty = extract_single_quantity_from_text(detail_desc)
        except Exception:
            found_qty = None
        if found_qty and found_qty.get("quantity"):
            item["quantity"] = found_qty["quantity"]
            item["unit_of_measure"] = found_qty.get("unit_of_measure") or "EA"
            item["quantity_source"] = "usaspending_award_detail_description"
            item["quantity_evidence"] = found_qty.get("quantity_evidence") or detail_desc[:160]
            item["quantity_verified"] = True
            item.setdefault("single_product", True)
            item["quantity_lookup_status"] = "resolved_from_award_detail"
    if latest.get("number_of_offers_received") not in (None, ""):
        try:
            item["bidder_count"] = int(str(latest.get("number_of_offers_received")).strip())
        except Exception:
            pass
    item["source_url"] = f"{USASPENDING_UI}award/{gid}"
    if not item.get("solicitation_id"):
        item.setdefault("quantity_lookup_status", "solicitation_id_missing_after_detail")
    elif item.get("quantity") in (None, "", "null"):
        item.setdefault("quantity_lookup_status", "has_solicitation_qty_not_resolved")
    return item


def fetch_award_detail(generated_internal_id: str, *, timeout: float = 40.0) -> dict[str, Any]:
    """Free USAspending award detail by generated_internal_id."""
    gid = (generated_internal_id or "").strip()
    if not gid:
        return {"ok": False, "error": "missing_generated_internal_id"}
    cache_key = _cache_key("detail", gid)
    cached = _try_cache_get(cache_key)
    if cached and cached.get("ok") is not None:
        out = dict(cached)
        out["cache_hit"] = True
        return out
    url = f"https://api.usaspending.gov/api/v2/awards/{gid}/"
    req = request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        result = {"ok": True, "data": data, "url": url, "cache_hit": False}
        _try_cache_put(cache_key, _CACHE_KIND_DETAIL, result)
        return result
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}", "url": url}


def _normalize_spending_row(row: dict[str, Any], *, keywords: list[str]) -> dict[str, Any]:
    desc = str(row.get("Description") or "").strip()
    amount = row.get("Award Amount")
    gid = row.get("generated_internal_id")
    # Exact single-product description vs keyword (e.g. COMPRESSOR,MARC350A)
    exact = False
    matched_kw = None
    desc_norm = "".join(ch for ch in desc.upper() if ch.isalnum())
    for kw in keywords:
        kn = "".join(ch for ch in str(kw).upper() if ch.isalnum())
        if kn and len(kn) >= 5 and kn in desc_norm and desc_norm.startswith(kn[: min(8, len(kn))]):
            # Strong exactness when description is essentially the product id
            if desc_norm == kn or desc_norm.replace("COMPRESSOR", "") == kn.replace("COMPRESSOR", ""):
                exact = True
                matched_kw = kw
                break
            if kn in desc_norm and len(desc) <= max(40, len(kw) + 15):
                exact = True
                matched_kw = kw
                break
    if exact:
        return {
            "award_id": row.get("Award ID"),
            "generated_internal_id": gid,
            "awardee": row.get("Recipient Name"),
            "total_award_value": amount,
            "description": desc,
            "buyer": row.get("Awarding Agency"),
            "award_date": row.get("Start Date"),
            "end_date": row.get("End Date"),
            "naics": row.get("NAICS Code"),
            "psc": row.get("PSC Code"),
            "mpn": matched_kw,
            "pricing_type": "awarded_extended_price",
            # Short single-line description = single-product award; unit price
            # is derived only after the original contract's quantity is verified.
            "single_product": True,
            "unit_price": None,
            "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH"
            if matched_kw and any(c.isalpha() for c in str(matched_kw))
            else "EXACT_VERIFIED_PRODUCT_IDENTIFIER_MATCH",
            "match_reason": (
                f"USAspending description matches product identifier '{matched_kw}' as a short "
                f"single-line award description. Total ${amount} is awarded extended value; "
                "unit price requires verified historical quantity."
            ),
            "relevance": "VERIFIED_COMPARABLE",
            "source_url": USASPENDING_UI,
            "api_endpoint": USASPENDING_SPENDING_BY_AWARD,
            "not_guaranteed_future_price": True,
            "evidence_class": "historical_exact_product_extended_price",
            "limitation": "Extended award total only until historical quantity is verified",
        }
    return {
        "award_id": row.get("Award ID"),
        "generated_internal_id": gid,
        "awardee": row.get("Recipient Name"),
        "total_award_value": amount,
        "description": desc,
        "buyer": row.get("Awarding Agency"),
        "award_date": row.get("Start Date"),
        "end_date": row.get("End Date"),
        "naics": row.get("NAICS Code"),
        "psc": row.get("PSC Code"),
        "pricing_type": "total_contract_award_amount",
        "unit_price": None,
        "match_class": "GENERAL_MARKET_CONTEXT_ONLY",
        "match_reason": (
            "USAspending contract-level total only; not verified product unit pricing. "
            "Requires original award docs / CLIN schedule before bidding use."
        ),
        "relevance": "MARKET_CONTEXT_ONLY",
        "source_url": USASPENDING_UI,
        "api_endpoint": USASPENDING_SPENDING_BY_AWARD,
        "not_guaranteed_future_price": True,
        "evidence_class": "historical_benchmark",
    }
