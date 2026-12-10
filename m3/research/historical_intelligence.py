"""On-demand historical pricing / competition intelligence for an opportunity.

Does NOT create a historical warehouse. Free sources only on live path.
OpenAI web_search is never invoked here — caller must use openai tools with owner auth.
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
    normalize_award_record,
)
from m3.research.historical_pricing_profile import (
    build_historical_pricing_profile,
    max_supplier_merchandise_cost,
)
from m3.research.historical_usaspending import search_awards_by_keyword


RESEARCH_ANGLES = (
    "A_same_buyer_exact",
    "B_other_federal_agencies",
    "C_manufacturer_part_number",
    "D_state_local",
    "E_comparable_products",
    "F_different_quantities",
    "G_competing_bids",
    "H_current_commercial",
)

# Full titles / solicitation numbers poison USAspending keyword queries.
_TITLE_QTY_PREFIX_RE = re.compile(
    r"(?i)^\s*(?:\d+\s*(?:each|ea\.?|units?|pcs?)\s*[—\-:]\s*|"
    r"(?:true|false|yes|no)\s*[—\-:]\s*)"
)
_STOP_TITLE_WORDS = frozenset(
    {
        "the", "and", "for", "with", "from", "this", "that", "solicitation",
        "synopsis", "combined", "purchase", "request", "quote", "rfq", "rfp",
        "ifb", "more", "lines", "each", "unit", "units", "part", "number",
        "model", "brand", "name", "new", "unused", "supply", "supplies",
    }
)
# Specific product/brand tokens only — never generic nouns (analyzer/welder)
# that flood USAspending with unrelated multi-million awards.
_PRODUCT_FAMILY_RE = re.compile(
    r"(?i)\b("
    r"fieldfox|snap-?on|miller\s+welders?|keysight|interacoustics|equinox|"
    r"welch\s*allyn|grainger|fluke|cisco|dell|lenovo|"
    r"ground\s+power(?:\s+unit)?|gpu"
    r")\b"
)


def empty_research_plan(*, keywords: list[str] | None = None) -> dict[str, Any]:
    return {
        "angles": {
            a: {"status": "not_searched", "observations": 0, "notes": None} for a in RESEARCH_ANGLES
        },
        "keywords": list(keywords or []),
        "sources_searched": [],
        "sources_failed": [],
        "stopping_conditions": {
            "max_keywords": 5,
            "max_awards_per_angle": 10,
            "stop_when_exact_and_multi_buyer": True,
        },
    }


# "Dept OF Defense" → "Dept SNUBBER Assembly" finds nothing and shadowed the real search.
_GENERIC_AGENCY_WORDS = {
    "dept", "department", "us", "u.s", "united", "the", "office", "city", "county",
    "state", "national", "federal", "general", "defense", "agency", "bureau",
}


def _short_product_keywords(title: str | None) -> list[str]:
    """Turn a listing title into short USAspending-safe product tokens."""
    raw = _TITLE_QTY_PREFIX_RE.sub("", str(title or "")).strip()
    if not raw:
        return []
    # Drop trailing / embedded solicitation numbers from the title phrase.
    raw = re.sub(
        r"(?i)\b(?:W\d{3}[A-Z0-9\-]+|FA\d{2,}[A-Z0-9\-]+|47[A-Z]{2,}\d+[A-Z]\d+)\b",
        " ",
        raw,
    )
    raw = re.sub(
        r"(?i)\b(?:solicitation|synopsis|combined|for|the|and)\b",
        " ",
        raw,
    )
    raw = re.sub(r"\s+", " ", raw).strip(" —-:|,")
    out: list[str] = []
    for m in _PRODUCT_FAMILY_RE.finditer(raw):
        tok = re.sub(r"\s+", " ", m.group(1)).strip()
        if tok and tok.lower() not in {x.lower() for x in out}:
            out.append(tok)
    # Mixed alnum model tokens already not covered by mpn.
    for m in re.finditer(
        r"\b([A-Z]{2,}\d{2,}[A-Z0-9\-]{0,16}|\d{1,3}[A-Z]{2,}\d[A-Z0-9\-]{2,16})\b",
        raw,
    ):
        tok = m.group(1)
        if tok.lower() not in {x.lower() for x in out}:
            out.append(tok)
    # Compact product phrase from remaining title words (2–4 tokens).
    words = [
        w
        for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", raw)
        if w.lower() not in _STOP_TITLE_WORDS
    ]
    if len(words) >= 2:
        phrase = " ".join(words[:4])
        if phrase.lower() not in {x.lower() for x in out} and len(phrase) <= 48:
            out.append(phrase)
    return out[:3]


def build_keywords_from_opportunity(item: dict[str, Any]) -> list[str]:
    """Short product identifiers only — never full titles or solicitation numbers.

    Prefer dual-pass / extracted identity (MPN, NSN, manufacturer, product
    description) before title heuristics. USAspending keyword arrays that
    include a long title phrase return zero hits even when a short product
    token (e.g. FieldFox) would match many awards.
    """
    keys: list[str] = []
    for field in ("nsn", "mpn", "part_number", "manufacturer_part_number"):
        val = item.get(field)
        if val and str(val).strip():
            keys.append(str(val).strip()[:64])
    # Dual-pass / line-item identity
    for line in item.get("line_items") or []:
        if not isinstance(line, dict):
            continue
        for field in ("mpn", "part_number", "nsn", "manufacturer_part_number"):
            val = line.get(field)
            if val and str(val).strip():
                keys.append(str(val).strip()[:64])
        desc = str(line.get("description") or line.get("product_name") or "").strip()
        if desc:
            keys.extend(_short_product_keywords(desc)[:2])
        mfr_line = str(line.get("manufacturer") or line.get("brand") or "").strip()
        if mfr_line and len(mfr_line) >= 3:
            keys.append(mfr_line.split()[0][:64])
    mfr = str(item.get("manufacturer") or item.get("brand") or "").strip()
    title_blob = str(item.get("title") or item.get("display_title") or "")
    product_desc = str(
        item.get("product_description")
        or item.get("what_they_want")
        or item.get("buying_profile_summary")
        or ""
    )
    keys.extend(_short_product_keywords(title_blob))
    if product_desc:
        keys.extend(_short_product_keywords(product_desc)[:2])
    family = _short_product_keywords(title_blob) or _short_product_keywords(product_desc)
    if mfr and family:
        mfr0 = mfr.split()[0]
        fam0 = family[0]
        if fam0.lower().startswith(mfr0.lower()):
            keys.append(fam0[:64])
        else:
            keys.append(f"{mfr0} {fam0}"[:64])
    elif mfr and len(mfr) >= 4:
        keys.append(mfr.split()[0][:64])
    agency = str(item.get("buyer") or item.get("buyer_name") or item.get("agency") or "").strip()
    if agency and family:
        # Agency + product often surfaces same-buyer awards without burying hits.
        agency_tok = agency.split()[0][:24]
        if len(agency_tok) >= 3 and agency_tok.lower().strip(".,") not in _GENERIC_AGENCY_WORDS:
            keys.append(f"{agency_tok} {family[0]}"[:64])
    cat = item.get("product_category")
    if cat and str(cat).strip():
        keys.append(str(cat).strip()[:64])
    body = str(item.get("body_text") or "")
    if body and len(keys) < 4:
        keys.extend(_short_product_keywords(body.splitlines()[0] if body.splitlines() else body))
    seen: set[str] = set()
    out: list[str] = []
    for k in keys:
        lk = k.lower()
        if lk in seen or len(k) < 3:
            continue
        try:
            from m3.research.extract_fields import _SOLICITATION_SHAPED_RE

            if _SOLICITATION_SHAPED_RE.fullmatch(k):
                continue
        except Exception:
            pass
        # Prefer stronger identifiers first; skip keywords fully contained in a
        # stronger token already queued (reduces redundant USAspending calls).
        if any(lk != s and (lk in s or s in lk) and len(s) >= len(lk) for s in seen):
            if not any(c.isdigit() for c in k):
                continue
        seen.add(lk)
        out.append(k)
    # Strong identifiers first
    def _rank(tok: str) -> tuple[int, int]:
        t = tok.lower()
        if any(c.isdigit() for c in tok) and any(c.isalpha() for c in tok):
            return (0, -len(tok))
        if " " in tok:
            return (1, -len(tok))
        return (2, -len(tok))

    out.sort(key=_rank)
    return out[:6]


def _norm_alnum(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def promote_award_against_current(
    award: dict[str, Any],
    *,
    current_mpn: str | None,
    title_keywords: list[str],
) -> dict[str, Any]:
    """Upgrade MARKET_CONTEXT rows when description clearly names our product family.

    Also attaches firm quantities printed in the award description itself
    (e.g. '3 EA KEYSIGHT FIELDFOX ANALYZERS') so totals can become unit prices.
    """
    row = dict(award or {})
    desc = str(row.get("description") or row.get("product") or "")
    desc_n = _norm_alnum(desc)
    if not desc_n:
        return row
    mpn_n = _norm_alnum(current_mpn)
    matched = False
    if mpn_n and len(mpn_n) >= 4 and mpn_n in desc_n:
        row["match_class"] = MATCH_EXACT_MPN
        row["mpn"] = current_mpn
        row["match_reason"] = (
            f"Award description contains current manufacturer part number '{current_mpn}'."
        )
        row["relevance"] = "VERIFIED_COMPARABLE"
        row["single_product"] = True
        matched = True
    elif mpn_n and len(mpn_n) >= 5:
        # Same family stem (N9950D vs N9950B).
        stem = mpn_n[: max(4, len(mpn_n) - 1)]
        if stem in desc_n:
            row["match_class"] = MATCH_BRAND_OR_EQUAL
            row["match_reason"] = (
                f"Award description names a closely related part number family for '{current_mpn}'."
            )
            row["relevance"] = "QUALIFIED_COMPARABLE"
            row["single_product"] = True
            matched = True
    if not matched:
        for kw in title_keywords:
            kn = _norm_alnum(kw)
            if len(kn) < 5:
                continue
            # Avoid upgrading on generic words alone.
            if kn in {"analyzer", "analysers", "welder", "welders", "miller"}:
                continue
            variants = {kn}
            if kn.endswith("s") and len(kn) > 5:
                variants.add(kn[:-1])  # Miller Welders → millerwelder
            if any(v in desc_n for v in variants):
                row["match_class"] = MATCH_BRAND_OR_EQUAL
                row["match_reason"] = (
                    f"Award description matches product-family token '{kw}' from the solicitation."
                )
                row["relevance"] = "QUALIFIED_COMPARABLE"
                row.setdefault("single_product", True)
                matched = True
                break
    if matched and row.get("quantity") in (None, "", "null"):
        found = None
        try:
            from m3.research.historical_quantity import extract_single_quantity_from_text

            found = extract_single_quantity_from_text(desc)
        except Exception:
            found = None
        if found and found.get("quantity"):
            row["quantity"] = found["quantity"]
            row["unit_of_measure"] = found.get("unit_of_measure") or "EA"
            row["quantity_source"] = "usaspending_award_description"
            row["quantity_evidence"] = found.get("quantity_evidence") or desc[:160]
            row["quantity_verified"] = True
            row["single_product"] = True
            if row.get("pricing_type") in {None, "", "total_contract_award_amount"}:
                row["pricing_type"] = "awarded_extended_price"
        elif str(row.get("match_class") or "").upper().startswith("EXACT"):
            # Singular exact-MPN award with no numeric qty → quantity 1 when the
            # description is a short single-product line (no accessory bundles).
            low = desc.lower()
            if (
                " and " not in low
                and "accessories" not in low
                and "kit" not in low
                and len(desc) <= 90
            ):
                row["quantity"] = 1
                row["unit_of_measure"] = "EA"
                row["quantity_source"] = "usaspending_singular_award_description"
                row["quantity_evidence"] = desc[:160]
                row["quantity_verified"] = True
                row["single_product"] = True
                if row.get("pricing_type") in {None, "", "total_contract_award_amount"}:
                    row["pricing_type"] = "awarded_extended_price"
    return row


def _mark_angle(plan: dict[str, Any], angle: str, *, status: str, observations: int = 0, notes: str | None = None) -> None:
    angles = plan.setdefault("angles", {})
    angles[angle] = {"status": status, "observations": observations, "notes": notes}


def research_historical_for_item(
    item: dict[str, Any],
    *,
    live_usaspending: bool = False,
    fixture_awards: list[dict[str, Any]] | None = None,
    commercial_prices: list[dict[str, Any]] | None = None,
    limit: int = 10,
    proposed_bid_value: float | None = None,
    quantity_lookups: list | None = None,
) -> dict[str, Any]:
    """Return normalized historical evidence + multi-angle pricing profile.

    ``live_usaspending`` hits the free USAspending API (no paid credits).
    Offline tests pass ``fixture_awards``.
    """
    keywords = build_keywords_from_opportunity(item)
    plan = empty_research_plan(keywords=keywords)
    raw_items: list[dict[str, Any]] = []
    errors: list[str] = []
    source = "fixture"

    if fixture_awards is not None:
        raw_items = list(fixture_awards)
        plan["sources_searched"].append("fixture")
        _mark_angle(plan, "A_same_buyer_exact", status="searched", observations=len(raw_items))
        _mark_angle(plan, "B_other_federal_agencies", status="searched", observations=len(raw_items))
        if item.get("mpn"):
            _mark_angle(plan, "C_manufacturer_part_number", status="searched", observations=len(raw_items))
        else:
            _mark_angle(plan, "C_manufacturer_part_number", status="no_identifier", notes="mpn_missing")
        _mark_angle(plan, "D_state_local", status="not_available_in_fixture_path", notes="fixture_scope")
        _mark_angle(plan, "E_comparable_products", status="evaluated_from_match_class")
        _mark_angle(plan, "F_different_quantities", status="evaluated_from_records")
        _mark_angle(plan, "G_competing_bids", status="evaluated_from_records")
        _mark_angle(
            plan,
            "H_current_commercial",
            status="searched" if commercial_prices else "not_searched",
            observations=len(commercial_prices or []),
        )
    elif live_usaspending:
        source = "usaspending"
        # Search strong keywords one-at-a-time and merge. Bundling a weak/generic
        # token with a good one lets USAspending return unrelated mega-awards and
        # bury the product hits (sort is by Award Amount desc).
        merged: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        per_kw_limit = max(5, min(int(limit), 15))
        any_ok = False
        cache_hits = 0
        searched_kws: list[str] = []
        for kw in keywords[:5]:
            # Skip near-duplicate keywords already searched this pass.
            kl = kw.lower()
            # Only exact repeats: a longer phrase with zero hits must not hide its core product.
            if any(kl == s.lower() for s in searched_kws):
                continue
            searched_kws.append(kw)
            result = search_awards_by_keyword([kw], limit=per_kw_limit)
            if result.get("cache_hit"):
                cache_hits += 1
            if result.get("ok"):
                any_ok = True
            else:
                errors.extend(result.get("errors") or [f"usaspending_failed:{kw}"])
            for row in result.get("items") or []:
                if not isinstance(row, dict):
                    continue
                aid = str(row.get("award_id") or row.get("generated_internal_id") or "")
                if aid and aid in seen_ids:
                    continue
                if aid:
                    seen_ids.add(aid)
                merged.append(row)
            if result.get("pricing_note"):
                pricing_note = result.get("pricing_note")
        plan["sources_searched"].append("usaspending")
        if not any_ok and keywords:
            plan["sources_failed"].append("usaspending")
            _mark_angle(plan, "B_other_federal_agencies", status="source_failed", notes="usaspending_failed")
        else:
            _mark_angle(
                plan,
                "B_other_federal_agencies",
                status="searched",
                observations=len(merged),
            )
        raw_items = merged[: max(int(limit) * 2, 15)]
        pricing_note = locals().get("pricing_note")
        if item.get("nsn") or item.get("mpn"):
            _mark_angle(plan, "A_same_buyer_exact", status="partial", notes="buyer_filter_applied_in_profile")
            _mark_angle(plan, "C_manufacturer_part_number", status="partial", notes="identifier_matched_in_normalize")
        _mark_angle(plan, "D_state_local", status="not_searched", notes="federal_usaspending_only_this_pass")
        _mark_angle(plan, "E_comparable_products", status="evaluated_from_match_class")
        _mark_angle(plan, "F_different_quantities", status="evaluated_from_records")
        _mark_angle(plan, "G_competing_bids", status="evaluated_from_records")
        _mark_angle(
            plan,
            "H_current_commercial",
            status="searched" if commercial_prices else "not_searched",
            observations=len(commercial_prices or []),
        )
    else:
        pricing_note = "offline_mode_no_live_call"
        return {
            "ok": True,
            "mode": "offline_skipped",
            "keywords": keywords,
            "awards": [],
            "usable_unit_prices": 0,
            "market_context_only": 0,
            "errors": [],
            "note": "Pass live_usaspending=True or fixture_awards for evidence.",
            "pricing_note": pricing_note,
            "research_plan": plan,
            "pricing_profile": None,
        }

    pricing_note = locals().get("pricing_note") or (
        "Award totals become per-unit prices only as total ÷ quantity verified "
        "from the original solicitation (single-product awards, labeled derived)."
    )

    current = {
        "nsn": item.get("nsn"),
        "mpn": item.get("mpn"),
        "title": item.get("title"),
        "buyer": item.get("buyer") or item.get("buyer_name") or item.get("agency"),
        "quantity": item.get("quantity") or item.get("firm_quantity"),
    }
    # Promote product-family hits + description quantities before derivation.
    title_kws = [k for k in keywords if k and k != current.get("mpn") and k != current.get("nsn")]
    promoted_items = [
        promote_award_against_current(
            row,
            current_mpn=str(current.get("mpn") or "") or None,
            title_keywords=title_kws,
        )
        for row in raw_items
        if isinstance(row, dict)
    ]
    family_hits = sum(
        1
        for row in promoted_items
        if str(row.get("match_class") or "").upper()
        not in {"", MATCH_MARKET, "GENERAL_MARKET_CONTEXT_ONLY", "NO_RELIABLE_MATCH"}
    )
    if current.get("mpn") or current.get("nsn"):
        _mark_angle(
            plan,
            "C_manufacturer_part_number",
            status="searched" if family_hits else "searched_no_hits",
            observations=family_hits,
            notes="promoted_from_award_description" if family_hits else None,
        )
    # Locate the original contract behind each promising award and pull its
    # verified quantity — normalize then derives unit = total ÷ quantity.
    quantity_resolution: dict[str, Any] = {"resolved": 0, "external_lookups": 0, "by_source": {}}
    try:
        from m3.research.historical_quantity import attach_verified_quantities

        quantity_resolution = attach_verified_quantities(
            promoted_items, lookups=quantity_lookups, max_external_lookups=20
        )
    except Exception:
        pass
    awards: list[dict[str, Any]] = []
    for row in promoted_items:
        awards.append(
            normalize_award_record(
                row,
                current_nsn=current.get("nsn"),
                current_mpn=current.get("mpn"),
            )
        )

    # Usable unit price requires an actual unit (derived via verified qty or
    # explicit awarded unit) — never a raw award total masquerading as unit $.
    usable = 0
    for a in awards:
        if str(a.get("relevance") or "").upper() in {"MARKET_CONTEXT_ONLY", "IRRELEVANT"}:
            continue
        if a.get("unit_price") in (None, "", "null"):
            continue
        # Reject totals incorrectly stored as unit_price without derivation proof.
        if a.get("unit_price_derived") or str(a.get("pricing_type") or "").lower() in {
            "awarded_unit_price",
            "unit",
            "awarded_unit",
        }:
            usable += 1
            continue
        # Explicit unit with quantity evidence on the row
        if a.get("quantity_verified") or a.get("quantity_source"):
            usable += 1
    context_only = sum(
        1 for a in awards if str(a.get("relevance") or "").upper() == "MARKET_CONTEXT_ONLY"
    )
    exact_matches = sum(
        1
        for a in awards
        if str(a.get("match_class") or "").upper()
        in {
            MATCH_EXACT_NSN,
            MATCH_EXACT_MPN,
            MATCH_EXACT_ID,
            "EXACT_NSN_MATCH",
            "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
            "EXACT_VERIFIED_PRODUCT_IDENTIFIER_MATCH",
        }
    )

    qty = None
    try:
        if current.get("quantity") is not None:
            qty = float(current["quantity"])
    except (TypeError, ValueError):
        qty = None

    profile = build_historical_pricing_profile(
        current_quantity=qty,
        current_buyer=str(current.get("buyer") or "") or None,
        current_nsn=current.get("nsn"),
        current_mpn=current.get("mpn"),
        awards=awards,
        commercial_prices=commercial_prices,
        proposed_bid_value=proposed_bid_value,
    )

    sourcing = None
    bid = proposed_bid_value
    if bid is None and profile.get("recommended_preliminary_bid_range"):
        rng = profile["recommended_preliminary_bid_range"]
        bid = (float(rng["low"]) + float(rng["high"])) / 2.0
    if bid is not None:
        sourcing = max_supplier_merchandise_cost(proposed_bid_value=float(bid))

    derived = sum(1 for a in awards if a.get("unit_price_derived"))
    live_ok = bool(locals().get("any_ok", True))
    if errors and not live_ok and not awards:
        outcome = "temporary_technical_failure"
    elif usable > 0:
        outcome = "usable_evidence"
    elif exact_matches > 0:
        outcome = "partial"  # exact product hit but no verified quantity → no unit $
    elif awards:
        outcome = "search_complete_no_relevant_results"
    else:
        outcome = "search_complete_no_relevant_results"

    return {
        "ok": True,
        "mode": source,
        "keywords": keywords,
        "keywords_searched": list(locals().get("searched_kws") or keywords),
        "cache_hits": int(locals().get("cache_hits") or 0),
        "awards": awards,
        "usable_unit_prices": usable,
        "exact_product_matches": exact_matches,
        "derived_unit_prices": derived,
        "quantity_resolution": quantity_resolution,
        "market_context_only": context_only,
        "errors": errors,
        "pricing_note": pricing_note,
        "research_plan": plan,
        "pricing_profile": profile,
        "sourcing_targets": sourcing,
        "research_outcome": outcome,
        "research_usable": usable > 0,
        "supports_quote_worthy_outreach": bool(
            usable > 0 or context_only > 0 or (profile or {}).get("value_research_priority")
        ),
        "supports_bid_ready_pricing": False,  # never — firm supplier quote still required
        "value_research_priority": bool((profile or {}).get("value_research_priority")),
        "supported_contract_value_range": (profile or {}).get("supported_contract_value_range"),
        "financing_gate_uses_confirmed_committed_value_only": True,
        "missing_historical_observation_is_not_solicitation_noncompliance": True,
    }
