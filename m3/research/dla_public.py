"""Public DLA DIBBS RFQ index — no vendor login, no bidding.

Official daily fixed-width files are published under DIBBS Downloads/RFQ/Archive.
Every host presents a DoD warning/consent banner before content; we accept that
banner only, never authenticate as a vendor, never submit quotes.

Activation: source key ``dla_dibbs_public_rfq`` must be owner-approved with
``live_acquisition=True`` in the allowlist before production pulls run.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from m3.config import get_settings

SOURCE_KEY = "dla_dibbs_public_rfq"
DIBBS_HOST = "https://www.dibbs.bsm.dla.mil"
# Documented public archive path pattern (post date = previous business day typical)
RFQ_INDEX_URL = DIBBS_HOST + "/Downloads/RFQ/Archive/in{yymmdd}.txt"
RFQ_PDF_BASE = DIBBS_HOST + "/RFQ/PDF/"

# Fixed-width layout derived from public DIBBS RFQ file documentation /
# community parsers. Verified against fixtures; live layout should be
# re-checked when owner activates (consent + sample day file).
# Positions are 0-based half-open [start, end).
RFQ_INDEX_FIELDS: list[tuple[str, int, int]] = [
    ("solicitation_number", 0, 13),
    ("nsn_or_part", 13, 32),
    ("purchase_request", 32, 49),
    ("return_by", 49, 57),
    ("pdf_name", 57, 82),
    ("quantity", 82, 93),
    ("unit", 93, 98),
    ("nomenclature", 98, 158),
    ("buyer_code", 158, 166),
    ("amsc", 166, 170),
    ("set_aside", 170, 178),
]


class DlaPublicConfigError(RuntimeError):
    pass


class DlaPublicNotActivated(RuntimeError):
    pass


def _keep_dir() -> Path:
    p = get_settings().data_root() / "dla_keep" / "rfq_index"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.mkdir(parents=True, exist_ok=True)
    return p


def live_acquisition_allowed() -> bool:
    from m3.research.source_allowlist import can_execute_live_acquisition

    return can_execute_live_acquisition(SOURCE_KEY)


def accept_dod_consent(client: httpx.Client, *, base_url: str = DIBBS_HOST) -> dict[str, Any]:
    """POST the public DoD warning/consent OK — not a login."""
    # Common WebForms consent patterns used on DIBBS hosts
    candidates = [
        (f"{base_url}/", {"btnOK": "OK"}),
        (f"{base_url}/", {"ctl00$ContentPlaceHolder1$btnOK": "OK"}),
        (f"{base_url}/default.aspx", {"btnAgree": "I Agree"}),
    ]
    last_status = None
    for url, data in candidates:
        try:
            resp = client.post(url, data=data, follow_redirects=True, timeout=30.0)
            last_status = resp.status_code
            if resp.status_code < 500:
                return {"ok": True, "status_code": resp.status_code, "url": str(resp.url)}
        except Exception as exc:  # noqa: BLE001
            last_status = f"{type(exc).__name__}:{exc}"
    return {"ok": False, "status_code": last_status, "url": base_url}


def index_url_for_day(day: date) -> str:
    return RFQ_INDEX_URL.format(yymmdd=day.strftime("%y%m%d"))


def parse_rfq_index_line(line: str) -> dict[str, Any] | None:
    raw = line.rstrip("\r\n")
    if not raw.strip() or raw.startswith("#"):
        return None
    # Pad short lines so slices stay safe
    if len(raw) < 170:
        raw = raw.ljust(178)
    fields = {name: raw[a:b].strip() for name, a, b in RFQ_INDEX_FIELDS}
    sol = fields.get("solicitation_number") or ""
    if len(sol) < 5:
        return None
    return fields


def parse_rfq_index_text(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        parsed = parse_rfq_index_line(line)
        if parsed:
            rows.append(parsed)
    return rows


def _parse_return_by(raw: str) -> str | None:
    s = (raw or "").strip()
    if not s:
        return None
    for fmt in ("%m%d%Y", "%Y%m%d", "%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:10] if fmt.startswith("%Y-%m") else s[:8], fmt).date().isoformat()
        except ValueError:
            continue
    return None


def normalize_dla_rfq_row(row: dict[str, Any], *, post_date: date | None = None) -> dict[str, Any]:
    sol = str(row.get("solicitation_number") or "").strip()
    nsn = str(row.get("nsn_or_part") or "").strip()
    qty = str(row.get("quantity") or "").strip()
    unit = str(row.get("unit") or "").strip()
    name = str(row.get("nomenclature") or "").strip()
    pdf = str(row.get("pdf_name") or "").strip()
    due = _parse_return_by(str(row.get("return_by") or ""))
    pdf_url = f"{RFQ_PDF_BASE}{pdf}" if pdf else None
    set_aside = str(row.get("set_aside") or "").strip() or None
    return {
        "external_key": f"dla:{sol}:{row.get('purchase_request') or nsn}",
        "notice_id": sol,
        "title": name or f"DLA RFQ {sol}",
        "solicitation_number": sol,
        "buyer_name": f"DLA buyer {row.get('buyer_code') or ''}".strip(),
        "geo_state": None,
        "deadline_at": f"{due}T23:59:59+00:00" if due else None,
        "official_url": pdf_url,
        "source_key": SOURCE_KEY,
        "set_aside": set_aside,
        "product_category": nsn[:4] if nsn else None,
        "procurement_type": "RFQ",
        "documents_available": "yes" if pdf_url else "unknown",
        "document_urls": [pdf_url] if pdf_url else [],
        "quantity": f"{qty} {unit}".strip() if qty else None,
        "nsn": nsn or None,
        "listing_status": "active",
        "estimated_value_unknown": True,
        "body_text": (
            f"DLA RFQ {sol}\nNSN/Part: {nsn}\nQty: {qty} {unit}\n"
            f"Nomenclature: {name}\nSet-aside: {set_aside or 'unknown'}\n"
            f"Return by: {due or 'unknown'}\nPosted index day: {post_date}"
        ),
        "evidence": {
            "dla_public_index": True,
            "purchase_request": row.get("purchase_request"),
            "buyer_code": row.get("buyer_code"),
            "amsc": row.get("amsc"),
            "pdf_name": pdf,
            "post_date": post_date.isoformat() if post_date else None,
            "raw": row,
        },
    }


def fetch_rfq_index_day(
    day: date,
    *,
    require_activation: bool = True,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Download and parse one public RFQ index day. Persist bytes before use."""
    if require_activation and not live_acquisition_allowed():
        raise DlaPublicNotActivated(
            f"{SOURCE_KEY} not activated on owner allowlist (live_acquisition)."
        )

    url = index_url_for_day(day)
    own_client = client is None
    http = client or httpx.Client(timeout=60.0, follow_redirects=True)
    try:
        consent = accept_dod_consent(http)
        resp = http.get(url)
        text = resp.text if resp.status_code < 400 else ""
        # Durable keep before parse
        store = _keep_dir() / f"in{day.strftime('%y%m%d')}.txt"
        store.write_text(text or f"# HTTP {resp.status_code} empty\n", encoding="utf-8", errors="replace")
        meta = {
            "url": url,
            "status_code": resp.status_code,
            "consent": consent,
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
            "bytes": len((text or "").encode("utf-8", errors="replace")),
        }
        store.with_suffix(".meta.json").write_text(
            __import__("json").dumps(meta, indent=2), encoding="utf-8"
        )
        if resp.status_code >= 400 or not text.strip():
            return {
                "ok": False,
                "day": day.isoformat(),
                "status_code": resp.status_code,
                "items": [],
                "store": str(store),
                "consent": consent,
            }
        rows = parse_rfq_index_text(text)
        items = [normalize_dla_rfq_row(r, post_date=day) for r in rows]
        return {
            "ok": True,
            "day": day.isoformat(),
            "status_code": resp.status_code,
            "raw_rows": len(rows),
            "items": items,
            "store": str(store),
            "consent": consent,
            "source_key": SOURCE_KEY,
        }
    finally:
        if own_client:
            http.close()


def fetch_recent_rfq_indexes(
    *,
    days_back: int = 5,
    require_activation: bool = True,
) -> dict[str, Any]:
    """Pull several recent index days (weekends often empty)."""
    if require_activation and not live_acquisition_allowed():
        return {
            "ok": False,
            "skipped": "not_activated",
            "source_key": SOURCE_KEY,
            "hint": "Approve dla_dibbs_public_rfq with live_acquisition=true on allowlist.",
        }
    today = datetime.now(timezone.utc).date()
    combined: dict[str, dict[str, Any]] = {}
    day_results = []
    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        for i in range(1, max(1, days_back) + 1):
            day = today - timedelta(days=i)
            try:
                result = fetch_rfq_index_day(day, require_activation=False, client=client)
            except Exception as exc:  # noqa: BLE001
                day_results.append({"day": day.isoformat(), "ok": False, "error": str(exc)[:200]})
                continue
            day_results.append(
                {
                    "day": day.isoformat(),
                    "ok": result.get("ok"),
                    "raw_rows": result.get("raw_rows"),
                    "status_code": result.get("status_code"),
                }
            )
            for item in result.get("items") or []:
                key = item.get("external_key")
                if key:
                    combined[key] = item
    return {
        "ok": True,
        "source_key": SOURCE_KEY,
        "days": day_results,
        "items": list(combined.values()),
        "count": len(combined),
    }


def load_index_fixture(path: Path) -> dict[str, Any]:
    """Offline parse of a saved index file (tests / fixtures)."""
    text = path.read_text(encoding="utf-8", errors="replace")
    day_m = re.search(r"in(\d{6})", path.name)
    day = None
    if day_m:
        try:
            day = datetime.strptime(day_m.group(1), "%y%m%d").date()
        except ValueError:
            day = None
    rows = parse_rfq_index_text(text)
    items = [normalize_dla_rfq_row(r, post_date=day) for r in rows]
    return {"ok": True, "items": items, "raw_rows": len(rows), "source_key": SOURCE_KEY, "fixture": str(path)}
