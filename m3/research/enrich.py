"""Recover opportunity fields from listing/title evidence — never fabricate."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from m3.web.titles import extract_product_from_official_title, resolve_buyer_display

_SOL_FROM_TITLE = re.compile(
    r"(?i)\b((?:RFB|RFP|RFQ|IFB|ITB|BID)[-/\s]?[A-Z0-9][-A-Z0-9/]*)\b"
)
_CLOSING_IN_TITLE = re.compile(
    r"(?i)Closing\s*:\s*(\d{1,2}/\d{1,2}/\d{2,4})(?:\s+(\d{1,2}:\d{2}\s*(?:AM|PM)?))?"
)
_QTY = re.compile(
    r"(?i)\b(?:qty|quantity|one|two|three|\d+)\s*(?:\((?:1|one)\))?\s*(?:each|ea|units?)?\b|"
    r"\b(\d+)\s+(?:each|units?|pcs?|pieces?)\b|"
    r"\bone\s*\(\s*1\s*\)\b|"
    r"\b(\d+)\s*[xX×]\b"
)
_BUDGET = re.compile(
    r"(?i)(?:budget|estimated\s+(?:cost|value|amount)|not\s+to\s+exceed|NTE|"
    r"approx(?:imate)?\s+value|estimated\s+contract\s+value)"
    r"[^\d$]{0,20}(?:\$\s*)?([\d,]+(?:\.\d+)?)\s*(k|m|million|thousand)?"
)
_MPN = re.compile(r"\b([A-Z]{1,6}[-/]?\d{2,}[A-Z0-9\-/]*)\b")
# "... Buffalo, NY 14202" from dual_pass shipping_delivery.destination
_DEST_CITY_STATE = re.compile(
    r",\s*([^,]+?),\s*([A-Z]{2})\s+(\d{5}(?:-\d{4})?)\s*$",
    re.I,
)

FIELD_STATUS = {
    "verified": "Verified",
    "not_yet_researched": "Not Yet Researched",
    "research_in_progress": "Research In Progress",
    "not_published": "Not Published",
    "unable_to_retrieve": "Unable to Retrieve",
}


def _parse_deadline(raw: Any) -> tuple[datetime | None, str | None, str]:
    """Return (dt, timezone_label, field_status)."""
    if raw is None or raw == "":
        return None, None, "not_published"
    try:
        if isinstance(raw, datetime):
            dt = raw
        else:
            s = str(raw).strip().replace("Z", "+00:00")
            # Full ISO with offset
            try:
                dt = datetime.fromisoformat(s)
            except ValueError:
                # Truncated ISO without offset
                dt = datetime.fromisoformat(s[:19])
                return dt.replace(tzinfo=timezone.utc), "UTC", "verified"
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
            return dt, "UTC", "verified"
        # Prefer named zone when offset is standard
        off = dt.utcoffset()
        if off is not None and off.total_seconds() == 0:
            return dt.astimezone(timezone.utc), "UTC", "verified"
        # Keep offset label like UTC-5 / UTC+0
        total = int(off.total_seconds() // 60) if off else 0
        sign = "+" if total >= 0 else "-"
        hh, mm = divmod(abs(total), 60)
        label = f"UTC{sign}{hh:02d}" + (f":{mm:02d}" if mm else "")
        return dt, label, "verified"
    except Exception:
        # Title-style US date
        m = _CLOSING_IN_TITLE.search(str(raw))
        if m:
            try:
                md = datetime.strptime(m.group(1), "%m/%d/%Y" if len(m.group(1).split("/")[-1]) == 4 else "%m/%d/%y")
                return md.replace(tzinfo=timezone.utc), "UTC (date only; time not published)", "verified"
            except Exception:
                pass
        return None, None, "unable_to_retrieve"


def _tz_from_label(tz_label: str | None):
    """'UTC-05' / 'UTC+05:30' / IANA name -> tzinfo; None when unparseable."""
    import re
    from datetime import timedelta

    text = str(tz_label or "").strip()
    if not text:
        return None
    m = re.fullmatch(r"(?i)(?:UTC|GMT)\s*([+-])(\d{1,2})(?::?(\d{2}))?", text)
    if m:
        minutes = int(m.group(2)) * 60 + int(m.group(3) or 0)
        return timezone(timedelta(minutes=minutes if m.group(1) == "+" else -minutes))
    if text.upper() in {"UTC", "GMT", "Z"}:
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(text)
    except Exception:
        return None


def human_datetime(dt: datetime | None, tz_label: str | None = None) -> dict[str, str]:
    if not dt:
        return {
            "date": "Unknown",
            "time": "Unknown",
            "timezone": tz_label or "Unknown",
            "status": "not_published",
            "human": "Not published on the listing",
        }
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    # Stored instants are UTC; show the clock time in the solicitation's own zone.
    target_tz = _tz_from_label(tz_label)
    if target_tz is not None:
        dt = dt.astimezone(target_tz)
    off = dt.utcoffset()
    if tz_label:
        label = tz_label
    elif off is not None and off.total_seconds() == 0:
        label = "UTC"
    elif off is not None:
        total = int(off.total_seconds() // 60)
        sign = "+" if total >= 0 else "-"
        hh, mm = divmod(abs(total), 60)
        label = f"UTC{sign}{hh:02d}" + (f":{mm:02d}" if mm else "")
    else:
        label = "UTC"
    local = dt
    date_s = local.strftime("%m/%d/%y")
    time_s = local.strftime("%I:%M %p").lstrip("0")
    return {
        "date": date_s,
        "time": time_s,
        "timezone": label,
        "status": "verified",
        "human": f"{date_s} {time_s} ({label})",
    }


def _city_state_from_destination(dest: str) -> tuple[str | None, str | None]:
    """Parse City, ST ZIP from a shipping destination line. Never invents."""
    text = (dest or "").strip()
    if not text:
        return None, None
    m = _DEST_CITY_STATE.search(text)
    if not m:
        return None, None
    city = (m.group(1) or "").strip(" ,")
    state = (m.group(2) or "").strip().upper()
    if not city or len(city) > 80 or city.lower() in {"floor", "suite", "room", "bldg", "building"}:
        return None, None
    return city, state


def enrich_opportunity_fields(item: dict[str, Any]) -> dict[str, Any]:
    """
    Fill gaps from title/listing evidence already present on the item.
    Returns a new dict; records field_status map for detail UI.
    """
    out = dict(item)
    evidence = dict(out.get("evidence") or {})
    field_status: dict[str, str] = dict(evidence.get("field_status") or {})
    reasons: dict[str, str] = dict(evidence.get("unavailable_reasons") or {})
    title = str(out.get("title") or "")
    dual = evidence.get("dual_pass") if isinstance(evidence.get("dual_pass"), dict) else {}
    shipping = dual.get("shipping_delivery") if isinstance(dual.get("shipping_delivery"), dict) else {}

    # Buyer
    buyer = resolve_buyer_display(out.get("buyer_name"), source_name=evidence.get("source_name"))
    if buyer:
        out["buyer_name"] = buyer
        field_status["buyer_name"] = "verified"
        reasons.pop("buyer_name", None)
    else:
        field_status.setdefault("buyer_name", "not_published")
        reasons.setdefault("buyer_name", "Purchasing entity not published on the listing retrieved by M3.")

    # Solicitation number from title
    if not out.get("solicitation_number"):
        m = _SOL_FROM_TITLE.search(title)
        if m:
            out["solicitation_number"] = m.group(1).replace(" ", "-").upper()
            field_status["solicitation_number"] = "verified"
            evidence["solicitation_from"] = "title_pattern"
            reasons.pop("solicitation_number", None)
        else:
            field_status["solicitation_number"] = "not_published"
            reasons["solicitation_number"] = "No solicitation number on the listing title or fields retrieved."
    else:
        field_status["solicitation_number"] = "verified"
        reasons.pop("solicitation_number", None)

    # Closing from structured field or title
    dt, tz_label, st = _parse_deadline(out.get("deadline_at"))
    if not dt:
        m = _CLOSING_IN_TITLE.search(title)
        if m:
            try:
                fmt = "%m/%d/%Y" if len(m.group(1).split("/")[-1]) == 4 else "%m/%d/%y"
                base = datetime.strptime(m.group(1), fmt)
                if m.group(2):
                    tpart = m.group(2).upper().replace(" ", "")
                    try:
                        tm = datetime.strptime(tpart, "%I:%M%p")
                        base = base.replace(hour=tm.hour, minute=tm.minute)
                    except ValueError:
                        pass
                dt = base.replace(tzinfo=timezone.utc)
                tz_label = "UTC (parsed from listing title; confirm local agency timezone)"
                st = "verified"
                evidence["deadline_from"] = "title_closing_text"
            except Exception:
                pass
    if dt:
        out["deadline_at"] = dt.isoformat()
        out["deadline_timezone"] = tz_label or out.get("deadline_timezone") or "UTC"
        field_status["deadline_at"] = st
        reasons.pop("deadline_at", None)
    else:
        field_status["deadline_at"] = "not_published"
        reasons["deadline_at"] = "Closing date/time was not present on the listing fields M3 retrieved."

    # City / state — listing fields first, then shipping destination from document read
    if not out.get("geo_city") or not out.get("geo_state"):
        dest = str(shipping.get("destination") or "").strip()
        city, state = _city_state_from_destination(dest)
        if city and not out.get("geo_city"):
            out["geo_city"] = city
            evidence["geo_city_from"] = "shipping_delivery_destination"
        if state and not out.get("geo_state"):
            out["geo_state"] = state
            evidence["geo_state_from"] = "shipping_delivery_destination"

    if out.get("geo_state"):
        field_status["geo_state"] = "verified"
        reasons.pop("geo_state", None)
    else:
        field_status["geo_state"] = "not_published"
        reasons["geo_state"] = "State not published on the retrieved listing."
    if out.get("geo_city"):
        field_status["geo_city"] = "verified"
        reasons.pop("geo_city", None)
    else:
        field_status["geo_city"] = "not_published"
        reasons["geo_city"] = "City not published on the retrieved listing."

    # Product description from title
    product = extract_product_from_official_title(title, out.get("solicitation_number"))
    if product:
        out["product_description"] = product
        field_status["product_description"] = "verified"
        reasons.pop("product_description", None)
    else:
        field_status["product_description"] = "not_yet_researched"
        reasons["product_description"] = "Product description not yet extracted beyond the official title."

    # Quantity: opportunity/doc_capture first, then title hints
    dc = evidence.get("doc_capture") if isinstance(evidence.get("doc_capture"), dict) else {}
    dc_qty = dc.get("quantity")
    if not out.get("quantity") and dc_qty not in (None, "", False):
        out["quantity"] = str(dc_qty)[:120]
        field_status["quantity"] = "verified"
        evidence["quantity_from"] = "doc_capture"
        reasons.pop("quantity", None)
    elif not out.get("quantity") and dc.get("quantity_extracted") and (dc.get("line_items") or []):
        field_status["quantity"] = "research_in_progress"
        reasons["quantity"] = (
            "Multi-line quantities extracted from documents; scalar buy qty not collapsed."
        )
        evidence["quantity_from"] = "doc_capture_line_items"
    elif not out.get("quantity"):
        qm = re.search(r"(?i)\b(?:one\s*\(\s*1\s\)|qty[:\s]*(\d+)|(\d+)\s*(?:each|ea|units?))\b", title)
        if qm:
            out["quantity"] = next((g for g in qm.groups() if g), "1")
            field_status["quantity"] = "verified"
            evidence["quantity_from"] = "title_pattern"
            reasons.pop("quantity", None)
        else:
            field_status["quantity"] = "not_published"
            reasons["quantity"] = "Quantity not published on the listing retrieved by M3."
    else:
        field_status["quantity"] = "verified"
        reasons.pop("quantity", None)

    # Category readable
    cat = out.get("product_category")
    if cat and str(cat).lower() not in {"unknown", "none"}:
        field_status["product_category"] = "verified"
        reasons.pop("product_category", None)
    else:
        field_status["product_category"] = "not_yet_researched"
        reasons["product_category"] = "Category not classified beyond listing text."

    # Set-aside
    if out.get("set_aside") and str(out.get("set_aside")).lower() not in {"unknown", "none"}:
        field_status["set_aside"] = "verified" if out.get("set_aside_verified") else "not_yet_researched"
        if field_status["set_aside"] == "verified":
            reasons.pop("set_aside", None)
    else:
        field_status["set_aside"] = "not_published"
        reasons["set_aside"] = "Set-aside not published on the retrieved listing."

    # Value / budget from evidence text or title
    if out.get("estimated_value_min") is None and out.get("estimated_value_max") is None:
        blob = " ".join(
            str(x)
            for x in (
                title,
                out.get("value_evidence"),
                evidence.get("category_raw"),
                evidence.get("status"),
                # Buyer-published budgets/estimates usually live in the body.
                out.get("description"),
                out.get("body_text"),
                out.get("description_text"),
                out.get("summary"),
            )
            if x
        )
        bm = _BUDGET.search(blob)
        if bm:
            raw_amt = (bm.group(1) or "").replace(",", "").strip()
            unit = (bm.group(2) or "").lower()
            # Comma-only matches ([\d,]+) must not become float("").
            if not raw_amt or not any(ch.isdigit() for ch in raw_amt):
                bm = None
            else:
                try:
                    amount = float(raw_amt)
                except ValueError:
                    bm = None
                    amount = 0.0
            if bm:
                if unit in {"k", "thousand"}:
                    amount *= 1_000
                elif unit in {"m", "million"}:
                    amount *= 1_000_000
                # Plausibility guard: solicitation numbers, FSC codes, NSN digits
                # and years are not budgets. Require a $ marker, a k/m suffix,
                # or a five-figure scale, and never under $100.
                if amount < 100 or ("$" not in bm.group(0) and not unit and amount < 10_000):
                    bm = None
        if bm:
            out["estimated_value_min"] = amount
            out["estimated_value_max"] = amount
            out["estimated_value_unknown"] = False
            out["value_estimate_method"] = "published_estimate"
            out["value_evidence"] = bm.group(0)[:200]
            out["value_evidence_class"] = "published_estimate"
            field_status["estimated_value"] = "verified"
            evidence["value_from"] = "listing_text_pattern"
            reasons.pop("estimated_value", None)
        else:
            out["estimated_value_unknown"] = True
            field_status["estimated_value"] = "not_published"
            reasons["estimated_value"] = (
                "No published budget or estimated value on the listing fields M3 retrieved. "
                "Historical awards and market benchmarks are not applied automatically without evidence."
            )
    else:
        field_status["estimated_value"] = "verified"
        reasons.pop("estimated_value", None)

    # Documents — prefer researched package / doc_capture over listing-only stale note
    url = out.get("official_url") or ""
    pr = evidence.get("package_retrieval") if isinstance(evidence.get("package_retrieval"), dict) else {}
    sd = evidence.get("sam_documents") if isinstance(evidence.get("sam_documents"), dict) else {}
    docs_on_hand = (
        int(pr.get("downloaded_count") or 0) > 0
        or int(sd.get("saved") or 0) > 0
        or int(dc.get("downloaded_count") or 0) > 0
        or str(dc.get("status") or "").startswith("researched")
    )
    if docs_on_hand:
        out["documents_available"] = "yes"
        field_status["documents"] = "verified"
        reasons.pop("documents", None)
        evidence["documents_from"] = "doc_capture_or_package"
    elif url.lower().endswith((".pdf", ".doc", ".docx", ".xlsx", ".xls")):
        out["documents_available"] = "yes"
        field_status["documents"] = "verified"
        reasons.pop("documents", None)
    elif out.get("documents_available") in {"yes", "available"}:
        field_status["documents"] = "verified"
        reasons.pop("documents", None)
    elif url:
        out["documents_available"] = out.get("documents_available") or "unknown"
        field_status["documents"] = "not_yet_researched"
        reasons["documents"] = "Listing URL present; attachment inventory not yet researched."
    else:
        field_status["documents"] = "not_published"
        reasons["documents"] = "No official URL retrieved."

    # Manufacturer / MPN hints (do not invent)
    if not out.get("manufacturer"):
        mpn = evidence.get("mpn") or evidence.get("part_number") or dc.get("manufacturer_part_number")
        if mpn:
            field_status["manufacturer"] = "research_in_progress"
            reasons.pop("manufacturer", None)
            evidence["mpn_from_docs"] = str(mpn)[:64]
        else:
            # Only keep if "MFR.:" style appears
            mm = re.search(r"(?i)MFR\.?\s*:\s*([A-Z0-9][A-Z0-9 &./-]{1,60})", title)
            if mm:
                out["manufacturer"] = mm.group(1).strip()
                field_status["manufacturer"] = "verified"
                reasons.pop("manufacturer", None)
            else:
                field_status["manufacturer"] = "not_published"
                reasons["manufacturer"] = "Manufacturer not stated on the retrieved listing title."
    else:
        field_status["manufacturer"] = "verified"
        reasons.pop("manufacturer", None)

    if dc.get("set_aside_extracted") and not out.get("set_aside"):
        out["set_aside"] = str(dc.get("set_aside_extracted"))[:80]
        field_status["set_aside"] = "verified"
        reasons.pop("set_aside", None)

    # Never keep "missing" notes for fields we already verified from listing or documents.
    reasons = {
        k: v
        for k, v in reasons.items()
        if field_status.get(k) not in {"verified", "research_in_progress"}
    }

    evidence["field_status"] = field_status
    evidence["unavailable_reasons"] = reasons
    out["evidence"] = evidence
    out["field_status"] = field_status
    out["unavailable_reasons"] = reasons
    return out
