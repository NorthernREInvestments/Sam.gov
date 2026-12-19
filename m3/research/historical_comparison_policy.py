"""Owner historical award comparison policy (mandatory research; exact not required).

Preference order (strongest first):
  1. Exact manufacturer / model / part with comparable quantities
  2. Exact product with different purchase quantities
  3. Technically equivalent products from other manufacturers
  4. Closely comparable products with documented specification differences
  5. Similar government procurements with comparable scope

Exact historical awards are preferred but NEVER required to complete research
or advance to Ready for Quote. After documented, limited search attempts with
no reliable awards → mark historical pricing unavailable (do not fabricate;
do not auto-reject). Prior award winners stay excluded from supplier outreach.
"""

from __future__ import annotations

import re
from typing import Any

from m3.research.historical_match import (
    MATCH_BRAND_OR_EQUAL,
    MATCH_EXACT_ID,
    MATCH_EXACT_MPN,
    MATCH_EXACT_NSN,
    MATCH_MARKET,
    MATCH_NONE,
    MATCH_SPEC,
    parse_quantity_value,
)

# Owner preference ranks (1 = strongest). Lower is better when sorting.
PREF_EXACT_COMPARABLE_QTY = 1
PREF_EXACT_DIFFERENT_QTY = 2
PREF_TECH_EQUIVALENT = 3
PREF_CLOSELY_COMPARABLE = 4
PREF_SIMILAR_SCOPE = 5
PREF_UNUSABLE = 99

PREFERENCE_LABELS = {
    PREF_EXACT_COMPARABLE_QTY: "exact_product_comparable_quantity",
    PREF_EXACT_DIFFERENT_QTY: "exact_product_different_quantity",
    PREF_TECH_EQUIVALENT: "technically_equivalent_other_manufacturer",
    PREF_CLOSELY_COMPARABLE: "closely_comparable_with_spec_differences",
    PREF_SIMILAR_SCOPE: "similar_government_procurement_comparable_scope",
    PREF_UNUSABLE: "unusable_or_unrelated",
}

# Relative qty band: historical qty within this factor of current = "comparable".
_QTY_COMPARABLE_LO = 0.25
_QTY_COMPARABLE_HI = 4.0

_INSTALL_SERVICE_TOKENS = re.compile(
    r"\b(install(?:ation)?|installed|labor|services?|training|maintenance|"
    r"warranty\s+service|site\s+work|turnkey|integration|commissioning)\b",
    re.I,
)
_FREIGHT_TOKENS = re.compile(
    r"\b(freight|shipping|delivery\s+included|fob\s+destination|"
    r"transportation\s+included|landed)\b",
    re.I,
)
_SUPPLY_ONLY_HINT = re.compile(
    r"\b(supply[\s\-]?only|product[\s\-]?only|goods[\s\-]?only|no\s+install)\b",
    re.I,
)

# Reasonable search limits (prevent hammering APIs when nothing exists).
DEFAULT_SEARCH_LIMITS = {
    "max_keywords": 5,
    "max_awards_per_angle": 10,
    "max_angles": 8,
    "max_awards_persisted": 12,
    "max_keys_per_angle": 4,
    "stop_when_exact_and_multi_buyer": True,
    "note": (
        "Historical research is mandatory to attempt within these caps. "
        "Exact awards are not mandatory. Exhaustion after documented attempts "
        "→ mark unavailable; do not fabricate; do not auto-reject."
    ),
}

POLICY_SUMMARY = (
    "Prioritize exact product matches; do not require exact matches to complete "
    "research or advance to Ready for Quote. Use strongest comparable evidence "
    "plus commercial market pricing when exact historical unit prices are "
    "unavailable. Never invent unit prices without verified quantities/line costs. "
    "Prior award winners are excluded from supplier outreach."
)


def _blob(row: dict[str, Any]) -> str:
    parts = [
        row.get("product"),
        row.get("description"),
        row.get("notes"),
        row.get("match_reason"),
        row.get("award_description"),
        (row.get("award_detail") or {}).get("description")
        if isinstance(row.get("award_detail"), dict)
        else None,
        row.get("scope_notes"),
        " ".join(str(x) for x in (row.get("similarities") or []) if x)
        if isinstance(row.get("similarities"), list)
        else row.get("similarities"),
        " ".join(str(x) for x in (row.get("differences") or []) if x)
        if isinstance(row.get("differences"), list)
        else row.get("differences"),
    ]
    return " ".join(str(p) for p in parts if p)


def detect_award_composition(row: dict[str, Any]) -> dict[str, Any]:
    """Flag install/services/freight inclusion from award text (never invent)."""
    text = _blob(row)
    explicit = row.get("includes_installation")
    includes_install = (
        bool(explicit)
        if explicit is not None
        else bool(_INSTALL_SERVICE_TOKENS.search(text))
    )
    freight_explicit = row.get("includes_freight")
    includes_freight = (
        bool(freight_explicit)
        if freight_explicit is not None
        else bool(_FREIGHT_TOKENS.search(text))
    )
    services_explicit = row.get("includes_services")
    includes_services = (
        bool(services_explicit)
        if services_explicit is not None
        else includes_install or bool(re.search(r"\bservices?\b", text, re.I))
    )
    supply_only_hint = bool(_SUPPLY_ONLY_HINT.search(text)) and not (
        includes_install or includes_services
    )
    return {
        "includes_installation": includes_install,
        "includes_services": includes_services,
        "includes_freight": includes_freight,
        "supply_only_indicated": supply_only_hint,
        "composition_source": "explicit_fields"
        if any(x is not None for x in (explicit, freight_explicit, services_explicit))
        else ("text_heuristic" if text.strip() else "unknown"),
    }


def composition_compatible_with_current(
    award: dict[str, Any],
    *,
    current_is_supply_only: bool | None = None,
) -> dict[str, Any]:
    """Do not treat install/service-inclusive awards as direct comps for supply-only buys."""
    comp = detect_award_composition(award)
    if current_is_supply_only is None:
        return {
            **comp,
            "direct_comparison_ok": True,
            "accounting_required": False,
            "reason": "current_solicitation_composition_unknown",
        }
    award_has_extra = bool(
        comp.get("includes_installation") or comp.get("includes_services")
    )
    if current_is_supply_only and award_has_extra:
        return {
            **comp,
            "direct_comparison_ok": False,
            "accounting_required": True,
            "reason": (
                "Current solicitation appears supply-only; historical award includes "
                "installation/services — identify and account for those costs before "
                "using as a direct price comparison."
            ),
        }
    if (not current_is_supply_only) and comp.get("supply_only_indicated") and not award_has_extra:
        return {
            **comp,
            "direct_comparison_ok": False,
            "accounting_required": True,
            "reason": (
                "Current solicitation includes installation/services; historical award "
                "appears supply-only — account for missing scope before direct comparison."
            ),
        }
    return {
        **comp,
        "direct_comparison_ok": True,
        "accounting_required": False,
        "reason": "composition_aligned_or_no_conflict_detected",
    }


def quantity_comparability(
    *,
    historical_qty: Any,
    current_qty: float | None,
) -> dict[str, Any]:
    hq = parse_quantity_value(historical_qty)
    cq = float(current_qty) if current_qty not in (None, "") else None
    try:
        cq = float(cq) if cq is not None else None
    except (TypeError, ValueError):
        cq = None
    if hq is None or cq is None or cq <= 0:
        return {
            "status": "unknown",
            "comparable": False,
            "historical_qty": hq,
            "current_qty": cq,
            "ratio": None,
        }
    ratio = hq / cq
    comparable = _QTY_COMPARABLE_LO <= ratio <= _QTY_COMPARABLE_HI
    return {
        "status": "comparable" if comparable else "different",
        "comparable": comparable,
        "historical_qty": hq,
        "current_qty": cq,
        "ratio": round(ratio, 4),
    }


def _is_exact_match(match_class: str) -> bool:
    return match_class in {MATCH_EXACT_NSN, MATCH_EXACT_MPN, MATCH_EXACT_ID}


def preference_rank(
    row: dict[str, Any],
    *,
    current_quantity: float | None = None,
) -> int:
    """Owner preference rank (1 best … 5 similar scope … 99 unusable)."""
    mc = str(row.get("match_class") or "").upper()
    if mc in {MATCH_NONE, "IRRELEVANT", "UNUSABLE"} or "NO_RELIABLE" in mc:
        return PREF_UNUSABLE
    if _is_exact_match(mc):
        qty = quantity_comparability(
            historical_qty=row.get("quantity"), current_qty=current_quantity
        )
        if qty["comparable"]:
            return PREF_EXACT_COMPARABLE_QTY
        return PREF_EXACT_DIFFERENT_QTY
    if mc == MATCH_BRAND_OR_EQUAL or str(row.get("same_product") or "").lower() in {
        "equivalent",
        "tech_equivalent",
        "technically_equivalent",
    }:
        return PREF_TECH_EQUIVALENT
    if mc == MATCH_SPEC:
        return PREF_CLOSELY_COMPARABLE
    if mc == MATCH_MARKET or "MARKET" in mc:
        return PREF_SIMILAR_SCOPE
    # Verified/qualified relevance without exact ID → treat as closely comparable
    rel = str(row.get("relevance") or "").upper()
    if rel in {"VERIFIED_COMPARABLE", "QUALIFIED_COMPARABLE"}:
        return PREF_CLOSELY_COMPARABLE
    return PREF_SIMILAR_SCOPE


def confidence_level(row: dict[str, Any], *, preference: int | None = None) -> str:
    pref = preference if preference is not None else preference_rank(row)
    ai = row.get("ai_validation") if isinstance(row.get("ai_validation"), dict) else {}
    rel_ai = str(ai.get("reliability") or "").strip().lower()
    if rel_ai in {"high", "medium", "low"}:
        return rel_ai
    if pref == PREF_EXACT_COMPARABLE_QTY and row.get("unit_price") not in (None, ""):
        return "high"
    if pref in {PREF_EXACT_COMPARABLE_QTY, PREF_EXACT_DIFFERENT_QTY, PREF_TECH_EQUIVALENT}:
        return "medium"
    if pref in {PREF_CLOSELY_COMPARABLE, PREF_SIMILAR_SCOPE}:
        return "low"
    return "none"


def build_comparison_record(
    row: dict[str, Any],
    *,
    current_quantity: float | None = None,
    current_is_supply_only: bool | None = None,
    source_default: str | None = None,
) -> dict[str, Any]:
    """Canonical fields required for every historical comparison."""
    pref = preference_rank(row, current_quantity=current_quantity)
    qty_cmp = quantity_comparability(
        historical_qty=row.get("quantity"), current_qty=current_quantity
    )
    composition = composition_compatible_with_current(
        row, current_is_supply_only=current_is_supply_only
    )
    unit = row.get("unit_price")
    # Never present a unit price when composition conflict blocks direct comparison
    # unless caller already accounted for differences.
    unit_ok = unit not in (None, "") and (
        composition.get("direct_comparison_ok")
        or bool(row.get("composition_differences_accounted"))
    )
    similarities = row.get("product_similarities") or row.get("similarities")
    if not similarities:
        similarities = [str(row.get("match_reason") or "").strip()] if row.get("match_reason") else []
    if isinstance(similarities, str):
        similarities = [similarities] if similarities.strip() else []
    differences = row.get("material_differences") or row.get("differences") or []
    if isinstance(differences, str):
        differences = [differences] if differences.strip() else []
    if composition.get("accounting_required"):
        diff_note = composition.get("reason")
        if diff_note and diff_note not in differences:
            differences = list(differences) + [diff_note]

    award_number = (
        row.get("award_number")
        or row.get("award_id")
        or row.get("Award ID")
        or row.get("generated_internal_id")
    )
    detail = row.get("award_detail") if isinstance(row.get("award_detail"), dict) else {}
    competing = row.get("competing_bids") or row.get("bidder_count") or detail.get(
        "number_of_offers"
    )

    return {
        "award_number": award_number,
        "award_date": row.get("award_date") or row.get("Start Date") or row.get("date"),
        "award_amount": row.get("total_award_value")
        or row.get("award_amount")
        or row.get("Award Amount")
        or detail.get("total_obligation"),
        "awarded_quantity": qty_cmp.get("historical_qty") or parse_quantity_value(row.get("quantity")),
        "quantity_comparability": qty_cmp.get("status"),
        "unit_price": unit if unit_ok else None,
        "unit_price_suppressed_reason": None
        if unit_ok
        else (
            "composition_mismatch_requires_accounting"
            if unit not in (None, "") and composition.get("accounting_required")
            else (
                "not_supported_by_verified_quantity_or_line_cost"
                if unit in (None, "")
                else None
            )
        ),
        "winning_contractor": row.get("awardee")
        or row.get("Recipient Name")
        or row.get("vendor")
        or row.get("winner"),
        "competing_offers": competing,
        "product_similarities": [str(s)[:300] for s in similarities if s][:8],
        "material_differences": [str(d)[:300] for d in differences if d][:8],
        "includes_installation": composition.get("includes_installation"),
        "includes_services": composition.get("includes_services"),
        "includes_freight": composition.get("includes_freight"),
        "composition_accounting_required": bool(composition.get("accounting_required")),
        "direct_comparison_ok": bool(composition.get("direct_comparison_ok")),
        "confidence_level": confidence_level(row, preference=pref),
        "source": row.get("source")
        or row.get("source_url")
        or source_default
        or "historical_research",
        "source_url": row.get("source_url"),
        "preference_rank": pref,
        "preference_label": PREFERENCE_LABELS.get(pref, "unknown"),
        "match_class": row.get("match_class"),
        "match_reason": row.get("match_reason"),
        "exact_match_required_for_quote_ready": False,
        "exact_match_required_for_research_complete": False,
    }


def enrich_award_with_comparison_policy(
    row: dict[str, Any],
    *,
    current_quantity: float | None = None,
    current_is_supply_only: bool | None = None,
) -> dict[str, Any]:
    """Stamp preference + comparison record onto a normalized award row."""
    a = dict(row)
    pref = preference_rank(a, current_quantity=current_quantity)
    a["preference_rank"] = pref
    a["preference_label"] = PREFERENCE_LABELS.get(pref, "unknown")
    a["quantity_comparability"] = quantity_comparability(
        historical_qty=a.get("quantity"), current_qty=current_quantity
    )
    composition = composition_compatible_with_current(
        a, current_is_supply_only=current_is_supply_only
    )
    a["award_composition"] = composition
    if composition.get("accounting_required") and a.get("unit_price") not in (None, ""):
        # Keep raw for audit; suppress for direct pricing use until accounted.
        a["unit_price_before_composition_gate"] = a.get("unit_price")
        a["unit_price_composition_gated"] = True
        a["unit_price"] = None
        a["notes"] = (
            str(a.get("notes") or "")
            + " Unit price gated: supply vs install/service composition mismatch — "
            + str(composition.get("reason") or "")
        ).strip()
    a["comparison"] = build_comparison_record(
        a,
        current_quantity=current_quantity,
        current_is_supply_only=current_is_supply_only,
    )
    a["confidence_level"] = a["comparison"]["confidence_level"]
    a["exact_historical_match_not_required"] = True
    return a


def sort_awards_by_preference(
    awards: list[dict[str, Any]],
    *,
    current_quantity: float | None = None,
) -> list[dict[str, Any]]:
    def _key(r: dict[str, Any]) -> tuple:
        pref = int(r.get("preference_rank") or preference_rank(r, current_quantity=current_quantity))
        has_unit = 0 if r.get("unit_price") not in (None, "") else 1
        date = str(r.get("award_date") or "")
        return (pref, has_unit, date)

    return sorted(list(awards or []), key=_key)


def infer_current_supply_only(opp_or_raw: Any) -> bool | None:
    """Best-effort: True if current solicitation looks supply-only."""
    raw = opp_or_raw
    if not isinstance(raw, dict):
        raw = getattr(opp_or_raw, "raw_evidence", None)
    if not isinstance(raw, dict):
        return None
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    text = " ".join(
        str(x)
        for x in (
            dual.get("fulfillment_summary"),
            dual.get("shipping_delivery"),
            raw.get("requirement_class"),
            raw.get("what_they_want"),
            " ".join(str(b) for b in (raw.get("fulfillment_blockers") or [])[:6]),
        )
        if x
    )
    if _INSTALL_SERVICE_TOKENS.search(text):
        return False
    req = str(raw.get("requirement_class") or "").lower()
    if "product" in req or "supply" in req:
        return True
    if text.strip():
        return True  # product dual-pass without install tokens → supply-leaning
    return None


def collect_prior_award_winners(*blobs: Any) -> list[str]:
    """Union of prior winners from historical / competitive evidence."""
    names: list[str] = []
    seen: set[str] = set()

    def _add(n: str) -> None:
        key = re.sub(r"[^a-z0-9]", "", n.lower())
        if len(key) < 3 or key in seen:
            return
        seen.add(key)
        names.append(n.strip())

    for blob in blobs:
        if not isinstance(blob, dict):
            continue
        for key in ("prior_winners", "awardees", "winners"):
            for w in blob.get(key) or []:
                if isinstance(w, str) and w.strip():
                    _add(w)
                elif isinstance(w, dict):
                    n = str(
                        w.get("name")
                        or w.get("awardee")
                        or w.get("vendor")
                        or w.get("winning_contractor")
                        or ""
                    ).strip()
                    if n:
                        _add(n)
        for a in blob.get("awards") or []:
            if not isinstance(a, dict):
                continue
            n = str(
                a.get("awardee")
                or a.get("winning_contractor")
                or a.get("recipient_name")
                or a.get("Recipient Name")
                or a.get("vendor")
                or (a.get("comparison") or {}).get("winning_contractor")
                or ""
            ).strip()
            if n:
                _add(n)
    return names[:40]


def _name_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def filter_suppliers_excluding_prior_winners(
    suppliers: list[Any],
    winners: list[str],
) -> dict[str, Any]:
    """Remove prior award winners from prospective supplier outreach lists."""
    win_keys = {_name_key(w) for w in winners if w and _name_key(w)}
    kept: list[Any] = []
    excluded: list[dict[str, Any]] = []
    for s in suppliers or []:
        if isinstance(s, dict):
            name = str(s.get("name") or s.get("supplier") or s.get("company") or "")
        else:
            name = str(s or "")
        key = _name_key(name)
        if key and any(key == w or key in w or w in key for w in win_keys):
            excluded.append({"name": name, "reason": "prior_award_winner_excluded_from_outreach"})
            continue
        kept.append(s)
    return {
        "suppliers": kept,
        "excluded": excluded,
        "excluded_count": len(excluded),
        "policy": "prior_award_winners_never_prospective_suppliers",
    }


def historical_policy_stamp(
    *,
    searched: bool,
    usable_unit_prices: int = 0,
    award_count: int = 0,
    comparable_count: int = 0,
    research_outcome: str | None = None,
) -> dict[str, Any]:
    """Status stamp: research mandatory; exact match not mandatory; no fabricate."""
    unavailable = bool(
        searched
        and usable_unit_prices <= 0
        and award_count <= 0
        and (research_outcome or "")
        in {
            "search_complete_no_relevant_results",
            "exhausted",
            "unavailable",
            "",
        }
    ) or bool(
        searched
        and usable_unit_prices <= 0
        and research_outcome == "search_complete_no_relevant_results"
    )
    return {
        "policy": POLICY_SUMMARY,
        "exact_match_required_for_research_complete": False,
        "exact_match_required_for_ready_for_quote": False,
        "historical_research_mandatory": True,
        "exact_historical_award_mandatory": False,
        "search_limits": dict(DEFAULT_SEARCH_LIMITS),
        "usable_unit_prices": int(usable_unit_prices),
        "award_count": int(award_count),
        "comparable_count": int(comparable_count),
        "historical_pricing_unavailable": unavailable and comparable_count <= 0,
        "use_strongest_comparable_plus_commercial": True,
        "do_not_fabricate": True,
        "do_not_auto_reject_when_unavailable": True,
        "prior_winners_excluded_from_outreach": True,
    }
