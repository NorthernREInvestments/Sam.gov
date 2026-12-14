"""SAM.gov Opportunities API client (M3).

All live search traffic goes through budget gates and durable response storage.
Never log the API key.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from m3.config import get_settings
from m3.research import sam_budget as budget

SAM_SEARCH_URL = "https://api.sam.gov/opportunities/v2/search"
SOURCE_KEY = "sam_gov"


class SamConfigError(RuntimeError):
    pass


class SamBudgetExhausted(RuntimeError):
    """Internal keyed-search ceiling reached — not proof of GSA daily exhaustion."""


class SamUnauthorized(RuntimeError):
    pass


# SAM Opportunities v2 rejects windows wider than ~1 year ("no more than 1 year apart").
# Use 364 days delta so inclusive calendar spans stay within the API rule.
SAM_MAX_POSTED_WINDOW_DAYS = 364


def _keep_dir() -> Path:
    p = get_settings().data_root() / "sam_keep" / "search"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _fingerprint(params: dict[str, Any]) -> str:
    clean = {k: v for k, v in sorted(params.items()) if k != "api_key" and v is not None}
    blob = SAM_SEARCH_URL + "?" + urlencode({k: str(v) for k, v in clean.items()}, doseq=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def clamp_posted_window(
    posted_from: date,
    posted_to: date,
    *,
    max_days: int = SAM_MAX_POSTED_WINDOW_DAYS,
) -> tuple[date, date]:
    """Clamp postedFrom/postedTo to a SAM-legal window (max ~1 year apart)."""
    if posted_to < posted_from:
        posted_from, posted_to = posted_to, posted_from
    if (posted_to - posted_from).days > max_days:
        posted_from = posted_to - timedelta(days=max_days)
    return posted_from, posted_to


def persist_sam_response(
    *,
    params: dict[str, Any],
    status_code: int,
    body: Any,
    raw_text: str | None = None,
    headers: dict[str, str] | None = None,
    endpoint: str | None = None,
) -> Path:
    """Durable store BEFORE parse/use — paid/metered keep rule."""
    from m3.research.sam_http_telemetry import extract_rate_limit_headers

    fp = _fingerprint(params)
    path = _keep_dir() / f"{budget.budget_day_key()}_{fp}.json"
    clean_params = {k: v for k, v in params.items() if k != "api_key"}
    payload = {
        "endpoint": endpoint or SAM_SEARCH_URL,
        "traffic": "keyed",
        "params": clean_params,
        "status_code": status_code,
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "body": body,
        "raw_text_chars": len(raw_text or "") if raw_text else None,
        "rate_limit_headers": extract_rate_limit_headers(headers) or None,
    }
    # Unique temp name avoids concurrent replace races across processes.
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{path.stem}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, default=str)
        Path(tmp_name).replace(path)
    except Exception:
        try:
            Path(tmp_name).unlink(missing_ok=True)
        except Exception:
            pass
        raise
    return path


def _parse_due(due_raw: Any) -> datetime | None:
    if not due_raw:
        return None
    cleaned = str(due_raw).strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(cleaned[:10], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        return None


def _place_city_state(place: Any) -> tuple[str | None, str | None]:
    if not isinstance(place, dict):
        return None, None
    st = place.get("state")
    if isinstance(st, dict):
        state = st.get("code") or st.get("name")
    else:
        state = st
    ct = place.get("city")
    if isinstance(ct, dict):
        city = ct.get("name") or ct.get("code")
    else:
        city = ct
    return (str(city) if city else None), (str(state) if state else None)


def _resource_link_urls(raw: dict[str, Any]) -> list[str]:
    """Pull every attachment URL already present on the search hit (no extra API call)."""
    urls: list[str] = []
    links = raw.get("resourceLinks")
    if isinstance(links, list):
        for entry in links:
            if isinstance(entry, str) and entry.strip().startswith("http"):
                urls.append(entry.strip())
            elif isinstance(entry, dict):
                for key in ("url", "href", "downloadUrl", "resourceLink", "link"):
                    val = entry.get(key)
                    if isinstance(val, str) and val.strip().startswith("http"):
                        urls.append(val.strip())
                        break
    # Some payloads nest under links[]
    extra = raw.get("links")
    if isinstance(extra, list):
        for entry in extra:
            if not isinstance(entry, dict):
                continue
            rel = str(entry.get("rel") or entry.get("relType") or "").lower()
            href = entry.get("href") or entry.get("url")
            if isinstance(href, str) and href.startswith("http") and (
                "resource" in rel or "download" in rel or "file" in rel
            ):
                urls.append(href.strip())
    # Dedupe preserve order
    return list(dict.fromkeys(urls))


def _description_from_raw(raw: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return (inline_text, description_url) from the search payload."""
    desc = raw.get("description")
    if isinstance(desc, dict):
        text = desc.get("description") or desc.get("text") or desc.get("body")
        url = desc.get("url") or desc.get("href")
        inline = str(text).strip() if text else None
        link = str(url).strip() if isinstance(url, str) and url.startswith("http") else None
        return inline or None, link
    if isinstance(desc, str):
        s = desc.strip()
        if s.startswith("http"):
            return None, s
        if s:
            return s, None
    return None, None


def normalize_sam_opportunity(raw: dict[str, Any]) -> dict[str, Any]:
    """Map a SAM search row into the free-pipeline item shape — keep max fields from the hit."""
    notice_id = str(raw.get("noticeId") or raw.get("solicitationNumber") or "").strip()
    due = _parse_due(raw.get("responseDeadLine") or raw.get("reponseDeadLine"))
    city, state = _place_city_state(raw.get("placeOfPerformance") or raw.get("officeAddress") or {})
    doc_urls = _resource_link_urls(raw)
    inline_desc, desc_url = _description_from_raw(raw)
    posted = raw.get("postedDate")
    contacts = raw.get("pointOfContact") if isinstance(raw.get("pointOfContact"), list) else []
    contact_bits = []
    for c in contacts[:6]:
        if not isinstance(c, dict):
            continue
        contact_bits.append(
            " / ".join(
                str(c.get(k) or "").strip()
                for k in ("fullName", "title", "email", "phone")
                if c.get(k)
            )
        )
    # Body text available without a second call — used by free-path api_text triage
    body_parts = [
        str(raw.get("title") or ""),
        f"Agency: {raw.get('fullParentPathName') or raw.get('department') or ''}",
        f"NAICS: {raw.get('naicsCode') or raw.get('naics') or ''}",
        f"Type: {raw.get('type') or raw.get('baseType') or ''}",
        f"Set-aside: {raw.get('typeOfSetAsideDescription') or raw.get('typeOfSetAside') or ''}",
        f"Classification: {raw.get('classificationCode') or ''}",
        f"Place: {', '.join(p for p in (city, state) if p)}",
        f"Posted: {posted or ''}",
        f"Due: {raw.get('responseDeadLine') or raw.get('reponseDeadLine') or ''}",
        f"Contacts: {'; '.join(x for x in contact_bits if x)}",
        inline_desc or "",
    ]
    body_text = "\n".join(p for p in body_parts if p and str(p).strip())
    active = str(raw.get("active") or "").strip().lower()
    listing_status = "active" if active in {"", "yes", "true", "1"} else (active or "active")
    return {
        "external_key": f"sam:{notice_id}" if notice_id else None,
        "notice_id": notice_id or None,
        "title": raw.get("title") or "Untitled",
        "solicitation_number": raw.get("solicitationNumber") or notice_id or None,
        "buyer_name": raw.get("fullParentPathName") or raw.get("department"),
        "geo_state": (str(state)[:8] if state else None),
        "geo_location": ", ".join(str(p) for p in (city, state) if p) or None,
        "deadline_at": due.isoformat() if due else None,
        "posted_at": str(posted) if posted else None,
        "official_url": raw.get("uiLink") or raw.get("additionalInfoLink"),
        "source_key": SOURCE_KEY,
        "set_aside": raw.get("typeOfSetAsideDescription") or raw.get("typeOfSetAside"),
        "product_category": raw.get("naicsCode") or raw.get("naics"),
        "procurement_type": raw.get("type") or raw.get("baseType"),
        "documents_available": "yes" if doc_urls else "unknown",
        "document_urls": doc_urls,
        "description_url": desc_url,
        "description_text": inline_desc,
        "body_text": body_text,
        "summary": (inline_desc or body_text)[:2000] if (inline_desc or body_text) else None,
        "listing_status": listing_status,
        "estimated_value_unknown": True,
        "evidence": {
            "sam_notice_id": notice_id,
            "sam_raw_keys": sorted(raw.keys())[:40],
            "resource_link_count": len(doc_urls),
            "has_inline_description": bool(inline_desc),
            "description_url": desc_url,
            "classification_code": raw.get("classificationCode"),
            "organization_type": raw.get("organizationType"),
        },
    }


def _html_description_to_text(raw: str) -> str:
    """Strip SAM noticedesc HTML to plain text for quantity/identity extractors."""
    import re
    from html import unescape

    s = str(raw or "")
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</p\s*>", "\n", s)
    s = re.sub(r"(?i)</div\s*>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = unescape(s)
    s = re.sub(r"[ \t\f\v]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def notice_description_url(notice_id: str) -> str:
    """Canonical free-form SAM synopsis endpoint (1 search credit when fetched)."""
    return f"https://api.sam.gov/prod/opportunities/v1/noticedesc?noticeid={notice_id}"


def fetch_notice_description(notice_id: str, description_url: str | None = None) -> dict[str, Any]:
    """Fetch notice description/synopsis text. Costs 1 search credit. Persist before use.

    Prefer the v1 ``noticedesc`` endpoint — v2 ``/opportunities/{id}`` often 404s
    and does not return the synopsis HTML that carries firm qty for DLA/CG notices.

    Uses curl with a hard ``--max-time`` — plain httpx regularly stalls 60–190s on
    this endpoint and looks like a hung job.
    """
    import shutil
    import subprocess
    import sys

    if not budget.sam_live_authorized():
        raise SamUnauthorized("SAM.gov not authorized for description fetch.")
    from m3.research import sam_http_telemetry as telem

    if telem.backoff_remaining_seconds(telem.TRAFFIC_KEYED) > 0:
        telem.wait_if_backing_off(telem.TRAFFIC_KEYED)
    ceiling = budget.search_daily_budget()
    if not budget.can_spend(budget.KIND_SEARCH, 1, ceiling=ceiling):
        raise SamBudgetExhausted(
            f"keyed_search_ceiling_reached "
            f"({budget.used_today(budget.KIND_SEARCH)}/{ceiling}) — "
            f"internal allotment, not proven GSA daily exhaustion"
        )
    api_key = budget.sam_api_key()
    url = (description_url or "").strip()
    # Reject known-bad default; always fall back to noticedesc.
    if (
        not url
        or "/opportunities/v2/opportunities/" in url
        or url.rstrip("/").endswith(f"/opportunities/{notice_id}")
    ):
        url = notice_description_url(notice_id)
    # Local reuse — never re-buy
    cache = _keep_dir().parent / "descriptions" / f"{notice_id}.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.exists():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            text = str(cached.get("text") or "").strip()
            if text:
                return {"ok": True, "text": text, "reused": True, "store": str(cache)}
        except Exception:
            pass

    raw_text = ""
    status_code = 0
    body: Any = {}
    _desc_headers: dict[str, str] = {}
    curl = "curl.exe" if sys.platform.startswith("win") else "curl"
    if shutil.which(curl):
        from m3.research.http_util import temp_path

        tmp = temp_path("m3_noticedesc_")
        try:
            # Keep noticeid in --data-urlencode (not only embedded in URL) so
            # curl -G builds a clean query string; httpx was returning 400s.
            base = url.split("?", 1)[0]
            cmd = [
                curl,
                "-sS",
                "-G",
                base,
                "--data-urlencode",
                f"noticeid={notice_id}",
                "--data-urlencode",
                f"api_key={api_key}",
                "--max-time",
                "25",
                "-o",
                str(tmp),
                "-w",
                "%{http_code}",
            ]
            proc = subprocess.run(cmd, capture_output=True, timeout=32)
            try:
                status_code = int((proc.stdout or b"").decode("utf-8", errors="replace").strip() or "0")
            except ValueError:
                status_code = 0
            raw_text = tmp.read_text(encoding="utf-8", errors="replace") if tmp.exists() else ""
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
    else:
        with httpx.Client(timeout=25.0) as client:
            resp = client.get(
                url.split("?", 1)[0],
                params={"noticeid": notice_id, "api_key": api_key},
            )
            status_code = int(resp.status_code)
            raw_text = resp.text
            _desc_headers = {k: v for k, v in resp.headers.items()}

    budget.record_spend(
        budget.KIND_SEARCH,
        1,
        meta={
            "endpoint": "noticedesc",
            "notice_id": notice_id,
            "status": status_code,
            "traffic": "keyed",
            "via": "curl" if shutil.which(curl) else "httpx",
        },
    )
    try:
        body = json.loads(raw_text) if raw_text else {}
    except Exception:
        body = {"raw_text": raw_text[:8000]}
    telem.record_http_event(
        traffic=telem.TRAFFIC_KEYED,
        endpoint=url.split("?", 1)[0],
        status_code=status_code,
        headers=_desc_headers,
        body_prefix=raw_text[:240] if status_code >= 400 else None,
        meta={"endpoint": "noticedesc", "notice_id": notice_id},
    )
    if status_code == 429:
        telem.note_http_429(
            telem.TRAFFIC_KEYED,
            endpoint=url.split("?", 1)[0],
            headers=_desc_headers,
            body_prefix=raw_text[:400],
            meta={"endpoint": "noticedesc", "notice_id": notice_id},
        )
    try:
        persist_sam_response(
            params={"api_key": "***", "notice_id": notice_id, "url": url},
            status_code=status_code,
            body=body,
            raw_text=raw_text,
            headers=_desc_headers,
            endpoint=url.split("?", 1)[0],
        )
    except Exception as exc:
        raise RuntimeError(f"SAM description persist failed — hard stop: {exc}") from exc
    if status_code >= 400:
        return {"ok": False, "text": "", "status_code": status_code}

    text = ""
    if isinstance(body, dict):
        for key in ("description", "body", "text", "opportunityDescription", "synopsis"):
            val = body.get(key)
            if isinstance(val, str) and val.strip():
                text = val.strip()
                break
            if isinstance(val, dict):
                inner = val.get("description") or val.get("text")
                if isinstance(inner, str) and inner.strip():
                    text = inner.strip()
                    break
        if not text and isinstance(body.get("raw_text"), str):
            text = body["raw_text"]
    elif isinstance(body, str):
        text = body
    if text and ("<" in text and ">" in text):
        text = _html_description_to_text(text)
    cache.write_text(
        json.dumps(
            {
                "notice_id": notice_id,
                "url": url.split("api_key")[0],
                "retrieved_at": datetime.now(timezone.utc).isoformat(),
                "text": text,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return {"ok": bool(text), "text": text, "reused": False, "store": str(cache)}


def search_sam_gov_adapter(
    source: dict[str, Any] | None = None,
    *,
    limit: int | None = None,
    fetch_detail_docs: bool = True,
) -> dict[str, Any]:
    """Free-pipeline step1 adapter — max rows from one budgeted search when possible."""
    _ = source, fetch_detail_docs
    lim = 1000 if limit is None else max(1, min(int(limit), 1000))
    result = search_opportunities(limit=lim, offset=0)
    return {
        "ok": bool(result.get("ok")),
        "items": result.get("items") or [],
        "rows_examined": result.get("raw_count") or result.get("count") or 0,
        "stats": {
            "total_records": result.get("total_records"),
            "store_path": result.get("store_path"),
            "budget": result.get("budget"),
        },
        "errors": [],
    }


def search_opportunities(
    *,
    posted_from: date | None = None,
    posted_to: date | None = None,
    naics_code: str | None = None,
    limit: int = 100,
    offset: int = 0,
    title: str | None = None,
    state: str | None = None,
    ptype: str | None = None,
    solnum: str | None = None,
    active: str | None = "yes",
    keyed_bucket: str = "discovery",
) -> dict[str, Any]:
    """One budgeted Opportunities v2 search. Persists raw body before return.

    ``active`` defaults to ``\"yes\"`` for discovery. Historical quantity hunts
    may pass ``\"no\"`` (closed notices still inside the posted window) or
    ``None`` to omit the filter when the API accepts it.
    ``keyed_bucket`` allocates against dynamic discovery/historical/reserve shares.
    """
    if not budget.sam_live_authorized():
        raise SamUnauthorized(
            "SAM.gov not authorized. Set SAM_FEDERAL_DISCOVERY_ENABLED=1 and SAM_GOV_API_KEY."
        )
    from m3.research import sam_http_telemetry as telem
    from m3.research.sam_keyed_alloc import can_use as keyed_can_use, record_use as keyed_record_use

    if telem.backoff_remaining_seconds(telem.TRAFFIC_KEYED) > 0:
        telem.wait_if_backing_off(telem.TRAFFIC_KEYED)
    ceiling = budget.search_daily_budget()
    if not budget.can_spend(budget.KIND_SEARCH, 1, ceiling=ceiling):
        raise SamBudgetExhausted(
            f"keyed_search_ceiling_reached for {budget.budget_day_key()} "
            f"({budget.used_today(budget.KIND_SEARCH)}/{ceiling}) — "
            f"internal allotment, not proven GSA daily exhaustion"
        )
    if not keyed_can_use(keyed_bucket, 1):
        raise SamBudgetExhausted(
            f"keyed_bucket_exhausted:{keyed_bucket} — dynamic allocation "
            f"preserved capacity for other buckets within the 100 ceiling"
        )

    api_key = budget.sam_api_key()
    today = datetime.now(timezone.utc).date()
    posted_to = posted_to or today
    posted_from = posted_from or (posted_to - timedelta(days=budget.federal_days_back()))
    posted_from, posted_to = clamp_posted_window(posted_from, posted_to)
    params: dict[str, Any] = {
        "api_key": api_key,
        "postedFrom": posted_from.strftime("%m/%d/%Y"),
        "postedTo": posted_to.strftime("%m/%d/%Y"),
        "limit": max(1, min(int(limit), 1000)),
        "offset": max(0, int(offset)),
        # Prefer solicitations/RFQs over forecasts/award notices when API accepts ptype
        "ptype": ptype or "o,k,p,r",
    }
    if active is not None and str(active).strip() != "":
        params["active"] = str(active).strip().lower()
    if naics_code:
        params["ncode"] = str(naics_code).strip()
    if solnum:
        params["solnum"] = str(solnum).strip()[:100]
    if title:
        params["title"] = str(title).strip()[:100]
    if state:
        params["state"] = str(state).strip()[:2].upper()

    # Re-read durable paid store first — never re-buy the same day+fingerprint
    fp = _fingerprint(params)
    reuse_path = _keep_dir() / f"{budget.budget_day_key()}_{fp}.json"
    if reuse_path.exists():
        try:
            cached = json.loads(reuse_path.read_text(encoding="utf-8"))
            # Do not reuse prior invalid date-range failures — re-query with clamp.
            cached_status = int(cached.get("status_code") or 200)
            cached_body = cached.get("body")
            err_msg = ""
            if isinstance(cached_body, dict):
                err_msg = str(
                    cached_body.get("errorMessage")
                    or cached_body.get("message")
                    or ""
                ).lower()
            bad_cache = cached_status >= 400 or "date range" in err_msg
            if not bad_cache:
                body = cached_body
                rows = body.get("opportunitiesData") if isinstance(body, dict) else None
                rows = rows if isinstance(rows, list) else []
                normalized = [normalize_sam_opportunity(r) for r in rows if isinstance(r, dict)]
                return {
                    "ok": True,
                    "count": len(normalized),
                    "total_records": (body.get("totalRecords") if isinstance(body, dict) else None),
                    "items": normalized,
                    "raw_count": len(rows),
                    "store_path": str(reuse_path),
                    "reused": True,
                    "budget": budget.search_snapshot(),
                }
        except Exception:
            pass

    with httpx.Client(timeout=60.0) as client:
        resp = client.get(SAM_SEARCH_URL, params=params)
        raw_text = resp.text
        resp_headers = {k: v for k, v in resp.headers.items()}
        try:
            body = resp.json()
        except Exception:
            body = {"raw_text": raw_text[:5000]}
        # Count against budget even on errors (do not treat failures as free)
        budget.record_spend(
            budget.KIND_SEARCH,
            1,
            meta={
                "status": resp.status_code,
                "naics": naics_code,
                "offset": offset,
                "traffic": "keyed",
                "endpoint": "v2/search",
                "keyed_bucket": keyed_bucket,
            },
        )
        try:
            keyed_record_use(
                keyed_bucket,
                1,
                meta={"status": resp.status_code, "offset": offset, "solnum": solnum},
            )
        except Exception:
            pass
        telem.record_http_event(
            traffic=telem.TRAFFIC_KEYED,
            endpoint=SAM_SEARCH_URL,
            status_code=int(resp.status_code),
            headers=resp_headers,
            body_prefix=raw_text[:240] if resp.status_code >= 400 else None,
            meta={"naics": naics_code, "offset": offset, "solnum": solnum},
        )
        if resp.status_code == 429:
            telem.note_http_429(
                telem.TRAFFIC_KEYED,
                endpoint=SAM_SEARCH_URL,
                headers=resp_headers,
                body_prefix=raw_text[:400],
                meta={"naics": naics_code, "offset": offset},
            )
        try:
            store_path = persist_sam_response(
                params=params,
                status_code=resp.status_code,
                body=body,
                raw_text=raw_text,
                headers=resp_headers,
                endpoint=SAM_SEARCH_URL,
            )
        except Exception as exc:
            raise RuntimeError(f"SAM paid response persist failed — hard stop: {exc}") from exc
        if resp.status_code == 429:
            raise SamConfigError(
                "SAM.gov HTTP 429 (keyed) — rate limited; backoff armed; "
                "not claimed as daily GSA exhaustion without quota headers"
            )
        if resp.status_code >= 400:
            err_detail = ""
            if isinstance(body, dict):
                err_detail = str(body.get("errorMessage") or body.get("message") or "")[:160]
            raise SamConfigError(
                f"SAM.gov HTTP {resp.status_code}"
                + (f": {err_detail}" if err_detail else "")
            )

    rows = body.get("opportunitiesData") if isinstance(body, dict) else None
    rows = rows if isinstance(rows, list) else []
    normalized = [normalize_sam_opportunity(r) for r in rows if isinstance(r, dict)]
    return {
        "ok": True,
        "count": len(normalized),
        "total_records": (body.get("totalRecords") if isinstance(body, dict) else None),
        "items": normalized,
        "raw_count": len(rows),
        "store_path": str(store_path),
        "budget": budget.search_snapshot(),
    }


def find_notice_by_solicitation_number(
    solicitation_number: str,
    *,
    award_date: Any = None,
) -> dict[str, Any]:
    """Locate the ORIGINAL notice for a solicitation number (historical qty hunt).

    SAM Opportunities v2 caps the posted window at ~1 year. Closed notices in
    that window are queried with ``active=no`` after ``active=yes``. Older
    awards outside the window are stamped ``outside_api_window`` — that is a
    real public-API limit, not “not researched.” Archived files live in SAM
    Data Services, not this API. Search calls stay budgeted + persisted.
    """
    sol = re.sub(r"[^A-Za-z0-9_-]+", "_", str(solicitation_number or "").strip())[:120]
    if not sol:
        return {"ok": False, "found": False, "error": "missing_solicitation_number"}

    end: date | None = None
    if award_date:
        if isinstance(award_date, datetime):
            end = award_date.date()
        elif isinstance(award_date, date):
            end = award_date
        else:
            for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
                try:
                    end = datetime.strptime(str(award_date)[:10], fmt).date()
                    break
                except Exception:
                    continue
            if end is None:
                try:
                    end = datetime.fromisoformat(str(award_date).replace("Z", "+00:00")).date()
                except Exception:
                    end = None
    end = end or datetime.now(timezone.utc).date()
    start = end - timedelta(days=364)
    today = datetime.now(timezone.utc).date()
    # Opportunities v2 cannot retrieve notices whose posted window is entirely
    # older than ~1 year from today.
    if end < (today - timedelta(days=370)):
        return {
            "ok": True,
            "found": False,
            "error": "outside_api_window",
            "solicitation_number": solicitation_number,
            "window": {"posted_from": start.isoformat(), "posted_to": end.isoformat()},
            "note": (
                "SAM Opportunities v2 search cannot retrieve notices outside its "
                "~1 year posted window. Quantity must come from award text, "
                "attachments already kept, or Data Services — not this API."
            ),
        }

    result: dict[str, Any] = {
        "ok": True,
        "found": False,
        "solicitation_number": solicitation_number,
        "window": {"posted_from": start.isoformat(), "posted_to": end.isoformat()},
        "active_tried": [],
    }
    # Historical awards are almost always closed. One inactive search first;
    # fall back to active only when the award window reaches "today" (still open).
    active_flags = ("no",) if end < today else ("no", "yes")
    for active_flag in active_flags:
        try:
            res = search_opportunities(
                posted_from=start,
                posted_to=min(end, today),
                limit=10,
                solnum=str(solicitation_number).strip(),
                ptype="o,k,a",
                active=active_flag,
                keyed_bucket="historical",
            )
            result["active_tried"].append(active_flag)
            items = res.get("items") or []
            if items:
                item = items[0]
                result.update(
                    {
                        "found": True,
                        "notice": item,
                        "notice_id": item.get("notice_id"),
                        "description_text": item.get("description_text"),
                        "description_url": item.get("description_url"),
                        "official_url": item.get("official_url"),
                        "active": active_flag,
                    }
                )
                return result
        except (SamBudgetExhausted, SamUnauthorized, SamConfigError) as exc:
            return {
                "ok": False,
                "found": False,
                "error": f"{type(exc).__name__}:{exc}",
                "solicitation_number": solicitation_number,
                "active_tried": result.get("active_tried") or [],
            }
    return result


def default_naics_codes() -> list[str]:
    """Product-first NAICS for SAM discovery / scheduler.

    Legacy facilities/janitorial-only env lists are replaced by the canonical
    tangible-product set (`m3.research.product_discovery_config`).
    """
    from m3.research.product_discovery_config import product_naics_from_env_or_default

    return product_naics_from_env_or_default()
