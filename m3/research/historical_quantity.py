"""Verified historical quantities — locate the original contract, pull its qty.

A USAspending award gives the total the government paid, but never the
quantity. The quantity lives in the ORIGINAL solicitation / award source.
Owner model: unit price = award total ÷ that verified quantity.

Channels, in trust order (first hit wins; every hit is labeled):
1. Quantity already carried on the award record with its source named
   (bid tabulations, award notices, contract documents found in research).
2. Go back to the source when needed: SAM.gov notice lookup by the
   solicitation number from the USAspending award detail (budgeted +
   persisted by `m3.research.sam_client`; caller supplies the lookup).
   SAM's search API only returns active notices, so this mainly covers
   recent awards. M3 deliberately does NOT stockpile expired solicitations
   to answer this — knowing where to find it beats keeping everything.

Nothing here invents a quantity: a quantity counts only when it was seen in
a source, and derivation (in `historical_match`) additionally requires a
single-product award so a multi-line total is never divided by one line.
"""

from __future__ import annotations

import re
from typing import Any, Callable

from m3.research.historical_match import parse_quantity_value

# A lookup takes the award row and returns quantity evidence or None:
# {quantity, unit_of_measure?, quantity_source, quantity_evidence?,
#  single_product, solicitation_id?}
QuantityLookup = Callable[[dict[str, Any]], dict[str, Any] | None]

_UOM_WORDS = (
    "each|ea|units?|pcs|pieces?|sets?|kits?|boxes|box|cases?|cartons?|packs?|"
    "rolls?|gallons?|gal|lbs?|pounds?|ft|feet|yards?|yds?|sheets?|reams?|pairs?|dozen"
)

# Thousands must use groups of 3 ("1,200") — never treat "350,2 EACH"
# (model XMT 350, qty 2) as quantity 3502.
_NUM = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"

_QTY_PATTERNS = [
    # "Quantity: 1,200 EA" / "Qty 500" / "Quantity of 30 each"
    re.compile(
        rf"\b(?:quantity|qty\.?|estimated qty\.?)\s*(?:of|:|is)?\s*"
        rf"({_NUM})\s*({_UOM_WORDS})?\b",
        re.IGNORECASE,
    ),
    # CLIN style: "0001  LAPTOP COMPUTER  30 EA  $500.00"
    re.compile(
        rf"^\s*\d{{4}}[A-Z]?\s+.*?\s({_NUM})\s+({_UOM_WORDS})\b",
        re.IGNORECASE | re.MULTILINE,
    ),
    # "model 350, 2 EACH" / "XMT 350,2 EACH" — comma before a *small* qty + UOM.
    # Restrict to 1–2 digits so "1,200 each" is not misread as qty 200.
    re.compile(
        rf",\s*(\d{{1,2}}(?:\.\d+)?)\s+({_UOM_WORDS})\b",
        re.IGNORECASE,
    ),
    # "500 EA" / "1,200 each" standing quantities
    re.compile(rf"\b({_NUM})\s+({_UOM_WORDS})\b", re.IGNORECASE),
]


def extract_single_quantity_from_text(text: str | None) -> dict[str, Any] | None:
    """One unambiguous quantity from solicitation/notice text, else None.

    Multiple *distinct* quantities means a multi-line buy — dividing the
    award total by any one of them would invent a price, so we refuse.
    Repeated mentions of the same quantity are fine.
    """
    body = str(text or "")
    if not body.strip():
        return None
    found: dict[float, dict[str, Any]] = {}
    for pattern in _QTY_PATTERNS:
        for m in pattern.finditer(body):
            qty = parse_quantity_value(m.group(1))
            if qty is None:
                continue
            uom = (m.group(2) or "").strip() or None
            start = max(0, m.start() - 60)
            evidence = re.sub(r"\s+", " ", body[start : m.end() + 40]).strip()
            found.setdefault(
                qty, {"quantity": qty, "unit_of_measure": uom, "evidence": evidence}
            )
        if found:
            break  # stronger patterns first; don't mix pattern tiers
    if len(found) != 1:
        return None
    only = next(iter(found.values()))
    return {
        "quantity": only["quantity"],
        "unit_of_measure": only["unit_of_measure"],
        "quantity_evidence": only["evidence"],
        "distinct_quantities_seen": 1,
    }


def solicitation_id_of(award: dict[str, Any]) -> str | None:
    """Solicitation number for the original contract behind an award."""
    for key in ("solicitation_id", "solicitation_number", "solicitation_identifier"):
        val = award.get(key)
        if val and str(val).strip():
            return str(val).strip()
    detail = award.get("award_detail")
    if isinstance(detail, dict):
        val = detail.get("solicitation_identifier") or detail.get("solicitation_id")
        if val and str(val).strip():
            return str(val).strip()
    return None


def _record_carried_quantity(award: dict[str, Any]) -> dict[str, Any] | None:
    """Channel 1: the record itself carries a quantity + where it was seen."""
    qty = parse_quantity_value(award.get("quantity"))
    if qty is None:
        return None
    source = str(award.get("quantity_source") or "").strip()
    if not source and not award.get("quantity_verified"):
        # A quantity with no named source is a claim, not evidence.
        return None
    single = award.get("single_product")
    if isinstance(single, str):
        single = single.strip().lower() in {"true", "yes", "1", "single"}
    return {
        "quantity": qty,
        "unit_of_measure": award.get("unit_of_measure") or award.get("uom"),
        "quantity_source": source or "record_verified",
        "quantity_evidence": award.get("quantity_evidence") or award.get("source_url"),
        "single_product": bool(single),
    }


def _apply_evidence(award: dict[str, Any], evidence: dict[str, Any]) -> None:
    award["quantity"] = evidence["quantity"]
    award["quantity_verified"] = True
    award["quantity_source"] = evidence.get("quantity_source") or "original_contract"
    if evidence.get("unit_of_measure"):
        award.setdefault("unit_of_measure", evidence["unit_of_measure"])
    if evidence.get("quantity_evidence"):
        award["quantity_evidence"] = evidence["quantity_evidence"]
    if evidence.get("single_product"):
        award["single_product"] = True
    if evidence.get("solicitation_id"):
        award.setdefault("solicitation_id", evidence["solicitation_id"])


def resolve_award_quantity(
    award: dict[str, Any],
    *,
    lookups: list[QuantityLookup] | None = None,
) -> dict[str, Any] | None:
    """Attach a verified quantity to one award row (mutates + returns evidence)."""
    carried = _record_carried_quantity(award)
    if carried:
        _apply_evidence(award, carried)
        return carried
    for lookup in lookups or []:
        try:
            evidence = lookup(award)
        except Exception:
            evidence = None
        if evidence and parse_quantity_value(evidence.get("quantity")) is not None:
            _apply_evidence(award, evidence)
            return evidence
    return None


_DERIVATION_CANDIDATE_PREFIXES = ("EXACT", "VERIFIED_")


def attach_verified_quantities(
    awards: list[dict[str, Any]],
    *,
    lookups: list[QuantityLookup] | None = None,
    max_external_lookups: int = 12,
) -> dict[str, Any]:
    """Resolve quantities for every award that could yield a unit price.

    Record-carried quantities are always used. External lookups (DB / SAM)
    are spent only on exact/verified-match rows with an award total and no
    unit price yet — the only rows where a quantity can legally become a
    derived per-unit price.
    """
    stats: dict[str, Any] = {"resolved": 0, "external_lookups": 0, "by_source": {}}
    for award in awards or []:
        if not isinstance(award, dict):
            continue
        carried = _record_carried_quantity(award)
        if carried:
            _apply_evidence(award, carried)
            stats["resolved"] += 1
            src = str(carried.get("quantity_source") or "record")
            stats["by_source"][src] = stats["by_source"].get(src, 0) + 1
            continue
        mc = str(award.get("match_class") or "").upper()
        candidate = (
            award.get("unit_price") in (None, "", "null")
            and award.get("total_award_value") not in (None, "", "null")
            and any(mc.startswith(p) for p in _DERIVATION_CANDIDATE_PREFIXES)
        )
        if not candidate or not lookups or stats["external_lookups"] >= max_external_lookups:
            continue
        stats["external_lookups"] += 1
        ev = resolve_award_quantity(award, lookups=lookups)
        if ev:
            stats["resolved"] += 1
            src = str(ev.get("quantity_source") or "unknown")
            stats["by_source"][src] = stats["by_source"].get(src, 0) + 1
    return stats
