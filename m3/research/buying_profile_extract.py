"""Deterministic buying-profile extraction taught from real solicitation text.

Owner finding (2026-12-04): dual-pass often returned unknown shipping / award basis
when the PDF already stated the answer (e.g. Tennessee Tech RFQ with
``F.O.B. Cookeville, TN 38505`` and ``will not be awarded by individual item``).
Government docs do not usually "forget" FOB — our extractors failed.

This module is a safety net that runs on full solicitation text (not AI
confidence). OpenAI still runs; known deterministic hits win over ``unknown``.
"""

from __future__ import annotations

import re
from typing import Any

# --- Shipping / FOB ---------------------------------------------------------

_FOB_DEST_WORD = re.compile(
    r"\bF\.?\s*O\.?\s*B\.?\b[\s:\-]*(Destination)\b",
    re.I,
)
_FOB_ORIGIN_WORD = re.compile(
    r"\bF\.?\s*O\.?\s*B\.?\b[\s:\-]*(Origin)\b",
    re.I,
)
# "F.O.B. Cookeville, TN 38505" / "FOB: Fort Worth, TX"
_FOB_PLACE = re.compile(
    r"\bF\.?\s*O\.?\s*B\.?(?:\s*\.)?[\s:\-]*([A-Za-z0-9 .#'\-]+,\s*[A-Z]{2}(?:\s+\d{5}(?:-\d{4})?)?)",
    re.I,
)
_FREIGHT_IN_PRICE = re.compile(
    r"(?i)("
    r"total bid price shall include[^\.]{0,120}(shipping|freight|delivery)|"
    r"prices?\s+include\s+(shipping|freight|delivery)|"
    r"shipping[,\s]+handling[,\s]+delivery|"
    r"freight\s+(is\s+)?included|"
    r"delivered\s+price|"
    r"contractor[^\.]{0,40}(bear|pay|include)[^\.]{0,40}(freight|shipping)|"
    r"FOB\s+destination[^\.]{0,80}(include|inclusive)"
    r")"
)
_GOV_PAYS_FREIGHT = re.compile(
    r"(?i)("
    r"government\s+(shall|will)\s+pay\s+(freight|shipping)|"
    r"freight\s+(prepaid\s+and\s+add|collect)|"
    r"FOB\s+origin[^\.]{0,60}(freight|shipping)\s+(collect|prepaid\s+and\s+add)"
    r")"
)

# --- Award basis ------------------------------------------------------------

_ALL_OR_NONE = re.compile(
    r"(?i)("
    r"\ball[\s\-]+or[\s\-]+none\b|"
    r"will not be awarded by individual item|"
    r"not be awarded by (line|individual) items?|"
    r"only one award will be made|"
    r"award will be made (to|as) a single|"
    r"complete (equipment )?package and will not be awarded|"
    r"must (bid|provide|offer) (on )?all (items|lines|CLINS|quantities)|"
    r"bidders must provide all equipment and quantities"
    r")"
)
_PER_LINE = re.compile(
    r"(?i)("
    r"award(ed|s)?\s+(will be|may be)?\s*(made\s+)?(on a\s+)?(line[\s\-]?item|per[\s\-]?item|per[\s\-]?CLIN)|"
    r"separately\s+priced\s+line|"
    r"each\s+item\s+will\s+be\s+awarded|"
    r"awards?\s+may\s+be\s+made\s+by\s+line"
    r")"
)
_LOT = re.compile(
    r"(?i)("
    r"award(ed|s)?\s+(by|on)\s+(lot|group)|"
    r"priced\s+by\s+lot|"
    r"each\s+lot\s+will\s+be\s+awarded"
    r")"
)
_SINGLE_TOTAL = re.compile(
    r"(?i)("
    r"single\s+(lump[\s\-]?sum|total)\s+(price|award)|"
    r"one\s+total\s+price\s+for\s+(all|the\s+entire)|"
    r"lump[\s\-]?sum\s+(bid|price|award)"
    r")"
)

# --- Simple quantity bullets (TN Tech style) --------------------------------

_QTY_PAREN = re.compile(
    r"(?i)(?:^|\n|\u2022|\-|•)\s*(?:Item\s*\d+[:.\)]\s*)?"
    r"(?:Nine|Ten|Eleven|Twelve|Twenty|Thirty|Forty|Fifty|Sixty|Seventy|Eighty|Ninety|"
    r"One|Two|Three|Four|Five|Six|Seven|Eight)\s*\((\d+)\)\s+"
    r"([^\n\.;]{5,120})"
)
_QTY_LABEL = re.compile(
    r"(?i)Quantity\s*:\s*([\d,]+)\s*(?:_____|\s{2,})?\s*([^\n]{5,120})"
)


def _snip(text: str, start: int, end: int) -> str:
    return re.sub(r"\s+", " ", text[max(0, start) : min(len(text), end)]).strip()[:240]


def extract_shipping_delivery(text: str) -> dict[str, Any] | None:
    body = text or ""
    if not body.strip():
        return None
    fob = "unknown"
    freight = "unknown"
    destination = None
    evidence = None
    page_ref = "deterministic"

    m = _FOB_DEST_WORD.search(body)
    if m:
        fob = "destination"
        evidence = _snip(body, m.start() - 40, m.end() + 80)
    m = _FOB_ORIGIN_WORD.search(body)
    if m and fob == "unknown":
        fob = "origin"
        evidence = _snip(body, m.start() - 40, m.end() + 80)

    m = _FOB_PLACE.search(body)
    if m:
        destination = m.group(1).strip(" .")
        # A named delivery place with F.O.B. is destination FOB in practice.
        if fob == "unknown":
            fob = "destination"
        evidence = evidence or _snip(body, m.start() - 40, m.end() + 100)

    if _FREIGHT_IN_PRICE.search(body):
        freight = "contractor_prices_include_delivery"
        if not evidence:
            mm = _FREIGHT_IN_PRICE.search(body)
            evidence = _snip(body, mm.start() - 20, mm.end() + 80) if mm else evidence
        # "include shipping ... F.O.B. City" implies destination.
        if fob == "unknown" and destination:
            fob = "destination"
    elif _GOV_PAYS_FREIGHT.search(body):
        freight = "government"
        mm = _GOV_PAYS_FREIGHT.search(body)
        evidence = evidence or (_snip(body, mm.start() - 20, mm.end() + 80) if mm else None)

    # FOB destination without explicit freight clause still usually means
    # contractor includes delivery — label it that way with evidence.
    if fob == "destination" and freight == "unknown":
        freight = "contractor_prices_include_delivery"

    if fob == "unknown" and freight == "unknown" and not destination:
        return None
    return {
        "fob": fob,
        "freight_paid_by": freight,
        "destination": destination,
        "delivery_days": None,
        "partial_shipments": "unknown",
        "evidence": evidence or "deterministic FOB/freight pattern",
        "page_ref": page_ref,
        "source": "deterministic_buying_profile",
    }


def extract_award_basis(text: str) -> dict[str, Any] | None:
    body = text or ""
    if not body.strip():
        return None
    for rx, kind in (
        (_ALL_OR_NONE, "all_or_none"),
        (_PER_LINE, "per_line_item"),
        (_LOT, "lot_or_group"),
        (_SINGLE_TOTAL, "single_total_price"),
    ):
        m = rx.search(body)
        if m:
            return {
                "type": kind,
                "evidence": _snip(body, m.start() - 40, m.end() + 120),
                "page_ref": "deterministic",
                "source": "deterministic_buying_profile",
            }
    return None


def extract_quantity_bullets(text: str, *, limit: int = 40) -> list[dict[str, Any]]:
    """TN Tech-style 'Eighty (80) Disposable…' and 'Quantity: 80 _____ …' lines."""
    body = text or ""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rx in (_QTY_PAREN, _QTY_LABEL):
        for m in rx.finditer(body):
            qty = m.group(1).replace(",", "")
            desc = re.sub(r"\s+", " ", m.group(2)).strip(" .-_:")
            if not desc or len(desc) < 4:
                continue
            key = f"{qty}|{desc.lower()[:60]}"
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "line_ref": None,
                    "description": desc[:300],
                    "quantity": qty,
                    "uom": "EA",
                    "specs": None,
                    "nsn": None,
                    "mpn": None,
                    "manufacturer": None,
                    "page_ref": "deterministic",
                    "source": "deterministic_buying_profile",
                }
            )
            if len(out) >= limit:
                return out
    return out


def extract_buying_profile(text: str) -> dict[str, Any]:
    """Run all deterministic extractors on solicitation text."""
    shipping = extract_shipping_delivery(text)
    award = extract_award_basis(text)
    lines = extract_quantity_bullets(text)
    return {
        "shipping_delivery": shipping or {},
        "award_basis": award or {},
        "line_items": lines,
        "found_shipping": bool(shipping and str(shipping.get("fob") or "unknown") != "unknown"),
        "found_award": bool(award and str(award.get("type") or "unknown") != "unknown"),
        "found_line_items": bool(lines),
    }
