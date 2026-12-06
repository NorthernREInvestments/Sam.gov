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
    # SAM archive CLIN pipes: "|0001|3 ea|90|" / "|0001|12 each|"
    re.compile(
        rf"\|\s*\d{{4}}[A-Z]?\s*\|\s*({_NUM})\s*({_UOM_WORDS})\s*\|",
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


# UOMs safe to divide an award *total* by (discrete buy count).
# Reject length/weight/volume tokens — "CHAIN, 25 FT" is not qty=25.
_DISCRETE_UOM = re.compile(
    r"^(?:each|ea|units?|pcs|pieces?|sets?|kits?|boxes|box|cases?|cartons?|"
    r"packs?|pairs?|dozen|ea\.)$",
    re.IGNORECASE,
)
_NON_DISCRETE_UOM = re.compile(
    r"^(?:ft|feet|foot|yards?|yds?|lbs?|pounds?|gal|gallons?|oz|ounces?|"
    r"kg|kilograms?|meters?|m|cm|mm|in|inch|inches)$",
    re.IGNORECASE,
)


def extract_single_quantity_from_text(
    text: str | None,
    *,
    discrete_uom_only: bool = True,
) -> dict[str, Any] | None:
    """One unambiguous quantity from solicitation/notice text, else None.

    Multiple *distinct* quantities means a multi-line buy — dividing the
    award total by any one of them would invent a price, so we refuse.
    Repeated mentions of the same quantity are fine.

    When ``discrete_uom_only`` (default), reject ft/lbs/gal etc. so award
    totals are never divided by a length/weight embedded in the nomenclature.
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
            if discrete_uom_only:
                if uom and _NON_DISCRETE_UOM.match(uom):
                    continue
                # Bare number with no UOM only counts next to explicit qty words
                # (first pattern) — standing "500 EA" has UOM; "25 FT" rejected above.
                if uom and not _DISCRETE_UOM.match(uom):
                    continue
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
    uom = str(award.get("unit_of_measure") or "").strip()
    evidence = str(award.get("quantity_evidence") or "")
    # Drop carried false positives: "25 FT" / "275 FT" nomenclature mistaken as qty.
    if uom and _NON_DISCRETE_UOM.match(uom):
        award["quantity"] = None
        award["unit_price"] = None
        award["unit_price_derived"] = False
        award["quantity_verified"] = False
        award["quantity_lookup_status"] = "rejected_non_discrete_uom"
        return None
    if re.search(r"(?i)\b\d[\d,]*\s*(?:ft|feet|foot|yards?|yds?|lbs?)\b", evidence):
        # Evidence itself is a length/weight token — not a buy count.
        if not re.search(r"(?i)\b(?:qty|quantity)\b", evidence):
            award["quantity"] = None
            award["unit_price"] = None
            award["unit_price_derived"] = False
            award["quantity_verified"] = False
            award["quantity_lookup_status"] = "rejected_length_weight_as_qty"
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


def _award_date_key(award: dict[str, Any]) -> str:
    raw = award.get("award_date") or award.get("award_date_signed") or ""
    return str(raw)[:10]


def triage_exact_award_quantity_gaps(awards: list[dict[str, Any]]) -> dict[str, Any]:
    """Cheap local stamps: classify exact awards without burning SAM credits.

    Separates SAM-eligible (in Opportunities API window) from awards that need
    archived notice / award-schedule documents, and from rows still missing
    USAspending detail / solicitation_id.
    """
    from datetime import date, datetime, timedelta, timezone

    today = datetime.now(timezone.utc).date()
    cutoff = today - timedelta(days=370)
    counts: dict[str, int] = {
        "examined": 0,
        "already_stamped": 0,
        "usable": 0,
        "outside_window": 0,
        "sam_eligible": 0,
        "needs_detail": 0,
        "missing_sol": 0,
    }
    for award in awards or []:
        if not isinstance(award, dict):
            continue
        mc = str(award.get("match_class") or "").upper()
        if not any(mc.startswith(p) for p in _DERIVATION_CANDIDATE_PREFIXES):
            continue
        counts["examined"] += 1
        if award.get("unit_price") not in (None, "", "null") and (
            award.get("unit_price_derived")
            or award.get("quantity_verified")
            or award.get("quantity_source")
        ):
            counts["usable"] += 1
            continue
        if award.get("quantity_lookup_status"):
            counts["already_stamped"] += 1
            continue
        sol = solicitation_id_of(award)
        ad_raw = _award_date_key(award)
        ad: date | None = None
        if ad_raw:
            try:
                ad = datetime.fromisoformat(ad_raw[:10]).date()
            except Exception:
                ad = None
        # No award date yet → pull USAspending detail before claiming SAM-eligible
        # (missing dates were falsely queued for SAM, then flipped to outside_window).
        if ad is None and award.get("generated_internal_id"):
            award["quantity_lookup_status"] = "needs_usaspending_detail"
            counts["needs_detail"] += 1
            continue
        outside = bool(ad and ad < cutoff)
        if outside:
            award["quantity_lookup_status"] = "sam_notice_outside_api_window"
            award.setdefault("quantity_lookup_attempts", [])
            if isinstance(award["quantity_lookup_attempts"], list):
                award["quantity_lookup_attempts"].append(
                    {
                        "status": "sam_notice_outside_api_window",
                        "at": datetime.now(timezone.utc).isoformat(),
                        "via": "local_triage",
                        "award_date": ad_raw,
                        "solicitation_id": sol,
                    }
                )
            counts["outside_window"] += 1
            continue
        if not sol:
            if award.get("generated_internal_id"):
                award["quantity_lookup_status"] = "needs_usaspending_detail"
                counts["needs_detail"] += 1
            else:
                award["quantity_lookup_status"] = "solicitation_id_missing"
                counts["missing_sol"] += 1
            continue
        award["quantity_lookup_status"] = "not_attempted_sam_eligible"
        counts["sam_eligible"] += 1
    return counts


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

    Prefer newest awards first so SAM Opportunities window hits come before
    older rows that can only be stamped outside_api_window.
    """
    stats: dict[str, Any] = {
        "resolved": 0,
        "external_lookups": 0,
        "by_source": {},
        "by_lookup_status": {},
        "candidates": 0,
        "not_attempted": 0,
    }
    # Newest first — SAM API window is ~1 year; older awards waste the cap.
    indexed = [(i, a) for i, a in enumerate(awards or []) if isinstance(a, dict)]
    indexed.sort(key=lambda pair: _award_date_key(pair[1]), reverse=True)
    for _i, award in indexed:
        carried = _record_carried_quantity(award)
        if carried:
            _apply_evidence(award, carried)
            stats["resolved"] += 1
            src = str(carried.get("quantity_source") or "record")
            stats["by_source"][src] = stats["by_source"].get(src, 0) + 1
            award["quantity_lookup_status"] = "resolved_carried"
            continue
        mc = str(award.get("match_class") or "").upper()
        candidate = (
            award.get("unit_price") in (None, "", "null")
            and award.get("total_award_value") not in (None, "", "null")
            and any(mc.startswith(p) for p in _DERIVATION_CANDIDATE_PREFIXES)
        )
        if not candidate:
            continue
        stats["candidates"] += 1
        if not lookups or stats["external_lookups"] >= max_external_lookups:
            # Distinguish "we never tried" from "public sources exhausted".
            if not award.get("quantity_lookup_status"):
                award["quantity_lookup_status"] = (
                    "not_attempted_lookup_cap"
                    if lookups
                    else "not_attempted_no_lookups"
                )
            stats["not_attempted"] += 1
            status = str(award.get("quantity_lookup_status") or "not_attempted")
            stats["by_lookup_status"][status] = (
                stats["by_lookup_status"].get(status, 0) + 1
            )
            continue
        stats["external_lookups"] += 1
        ev = resolve_award_quantity(award, lookups=lookups)
        if ev:
            stats["resolved"] += 1
            src = str(ev.get("quantity_source") or "unknown")
            stats["by_source"][src] = stats["by_source"].get(src, 0) + 1
        status = str(award.get("quantity_lookup_status") or "lookup_ran_no_status")
        stats["by_lookup_status"][status] = stats["by_lookup_status"].get(status, 0) + 1
    return stats
