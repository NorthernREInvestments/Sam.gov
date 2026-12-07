"""Deterministic buying-profile extraction taught from real solicitation text.

Owner audits (2026-12-04): dual-pass often returned unknown shipping / award basis
when the PDF already stated the answer. Examples taught here:

- Tennessee Tech: ``F.O.B. Cookeville, TN 38505`` + shipping included in bid price
- SAM SF1449: ``FREE ON BOARD (FOB) DESTINATION`` / ``FOB DESTINA- TION`` (hyphen wrap)
- Louisiana: ``Prices shall be FOB SWBNO Central Yard, … New Orleans, LA``
- Chrysler parts ITB: ``F.O.B. delivered to the place designated``
- Delaware: ``F.O.B. point of destination``
- Alaska ITB: ``F.O.B. POINT … Mekoryuk, Alaska``
- Award: ``will not be awarded by individual item``, ``All or None``,
  ``ONLY ONE AWARD``, ``item-by-item or lump sum``

Government docs do not usually "forget" FOB — our extractors failed.
OpenAI still runs; known deterministic hits win over ``unknown``.
"""

from __future__ import annotations

import re
from typing import Any

# --- Shipping / FOB ---------------------------------------------------------

# IMPORTANT: never use f\s*o\s*b without periods — that matches "of obtaining".
_FOB_TOKEN = r"(?:free\s+on\s+board|f\.o\.b\.?|\bfob\b)"
_FOB_DEST_WORD = re.compile(
    rf"(?i){_FOB_TOKEN}[\s\-()]*"
    r"(?:\(fob\)[\s\-()]*)?(destination|destina[\-\s]*tion)\b"
)
_FOB_ORIGIN_WORD = re.compile(
    rf"(?i){_FOB_TOKEN}[\s\-()]*"
    r"(?:\(fob\)[\s\-()]*)?(origin)\b"
)
_FOB_DELIVERED = re.compile(
    r"(?i)\b(?:F\.O\.B\.?|FOB)\s+delivered\b"
)
_FOB_POINT_DEST = re.compile(
    r"(?i)\b(?:F\.O\.B\.?|FOB)\s+(?:point(?:\s+of)?\s+destination|point)\b"
)
# "F.O.B. Cookeville, TN 38505" / "FOB SWBNO Central Yard, 2900 Peoples Avenue, New Orleans, LA"
# / "F.O.B. Tulsa, Oklahoma" / "F.O.B. POINT … Mekoryuk, Alaska"
_FOB_PLACE = re.compile(
    r"(?i)\b(?:F\.O\.B\.?|FOB)(?:\s*\.)?[\s:\-]+"
    r"(?:point(?:\s+of\s+destination)?[\s:\-]+|delivered\s+to\s+(?:the\s+place\s+designated[^\.]{0,80})?|"
    r"destination[\s\-]*(?:title\s+passing[^\.]{0,40})?[\s:\-]*)?"
    r"([A-Z][A-Za-z0-9 .#'\-/]{2,80}(?:,\s*[A-Za-z .]{2,40})?(?:\s+\d{5}(?:-\d{4})?)?)"
)
_FREIGHT_IN_PRICE = re.compile(
    r"(?i)("
    r"total bid price shall include[^\.]{0,120}(shipping|freight|delivery)|"
    r"prices?\s+(shall\s+be\s+)?(complete,\s+)?including\s+(transportation|freight|shipping|delivery)|"
    r"prices?\s+include\s+(shipping|freight|delivery|transportation)|"
    r"shipping[,\s]+handling[,\s]+delivery|"
    r"freight\s+(is\s+)?included|"
    r"transportation/freight\s+charges\s+prepaid|"
    r"freight\s+charges\s+prepaid\s+by\s+the\s+bidder|"
    r"delivered\s+price|"
    r"title\s+passing\s+upon\s+receipt|"
    r"contractor[^\.]{0,40}(bear|pay|include|prepaid)[^\.]{0,40}(freight|shipping|transportation)|"
    r"FOB\s+destination[^\.]{0,80}(include|inclusive|title)"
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
    r"(?:intends?\s+to\s+|will\s+)?make\s+a\s+single\s+award|"
    r"complete (equipment )?package and will not be awarded|"
    r"must (bid|provide|offer) (on )?all (items|lines|CLINS|quantities)|"
    r"bidders must provide all equipment and quantities|"
    r"offers?\s+must\s+be\s+submitted\s+for\s+the\s+total\s+quantity"
    r")"
)
# FAR Part 12 comparative / best-value (Kubota 36C24827Q0169 false-unknown 2026-12-06).
_COMPARATIVE_BEST_VALUE = re.compile(
    r"(?i)("
    r"comparative\s+evaluation|"
    r"basis\s+for\s+award[^\.]{0,160}best\s+value|"
    r"best\s+value\s+after\s+a\s+comparison|"
    r"make\s+award\s+using\s+a\s+comparative\s+evaluation|"
    r"evaluated\s+merits\s+of\s+all\s+offers"
    r")"
)
_LPTA = re.compile(
    r"(?i)("
    r"lowest\s+price\s+technically\s+acceptable|"
    r"low\s+price\s+technically\s+acceptable|"
    r"\bLPTA\b|"
    r"basis\s+for\s+award\s+is\s+lowest\s+price"
    r")"
)
_PER_LINE = re.compile(
    r"(?i)("
    r"award(ed|s)?\s+(will be|may be)?\s*(made\s+)?(on a\s+)?(line[\s\-]?item|per[\s\-]?item|per[\s\-]?CLIN|item[\s\-]?by[\s\-]?item)|"
    r"separately\s+priced\s+line|"
    r"each\s+item\s+will\s+be\s+awarded|"
    r"awards?\s+may\s+be\s+made\s+by\s+line|"
    r"item[\s\-]?by[\s\-]?item\s+or\s+lump\s+sum|"
    r"on\s+an\s+item[\s\-]?by[\s\-]?item"
    r")"
)
_LOT = re.compile(
    r"(?i)("
    r"award(ed|s)?\s+(by|on)\s+(lot|group|zone)|"
    r"priced\s+by\s+lot|"
    r"each\s+lot\s+will\s+be\s+awarded|"
    r"zone[\s\-]?by[\s\-]?zone"
    r")"
)
_SINGLE_TOTAL = re.compile(
    r"(?i)("
    r"single\s+(annual\s+)?(lump[\s\-]?sum|total)\s+(price|award|per\s+year)|"
    r"one\s+total\s+price\s+for\s+(all|the\s+entire)|"
    r"lump[\s\-]?sum\s+(bid|price|award|total)|"
    r"lump\s+sum\s+total"
    r")"
)

# --- Simple quantity bullets / schedule lines --------------------------------

_QTY_PAREN = re.compile(
    r"(?i)(?:^|\n|\u2022|\-|•)\s*(?:Item\s*\d+[:.\)]\s*)?"
    r"(?:Nine|Ten|Eleven|Twelve|Twenty|Thirty|Forty|Fifty|Sixty|Seventy|Eighty|Ninety|"
    r"One|Two|Three|Four|Five|Six|Seven|Eight)\s*\((\d+)\)\s+"
    r"([^\n\.;]{5,120})"
)
_QTY_LABEL = re.compile(
    r"(?i)Quantity\s*:\s*([\d,]+)\s*(?:_____|\s{2,})?\s*([^\n]{5,120})"
)
_CLIN_LINE = re.compile(
    r"(?i)(?:^|\n)\s*(?:CLIN|Item\s*No\.?|Line\s*Item)\s*[:#]?\s*([A-Z0-9\-]+)\s+"
    r"(?:.*?)\b(?:QTY|Quantity|Qty)\b\s*[:#]?\s*([\d,]+)\s+"
    r"([^\n]{5,120})"
)


def _normalize_wraps(text: str) -> str:
    """Fix PDF wrap artifacts like ``DESTINA- TION`` / ``FOB DESTINA-\\nTION``."""
    body = text or ""
    body = re.sub(r"(\w)-\s+(\w)", r"\1\2", body)
    body = re.sub(r"[ \t]+", " ", body)
    return body


def _snip(text: str, start: int, end: int) -> str:
    return re.sub(r"\s+", " ", text[max(0, start) : min(len(text), end)]).strip()[:240]


def extract_shipping_delivery(text: str) -> dict[str, Any] | None:
    body = _normalize_wraps(text or "")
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
    if _FOB_DELIVERED.search(body) or _FOB_POINT_DEST.search(body):
        if fob == "unknown":
            fob = "destination"
        mm = _FOB_DELIVERED.search(body) or _FOB_POINT_DEST.search(body)
        evidence = evidence or (_snip(body, mm.start() - 40, mm.end() + 80) if mm else evidence)

    m = _FOB_PLACE.search(body)
    if m:
        dest = (m.group(1) or "").strip(" .")
        # Reject garbage captures that are clearly instructions, not places.
        bad = re.search(
            r"(?i)^(point|destination|title|delivered|unless|block|see schedule|as indicated)",
            dest or "",
        )
        if dest and not bad and len(dest) >= 3:
            destination = dest[:120]
            if fob == "unknown":
                fob = "destination"
            evidence = evidence or _snip(body, m.start() - 40, m.end() + 100)

    if _FREIGHT_IN_PRICE.search(body):
        freight = "contractor_prices_include_delivery"
        if not evidence:
            mm = _FREIGHT_IN_PRICE.search(body)
            evidence = _snip(body, mm.start() - 20, mm.end() + 80) if mm else evidence
        if fob == "unknown" and destination:
            fob = "destination"
    elif _GOV_PAYS_FREIGHT.search(body):
        freight = "government"
        mm = _GOV_PAYS_FREIGHT.search(body)
        evidence = evidence or (_snip(body, mm.start() - 20, mm.end() + 80) if mm else None)

    # FOB destination / delivered / named place → contractor typically includes delivery.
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
    body = _normalize_wraps(text or "")
    if not body.strip():
        return None
    # Prefer explicit all-or-none / per-line / LPTA / comparative before lump-sum.
    for rx, kind in (
        (_ALL_OR_NONE, "all_or_none"),
        (_LPTA, "lowest_price_technically_acceptable"),
        (_COMPARATIVE_BEST_VALUE, "comparative_best_value"),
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
    """TN Tech-style bullets, Quantity: labels, and CLIN/qty schedule lines."""
    body = _normalize_wraps(text or "")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(qty: str, desc: str, *, line_ref: str | None = None) -> None:
        qty = (qty or "").replace(",", "").strip()
        desc = re.sub(r"\s+", " ", desc or "").strip(" .-_:")
        if not qty or not desc or len(desc) < 4:
            return
        key = f"{line_ref or ''}|{qty}|{desc.lower()[:60]}"
        if key in seen:
            return
        seen.add(key)
        out.append(
            {
                "line_ref": line_ref,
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

    for rx in (_QTY_PAREN, _QTY_LABEL):
        for m in rx.finditer(body):
            _add(m.group(1), m.group(2))
            if len(out) >= limit:
                return out
    for m in _CLIN_LINE.finditer(body):
        _add(m.group(2), m.group(3), line_ref=str(m.group(1)))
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
