"""Contract-driven supplier lookup across catalogs, APIs, and public sites.

A supplier website is a research source when it exposes a public search, a
public product feed, or a downloadable price file. Login walls are recorded
with the action that unblocks them. This module does not submit credentials,
does not bypass access controls, and does not require a person to paste each
product URL first.
"""

from __future__ import annotations

import re
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

from m3.research.package import _looks_like_login_html

FetchText = Callable[[str], tuple[int, str, str]]

_PRICE = re.compile(r"\$\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})|[0-9]+\.[0-9]{2})")
_JSON_LD_PRICE = re.compile(
    r'(?i)"price"\s*:\s*"?(?P<price>[0-9]+(?:\.[0-9]{2})?)"?'
)
_SEARCH_FORM = re.compile(
    r'(?is)<form[^>]*action=["\'](?P<action>[^"\']+)["\'][^>]*>'
    r'(?P<body>.*?)</form>'
)
_QUERY_INPUT = re.compile(
    r'(?i)name=["\'](?P<name>q|query|search|keyword|keywords|searchterm|k)["\']'
)
_FILE_LINK = re.compile(
    r'(?is)<a[^>]+href=["\'](?P<href>[^"\']+\.(?:csv|xlsx|xls|pdf))["\'][^>]*>'
    r'(?P<label>.*?)</a>'
)
_ROBOTS_DISALLOW = re.compile(r"(?im)^Disallow:\s*(?P<path>\S+)")


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _robots_blocks(robots_body: str, path: str) -> bool:
    for match in _ROBOTS_DISALLOW.finditer(robots_body or ""):
        rule = match.group("path")
        if rule == "/":
            return True
        if path.startswith(rule):
            return True
    return False


def _public_search_url(page_url: str, html: str) -> str | None:
    for form in _SEARCH_FORM.finditer(html or ""):
        action = form.group("action") or ""
        body = form.group("body") or ""
        if "post" in form.group(0)[:180].lower() and "method" in form.group(0)[:180].lower():
            if re.search(r"(?i)method=[\"']post", form.group(0)[:180]):
                continue
        field = _QUERY_INPUT.search(body)
        if not field:
            continue
        target = urljoin(page_url, action)
        if urlparse(target).scheme != "https":
            continue
        join = "&" if "?" in target else "?"
        return f"{target}{join}{field.group('name')}="
    return None


def _catalog_files(page_url: str, html: str) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for match in _FILE_LINK.finditer(html or ""):
        label = re.sub(r"<[^>]+>", " ", match.group("label") or "")
        blob = f"{label} {match.group('href')}".lower()
        if not any(word in blob for word in ("price", "catalog", "pricelist", "line card")):
            continue
        href = urljoin(page_url, match.group("href"))
        if urlparse(href).scheme != "https":
            continue
        found.append({"url": href, "label": " ".join(label.split())[:160]})
    return found[:3]


def _prices_for_query(html: str, query: str) -> list[dict[str, str]]:
    """Return dollar amounts only when they sit near the queried part number.

    A search-results page often contains many unrelated list prices. Matching
    the query anywhere in the HTML and then taking the first page dollars is
    not a product match. Exact alphanumeric MPNs in a tight window are
    preliminary public/list evidence, not a firm quote.
    """
    blob = html or ""
    token = (query or "").strip()
    if not token or token.lower() not in blob.lower():
        return []
    # Description-only queries need a tighter window than exact MPNs.
    is_mpn = bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-/.]{2,40}", token)) and any(
        ch.isdigit() for ch in token
    )
    pad = 80 if is_mpn else 40
    found: list[dict[str, str]] = []
    seen_p: set[str] = set()
    for match in re.finditer(re.escape(token), blob, flags=re.IGNORECASE):
        start = max(0, match.start() - pad)
        end = min(len(blob), match.end() + pad + 40)
        window = blob[start:end]
        # Require the token and a price with little intervening noise.
        for price in _PRICE.findall(window)[:2] + _JSON_LD_PRICE.findall(window)[:2]:
            if price in seen_p:
                continue
            seen_p.add(price)
            found.append(
                {
                    "unit_price": price.replace(",", ""),
                    "match_class": "exact_mpn_window" if is_mpn else "description_window",
                    "pricing_tier": "public_list_or_retail",
                }
            )
        if len(found) >= 3:
            break
    return found[:3]


# Public search endpoints when the homepage has no discoverable GET form.
_KNOWN_PUBLIC_SEARCH = (
    ("grainger.com", "https://www.grainger.com/search?searchQuery="),
    ("globalindustrial.com", "https://www.globalindustrial.com/search?q="),
    ("wynndepot.com", "https://www.wynndepot.com/search?q="),
)


def _known_search_url(page_url: str) -> str | None:
    host = _host(page_url)
    for needle, template in _KNOWN_PUBLIC_SEARCH:
        if needle in host:
            return template
    return None


def _endpoint(supplier: Any) -> str:
    return str(getattr(supplier, "catalog_url", None) or getattr(supplier, "website", None) or "").strip()


def _supplier_name(supplier: Any) -> str:
    return str(getattr(supplier, "name", None) or "supplier")


def _relationship_lane(supplier: Any) -> str:
    rel = str(getattr(supplier, "relationship_status", "") or "lead").lower()
    if rel in {"active", "established", "approved", "preferred", "authorized"}:
        return "established_relationship"
    if getattr(supplier, "api_enabled", False) or str(getattr(supplier, "catalog_url", "") or "").strip():
        return "research_channel"
    return "potential_supplier"


def search_suppliers_for_lines(
    *,
    lines: list[dict[str, Any]],
    suppliers: list[Any],
    fetch_text: FetchText | None = None,
    catalog_lookup: Callable[[str], list[Any]] | None = None,
    api_lookup: Callable[[Any, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Search every supplier for the solicitation's parts.

    ``catalog_lookup`` and ``api_lookup`` are the existing catalog and live
    API adapters. ``fetch_text`` performs one public GET. Missing callables
    record the source as not available rather than as a completed price search.
    """
    queries: list[dict[str, str]] = []
    seen_q: set[str] = set()
    for line in lines or []:
        if not isinstance(line, dict):
            continue
        mpn = str(line.get("mpn") or "").strip()
        desc = str(line.get("description") or "").strip()
        key = (mpn or desc).lower()
        if not key or key in seen_q:
            continue
        seen_q.add(key)
        queries.append({"mpn": mpn, "description": desc})

    hits: list[dict[str, Any]] = []
    attempted: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []

    if catalog_lookup:
        for query in queries[:3]:
            if not query["mpn"]:
                continue
            rows = list(catalog_lookup(query["mpn"]) or [])
            attempted.append(
                {"supplier": "all_imported_catalogs", "method": "imported_catalog", "query": query["mpn"], "found": bool(rows)}
            )
            for row in rows[:8]:
                price = getattr(row, "published_price", None)
                supplier_name = "catalog"
                if isinstance(row, dict):
                    price = row.get("published_price")
                    supplier_name = str(row.get("supplier") or supplier_name)
                else:
                    supplier_name = str(getattr(row, "supplier_name", None) or supplier_name)
                if price in (None, ""):
                    continue
                hits.append(
                    {
                        "supplier": supplier_name,
                        "query": query["mpn"],
                        "unit_price": price,
                        "source": "imported_catalog",
                        "pricing_tier": "published_distributor",
                        "match_class": "exact_mpn",
                        "firm_quote": False,
                        "stock": getattr(row, "availability", None) if not isinstance(row, dict) else row.get("availability"),
                    }
                )

    for supplier in suppliers or []:
        name = _supplier_name(supplier)
        sid = str(getattr(supplier, "id", "") or "")
        for query in queries[:3]:
            if api_lookup and query["mpn"]:
                try:
                    api_hit = api_lookup(supplier, query["mpn"]) or {}
                except Exception as exc:  # noqa: BLE001
                    api_hit = {"ok": False, "error": type(exc).__name__}
                attempted.append(
                    {
                        "supplier": name,
                        "method": "supplier_api",
                        "query": query["mpn"],
                        "found": bool(api_hit.get("ok") and api_hit.get("unit_price") not in (None, "")),
                    }
                )
                if api_hit.get("ok") and api_hit.get("unit_price") not in (None, ""):
                    hits.append(
                        {
                            "supplier": name,
                            "supplier_id": sid,
                            "query": query["mpn"],
                            "unit_price": api_hit.get("unit_price"),
                            "stock": api_hit.get("availability"),
                            "lead_time": api_hit.get("lead_time"),
                            "source": api_hit.get("source") or "supplier_api",
                            "pricing_tier": "account_supplier_api",
                            "match_class": "exact_mpn",
                            "relationship_lane": _relationship_lane(supplier),
                            "firm_quote": False,
                        }
                    )

        url = _endpoint(supplier)
        if not url:
            blockers.append(
                {
                    "supplier": name,
                    "outcome": "no_public_endpoint",
                    "retry": False,
                    "action": (
                        f"Add a public catalog URL, an API key, or a price-list upload for {name}. "
                        "There is no website on the supplier record to search."
                    ),
                }
            )
            continue
        if getattr(supplier, "catalog_login_required", False):
            blockers.append(
                {
                    "supplier": name,
                    "url": url,
                    "outcome": "authentication_required",
                    "retry": False,
                    "action": (
                        f"{name} catalog requires a login. Upload a price file or store API credentials. "
                        "Automated login is not attempted."
                    ),
                }
            )
            continue
        if fetch_text is None:
            blockers.append(
                {
                    "supplier": name,
                    "url": url,
                    "outcome": "fetch_unavailable",
                    "retry": False,
                    "action": f"Public page for {name} was not fetched in this run.",
                }
            )
            continue
        if not url.lower().startswith("https://"):
            blockers.append(
                {
                    "supplier": name,
                    "url": url,
                    "outcome": "unsupported_url",
                    "retry": False,
                    "action": f"{name} URL is not HTTPS. Replace it with the public https catalog or upload a price file.",
                }
            )
            continue

        origin = f"https://{_host(url)}"
        lane = _relationship_lane(supplier)
        try:
            robots_status, _, robots = fetch_text(origin + "/robots.txt")
        except Exception:  # noqa: BLE001
            robots_status, robots = 0, ""
        known_search = _known_search_url(url)
        path = urlparse(url).path or "/"
        homepage_blocked = robots_status == 200 and _robots_blocks(robots, path)
        search_blocked = False
        if known_search and robots_status == 200:
            search_blocked = _robots_blocks(robots, urlparse(known_search).path or "/")
        if homepage_blocked and (not known_search or search_blocked):
            blockers.append(
                {
                    "supplier": name,
                    "url": url,
                    "outcome": "robots_disallow",
                    "relationship_lane": lane,
                    "retry": False,
                    "action": (
                        f"{name} robots.txt disallows automated reads of this path. "
                        "Upload a price file or use an official API."
                    ),
                }
            )
            continue

        status, final, html = 0, url, ""
        if not homepage_blocked:
            try:
                status, final, html = fetch_text(url)
            except Exception as exc:  # noqa: BLE001
                blockers.append(
                    {
                        "supplier": name,
                        "url": url,
                        "outcome": "fetch_failed",
                        "relationship_lane": lane,
                        "retry": False,
                        "action": f"Could not read {name} ({type(exc).__name__}). Upload a price file or retry later.",
                    }
                )
                continue
            attempted.append(
                {
                    "supplier": name,
                    "method": "public_page",
                    "query": url,
                    "found": status == 200,
                    "relationship_lane": lane,
                }
            )
            if status in {401, 403} or _looks_like_login_html(
                (html or "").encode("utf-8", errors="ignore"), "text/html"
            ):
                blockers.append(
                    {
                        "supplier": name,
                        "url": final or url,
                        "outcome": "authentication_required",
                        "relationship_lane": lane,
                        "retry": False,
                        "action": (
                            f"{name} returned a login wall (HTTP {status}). "
                            "Upload a price file or store API credentials. Automated login is not attempted."
                        ),
                    }
                )
                continue
            if status in {400, 404, 410}:
                blockers.append(
                    {
                        "supplier": name,
                        "url": url,
                        "outcome": "invalid_url",
                        "relationship_lane": lane,
                        "retry": False,
                        "action": f"{name} URL returned HTTP {status}. Correct the catalog URL. Do not request it again.",
                    }
                )
                continue

        search = _public_search_url(final or url, html or "") if html else None
        search = search or (known_search if not search_blocked else None)
        files = _catalog_files(final or url, html or "") if html else []
        if search:
            from urllib.parse import quote_plus

            for query in queries[:3]:
                token = query["mpn"] or query["description"]
                search_path = urlparse(search).path or "/"
                if robots_status == 200 and _robots_blocks(robots, search_path):
                    blockers.append(
                        {
                            "supplier": name,
                            "outcome": "robots_disallow",
                            "relationship_lane": lane,
                            "retry": False,
                            "action": f"{name} robots.txt disallows the public search path.",
                        }
                    )
                    break
                target = search + quote_plus(token)
                try:
                    s_status, _, body = fetch_text(target)
                except Exception as exc:  # noqa: BLE001
                    attempted.append(
                        {
                            "supplier": name,
                            "method": "public_search",
                            "query": token,
                            "found": False,
                            "error": type(exc).__name__,
                            "relationship_lane": lane,
                        }
                    )
                    continue
                prices = _prices_for_query(body or "", token) if s_status == 200 else []
                attempted.append(
                    {
                        "supplier": name,
                        "method": "public_search",
                        "query": token,
                        "found": bool(prices),
                        "relationship_lane": lane,
                        "product_match": bool(prices),
                    }
                )
                for price in prices:
                    hits.append(
                        {
                            "supplier": name,
                            "supplier_id": sid,
                            "query": token,
                            "unit_price": price["unit_price"],
                            "source": "public_search",
                            "pricing_tier": price.get("pricing_tier") or "public_list_or_retail",
                            "match_class": price.get("match_class"),
                            "relationship_lane": lane,
                            "firm_quote": False,
                            "url": target,
                        }
                    )
        elif files:
            blockers.append(
                {
                    "supplier": name,
                    "outcome": "downloadable_catalog",
                    "catalog_urls": files,
                    "relationship_lane": lane,
                    "retry": False,
                    "action": (
                        f"{name} publishes a price file. Download that file from the supplier record "
                        "and upload it as a catalog so part numbers can be matched. "
                        "A product URL does not have to be pasted first."
                    ),
                }
            )
            attempted.append(
                {
                    "supplier": name,
                    "method": "downloadable_catalog",
                    "query": files[0]["url"],
                    "found": False,
                    "relationship_lane": lane,
                }
            )
        else:
            found_on_page = False
            for query in queries[:3]:
                token = query["mpn"] or query["description"]
                page_prices = _prices_for_query(html or "", token)
                found_on_page = found_on_page or bool(page_prices)
                attempted.append(
                    {
                        "supplier": name,
                        "method": "public_page_text",
                        "query": token,
                        "found": bool(page_prices),
                        "relationship_lane": lane,
                        "product_match": bool(page_prices),
                    }
                )
                for price in page_prices:
                    hits.append(
                        {
                            "supplier": name,
                            "supplier_id": sid,
                            "query": token,
                            "unit_price": price["unit_price"],
                            "source": "public_page",
                            "pricing_tier": price.get("pricing_tier") or "public_list_or_retail",
                            "match_class": price.get("match_class"),
                            "relationship_lane": lane,
                            "firm_quote": False,
                            "url": final or url,
                        }
                    )
            if not found_on_page:
                blockers.append(
                    {
                        "supplier": name,
                        "url": final or url,
                        "outcome": "no_public_product_search",
                        "relationship_lane": lane,
                        "retry": False,
                        "action": (
                            f"{name}'s public page has no product search, feed, or price file. "
                            "Upload a price list or add an official API. Do not paste individual product URLs."
                        ),
                    }
                )

    priced = [h for h in hits if h.get("unit_price") not in (None, "")]
    return {
        "queries": queries,
        "hits": priced,
        "prices_found": len(priced),
        "attempted": attempted,
        "attempted_count": len(attempted),
        "blockers": blockers,
        "prices_are_list_or_published": True,
        "firm_quote": False,
        "note": (
            "Published and API prices are sourcing evidence, not a firm supplier quote. "
            "An attempted search with no price is not a completed price."
        ),
    }
