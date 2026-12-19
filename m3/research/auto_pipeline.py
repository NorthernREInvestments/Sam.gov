"""Automatic opportunity research progression — connect existing engines.

After a product Opportunity is UI-ready, this module decides and executes the
next free/deterministic (then budgeted OpenAI) research step. It does not
duplicate historical, supplier, package, dual-pass, readiness, or bid systems —
it calls them.

State lives on Opportunity.raw_evidence["auto_pipeline"] (in-app, not a dump file).
"""

from __future__ import annotations

import os
import re
import threading
import time as _time_mod
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from m3.models import Opportunity, Task, User
from m3.policy.qualification import (
    GROSS_MARGIN_MIN_BEFORE_FINANCING,
    INITIAL_MIN_COMMITTED_AWARD_USD,
    meets_initial_committed_award_threshold,
)

# Ordered research actions (dependencies, not a rigid single path).
ACTION_VALUE = "value_research"
ACTION_HISTORICAL = "historical_pricing"
ACTION_COMPETITIVE = "competitive_intel"
ACTION_SUPPLIER = "supplier_research"
ACTION_PRELIM_FINANCIAL = "prelim_financial"
ACTION_WORTH_GATE = "worth_reviewing_gate"
ACTION_DOC_CAPTURE = "doc_capture"
ACTION_PACKAGE = "package_retrieval"
ACTION_DUAL_PASS = "dual_pass_review"
ACTION_QUOTE_WORTHY = "quote_worthy_eval"
ACTION_SOURCING = "sourcing_queue"
ACTION_BLOCKED_HUMAN = "human_required"
ACTION_DONE = "idle"

PIPELINE_KEY = "auto_pipeline"


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _raw(opp: Opportunity) -> dict[str, Any]:
    return dict(opp.raw_evidence or {}) if isinstance(opp.raw_evidence, dict) else {}


def pipeline_state(opp: Opportunity) -> dict[str, Any]:
    raw = _raw(opp)
    state = dict(raw.get(PIPELINE_KEY) or {})
    state.setdefault("completed", [])
    state.setdefault("outstanding", [])
    state.setdefault("blocked_reason", None)
    state.setdefault("next_action", ACTION_DOC_CAPTURE)
    state.setdefault("enqueued_at", None)
    state.setdefault("updated_at", None)
    state.setdefault("last_error", None)
    return state


def save_pipeline_state(opp: Opportunity, state: dict[str, Any]) -> None:
    raw = _raw(opp)
    state = dict(state)
    state["updated_at"] = _utc()
    raw[PIPELINE_KEY] = state
    opp.raw_evidence = raw
    # Gravity funnel: Worth finish or hard eliminate frees a seat — never soft idle.
    try:
        from m3.research.funnel_cohort import maybe_release_if_terminal

        maybe_release_if_terminal(opp)
    except Exception:
        pass


def enqueue_auto_pipeline(opp: Opportunity, *, reason: str = "promoted_ui_ready") -> dict[str, Any]:
    """Call after a UI-ready product keep. Does not grant Worth Reviewing."""
    state = pipeline_state(opp)
    if not state.get("enqueued_at"):
        state["enqueued_at"] = _utc()
    state["enqueue_reason"] = reason
    state["blocked_reason"] = None
    # Preserve OpenAI product-fit separately from commercial Worth Reviewing.
    raw = _raw(opp)
    if raw.get("openai_kept"):
        raw["openai_product_fit"] = True
    # Clear premature Worth Reviewing until commercial gate passes.
    if raw.get("owner_pursuit_review") and not raw.get("worth_reviewing_commercial"):
        raw["owner_pursuit_review"] = False
    opp.raw_evidence = raw
    # Docs-first: compute from completed set (default empty → doc_capture).
    state["next_action"] = decide_next_action(opp) if state.get("completed") else ACTION_DOC_CAPTURE
    if not state.get("next_action") or state.get("next_action") == ACTION_DONE:
        state["next_action"] = ACTION_DOC_CAPTURE
    save_pipeline_state(opp, state)
    return state


def _parse_qty(value: Any) -> float | None:
    if value is None or value == "":
        return None
    # Boolean True/False (and their string forms) must never become qty 1.0 / junk.
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    import re

    s = str(value).strip().replace(",", "")
    if s.lower() in {"true", "false", "none", "null", "nan"}:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    if not m:
        return None
    try:
        return float(m.group(1))
    except Exception:
        return None


def _is_bogus_quantity(value: Any) -> bool:
    """True for bool / 'True'/'False' pollution that blocks firm-qty valuation."""
    if isinstance(value, bool):
        return True
    if value is None or value == "":
        return False
    return str(value).strip().lower() in {"true", "false"}


def _assign_firm_quantity(opp: Opportunity, value: Any) -> bool:
    """Write opp.quantity only when value parses as a real firm number."""
    q = _parse_qty(value)
    if q is None:
        return False
    opp.quantity = str(int(q) if q == int(q) else q)[:120]
    return True


def _hist_sam_api_allowed() -> bool:
    """Owner gate: historical pricing must not spend SAM API by default."""
    try:
        from m3.config import get_settings

        return bool(get_settings().hist_sam_api_enabled)
    except Exception:
        return False


def _firm_qty_from_line_items(line_items: Any) -> float | None:
    """Single-product firm qty from dual/doc line_items (sum only when one product)."""
    lines = [li for li in (line_items or []) if isinstance(li, dict)]
    product_qtys: list[float] = []
    for li in lines:
        desc = str(li.get("description") or "")
        if line_description_is_debris(desc):
            continue
        if _NON_PRODUCT_LINE_RE.search(desc) or _OPTION_LINE_RE.search(desc):
            continue
        q = _parse_qty(li.get("quantity") or li.get("qty"))
        if q is not None and q > 0:
            product_qtys.append(q)
    if len(product_qtys) == 1:
        return product_qtys[0]
    if len(product_qtys) > 1:
        # Multi-line buys keep per-line math; scalar qty is the primary line only
        # when descriptions collapse to one product key.
        return product_qtys[0]
    return None


def _sync_dual_line_items_into_capture(opp: Opportunity) -> dict[str, Any]:
    """After dual completes: mirror line qty/MPN into capture so value/hist see them.

    Failure mode: dual has firm line_items but opp.quantity / doc_capture stay
    empty → value_unknown → idle. Cheap local sync; no API calls.
    """
    from sqlalchemy.orm.attributes import flag_modified

    raw = _raw(opp)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    lines = [li for li in (dual.get("line_items") or []) if isinstance(li, dict)]
    if not lines:
        return {"synced": False, "reason": "no_dual_lines"}

    changed = False
    dc = dict(raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {})
    if not (dc.get("line_items") or []):
        dc["line_items"] = lines
        changed = True

    qty = _firm_qty_from_line_items(lines)
    if qty is not None:
        if _assign_firm_quantity(opp, qty):
            changed = True
        if _parse_qty(dc.get("quantity")) is None:
            dc["quantity"] = qty
            changed = True
        if _parse_qty(dual.get("quantity")) is None:
            dual = dict(dual)
            dual["quantity"] = qty
            raw["dual_pass"] = dual
            changed = True
        if _parse_qty(raw.get("quantity")) is None:
            raw["quantity"] = qty
            changed = True

    # Promote first usable MPN/NSN onto opportunity-level identifiers.
    for li in lines:
        mpn = str(li.get("mpn") or li.get("part_number") or li.get("manufacturer_part_number") or "").strip()
        nsn = str(li.get("nsn") or "").strip()
        if mpn and not str(raw.get("mpn") or "").strip():
            raw["mpn"] = mpn[:120]
            changed = True
        if nsn and not str(raw.get("nsn") or raw.get("NSN") or "").strip():
            raw["nsn"] = nsn[:32]
            changed = True
        if mpn or nsn:
            break

    if changed:
        raw["doc_capture"] = dc
        raw["dual_line_sync"] = {"at": _utc(), "line_count": len(lines), "quantity": qty}
        opp.raw_evidence = raw
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
    return {"synced": changed, "quantity": qty, "line_count": len(lines)}


def _current_solicitation_quantity(opp: Opportunity) -> float | None:
    """Firm qty for valuation — local evidence only (no SAM fetch)."""
    from m3.research.valuation import parse_title_quantity

    raw = _raw(opp)
    qty = _parse_qty(opp.quantity or raw.get("quantity"))
    if qty is not None:
        return qty
    # Free text: only an explicit leading "10 EA — Product"; "48--VALVE" is a supply class.
    qty = parse_title_quantity(raw.get("what_they_want"))
    if qty is not None:
        return qty
    dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    qty = _parse_qty(dc.get("quantity"))
    if qty is not None:
        return qty
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    qty = _parse_qty(dual.get("quantity"))
    if qty is not None:
        return qty
    profile = dual.get("buying_profile") if isinstance(dual.get("buying_profile"), dict) else {}
    qty = _parse_qty(profile.get("quantity"))
    if qty is not None:
        return qty
    # Dual/doc line_items often hold the only firm qty after OpenAI extract.
    qty = _firm_qty_from_line_items(dual.get("line_items"))
    if qty is not None:
        return qty
    qty = _firm_qty_from_line_items(dc.get("line_items"))
    if qty is not None:
        return qty
    return parse_title_quantity(opp.display_title or raw.get("display_title"))


# Absurd "unit prices" from bad MPN hits (Kubota dump trucks ← $149M ship repair).
_ABSURD_UNIT_PRICE_USD = 500_000.0


def _sane_hist_unit_price(raw: Any) -> float | None:
    try:
        price = float(raw)
    except (TypeError, ValueError):
        return None
    if price <= 0 or price >= _ABSURD_UNIT_PRICE_USD:
        return None
    return price


_FAKE_UNIT_SOURCE_RE = re.compile(
    r"(?i)\b(bench|benchmark|invented|placeholder|synthetic)\b"
)
_UNSOURCED_COMMERCIAL_LABELS = {
    "commercial_or_manufacturer_price",
    "commercial_benchmark",
    "market_benchmark_prior_dotd_estimate",
    "market_benchmark",
}


def _award_verified_unit_source(a: dict[str, Any]) -> bool:
    """True only when an award may drive usable hist unit $ / Worth.

    Invented commercial benches (BENCH-* ids, *benchmark* sources, commercial
    labels without an http source_url) must never clear value or Worth.
    Verified channels: USAspending/FPDS/catalog/buyer with sane unit $.
    """
    if not isinstance(a, dict):
        return False
    if _sane_hist_unit_price(a.get("unit_price")) is None:
        return False
    if str(a.get("relevance") or "").upper() in {"IRRELEVANT", "UNUSABLE", "MARKET_CONTEXT_ONLY"}:
        return False
    award_id = str(a.get("award_id") or a.get("piid") or "").upper()
    if award_id.startswith("BENCH") or "-BENCH" in award_id or award_id.endswith("BENCH"):
        return False
    source = str(a.get("source") or "").strip().lower()
    url = str(a.get("source_url") or "").strip()
    blob = f"{source} {url} {a.get('evidence_class') or ''}".lower()
    if _FAKE_UNIT_SOURCE_RE.search(blob):
        return False
    if source in _UNSOURCED_COMMERCIAL_LABELS and not url.startswith("http"):
        return False
    # A contract total is not a unit price unless the award's quantity was
    # actually read from the record (assumed "1 unit" does not count).
    qty_src = str(a.get("quantity_source") or "").lower()
    if "single_unit" in qty_src or "assumed" in qty_src:
        return False
    detail = a.get("award_detail") if isinstance(a.get("award_detail"), dict) else {}
    total = detail.get("total_obligation") or a.get("total_obligation") or a.get("award_amount")
    try:
        total_is_unit = total is not None and abs(float(total) - float(a.get("unit_price"))) < 0.01
    except (TypeError, ValueError):
        total_is_unit = False
    if total_is_unit and not qty_src:
        return False
    if any(
        tok in blob
        for tok in (
            "usaspending",
            "catalog",
            "fpds",
            "sam.gov",
            "buyer_published",
            "scientificsales",
            "kubota",
            "store.dex.com",
            "austin_po",
            "austintexas.gov",
            "california_scprs",
            "data.ca.gov",
        )
    ):
        return True
    if url.startswith("http"):
        return True
    return False


_UNUSABLE_MATCH_LABELS = {"UNUSABLE", "NO_RELIABLE_MATCH", "MARKET_CONTEXT_ONLY", "IRRELEVANT"}


def _profile_unit_price_trusted(hist: dict[str, Any] | None) -> bool:
    """A profile's representative unit $ counts only if an award behind it is usable."""
    hist = hist or {}
    profile = hist.get("pricing_profile") if isinstance(hist.get("pricing_profile"), dict) else {}
    pool = [a for a in (profile.get("awards") or hist.get("awards") or []) if isinstance(a, dict)]
    return any(
        _award_verified_unit_source(a)
        and str(a.get("relevance") or "").upper() not in _UNUSABLE_MATCH_LABELS
        and str(a.get("match_class") or "").upper() not in _UNUSABLE_MATCH_LABELS
        for a in pool
    )


def _count_usable_hist_unit_prices(awards: list[dict[str, Any]] | None) -> int:
    n = 0
    for a in awards or []:
        if not isinstance(a, dict):
            continue
        if not _award_verified_unit_source(a):
            continue
        if (
            a.get("unit_price_derived")
            or a.get("quantity_verified")
            or str(a.get("quantity_source") or "").strip()
        ):
            n += 1
    return n


def _hist_award_key(award: dict[str, Any]) -> str:
    return str(award.get("award_id") or award.get("generated_internal_id") or "").strip()


def _hist_review_candidates(awards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Awards that could move a price: product-matched or already carrying a unit $."""
    out = []
    for a in awards:
        if not isinstance(a, dict) or not _hist_award_key(a):
            continue
        mc = str(a.get("match_class") or "").upper()
        priced = a.get("unit_price") not in (None, "", "null")
        if priced or (mc and mc not in {"GENERAL_MARKET_CONTEXT_ONLY", "NO_RELIABLE_MATCH", "MARKET_CONTEXT_ONLY"}):
            out.append(a)
    out.sort(key=lambda a: (a.get("unit_price") in (None, "", "null"), not str(a.get("match_class") or "").upper().startswith("EXACT")))
    return out[:12]


def _norm_ws(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _verdict_key(key: Any) -> str:
    return str(key or "").strip().strip("[]").strip()


def _id_norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def apply_historical_verdicts(
    awards: list[dict[str, Any]],
    verdicts: dict[str, Any],
    current_ids: set[str] | None = None,
) -> int:
    """Apply kept OpenAI review verdicts to award rows (idempotent).

    A verdict can only remove or downgrade an award, or supply a quantity it
    quoted verbatim from the award's own description (code re-checks the quote
    and does the division). It never supplies a price. When the current buy
    names a part number / NSN, a match counts only if the award shows one of them.
    """
    verdicts = {_verdict_key(k): v for k, v in (verdicts or {}).items()}
    ids = {i for i in (current_ids or set()) if len(i) >= 5}
    changed = 0
    for a in awards:
        if not isinstance(a, dict):
            continue
        v = verdicts.get(_hist_award_key(a))
        if not isinstance(v, dict):
            continue
        a["ai_validation"] = {k: v.get(k) for k in ("same_product", "matched_line", "relevant", "winner_type", "reliability", "reason")}
        same = str(v.get("same_product") or "").lower()
        if ids and same in {"exact", "equivalent"}:
            award_text = _id_norm(
                " ".join(str(a.get(k) or "") for k in ("nsn", "national_stock_number", "part_number", "manufacturer_part_number", "mpn", "description"))
            )
            if not any(i in award_text for i in ids):
                same = "unclear"
                a["ai_validation"]["same_product"] = "unclear"
                a["ai_validation"]["identifier_check"] = "award_shows_no_matching_part_number_or_nsn"
        rel = str(a.get("relevance") or "").upper()
        if v.get("relevant") is False or same == "different":
            if rel != "IRRELEVANT":
                a.setdefault("relevance_before_ai", a.get("relevance"))
                a["relevance"] = "IRRELEVANT"
                changed += 1
            continue
        if same not in {"exact", "equivalent"}:
            if rel not in {"IRRELEVANT", "MARKET_CONTEXT_ONLY"}:
                a.setdefault("relevance_before_ai", a.get("relevance"))
                a["relevance"] = "MARKET_CONTEXT_ONLY"
                changed += 1
            continue
        if a.get("unit_price") not in (None, "", "null") or not v.get("quantity_is_single_product"):
            continue
        try:
            qty = float(v.get("quantity"))
            total = float(a.get("total_award_value"))
        except (TypeError, ValueError):
            continue
        quote = _norm_ws(v.get("quantity_quote"))
        desc = _norm_ws(" | ".join(str(a.get(k) or "") for k in ("description", "quantity_evidence")))
        qty_txt = str(int(qty)) if qty == int(qty) else str(qty)
        if not (qty >= 1 and total > 0 and quote and quote in desc and re.search(rf"(?<![\d.]){re.escape(qty_txt)}(?![\d])", quote)):
            continue
        a["quantity"] = qty
        a["quantity_source"] = "ai_reviewed_award_description"
        a["quantity_evidence"] = str(v.get("quantity_quote"))[:200]
        a["unit_price"] = round(total / qty, 2)
        a["unit_price_derived"] = True
        changed += 1
    return changed


def current_identifiers(opp: Opportunity) -> set[str]:
    """Normalized part numbers / NSNs the current buy names (opportunity + lines)."""
    raw = _raw(opp)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    vals = [raw.get("nsn"), raw.get("NSN"), raw.get("mpn"), dual.get("nsn"), _opportunity_mpn(opp)]
    for li in dual.get("line_items") or []:
        if isinstance(li, dict):
            vals += [li.get("nsn"), li.get("mpn"), li.get("part_number"), li.get("manufacturer_part_number")]
    return {n for n in (_id_norm(v) for v in vals if v) if len(n) >= 5}


def historical_review_pending(raw: dict[str, Any]) -> bool:
    """True when a priced historical award has not been through the OpenAI review."""
    hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    verdicts = {_verdict_key(k) for k in ((raw.get("historical_validation") or {}).get("verdicts") or {})}
    return any(
        _award_verified_unit_source(a) and _hist_award_key(a) not in verdicts
        for a in hist.get("awards") or []
        if isinstance(a, dict)
    )


def sync_historical_pricing_into_opportunity(
    opp: Opportunity,
    *,
    awards: list[dict[str, Any]] | None = None,
    reopen_downstream: bool = True,
) -> dict[str, Any]:
    """Rebuild pricing profile from usable hist unit $ and re-run value research.

    Call after any path that newly derives unit prices (archive apply, free
    lookups, hist step) so estimated_value_* actually consume what we have.
    Does not call SAM.gov.
    """
    from m3.research.historical_pricing_profile import build_historical_pricing_profile

    raw = _raw(opp)
    hist = dict(raw.get("historical_research") or {})
    if awards is not None:
        hist["awards"] = awards
    awards_list = [a for a in (hist.get("awards") or []) if isinstance(a, dict)]
    verdicts = (raw.get("historical_validation") or {}).get("verdicts") or {}
    if verdicts:
        apply_historical_verdicts(awards_list, verdicts, current_identifiers(opp))
    profile_awards = [a for a in awards_list if str(a.get("relevance") or "").upper() not in {"IRRELEVANT", "UNUSABLE"}]
    usable = _count_usable_hist_unit_prices(awards_list)
    prior_profile = hist.get("pricing_profile") if isinstance(hist.get("pricing_profile"), dict) else {}
    qty = _current_solicitation_quantity(opp)
    nsn = raw.get("nsn") or raw.get("NSN")
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    if not nsn:
        nsn = dual.get("nsn")
    from m3.research.historical_comparison_policy import (
        collect_prior_award_winners,
        historical_policy_stamp,
        infer_current_supply_only,
    )

    profile = build_historical_pricing_profile(
        current_quantity=qty,
        current_buyer=opp.buyer_name,
        current_nsn=str(nsn) if nsn else None,
        current_mpn=_opportunity_mpn(opp),
        awards=profile_awards,
        commercial_prices=list(prior_profile.get("commercial_prices") or []),
        current_is_supply_only=infer_current_supply_only(raw),
    )
    hist["awards"] = awards_list
    hist["pricing_profile"] = profile
    hist["usable_unit_prices"] = usable
    hist["research_usable"] = usable > 0
    if usable > 0:
        hist["research_outcome"] = "usable_evidence"
    elif hist.get("research_outcome") == "usable_evidence":
        hist["research_outcome"] = "partial"
    hist["pricing_synced_at"] = _utc()
    hist["quantity_gap_summary"] = _historical_quantity_gap_summary(awards_list)
    hist["owner_comparison_policy"] = historical_policy_stamp(
        searched=True,
        usable_unit_prices=usable,
        award_count=len(awards_list),
        comparable_count=int(profile.get("comparable_product_observations") or 0),
        research_outcome=str(hist.get("research_outcome") or "") or None,
    )
    hist["exact_historical_match_not_required"] = True
    winners = collect_prior_award_winners(
        hist, raw.get("competitive_intel") if isinstance(raw.get("competitive_intel"), dict) else {}
    )
    if winners:
        hist["prior_winners"] = winners
    raw["historical_research"] = hist
    opp.raw_evidence = raw

    if reopen_downstream:
        state = pipeline_state(opp)
        drop = {ACTION_VALUE, ACTION_PRELIM_FINANCIAL, ACTION_WORTH_GATE}
        state["completed"] = [c for c in (state.get("completed") or []) if c not in drop]
        save_pipeline_state(opp, state)

    value_result = _step_value_research(opp)
    return {
        "usable_unit_prices": usable,
        "representative_unit_price": profile.get("representative_unit_price"),
        "estimated_value_min": (
            float(opp.estimated_value_min) if opp.estimated_value_min is not None else None
        ),
        "value_class": (value_result.get("result") or {}).get("class")
        if isinstance(value_result, dict)
        else None,
        "value_source": (value_result.get("result") or {}).get("source")
        if isinstance(value_result, dict)
        else None,
    }


_TOKEN_STOP = {
    "the", "and", "for", "with", "each", "item", "items", "per", "of", "a", "an",
    "to", "in", "on", "ea", "unit", "units", "qty", "quantity", "new", "set",
    "kit", "incl", "including",
}


def _desc_tokens(text: Any) -> set[str]:
    import re

    return {
        w
        for w in re.findall(r"[a-z0-9]+", str(text or "").lower())
        if len(w) > 2 and w not in _TOKEN_STOP
    }


def _opportunity_mpn(opp: Opportunity) -> str | None:
    """Canonical MPN from raw / doc_capture — never invent; never a solicitation #."""
    from m3.research.extract_fields import _clean_mpn_candidate, extract_identity_fields

    raw = _raw(opp)
    # Prefer the most specific dual-pass line MPN (e.g. N9950D-210 over truncated N9950D).
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    line_mpns = _line_item_mpns(dual.get("line_items") if isinstance(dual, dict) else None)
    if line_mpns:
        return line_mpns[0]
    for key in ("mpn", "part_number", "manufacturer_part_number"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            cleaned = _clean_mpn_candidate(val)
            if cleaned:
                return cleaned[:64]
    dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    val = dc.get("manufacturer_part_number")
    if isinstance(val, str) and val.strip():
        cleaned = _clean_mpn_candidate(val)
        if cleaned:
            return cleaned[:64]
    # Last resort: title-only extraction (e.g. PV90-4 in the listing title).
    try:
        ident = extract_identity_fields("", title=str(opp.title or opp.display_title or ""))
        mpn = ident.get("manufacturer_part_number")
        if mpn:
            return str(mpn)[:64]
    except Exception:
        pass
    return None


def _line_item_mpns(line_items: Any) -> list[str]:
    """Unique product MPNs from dual-pass lines, longest/most specific first."""
    from m3.research.extract_fields import _clean_mpn_candidate

    found: list[str] = []
    seen: set[str] = set()
    for line in line_items or []:
        if not isinstance(line, dict):
            continue
        for key in ("mpn", "part_number", "manufacturer_part_number", "model"):
            raw = line.get(key)
            if not isinstance(raw, str) or not raw.strip():
                continue
            # Dual-pass sometimes concatenates alternates: "1113043, 1113083".
            parts = [p.strip() for p in re.split(r"[,/;]+", raw) if p and p.strip()]
            if not parts:
                parts = [raw.strip()]
            for part in parts:
                cleaned = _clean_mpn_candidate(part) or part.strip()
                if not cleaned or len(cleaned) < 3:
                    continue
                # Reject still-compound tokens that slipped through.
                if "," in cleaned or ";" in cleaned:
                    continue
                key_n = cleaned.upper()
                if key_n in seen:
                    continue
                seen.add(key_n)
                found.append(cleaned[:64])
    # Longer identifiers first so N9950D-210 beats a truncated N9950D stem.
    found.sort(key=lambda s: (-len(s), s))
    return found


# Public manufacturer / specialty-distributor search homes (HTTPS only).
_MANUFACTURER_PUBLIC_SEARCH: tuple[tuple[str, str, str], ...] = (
    ("keysight", "Keysight public catalog", "https://www.keysight.com/us/en/search.html/general?keyword="),
    ("licor", "LI-COR public catalog", "https://www.licor.com/search?q="),
    ("li-cor", "LI-COR public catalog", "https://www.licor.com/search?q="),
    ("miller", "Miller Electric public catalog", "https://www.millerwelds.com/search?q="),
    ("fluke", "Fluke public catalog", "https://www.fluke.com/en-us/search#q="),
    ("grainger", "Grainger public catalog", "https://www.grainger.com/search?searchQuery="),
    ("newark", "Newark public catalog", "https://www.newark.com/search?st="),
    ("digikey", "DigiKey public catalog", "https://www.digikey.com/en/products/result?keywords="),
    ("testequity", "TestEquity public catalog", "https://www.testequity.com/search?q="),
)

# Always-on public distributors when an MPN/NSN exists (category-priority set).
# Not gated on manufacturer name — that was why commercial lane returned 0.
_DEFAULT_PUBLIC_DISTRIBUTORS: tuple[tuple[str, str], ...] = (
    ("DigiKey public catalog", "https://www.digikey.com/en/products/result?keywords="),
    ("Newark public catalog", "https://www.newark.com/search?st="),
    ("Mouser public catalog", "https://www.mouser.com/c/?q="),
    ("Grainger public catalog", "https://www.grainger.com/search?searchQuery="),
    ("Provantage public catalog", "https://www.provantage.com/search.htm?q="),
)

_SYNTH_SUPPLIER_RE = re.compile(r"(?i)\bsynth\b|example\.invalid|http-synth|phase1\s+http")


class _PublicSearchTarget:
    """Lightweight supplier-shaped object for manufacturer site search."""

    def __init__(self, name: str, catalog_url: str):
        self.id = None
        self.name = name
        self.catalog_url = catalog_url
        self.website = catalog_url
        self.catalog_login_required = False
        self.api_enabled = False
        self.relationship_status = "research_channel"


def _manufacturer_public_search_targets(
    opp: Opportunity, line_items: list[dict[str, Any]] | None
) -> list[Any]:
    raw = _raw(opp)
    blobs = [
        str(raw.get("manufacturer") or ""),
        str(raw.get("brand") or ""),
        str(opp.title or ""),
    ]
    for line in line_items or []:
        if isinstance(line, dict):
            blobs.append(str(line.get("manufacturer") or ""))
            blobs.append(str(line.get("description") or ""))
    hay = " ".join(blobs).lower()
    out: list[Any] = []
    seen: set[str] = set()
    for needle, name, url in _MANUFACTURER_PUBLIC_SEARCH:
        if needle not in hay:
            continue
        host = url.split("/")[2]
        if host in seen:
            continue
        seen.add(host)
        out.append(_PublicSearchTarget(name, url))
    return out[:4]


def _default_public_distributor_targets(
    opp: Opportunity, line_items: list[dict[str, Any]] | None
) -> list[Any]:
    """Public catalog homes when we have a firm MPN/NSN — independent of brand match."""
    mpns = _line_item_mpns(line_items)
    raw = _raw(opp)
    nsn = str(raw.get("nsn") or raw.get("NSN") or "").strip()
    if not mpns and not nsn and not _opportunity_mpn(opp):
        return []
    out: list[Any] = []
    seen: set[str] = set()
    for name, url in _DEFAULT_PUBLIC_DISTRIBUTORS:
        host = url.split("/")[2]
        if host in seen:
            continue
        seen.add(host)
        out.append(_PublicSearchTarget(name, url))
    return out[:4]


def _is_synth_or_invalid_supplier(supplier: Any) -> bool:
    name = str(getattr(supplier, "name", None) or "")
    url = str(getattr(supplier, "catalog_url", None) or getattr(supplier, "website", None) or "")
    if _SYNTH_SUPPLIER_RE.search(name) or _SYNTH_SUPPLIER_RE.search(url):
        return True
    host = ""
    try:
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").lower()
    except Exception:
        host = ""
    if host.endswith(".invalid") or host.endswith(".example") or "localhost" in host:
        return True
    return False


# Lines that are never a product purchase: freight, data deliverables, option
# quantities (not guaranteed buys), and extraction debris like "each"/"00 EA".
_NON_PRODUCT_LINE_RE = re.compile(
    r"(?i)\b(shipping|freight|handling|delivery\s+charge|delivery\s+address|ship\s+to|"
    r"cdrl|contract\s+data\s+requirements?)\b"
)
_OPTION_LINE_RE = re.compile(r"(?i)\boption(?:al)?\b")
_HIST_LINE_MATCH_MIN = 0.5


def line_description_is_debris(desc: Any) -> bool:
    """True when a 'description' is only numbers / units — an extraction error."""
    text = str(desc or "").strip()
    if not text:
        return True
    words = re.findall(r"[a-z]+", text.lower())
    unitish = {"each", "ea", "eaches", "lot", "lots", "unit", "units", "pc", "pcs", "set", "sets", "box", "bx", "pk", "pkg", "pr", "qty", "quantity"}
    return not words or all(w in unitish for w in words)


def _line_item_value_estimates(
    opp: Opportunity, hist: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Owner ballpark model, per line item: line quantity x best sourced
    unit price — historical government price first (past winner's awarded
    price, age-escalated), then catalog published price, then recorded
    commercial/manufacturer pricing. Every price keeps its source label.

    Historical prices generally lag today's market, so treat them as a
    ballpark floor — never a verified current value. Historical lines also
    get the max buy price per unit that clears the gross-margin floor at
    the historical price — Sam's sourcing target.
    """
    raw = _raw(opp)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    lines = list(dual.get("line_items") or [])
    if not lines:
        dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
        lines = list(dc.get("line_items") or [])
    # Single firm qty + known product: synthesize one priced line so catalog/API
    # unit prices can form a ballpark without waiting on dual-pass AI.
    if not lines:
        qty = _current_solicitation_quantity(opp)
        mpn = _opportunity_mpn(opp)
        title = str(opp.display_title or opp.title or "").strip()
        if qty and (mpn or title):
            lines = [
                {
                    "description": title[:160] or (mpn or "product"),
                    "quantity": qty,
                    "mpn": mpn,
                    "uom": "EA",
                    "synthesized": True,
                }
            ]
    if not lines:
        return []
    # Deduplicate amendment/OCR twin lines so Worth ballparks are not 2–3× inflated
    # (W912CH27QA005 scan tools: same Snap-On CLIN repeated across attachments).
    deduped: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    for line in lines:
        if not isinstance(line, dict):
            continue
        key = (
            re.sub(r"\s+", " ", str(line.get("description") or "").lower()).strip()[:80],
            str(line.get("quantity") or "").strip(),
            str(line.get("mpn") or line.get("part_number") or "").strip().lower(),
        )
        if key in seen_keys and key[0]:
            continue
        seen_keys.add(key)
        deduped.append(line)
    lines = deduped or lines
    hist = hist or {}
    awards: list[tuple[dict[str, Any], float]] = []
    for a in hist.get("awards") or []:
        if not isinstance(a, dict) or not _award_verified_unit_source(a):
            continue
        if str(a.get("relevance") or "").upper() in {"MARKET_CONTEXT_ONLY", "IRRELEVANT"}:
            continue
        price = _sane_hist_unit_price(a.get("unit_price"))
        if price is None:
            continue
        awards.append((a, price))
    profile = hist.get("pricing_profile") or {}
    fallback_unit = (
        profile.get("representative_unit_price") or profile.get("median_unit_price")
        if _profile_unit_price_trusted(hist)
        else None
    )
    if fallback_unit is None and awards:
        fallback_unit = awards[0][1]
    # Non-historical price sources (owner multi-source valuation): catalog
    # published prices matched at the supplier step, and commercial /
    # manufacturer prices recorded in the pricing profile with sources.
    suppliers = raw.get("supplier_research") or {}
    web_prices = raw.get("web_list_prices") if isinstance(raw.get("web_list_prices"), dict) else {}
    dual_for_prices = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    catalog_matches = [
        m
        for m in list(suppliers.get("catalog_matches") or []) + list(web_prices.get("matches") or [])
        if isinstance(m, dict) and m.get("published_price") not in (None, "")
    ]
    # dual.commercial_prices is where the supplier step stores live public hits —
    # must feed valuation (was only reading hist profile, so benchmarks vanished).
    commercial_prices = [
        c
        for c in list(profile.get("commercial_prices") or [])
        + list(dual_for_prices.get("commercial_prices") or [])
        if isinstance(c, dict) and (c.get("unit_price") or c.get("price"))
    ]
    margin = float(GROSS_MARGIN_MIN_BEFORE_FINANCING)
    out: list[dict[str, Any]] = []
    for line in lines:
        if not isinstance(line, dict):
            continue
        desc = str(line.get("description") or "")
        qty = _parse_qty(line.get("quantity"))
        from m3.research.valuation import classify_quantity_basis

        excluded = None
        if line_description_is_debris(desc):
            excluded = "extraction_debris"
        elif _NON_PRODUCT_LINE_RE.search(desc):
            excluded = "non_product_line"
        elif _OPTION_LINE_RE.search(desc):
            excluded = "option_quantity_not_guaranteed"
        if excluded:
            out.append(
                {
                    "description": desc[:160],
                    "quantity": qty,
                    "quantity_text": str(line.get("quantity") or ""),
                    "uom": line.get("uom"),
                    "quantity_basis": "option" if excluded.startswith("option") else "n/a",
                    "unit_price": None,
                    "line_total": None,
                    "max_buy_unit_price": None,
                    "price_source": None,
                    "excluded": excluded,
                }
            )
            continue
        unit: float | None = None
        source: str | None = None
        ltokens = _desc_tokens(desc)
        matched: list[dict[str, Any]] = []
        for a, _price in awards:
            atokens = _desc_tokens(
                a.get("product") or a.get("description") or a.get("title") or ""
            )
            score = (len(ltokens & atokens) / max(1, len(ltokens))) if ltokens else 0.0
            if score >= _HIST_LINE_MATCH_MIN:
                matched.append(a)
        if matched:
            # Average ALL matching historical prices, each escalated to
            # today's dollars first (old prices must not drag it down raw).
            from m3.research.historical_pricing_profile import age_adjusted_unit_average

            adj = age_adjusted_unit_average(matched)
            if adj:
                unit = float(adj["average_unit_price"])
                source = (
                    f"historical_awards_age_adjusted_avg:n={adj['count']},"
                    f"ages {adj['newest_age_years']}-{adj['oldest_age_years']}y"
                )[:110]
        if unit is None and len(lines) == 1 and fallback_unit is not None:
            try:
                unit = float(fallback_unit)
                source = "historical_pricing_profile"
            except Exception:
                unit = None
        if unit is None:
            # Catalog published price (supplier step) — MPN match first,
            # then shared description tokens. Labeled, never a firm quote.
            line_mpn = str(line.get("mpn") or "").strip().lower()
            from m3.services import _normalize_mpn_key

            line_mpn_key = _normalize_mpn_key(line_mpn) if line_mpn else ""
            for m in catalog_matches:
                m_mpn = str(m.get("mpn") or "").strip().lower()
                if line_mpn and m_mpn and (
                    line_mpn == m_mpn
                    or (line_mpn_key and line_mpn_key == _normalize_mpn_key(m_mpn))
                ):
                    unit = float(m["published_price"])
                    source = f"catalog_published_price:{m.get('price_basis') or 'list'}"
                    break
            if unit is None and desc:
                for m in catalog_matches:
                    if str(m.get("description") or "") == desc:
                        unit = float(m["published_price"])
                        source = f"catalog_published_price:{m.get('price_basis') or 'list'}"
                        break
            if unit is None:
                for m in catalog_matches:
                    if str(m.get("price_basis") or "").startswith("web_list_price"):
                        continue
                    mtokens = _desc_tokens(m.get("description"))
                    if ltokens and (ltokens & mtokens):
                        unit = float(m["published_price"])
                        source = f"catalog_published_price:{m.get('price_basis') or 'list'}"
                        break
        if unit is None:
            # Recorded commercial / manufacturer pricing (profile tier-5).
            for c in commercial_prices:
                ctokens = _desc_tokens(
                    c.get("product") or c.get("description") or c.get("title") or ""
                )
                if ltokens and (ltokens & ctokens):
                    unit = float(c.get("unit_price") or c.get("price"))
                    source = (
                        f"commercial_price:{c.get('pricing_type') or 'commercial'}"
                    )[:110]
                    break
        out.append(
            {
                "description": desc[:160],
                "quantity": qty,
                "quantity_text": str(line.get("quantity") or ""),
                "uom": line.get("uom"),
                "quantity_basis": classify_quantity_basis(
                    f"{line.get('quantity') or ''} {desc}"
                ),
                "unit_price": round(unit, 4) if unit is not None else None,
                "line_total": round(qty * unit, 2) if (qty and unit) else None,
                "max_buy_unit_price": round(unit * (1 - margin), 2)
                if unit and str(source or "").startswith("historical")
                else None,
                "price_source": source,
                "synthesized": bool(line.get("synthesized")),
            }
        )
    # The same CLIN extracted twice under different wording (item + spec line,
    # "1 x 10 Big Pig Traps" + "Big Pig Traps") prices identically — count once.
    seen_priced: dict[tuple[float, float, str], str] = {}
    for est in out:
        if est.get("line_total") is None:
            continue
        key = (float(est["quantity"] or 0), float(est["unit_price"] or 0), str(est.get("price_source") or ""))
        if key in seen_priced:
            est["duplicate_of"] = seen_priced[key]
            est["line_total"] = None
            continue
        seen_priced[key] = est["description"]
    return out


# value_estimate_method prefixes written by M3's own value step. Those mirrors
# are refreshable outputs, never inputs ("buyer published") to the next pass.
_AUTO_VALUE_METHODS = (
    "line_items_x_", "qty_x_", "quantity_x_", "buyer_published",
    "catalog_published_price", "commercial_price", "auto_pipeline",
    "historical_pricing_profile", "qty_x_historical_or_commercial_unit",
    "opportunity.committed_award_value",
)


def _is_auto_value_method(method: str | None) -> bool:
    return str(method or "").startswith(_AUTO_VALUE_METHODS)


def _published_estimate_revalidates(est: dict[str, Any]) -> bool:
    """Stored regex estimates must still pass the current extractor rules."""
    from m3.research.valuation import extract_published_estimates

    evidence = str(est.get("evidence") or "")
    if not evidence:
        return False
    amt = float(est.get("amount_min") or 0)
    return any(
        abs(float(e.get("amount_min") or 0) - amt) < 0.01
        for e in extract_published_estimates(evidence, source="revalidate")
    )


def _gather_published_estimates(opp: Opportunity, raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Buyer-published budget/estimate/ceiling signals from stored evidence."""
    from m3.research.valuation import extract_published_estimates

    out: list[dict[str, Any]] = []
    if (
        opp.estimated_value_min is not None or opp.estimated_value_max is not None
    ) and not _is_auto_value_method(opp.value_estimate_method):
        amt_min = float(opp.estimated_value_min or opp.estimated_value_max)
        amt_max = float(opp.estimated_value_max or opp.estimated_value_min)
        # Drop polluted auto mirrors (e.g. Kubota $299M from bad hist MPN).
        if amt_min < _ABSURD_UNIT_PRICE_USD * 20 and amt_max < _ABSURD_UNIT_PRICE_USD * 20:
            out.append(
                {
                    "amount_min": amt_min,
                    "amount_max": amt_max,
                    "kind": "buyer_published_estimate",
                    "source": str(opp.value_estimate_method or "published_estimate"),
                    "evidence": str(opp.value_evidence or "")[:220],
                }
            )
    for est in raw.get("published_estimates") or []:
        if (
            isinstance(est, dict)
            and est.get("amount_min") is not None
            and _published_estimate_revalidates(est)
        ):
            out.append(est)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    for est in dual.get("published_estimates") or []:
        if isinstance(est, dict) and est.get("amount_min") is not None:
            out.append(est)
    texts = " ".join(
        str(x or "")
        for x in (opp.title, raw.get("what_they_want"), raw.get("value_evidence"))
    )
    out.extend(extract_published_estimates(texts, source="listing_text"))
    # De-dupe identical figures.
    seen: set[tuple[float, float]] = set()
    uniq: list[dict[str, Any]] = []
    for est in out:
        k = (float(est["amount_min"]), float(est.get("amount_max") or est["amount_min"]))
        if k in seen:
            continue
        seen.add(k)
        uniq.append(est)
    return uniq[:6]


def _value_class_from_evidence(opp: Opportunity, hist: dict[str, Any] | None = None) -> dict[str, Any]:
    """Classify contract value without inventing numbers."""
    raw = _raw(opp)
    committed = opp.committed_award_value
    if committed is not None:
        gate = meets_initial_committed_award_threshold(float(committed))
        return {
            "class": "verified_current_committed"
            if gate.get("ok")
            else ("confirmed_below_threshold" if gate.get("ok") is False else "unknown"),
            "amount": float(committed),
            "gate": gate,
            "source": "opportunity.committed_award_value",
        }

    from m3.research.valuation import (
        build_value_result,
        classify_quantity_basis,
    )

    qty = _current_solicitation_quantity(opp)
    unit = None
    unit_source = None
    usable = 0
    profile: dict[str, Any] = {}
    if hist:
        usable = int(hist.get("usable_unit_prices") or 0) or _count_usable_hist_unit_prices(
            [a for a in (hist.get("awards") or []) if isinstance(a, dict)]
        )
        profile = hist.get("pricing_profile") or {}
        unit = (
            _sane_hist_unit_price(profile.get("representative_unit_price") or profile.get("median_unit_price"))
            if _profile_unit_price_trusted(hist)
            else None
        )
        if unit is not None:
            unit_source = "historical_awarded_unit_price"
        if unit is None:
            # Average all usable historical prices, age-escalated (owner model).
            from m3.research.historical_pricing_profile import age_adjusted_unit_average

            usable_awards = [
                a
                for a in hist.get("awards") or []
                if isinstance(a, dict)
                and _award_verified_unit_source(a)
                and str(a.get("relevance") or "").upper()
                not in {"MARKET_CONTEXT_ONLY", "IRRELEVANT"}
            ]
            adj = age_adjusted_unit_average(usable_awards)
            if adj and _sane_hist_unit_price(adj.get("average_unit_price")) is not None:
                unit = float(adj["average_unit_price"])
                unit_source = "historical_awarded_unit_price"

    # Per-line-item ballpark (owner model): each line quantity x the best
    # sourced unit price for that product (historical, catalog, commercial).
    line_estimates = _line_item_value_estimates(opp, hist)
    priced_lines = [e for e in line_estimates if e.get("line_total") is not None]

    signals: list[dict[str, Any]] = []
    published = _gather_published_estimates(opp, raw)
    for est in published:
        est_kind = str(est.get("kind") or "buyer_published_estimate")
        # Ceilings / NTE are labeled for display only — never the Worth ballpark
        # amount (owner rule; FA462527Q1006 size-standard/ceiling false $12.5M).
        if est_kind == "contract_ceiling":
            continue
        signals.append(
            {
                "kind": "buyer_published",
                # Conservative: the low end of a published range is the floor.
                "amount": float(est["amount_min"]),
                "amount_max": float(est.get("amount_max") or est["amount_min"]),
                "source": f"{est_kind}:{est.get('source')}",
                "evidence": est.get("evidence"),
                "quantity_basis": "unknown",
            }
        )
    if priced_lines:
        total = round(sum(float(e["line_total"]) for e in priced_lines), 2)
        sources = {str(e.get("price_source") or "") for e in priced_lines}
        all_hist = all(s.startswith("historical") for s in sources)
        signals.append(
            {
                "kind": "line_items_x_sourced_unit_prices",
                "amount": total,
                "source": (
                    "line_items_x_historical_unit_prices"
                    if all_hist
                    else "line_items_x_sourced_unit_prices"
                ),
                "quantity_basis": (
                    "estimated"
                    if any(e.get("quantity_basis") == "estimated" for e in priced_lines)
                    else "firm"
                ),
            }
        )
    # Whole-quantity fallback unit sources: catalog, live supplier API, then
    # commercial profile. Live API hits are paid/metered responses already kept.
    suppliers = raw.get("supplier_research") or {}
    if unit is None:
        for m in suppliers.get("catalog_matches") or []:
            if isinstance(m, dict) and m.get("published_price") not in (None, ""):
                unit = float(m["published_price"])
                unit_source = "catalog_published_price"
                break
    if unit is None:
        for hit in suppliers.get("api_price_lookups") or []:
            if not isinstance(hit, dict) or not hit.get("ok"):
                continue
            if hit.get("unit_price") in (None, ""):
                continue
            unit = float(hit["unit_price"])
            unit_source = "commercial_or_manufacturer_price"
            break
    if unit is None:
        for c in profile.get("commercial_prices") or []:
            if isinstance(c, dict) and (c.get("unit_price") or c.get("price")):
                unit = float(c.get("unit_price") or c.get("price"))
                unit_source = "commercial_or_manufacturer_price"
                break
    # Whole-quantity math only when the schedule has no product lines: with lines
    # present, the header quantity is often a model number or a sum of CLINs.
    has_purchasing_lines = any(
        not e.get("excluded") and not e.get("duplicate_of") and not e.get("synthesized")
        for e in line_estimates
    )
    if qty and unit and not has_purchasing_lines:
        signals.append(
            {
                "kind": "quantity_x_sourced_unit_price",
                "amount": round(float(qty) * float(unit), 2),
                "source": (
                    "qty_x_historical_or_commercial_unit"
                    if unit_source in {"historical_awarded_unit_price", "commercial_or_manufacturer_price"}
                    else f"quantity_x_{unit_source}"
                ),
                "quantity_basis": classify_quantity_basis(opp.quantity or raw.get("quantity")),
                "quantity": qty,
                "unit_price": float(unit),
                "unit_price_source": unit_source,
            }
        )

    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    suppliers = raw.get("supplier_research") if isinstance(raw.get("supplier_research"), dict) else {}
    catalog_matches = suppliers.get("catalog_matches") or []
    api_lookups = suppliers.get("api_price_lookups") or []
    mpn_known = bool(_opportunity_mpn(opp))
    # Honest audit: "searched" means a real attempt, not merely that a stage object exists.
    catalog_attempted = bool(suppliers) and (
        mpn_known or bool(catalog_matches) or int(suppliers.get("imported_catalog_product_count") or 0) > 0
    )
    catalog_found = any(s.get("unit_price_source") == "catalog_published_price" for s in signals) or any(
        str(e.get("price_source") or "").startswith("catalog") for e in priced_lines
    )
    api_price_found = any(
        isinstance(h, dict) and h.get("ok") and h.get("unit_price") not in (None, "")
        for h in api_lookups
    )
    # Catalog URL lists alone are NOT completed pricing research.
    site_prices = int(suppliers.get("public_prices_obtained") or 0)
    site_blob = suppliers.get("site_search") if isinstance(suppliers.get("site_search"), dict) else {}
    site_attempted = int(site_blob.get("attempted_count") or 0) > 0 or site_prices > 0
    api_attempted = bool(api_lookups)
    commercial_attempted = bool(api_attempted or site_attempted or profile.get("commercial_prices"))
    commercial_found = bool(profile.get("commercial_prices")) or api_price_found or site_prices > 0 or any(
        s.get("unit_price_source") == "commercial_or_manufacturer_price" for s in signals
    )
    sources_checked = [
        {"source": "committed_award_value", "found": False, "status": "searched"},
        {
            "source": "buyer_published_estimate",
            "found": bool(published),
            "status": "searched",
        },
        {
            "source": "historical_awarded_unit_price",
            "found": usable > 0,
            "status": "searched" if hist else "not_searched_yet",
        },
        {
            "source": "catalog_published_price",
            "found": catalog_found,
            "status": "searched" if catalog_attempted else "not_searched_yet",
            "reason": None
            if catalog_attempted
            else ("mpn_missing" if not mpn_known else "supplier_research_not_run"),
        },
        {
            "source": "commercial_or_manufacturer_price",
            "found": commercial_found,
            "status": "searched" if commercial_attempted else "not_searched_yet",
            "reason": (
                None
                if commercial_found
                else (
                    "searched_no_price"
                    if commercial_attempted
                    else (
                        "catalog_url_listed_but_not_fetched"
                        if (bool(suppliers.get("online_catalog_sources")) and mpn_known)
                        else "no_api_or_commercial_price_attempt"
                    )
                )
            ),
        },
        {"source": "line_item_quantities", "found": bool(line_estimates), "status": "searched"},
        {
            "source": "solicitation_quantities",
            "found": qty is not None,
            "status": "searched",
        },
    ]
    qbasis = classify_quantity_basis(opp.quantity or raw.get("quantity"))
    if priced_lines:
        qbasis = (
            "estimated"
            if any(e.get("quantity_basis") == "estimated" for e in priced_lines)
            else "firm"
        )
    result = build_value_result(
        signals=signals, sources_checked=sources_checked, quantity_basis=qbasis
    )
    from m3.policy.qualification import (
        PRELIMINARY_PURSUIT_TARGET_USD,
        PRIMARY_PURSUIT_PREFERENCE_USD,
    )
    from m3.research.valuation import classify_purchasing_type

    result["purchasing_type"] = classify_purchasing_type(
        " ".join(
            str(x or "")
            for x in (
                opp.title,
                getattr(opp, "procurement_type", None),
                raw.get("what_they_want"),
                opp.quantity or raw.get("quantity"),
            )
        )
    )
    _amt = result.get("amount")
    result["pursuit_target"] = {
        "target_usd": float(PRELIMINARY_PURSUIT_TARGET_USD),
        "meets": bool(_amt is not None and float(_amt) >= float(PRELIMINARY_PURSUIT_TARGET_USD)),
        "retention_threshold_usd": float(INITIAL_MIN_COMMITTED_AWARD_USD),
        "primary_pursuit_preference_usd": float(PRIMARY_PURSUIT_PREFERENCE_USD),
        "primary_pursuit": bool(
            _amt is not None and float(_amt) >= float(PRIMARY_PURSUIT_PREFERENCE_USD)
        ),
        "note": (
            "$10,000 is the retention floor and the Worth evidence floor when value "
            "is known. Unknown value is not below that floor. $100,000 is the "
            "primary pursuit preference, not a second rejection gate."
        ),
    }
    result["usable_unit_prices"] = usable
    result["line_item_estimates"] = line_estimates
    purchasing_lines = [
        e for e in line_estimates if not e.get("excluded") and not e.get("duplicate_of")
    ]
    result["estimate_partial"] = len(priced_lines) < len(purchasing_lines)
    result["unpriced_line_count"] = len(purchasing_lines) - len(priced_lines)
    result["excluded_line_count"] = len(line_estimates) - len(purchasing_lines)
    result["margin_floor"] = float(GROSS_MARGIN_MIN_BEFORE_FINANCING)
    result["published_estimates"] = published
    if qty is not None:
        result["quantity"] = qty
    if result.get("amount") is not None:
        amount = float(result["amount"])
        gate = meets_initial_committed_award_threshold(amount)
        result["gate"] = gate
        # Partial schedules must not be treated as a confirmed below-$10k reject —
        # missing lines (common on OF336 page-break qty columns) understate value.
        schedule_incomplete = bool(
            result.get("estimate_partial")
            or (isinstance(dual, dict) and dual.get("incomplete_rows"))
            or (isinstance(dual, dict) and dual.get("verified_local_schedule") is False and dual.get("line_items"))
        )
        if not gate.get("ok"):
            if schedule_incomplete and amount < float(INITIAL_MIN_COMMITTED_AWARD_USD):
                result["class"] = "supported_preliminary_estimate"
                result["below_threshold_unconfirmed"] = True
                result["note"] = (
                    "Preliminary amount is under the retention floor, but the "
                    "schedule/pricing coverage is incomplete — not a confirmed reject."
                )
            else:
                result["class"] = (
                    "confirmed_below_threshold"
                    if amount < float(INITIAL_MIN_COMMITTED_AWARD_USD)
                    else "potentially_above_insufficient"
                )
        chosen = next(
            (s for s in signals if s.get("amount") == amount), signals[0] if signals else {}
        )
        if chosen.get("kind") == "quantity_x_sourced_unit_price":
            result["unit_price"] = chosen.get("unit_price")
        if not result.get("below_threshold_unconfirmed"):
            result["note"] = (
                "Ballpark only, from labeled sources (see signals). Not a bid "
                "price and not profitability — firm supplier pricing decides that."
            )
    return result


def _dual_review_complete(dual: dict[str, Any]) -> bool:
    """True when OpenAI dual-pass coverage finished for the package.

    Deterministic extractors may assist buying-profile fields, but they never
    satisfy document understanding. Owner rule 2026-12-05: every viable product
    contract requires comprehensive OpenAI analysis of the solicitation package.
    """
    if not isinstance(dual, dict) or not dual:
        return False
    if dual.get("document_understanding_method") == "deterministic":
        return False
    if dual.get("openai_skipped_reason"):
        return False
    cov = dual.get("coverage")
    if not isinstance(cov, dict):
        summary = dual.get("summary")
        cov = summary.get("coverage") if isinstance(summary, dict) else None
    method = str(dual.get("document_understanding_method") or "").lower()
    openai_method = method in {"openai_dual_pass", "openai", "openai_four_phase"}
    # Dual-pass coverage ledger (pass1+pass2 pages) is OpenAI-shaped proof even
    # when older rows forgot document_understanding_method.
    cov_openai_shaped = bool(
        isinstance(cov, dict)
        and cov
        and int(cov.get("pages_analyzed") or 0) > 0
        and cov.get("pass1_complete")
        and cov.get("pass2_complete")
    )
    openai_proof = openai_method or cov_openai_shaped or bool(
        dual.get("paid_calls") or dual.get("analyzed_at") or dual.get("actual_cost_usd")
    )
    if isinstance(cov, dict) and cov:
        pages_total = int(cov.get("pages_total") or 0)
        package_prep = dual.get("package_prep") if isinstance(dual.get("package_prep"), dict) else {}
        if package_prep.get("truncated") or package_prep.get("docs_omitted"):
            return False
        return bool(
            openai_proof
            and pages_total > 0
            and cov.get("pass1_complete")
            and cov.get("pass2_complete")
            and cov.get("inventory_complete")
            and not cov.get("budget_paused")
            and int(cov.get("pages_analyzed") or 0) >= pages_total
            and int(cov.get("pages_independent_review") or 0) >= pages_total
        )
    # Legacy OpenAI stamp without coverage ledger — only when the OpenAI path
    # stamped the method. Bare review_complete (deterministic assist leftovers)
    # must NOT count as document understanding.
    if dual.get("review_complete") is True:
        return openai_method
    return False


def worth_reviewing_prerequisites(opp: Opportunity) -> dict[str, bool]:
    """Owner rule: Worth Reviewing requires research-complete, not documents-read.

    Canonical evaluator: ``m3.research.research_complete.evaluate_research_completion``.
    Documents OpenAI-reviewed is one component only.
    """
    from m3.research.research_complete import (
        evaluate_research_completion,
        worth_reviewing_prerequisites_from_completion,
    )

    return worth_reviewing_prerequisites_from_completion(evaluate_research_completion(opp))


# Display titles are often "1 EA — …"; real service/construction language
# lives in dual_pass line items. Audit both before Worth Reviewing.
_NOT_BIDDABLE_PRODUCT_RE = re.compile(
    r"(?i)\b("
    r"janitorial|custodial|lodging|billeting|renovation|renovations|"
    r"roof(?:ing)?\s+replacement|roof\s+replacement|fire truck rental|equipment rental|lease of|"
    r"alarm installation|fume hood(?:\s+alarm)?\s+installation|"
    r"tree pruning|pruning services|cleaning services|general cleaning|"
    r"carpet deep cleaning|vocational training|service contract|"
    r"services,\s*non-personal|non-personal\s+services|"
    r"mobilization|selective demolition|"
    r"heating,\s*ventilating|air conditioning|"
    r"software license|saas|perpetual(?:\s+with)?\s+tier|"
    r"concurrent\s*\(shareable\)|maintenance and support|"
    r"aviation fuel|jet fuel|diesel fuel|"
    r"\brental\b|"
    # Civil works / food / space-ops — mis-tagged product_supply was starving
    # OpenAI dual-pass focus (road/LEO/meat ahead of welders/GPUs).
    r"road\s+(?:reconstruction|paving)|bridge\s+repair|highway\s+repair|erfo\b|"
    r"wallkill|subsistence|chewing\s+tobacco|meat\s+and|"
    r"low\s+earth\s+orbit|\bleo\b\s+destin|commercial\s+crew|"
    r"timber\s+sale|forest(?:ry)?\s+(?:prep|preparation)|chippewa\s+nf|"
    r"call\s+center|vehicle\s+insurance|repaint\s+exterior|"
    # Funnel dual pollution 2026-12-06: services/construction mis-tagged product_supply
    r"support\s+services|professional\s+services|cloud\s+support|"
    r"marketplace\s+for\s+acquisition|\bMAPS\b|"
    r"barracks|wastewater|water\s+treatment\s+plant\s+operators?|"
    r"trash\s+removal|refuse\s+removal|\be-?911\b|911\s+evolution|"
    r"\binsurance\b|\boverhaul\b(?!\s+kits?\b)|flush\s+tank|haul\s+systems?|"
    r"lie-?down\s+zone|contractor\s+lie-?down|"
    r"bread\s+requirement|\bcafe\b|life\s+and\s+ad\s*(?:and|&)\s*d|"
    r"commercial\s+corridor|printing:\s*title\s+forms|"
    r"\bhvac\b|rooftop\s+unit|case\s+planning|land\s+lease|"
    r"veg(?:etation)?\s+management|apron\s+replacement|underpass|"
    r"gateway\s+lighting|sustainment\s+program|\bBOA\b|"
    r"e-?cigarettes?|tobacco\s+cessation|related\s+audits|"
    r"site\s+electrical\s+reconfiguration|repair\s+fan|"
    r"codes?\s+enforcement\s+system|early\s+intervention\s+system|"
    r"file\s+number\s*:|file\s+number\b|"
    # Grants / construction vehicles / field work — not reseller product duals.
    r"americorps|grant\s+applications?|\bNDA\b|"
    r"playground|baseball\s+field|field\s+improvements?|"
    r"coarse\s+aggregate|bucket\s+truck|work\s+truck|kenworth|"
    r"incident\s+management\s+response\s+truck|"
    r"communications?\s+support|lump\s+sum\s+contract|"
    # Not a firm product buy — park after docs, do not keep hunting qty.
    r"sources\s+sought|request\s+for\s+information|\brfi\b|industry\s+day|open\s+call\s+for|"
    r"market\s+research|architect-?engineering|\bae\b\s+indefinite|"
    r"indefinite\s+delivery\s+contract|\bidc\b|"
    r"certification\s+course|paramedic\s+training|"
    # Custom print/bind shops only — bare "custom" (e.g. custom stenciling on
    # traffic cones) must NOT hard-kill product RFQs (owner shortlist 2026-12-06).
    # SOW/PWS/brand-name/auth-letter/purchase+install are soft Worth flags elsewhere,
    # not funnel hard-eliminates — real product buys often include that language.
    r"custom\s+(?:printing|print|binding)|printing\s+and\s+binding|"
    r"pre-?production\s+proof|electronic\s+proofs|physical\s+samples|"
    r"embroidery|custom\s+patches|measure\s+and\s+fit|fitting\s+within|"
    # Aerospace OEM custom component — not reseller-shaped.
    r"bearing\s+carbon\s+seal|end\s+item\s+f100"
    # No trailing \b — patterns ending in ':' otherwise never match.
    r")"
)


# First Article Testing (FAT) is a distinct M3 business-rule disqualifier — never
# mislabel it as a generic service-shape hit (Wave S1).
_FIRST_ARTICLE_TEST_RE = re.compile(
    r"(?i)\b(?:first\s+article(?:\s+test(?:ing)?|\s+contractor)?|fat\s+report)\b"
)


def first_article_test_hit(text: str) -> bool:
    """True when text indicates mandatory First Article Testing / FAT report."""
    return bool(_FIRST_ARTICLE_TEST_RE.search(text or ""))


# "Parts Kit, Valve, Overhaul" / "Engine Overhaul Parts" are spare-part buys, not overhaul work.
_OVERHAUL_PARTS_TITLE_RE = re.compile(r"(?i)\bparts?\s*,?\s*kits?\b|\boverhaul\s+(?:parts?|kits?)\b")


def service_shape_hit(text: str, title: str | None = None) -> bool:
    """True when text reads as a non-product buy (service/construction/RFI...)."""
    hits = {m.group(0).lower() for m in _NOT_BIDDABLE_PRODUCT_RE.finditer(text or "")}
    if hits == {"overhaul"} and _OVERHAUL_PARTS_TITLE_RE.search(title if title is not None else text or ""):
        return False
    return bool(hits)


def _historical_usable_for_worth(hist: dict[str, Any]) -> bool:
    """True only with a sane verified unit price — not match-class noise alone.

    Exact/NSN/MPN hits without a usable unit $ must NOT clear Worth. Those seats
    requeue for verified pricing instead of promoting on title-similar awards.
    Invented commercial benches never count.
    """
    for a in hist.get("awards") or []:
        if not isinstance(a, dict):
            continue
        if not _award_verified_unit_source(a):
            continue
        cls = str(a.get("match_class") or a.get("match_type") or "").upper()
        rel = str(a.get("relevance") or "").upper()
        if "MARKET_CONTEXT" in cls or "GENERAL_MARKET" in cls or rel == "MARKET_CONTEXT_ONLY":
            continue
        # Prefer product-relevant matches; still allow sane unit $ from hist profile.
        if any(
            tok in cls
            for tok in (
                "SAME_SOLICITATION",
                "SAME_NSN",
                "SAME_MPN",
                "PRODUCT_MATCH",
                "EXACT",
                "NEAR_EXACT",
                "COMPARABLE",
                "VERIFIED",
            )
        ) or a.get("quantity_verified") or a.get("unit_price_derived"):
            return True
        # Sane unit price with verified qty source counts even without fancy class.
        if a.get("quantity_verified") or str(a.get("quantity_source") or "").strip():
            return True
    return False

_LICENSE_DISQUALIFY_RE = re.compile(
    r"(?i)\b("
    r"contractor'?s?\s*license\s*required|"
    r"must\s*hold\s*(?:a\s*)?(?:valid\s*)?(?:class\s*)?[abc]\-?\s*license|"
    r"licensed\s*contractor\s*only|gc\s*license\s*required|"
    r"dea\s*license|pharmacy\s*license|hazmat\s*endorsement|"
    r"security\s*clearance\s*required|facility\s*clearance\s*required|"
    r"must\s*be\s*licensed\s*(?:and\s*)?bonded"
    r")\b"
)

# Significant fulfillment beyond drop-ship product resale (FieldFox FA486127Q0003:
# 5 days onsite training + 3-year return-to-OEM calibration plan). Incidental
# "training" / warranty language alone must not fire — require on-site days or
# multi-year calibration / OEM return plans.
_ONSITE_TRAINING_OBLIGATION_RE = re.compile(
    r"(?i)\b("
    r"\d+\s*days?\s+of\s+(?:on[- ]?site\s+)?(?:\([^)]*\)\s*)?training|"
    r"on[- ]?site\s+(?:\([^)]*\)\s*)?training|"
    r"onsite\s+(?:\([^)]*\)\s*)?training|"
    r"training\s+included\s+with\s+this\s+purchase|"
    r"(?:provide|perform|include|furnish)\s+(?:on[- ]?site|onsite)\s+training|"
    r"instructor[- ]?led\s+(?:on[- ]?site|onsite)\s+training"
    r")\b"
)
_CALIBRATION_PLAN_OBLIGATION_RE = re.compile(
    r"(?i)\b("
    r"calibration\s+plan|"
    r"return\s+to\s+\w[\w\s\-]{0,40}calibrat|"
    r"(?:multi[- ]?year|\d+\s*years?)\s+(?:of\s+)?(?:return[- ]?to[- ]?\w+\s+)?calibrat|"
    r"calibrat(?:ion|e)\s+(?:plan|service|coverage)\s*[-–—]?\s*(?:return\s+to|\d+\s*years?)"
    r")\b"
)
# Install / remove / commission — not drop-ship product resale
# (FA462527Q1006 blasting booth: installation + remove existing + commissioning).
# Do NOT match bare "installation" — FAR portable defs + PWS storage-prior-to-
# installation killed Pressure Gage / Scan Tools (owner keep) as false positives.
_INSTALLATION_OBLIGATION_RE = re.compile(
    r"(?i)\b("
    r"(?:provide|perform|include|furnish|offerors?\s+shall\s+provide)\s+"
    r"(?:a\s+|the\s+|complete\s+)*installation\b|"
    r"complete\s+installation\b|"
    r"installation\s+and\s+(?:commission(?:ing)?|startup|start[- ]?up)\b|"
    r"\binstall(?:ation)?\s+and\s+(?:commission(?:ing)?|startup|start[- ]?up)\b|"
    r"removal\s+of\s+(?:the\s+)?(?:existing|old)\s+(?:equipment|booth|system)|"
    r"remove\s+(?:and\s+dispose\s+of\s+)?(?:the\s+)?(?:existing|old)\s+(?:equipment|booth|system)|"
    r"install(?:ation)?\s+of\s+(?:the\s+)?(?:new\s+)?(?:media\s+)?(?:blast(?:ing)?\s+)?(?:booth|system|equipment)"
    r")"
)


def _pursuit_text_blob(opp: Opportunity, *, include_summary: bool = False) -> str:
    """Display title + dual-pass lines for bid-fit. Summary is opt-in (scope/license).

    Prefer display_title (built from extracted lines) over raw listing title —
    stale/wrong titles sometimes carry unrelated FAR 'non-personal services' or
    renovation language that must not kill a clear product buy. Package
    summaries are also opt-in for the same boilerplate reason.
    """
    display = (getattr(opp, "display_title", None) or "").strip()
    raw_title = (getattr(opp, "title", None) or "").strip()
    primary = display or raw_title
    raw = _raw(opp)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    lines = " ".join(
        str((li or {}).get("description") or "")
        for li in (dual.get("line_items") or [])
        if isinstance(li, dict)
    )
    parts = [primary, getattr(opp, "product_category", None) or "", lines]
    if include_summary:
        pkg = raw.get("research_package") if isinstance(raw.get("research_package"), dict) else {}
        parts.append(str(pkg.get("summary") or "")[:2000])
        # Clarifications / requirements often hold training & calibration wording
        # that dual line_items may have under-captured (FieldFox accuracy miss).
        for key in ("clarifications", "requirements", "additional_requirements", "notes"):
            val = dual.get(key)
            if isinstance(val, list):
                for item in val[:40]:
                    if isinstance(item, dict):
                        parts.append(
                            str(
                                item.get("source_wording")
                                or item.get("text")
                                or item.get("issue")
                                or item
                            )[:500]
                        )
                    else:
                        parts.append(str(item)[:500])
            elif isinstance(val, str) and val.strip():
                parts.append(val[:2000])
    return "\n".join(parts)


def _package_excerpt_blob(opp: Opportunity) -> str:
    """Join stored package excerpts so schedule obligations survive under-extracted duals.

    FieldFox (FA486127Q0003) kept calibration as a dual line item but left
    ``5 days of onsite training`` only in document text. Worth must still see it.
    """
    try:
        from m3.db import SessionLocal
        from m3.models import PackageDocument, SolicitationPackage

        db = SessionLocal()
        try:
            pkg = (
                db.query(SolicitationPackage)
                .filter(SolicitationPackage.opportunity_id == opp.id)
                .order_by(SolicitationPackage.updated_at.desc())
                .first()
            )
            if not pkg:
                return ""
            docs = (
                db.query(PackageDocument)
                .filter(PackageDocument.package_id == pkg.id)
                .order_by(PackageDocument.created_at.asc())
                .all()
            )
            parts: list[str] = []
            for d in docs:
                excerpt = (d.extracted_excerpt or "").strip()
                if excerpt:
                    parts.append(excerpt[:8000])
                title = (d.original_filename or d.document_title or "").strip()
                if title:
                    parts.append(title)
            return "\n".join(parts)
        finally:
            db.close()
    except Exception:
        return ""


_INSTALL_LINE_ITEM_RE = re.compile(
    r"(?i)^\s*(?:complete\s+)?install(?:ation)?(?:\s+(?:services?|and\s+commissioning))?\s*$"
)


def _fulfillment_obligation_blockers(opp: Opportunity) -> list[str]:
    """Block Worth when schedule includes OEM/on-site services beyond product resale.

    Owner rule: straightforward product resale only. Multi-day on-site training
    and multi-year return-to-OEM calibration must be confirmed fulfillable
    (typically via OEM) before the buy is executable / Worth Reviewing.
    """
    blob = "\n".join(
        [
            _pursuit_text_blob(opp, include_summary=True),
            _package_excerpt_blob(opp),
        ]
    )
    out: list[str] = []
    if _ONSITE_TRAINING_OBLIGATION_RE.search(blob):
        out.append("fulfillment_obligation:onsite_training")
    if _CALIBRATION_PLAN_OBLIGATION_RE.search(blob):
        out.append("fulfillment_obligation:calibration_plan")
    install_hit = bool(_INSTALLATION_OBLIGATION_RE.search(blob))
    if not install_hit:
        dual = _raw(opp).get("dual_pass") if isinstance(_raw(opp).get("dual_pass"), dict) else {}
        for li in dual.get("line_items") or []:
            if not isinstance(li, dict):
                continue
            if _INSTALL_LINE_ITEM_RE.match(str(li.get("description") or "")):
                install_hit = True
                break
    if install_hit:
        out.append("fulfillment_obligation:installation")
    return out


# A notice of intent announces a planned (usually sole-source) award, not an open buy.
_NOTICE_OF_INTENT_RE = re.compile(r"(?i)notice\s*_?of\s*_?intent|intent\s+to\s+(?:award\s+)?sole[\s-]?source")
# The title itself says the buy is a service ("Profiling Services", "Repair Services").
_TITLE_SERVICES_RE = re.compile(r"(?i)\bservices\b")
# FAR contract-type boilerplate that also appears on pure supply buys.
_TITLE_SERVICES_BOILERPLATE_RE = re.compile(
    r"(?i)\bnon[\s-]?personal\s+services\b|\bsupplies\s*(?:and|&|or|/)\s*services\b"
)


def _title_non_product_blocker(opp: Opportunity) -> str | None:
    """Catch service/construction/software/rental buys mis-stored as product_supply.

    Uses title + dual-pass line text — display titles alone are not enough.
    """
    title = f"{getattr(opp, 'title', None) or ''} {getattr(opp, 'display_title', None) or ''}"
    if _NOTICE_OF_INTENT_RE.search(f"{title} {getattr(opp, 'solicitation_number', None) or ''}"):
        return "title_requirement_notice_of_intent"
    if _TITLE_SERVICES_RE.search(_TITLE_SERVICES_BOILERPLATE_RE.sub(" ", title)):
        return "title_requirement_services"
    blob = _pursuit_text_blob(opp, include_summary=False)
    if not blob.strip():
        return None
    try:
        from m3.research.classify import classify_requirement

        clf = classify_requirement(blob[:1500])
    except Exception:
        clf = {}
    cls = str(clf.get("requirement_class") or "")
    if cls in {
        "services",
        "professional_services",
        "maintenance_repair_services",
        "construction",
        "vendor_qualification",
        "software_only",
        "rental_lease",
    }:
        return f"title_requirement_{cls}"
    if clf.get("include_in_product_resale") is False and cls not in {
        "unknown_mixed",
        "not_applicable_non_solicitation",
        "",
    }:
        return f"title_requirement_{cls}"
    if first_article_test_hit(blob):
        return "title_requirement_first_article_testing"
    if service_shape_hit(blob, str(opp.title or "")):
        return "title_requirement_service_shape"
    return None


def _park_hard_to_source_from_free_docs(
    opp: Opportunity,
    *,
    doc_text: str,
    delivery_location: str | None = None,
) -> dict[str, Any] | None:
    """After free PDF/portal text: stop spends on hard-to-source / overseas-only.

    Title screen can miss these; free doc extract is the second gate before
    OpenAI. Returns a step result dict when parked, else None.
    """
    from sqlalchemy.orm.attributes import flag_modified

    from m3.research.product_discovery_config import hard_to_source_from_free_docs

    if not str(doc_text or "").strip() and not str(delivery_location or "").strip():
        return None
    reason = hard_to_source_from_free_docs(
        str(opp.display_title or opp.title or ""),
        str(doc_text or ""),
        delivery_location=str(delivery_location or ""),
    )
    if not reason:
        return None
    raw = dict(_raw(opp))
    stamp = {
        "at": _utc(),
        "result": "reject",
        "reason": reason,
        "source": "free_doc_extract",
        "attachments_required": False,
    }
    raw["title_screen"] = stamp
    raw["disposition"] = {**(raw.get("disposition") or {}), **stamp}
    raw["archived_reason"] = f"free_doc_scope:{reason}"[:160]
    dc = dict(raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {})
    dc.update(
        {
            "at": _utc(),
            "status": "skipped_not_product_or_out_of_scope",
            "scope_reject": reason,
            "scope_reject_source": "free_doc_extract",
            "text_chars": len(str(doc_text or "")),
        }
    )
    raw["doc_capture"] = dc
    pipe = dict(raw.get(PIPELINE_KEY) or {})
    pipe["next_action"] = ACTION_DONE
    pipe["outstanding"] = []
    completed = list(pipe.get("completed") or [])
    for tok in (ACTION_DOC_CAPTURE, ACTION_DONE):
        if tok not in completed:
            completed.append(tok)
    pipe["completed"] = completed
    raw[PIPELINE_KEY] = pipe
    prev = opp.status
    if str(prev or "") != "pursuing":
        opp.status = "archived"
        hist = list(raw.get("status_history") or [])
        hist.append(
            {
                "at": _utc(),
                "from": prev,
                "to": "archived",
                "reason": f"free_doc_scope:{reason}"[:160],
            }
        )
        raw["status_history"] = hist[-30:]
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    try:
        from m3.research.funnel_cohort import release_from_funnel

        release_from_funnel(opp, reason="hard_to_source_free_docs")
    except Exception:
        pass
    return {
        "ok": True,
        "action": ACTION_DOC_CAPTURE,
        "skipped": True,
        "status": "skipped_not_product_or_out_of_scope",
        "reason": reason,
        "parked": True,
    }


def _scope_and_license_blockers(opp: Opportunity) -> list[str]:
    """Hard owner scope: chemicals, perishables, license-gated work."""
    from m3.research.opportunity_checklist_triage import perishable_food_reason
    from m3.research.product_discovery_config import (
        excluded_scope_reason,
        hard_to_source_from_free_docs,
    )

    raw = _raw(opp)
    blob = _pursuit_text_blob(opp, include_summary=True)
    out: list[str] = []
    scope = excluded_scope_reason(blob) or perishable_food_reason(blob)
    if scope:
        out.append(scope)
    # Free PDF/portal extract uses a doc-aware checker (ignores packaging MIL-STDs).
    dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    extracted = str(dc.get("extracted_text") or "")
    if extracted:
        doc_scope = hard_to_source_from_free_docs(
            str(opp.display_title or opp.title or ""),
            extracted,
            delivery_location=str(dc.get("delivery_location") or ""),
        )
        if doc_scope and doc_scope not in out:
            out.append(doc_scope)
    # Bare milk commodities that regex lists can miss in short titles.
    if re.search(r"(?i)\bmilk\b", blob) and not re.search(
        r"(?i)milk\s+(?:crate|jug|carton|dispenser|cooler)\b", blob
    ):
        if not any(str(x).startswith("perishable_food:") for x in out):
            out.append("perishable_food:milk")
    if raw.get("known_disqualifying_obligation"):
        out.append("known_disqualifying_obligation")
    if _LICENSE_DISQUALIFY_RE.search(blob):
        out.append("license_or_clearance_required")
    for b in _fulfillment_obligation_blockers(opp):
        if b not in out:
            out.append(b)
    return out


def evaluate_commercial_promise(opp: Opportunity) -> dict[str, Any]:
    """Cheap commercial-promise pre-check (free evidence only, no flag set).

    Decides whether an opportunity justifies spending on package retrieval +
    OpenAI dual-pass. Product fit alone is insufficient.
    """
    raw = _raw(opp)
    reasons: list[str] = []
    blockers: list[str] = []

    value = dict(raw.get("value_research") or {})
    vclass = str(value.get("class") or "")
    amount = value.get("amount")
    hist = dict(raw.get("historical_research") or {})
    suppliers = dict(raw.get("supplier_research") or {})
    competitive = dict(raw.get("competitive_intel") or {})
    usable = int(hist.get("usable_unit_prices") or 0)
    has_qty = _parse_qty(opp.quantity) is not None

    title_block = _title_non_product_blocker(opp)
    if title_block:
        blockers.append(title_block)
    for b in _scope_and_license_blockers(opp):
        if b not in blockers:
            blockers.append(b)
    if vclass == "confirmed_below_threshold":
        blockers.append("confirmed_below_financing_threshold")

    threshold_ok = False
    known_below_floor = False
    if vclass in {"verified_current_committed", "supported_preliminary_estimate"}:
        gate = value.get("gate") or meets_initial_committed_award_threshold(amount)
        if gate.get("ok"):
            threshold_ok = True
            reasons.append(f"value_{vclass}")
        elif amount is not None and float(amount) > 0 and not gate.get("ok"):
            # Known dollar amount under the $10k floor is a hard Worth reject.
            # Partial/incomplete schedules may still be retained elsewhere, but
            # they must not promote via docs/hist alternate paths.
            known_below_floor = True
            blockers.append("value_not_above_threshold")
            if value.get("below_threshold_unconfirmed") or value.get("estimate_partial"):
                reasons.append("value_partial_below_floor_unconfirmed")
        else:
            blockers.append("value_not_above_threshold")
    elif vclass == "potentially_above_insufficient":
        reasons.append("substantial_purchase_signal_pending_verification")

    hist_usable_worth = _historical_usable_for_worth(hist)
    if hist_usable_worth:
        reasons.append("historical_pricing_evidence")
    if usable > 0 and has_qty and vclass in {"", "value_unknown"}:
        reasons.append("qty_plus_historical_unit_awaiting_value_verification")
    # Post-document path: firm quantity + dual-pass + product-relevant historical
    # pricing (not USAspending market-context noise).
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    if has_qty and hist_usable_worth and _dual_review_complete(dual):
        reasons.append("docs_verified_firm_qty_historical_demand")
    # Complete buying profile = structure for Sam sourcing, NOT alone enough for
    # Worth Reviewing. Owner floor is $10k+ when value is established; unknown
    # value + market-context "awards" must not promote (trailer/hose audits).
    lines_ok, award_ok, ship_ok = _profile_fields_ok(dual) if dual else (False, False, False)
    if lines_ok and award_ok and ship_ok and _dual_review_complete(dual):
        reasons.append("docs_verified_complete_buying_profile")
    if competitive.get("independent_reseller_signal") or competitive.get("prior_winners"):
        reasons.append("competitive_intel_present")
    if (suppliers.get("match_count") or 0) > 0 or suppliers.get("catalog_matches"):
        reasons.append("supplier_leads_present")

    if blockers or known_below_floor:
        promising = False
    elif threshold_ok:
        promising = True
    elif "substantial_purchase_signal_pending_verification" in reasons and (
        "historical_pricing_evidence" in reasons or "supplier_leads_present" in reasons
    ):
        promising = True
    elif "qty_plus_historical_unit_awaiting_value_verification" in reasons and (
        "supplier_leads_present" in reasons or "competitive_intel_present" in reasons
    ):
        promising = True
    elif "docs_verified_firm_qty_historical_demand" in reasons and (
        "supplier_leads_present" in reasons or "competitive_intel_present" in reasons
    ):
        promising = True
    elif "docs_verified_complete_buying_profile" in reasons:
        # Structure yes; Worth no — until value clears the $10k floor.
        promising = False
        if "value_unproven_above_worth_floor" not in blockers:
            blockers.append("value_unproven_above_worth_floor")
    else:
        promising = False
        if "insufficient_commercial_evidence" not in blockers:
            blockers.append("insufficient_commercial_evidence")

    return {
        "worth_reviewing": promising,
        "promising": promising,
        "reasons": reasons,
        "blockers": blockers,
        "value_class": vclass,
        "value_amount": amount,
    }


def evaluate_worth_reviewing(opp: Opportunity) -> dict[str, Any]:
    """Final Worth Reviewing gate — research-complete AND commercial viability.

    Documents-read alone is never enough. Research-complete opportunities that
    lack commercial evidence stay out of Worth Reviewing.
    """
    from m3.research.research_complete import (
        build_research_package,
        evaluate_research_completion,
    )

    decision = evaluate_commercial_promise(opp)
    completion = evaluate_research_completion(opp)
    prereq = worth_reviewing_prerequisites(opp)
    blockers = list(decision.get("blockers") or [])
    for b in completion.get("blockers") or []:
        if b not in blockers:
            blockers.append(b)
    if not completion.get("deadline_open") and "deadline_not_open" not in blockers:
        blockers.append("deadline_not_open")
    if not completion.get("research_complete") and "research_not_complete" not in blockers:
        blockers.append("research_not_complete")
    # Persistent checklist audit — application-enforced GO gate (not Worth alone).
    # AI "research complete" is never enough for supplier-quote GO.
    checklist_audit = None
    go_supplier_ready = False
    try:
        from m3.research.research_checklist import completion_audit

        checklist_audit = completion_audit(opp, persist=True)
        go_supplier_ready = bool(checklist_audit.get("research_complete_for_go"))
        if not go_supplier_ready and "research_checklist_incomplete" not in blockers:
            blockers.append("research_checklist_incomplete")
    except Exception:
        checklist_audit = None
        go_supplier_ready = False
    worth = (
        bool(decision.get("promising"))
        and bool(completion.get("research_complete"))
        and bool(completion.get("deadline_open"))
    )
    package = build_research_package(opp) if worth or completion.get("research_complete") else None
    return {
        **decision,
        "worth_reviewing": worth,
        "go_supplier_ready": go_supplier_ready,
        "blockers": blockers,
        "prerequisites": prereq,
        "research_completion": completion,
        "research_checklist_audit": checklist_audit,
        "documents_read": bool(completion.get("documents_read")),
        "research_complete": bool(completion.get("research_complete")),
        "research_package": package,
    }


def doc_research_base_criteria(opp: Opportunity) -> dict[str, Any]:
    """Base criteria to spend on document download + OpenAI doc-read.

    Deliberately NOT the $350k commercial-promise test: quantities and pricing
    evidence often exist only inside the documents, so gating downloads on
    already-proven value starves the funnel. Base = owner scope + product
    verified + open solicitation. The Worth Reviewing flag still requires
    commercial promise after all research completes.
    """
    from m3.research.opportunity_checklist_triage import perishable_food_reason
    from m3.research.product_discovery_config import excluded_scope_reason

    raw = _raw(opp)
    blockers: list[str] = []
    if (opp.status or "") not in {"saved", "pursuing", "researching"}:
        blockers.append("status_not_active")
    if raw.get("known_disqualifying_obligation"):
        blockers.append("known_disqualifying_obligation")
    title = opp.display_title or opp.title or ""
    title_block = _title_non_product_blocker(opp)
    if title_block:
        blockers.append(title_block)
    for b in _scope_and_license_blockers(opp):
        if b not in blockers:
            blockers.append(b)
    # Keep legacy helpers for callers that only pass title elsewhere.
    scope = excluded_scope_reason(title) or perishable_food_reason(title)
    if scope and scope not in blockers:
        blockers.append(scope)
    req = (opp.requirement_class or "").lower()
    if req in {"services", "service", "construction"}:
        blockers.append(f"requirement_class_{req}")
    stage = (opp.readiness_stage or "").strip()
    product_ok = (
        req in {"product", "products", "goods", "product_supply"}
        or stage in {"product_verified", "quote_worthy", "commercially_verified"}
        or bool(raw.get("openai_product_fit") or raw.get("openai_kept"))
        or bool(raw.get("free_source_keep"))
    )
    # Title classifier overrides a stale product_supply / openai_product_fit label.
    if title_block or any(
        str(b).startswith(
            (
                "excluded_scope:",
                "perishable_food:",
                "license_",
                "hard_to_source:",
                "overseas_shipping:",
            )
        )
        or b == "known_disqualifying_obligation"
        for b in blockers
    ):
        product_ok = False
    if not product_ok:
        blockers.append("product_not_verified")
    if opp.deadline_at is not None:
        dl = opp.deadline_at
        if dl.tzinfo is None:
            dl = dl.replace(tzinfo=timezone.utc)
        if dl < datetime.now(timezone.utc):
            blockers.append("deadline_passed")
    return {"eligible": not blockers, "blockers": blockers}


_SERVICE_LINE_RE = re.compile(
    r"(?i)\b(install(?:ation|ing)?|training|service\s+plan|protection\s+plan|"
    r"maintenance|labor|repair\s+(?:of|services?)|removal|disposal|"
    r"calibration\s+services?|support\s+services?|annual\s+service)\b"
)
_SHIPPING_LINE_RE = re.compile(r"(?i)\b(shipping|freight|delivery|handling)\b")
_SERVICE_TITLE_RE = re.compile(
    r"(?i)\b(replacement\s+of|remove\s+and\s+replace|install(?:ation)?\s+of|"
    r"repair\s+of|maintenance\s+of|training)\b"
)
STANDALONE_PRODUCT_LINE_MIN_USD = 10_000.0


def _standalone_biddable_blocker(opp: Opportunity) -> str | None:
    """Owner rule: Worth needs a product Sam can bid and win by itself.

    All-or-none (or unknown award basis) with installation/training/service
    work bundled in is a service buy. Line-by-line awards that mix services
    still qualify when one product-only line is worth ≥ $10k on its own.
    """
    raw = _raw(opp)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    lines = [l for l in (dual.get("line_items") or []) if isinstance(l, dict)]
    if not lines:
        return None
    service, product = [], []
    for line in lines:
        desc = str(line.get("description") or "")
        if _SERVICE_LINE_RE.search(desc):
            service.append(line)
        elif not _SHIPPING_LINE_RE.search(desc):
            product.append(line)
    if not product:
        return "no_standalone_biddable_product:all_lines_service"
    award = dual.get("award_basis") if isinstance(dual.get("award_basis"), dict) else {}
    per_line = str(award.get("type") or "").lower() == "per_line_item"
    title = f"{opp.title or ''} {opp.display_title or ''}"
    if not per_line:
        if service or _SERVICE_TITLE_RE.search(title):
            return "no_standalone_biddable_product:all_or_none_with_service"
        return None
    if not service:
        return None
    product_desc = {str(l.get("description") or "")[:160] for l in product}
    hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    for est in _line_item_value_estimates(opp, hist):
        if est.get("description") in product_desc and float(est.get("line_total") or 0) >= STANDALONE_PRODUCT_LINE_MIN_USD:
            return None
    return "no_standalone_biddable_product:no_product_line_over_10k"


_IDIQ_TITLE_RE = re.compile(
    r"(?i)\b(IDIQ|ID/IQ|indefinite[\s-]+delivery|indefinite[\s-]+quantity|"
    r"blanket\s+purchase\s+agreement|BPA|basic\s+ordering\s+agreement|requirements\s+contract)\b"
)
# FAR 52.216-22 Indefinite Quantity / 52.216-19 Order Limitations appear only in
# indefinite-quantity contracts.
_IDIQ_CLAUSE_RE = re.compile(
    r"(?i)52\.216-22|52\.216-19|indefinite[\s-]+delivery[\s,/-]+indefinite[\s-]+quantity"
)


def _idiq_blocker(opp: Opportunity) -> str | None:
    """Owner rule (2026-12-10): IDIQ / BPA / ordering agreements are not pursued now."""
    from m3.research.research_complete import normalize_award_type

    raw = _raw(opp)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    award = dual.get("award_basis") if isinstance(dual.get("award_basis"), dict) else {}
    if normalize_award_type(award.get("type")) == "indefinite_delivery":
        return "idiq_not_pursued:award_basis"
    head = f"{getattr(opp, 'title', '') or ''} {getattr(opp, 'display_title', '') or ''} {raw.get('what_they_want') or ''}"
    if _IDIQ_TITLE_RE.search(head):
        return "idiq_not_pursued:listing"
    if _IDIQ_CLAUSE_RE.search(_package_excerpt_blob(opp) or ""):
        return "idiq_not_pursued:indefinite_quantity_clause"
    return None


def apply_worth_reviewing_flag(opp: Opportunity) -> dict[str, Any]:
    decision = evaluate_worth_reviewing(opp)
    raw = _raw(opp)
    standalone = _standalone_biddable_blocker(opp) if decision.get("worth_reviewing") else None
    if standalone:
        decision = dict(decision)
        decision["worth_reviewing"] = False
        decision["blockers"] = list(decision.get("blockers") or []) + [standalone]
    idiq = _idiq_blocker(opp) if decision.get("worth_reviewing") else None
    if idiq:
        decision = dict(decision)
        decision["worth_reviewing"] = False
        decision["blockers"] = list(decision.get("blockers") or []) + [idiq]
    # Sticky owner hold (e.g. CDC mobile labs) — never auto-repromote.
    hold = raw.get("owner_worth_hold")
    if isinstance(hold, dict) and hold.get("reason"):
        decision = dict(decision)
        decision["worth_reviewing"] = False
        blockers = list(decision.get("blockers") or [])
        if "owner_worth_hold" not in blockers:
            blockers.append("owner_worth_hold")
        decision["blockers"] = blockers
    # Hard stop: never stamp Worth on value_unknown / missing amount.
    value = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
    if decision.get("worth_reviewing") and (
        not value.get("amount")
        or str(value.get("class") or "") == "value_unknown"
        or decision.get("value_amount") in (None, "")
        or str(decision.get("value_class") or "") == "value_unknown"
    ):
        decision = dict(decision)
        decision["worth_reviewing"] = False
        decision["promising"] = False
        blockers = list(decision.get("blockers") or [])
        if "value_unproven_above_worth_floor" not in blockers:
            blockers.append("value_unproven_above_worth_floor")
        decision["blockers"] = blockers
    # Hard stop: value built only from invented commercial benches.
    if decision.get("worth_reviewing"):
        hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
        awards = [a for a in (hist.get("awards") or []) if isinstance(a, dict)]
        vsrc = str(value.get("source") or "").lower()
        needs_verified_hist = any(
            tok in vsrc
            for tok in (
                "historical_unit",
                "line_items_x_historical",
                "qty_x_historical",
                "historical_or_commercial",
            )
        )
        catalog = raw.get("supplier_research") if isinstance(raw.get("supplier_research"), dict) else {}
        has_catalog = any(
            isinstance(m, dict)
            and m.get("published_price") not in (None, "")
            and str(m.get("source_url") or "").startswith("http")
            for m in (catalog.get("catalog_matches") or [])
        )
        has_verified_award = any(_award_verified_unit_source(a) for a in awards)
        buyer_ok = "buyer_published" in vsrc or "committed_award" in vsrc or str(value.get("class") or "") == "verified_current_committed"
        if needs_verified_hist and not has_verified_award and not has_catalog and not buyer_ok:
            decision = dict(decision)
            decision["worth_reviewing"] = False
            decision["promising"] = False
            blockers = list(decision.get("blockers") or [])
            if "value_unproven_above_worth_floor" not in blockers:
                blockers.append("value_unproven_above_worth_floor")
            decision["blockers"] = blockers
    # A value built on historical awards waits for the OpenAI evidence review.
    if decision.get("worth_reviewing") and historical_review_pending(raw):
        vsrc = str(value.get("source") or value.get("method") or "").lower()
        if "historical" in vsrc or "line_items" in vsrc:
            decision = dict(decision)
            decision["worth_reviewing"] = False
            decision["blockers"] = list(decision.get("blockers") or []) + ["historical_review_pending"]
    # Unresolved high-severity material conflicts across segments/amendments
    # MUST remain visible and prevent premature commercial qualification.
    dual_cf = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    unresolved_conflicts = [
        d
        for d in (dual_cf.get("discrepancies") or [])
        if isinstance(d, dict)
        and str(d.get("severity") or "").lower() == "high"
        and not d.get("resolved")
    ]
    if unresolved_conflicts:
        raw["unresolved_material_conflicts"] = unresolved_conflicts
        if decision.get("worth_reviewing"):
            decision = dict(decision)
            decision["worth_reviewing"] = False
            blockers = list(decision.get("blockers") or [])
            if "unresolved_material_document_conflicts" not in blockers:
                blockers.append("unresolved_material_document_conflicts")
            decision["blockers"] = blockers
    else:
        raw.pop("unresolved_material_conflicts", None)
    raw["worth_reviewing_commercial"] = bool(decision["worth_reviewing"])
    raw["worth_reviewing_reasons"] = decision.get("reasons") or []
    raw["worth_reviewing_blockers"] = decision.get("blockers") or []
    raw["owner_pursuit_review"] = bool(decision["worth_reviewing"])
    raw["documents_read"] = bool(decision.get("documents_read"))
    raw["research_complete"] = bool(decision.get("research_complete"))
    # Keep commercial_promise stamp in lockstep with live eval — stale
    # promising=false + Worth=true confused audits after install-hygiene restore.
    promise = evaluate_commercial_promise(opp)
    raw["commercial_promise"] = {
        "promising": bool(promise.get("promising")) and not (
            isinstance(hold, dict) and hold.get("reason")
        ),
        "reasons": promise.get("reasons") or [],
        "blockers": (
            list(promise.get("blockers") or []) + (["owner_worth_hold"] if isinstance(hold, dict) and hold.get("reason") else [])
        ),
        "at": _utc(),
    }
    completion = decision.get("research_completion")
    if isinstance(completion, dict):
        raw["research_completion"] = {
            "ok": completion.get("ok"),
            "documents_read": completion.get("documents_read"),
            "blockers": completion.get("blockers") or [],
            "missing": completion.get("missing") or [],
            "exhausted_incomplete": completion.get("exhausted_incomplete") or [],
            "at": _utc(),
        }
    if decision.get("research_package"):
        raw["research_package"] = decision["research_package"]
    # worth_reviewing_at is refreshed on every re-check; worth_entered_at is the
    # moment this row last joined Worth and only moves on a real transition.
    history = [h for h in (raw.get("worth_history") or []) if isinstance(h, dict)]
    if decision["worth_reviewing"]:
        now = _utc()
        raw["worth_reviewing_at"] = now
        if not raw.get("worth_entered_at"):
            raw["worth_entered_at"] = now
            history.append({"event": "entered", "at": now})
    else:
        # Keep openai product-fit audit trail; do not leave pursuit queue polluted.
        raw.pop("worth_reviewing_at", None)
        if raw.pop("worth_entered_at", None):
            history.append(
                {"event": "left", "at": _utc(), "blockers": list(decision.get("blockers") or [])[:6]}
            )
    if history:
        raw["worth_history"] = history[-12:]
    opp.raw_evidence = raw
    return decision


def _historical_refresh_pending(opp: Opportunity) -> bool:
    """One-time owner-requested re-run of the historical step.

    Set `raw_evidence["historical_refresh"]["requested_at"]` to queue; the
    step clears it when it re-runs. Expired solicitations never refresh
    (decide_next_action's deadline guard runs first).
    """
    raw = _raw(opp)
    # Exhausted pricing requeues must not keep forcing hist via sticky refresh.
    if _pricing_requeue_exhausted(raw):
        return False
    req = raw.get("historical_refresh")
    if not isinstance(req, dict) or not req.get("requested_at"):
        return False
    hist = raw.get("historical_research")
    hist_at = str(hist.get("at") or "") if isinstance(hist, dict) else ""
    return hist_at < str(req["requested_at"])


# Small-vs-large tier boundary for fair OpenAI scheduling:
# - <=40 pages ("small" tier): runs to completion in a single bounded step.
# - >40 pages ("medium"/"large" tiers): runs via controlled resumable segment
#   batches (`OPENAI_LARGE_PACKAGE_SEGMENTS_PER_RUN`) — NEVER indefinitely deferred.
OPENAI_FIRST_PASS_PAGE_SOFT_CAP = 40
OPENAI_MEDIUM_PACKAGE_PAGE_CAP = 150
OPENAI_LARGE_PACKAGE_SEGMENTS_PER_RUN = int(
    os.getenv("M3_OPENAI_SEGMENTS_PER_RUN") or "6"
)
OPENAI_STEP_WALL_BUDGET_SEC = float(
    os.getenv("M3_OPENAI_STEP_WALL_SEC") or "80.0"
)
MIN_HOURS_BEFORE_CLOSE_DEFAULT = float(
    os.getenv("M3_MIN_HOURS_BEFORE_CLOSE") or "24.0"
)


def _is_actionable_unexpired(
    opp: Opportunity,
    *,
    now: datetime | None = None,
    min_hours_remaining: float | None = None,
) -> bool:
    """True when the opportunity is unexpired with sufficient lead time to bid."""
    dl = getattr(opp, "deadline_at", None)
    if dl is None:
        return True
    if dl.tzinfo is None:
        dl = dl.replace(tzinfo=timezone.utc)
    ref = now or datetime.now(timezone.utc)
    min_h = (
        MIN_HOURS_BEFORE_CLOSE_DEFAULT
        if min_hours_remaining is None
        else float(min_hours_remaining)
    )
    remaining_sec = (dl - ref).total_seconds()
    return remaining_sec >= max(0.0, min_h) * 3600.0


def _package_size_tier(raw: dict[str, Any] | None) -> str:
    """Classify package into 'small' (<=40p), 'medium' (41-150p), or 'large' (>150p)."""
    pages = _persisted_prep_pages_total(raw)
    if pages <= 0 or pages <= OPENAI_FIRST_PASS_PAGE_SOFT_CAP:
        return "small"
    if pages <= OPENAI_MEDIUM_PACKAGE_PAGE_CAP:
        return "medium"
    return "large"


def select_fair_openai_dual_queue(
    rows: list[Opportunity],
    *,
    priority_fn: Any,
    now: datetime | None = None,
    min_hours_remaining: float | None = None,
) -> list[Opportunity]:
    """Order OpenAI candidates with fair progression across package sizes.

    - Excludes expired or closing-imminently opportunities (<min_hours_remaining).
    - Prioritizes in-progress resumable packages and actionable deadlines within
      each size tier.
    - Interleaves tiers at 3 small : 1 medium : 1 large per round so large
      packages advance steadily without starving smaller eligible packages or
      being indefinitely deferred.
    """
    ref = now or datetime.now(timezone.utc)
    tiers: dict[str, list[Opportunity]] = {"small": [], "medium": [], "large": []}
    for opp in rows:
        if not _is_actionable_unexpired(opp, now=ref, min_hours_remaining=min_hours_remaining):
            continue
        raw = _raw(opp)
        tiers[_package_size_tier(raw)].append(opp)

    def _tier_key(o: Opportunity) -> tuple:
        raw = _raw(o)
        dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
        cov = dual.get("coverage") if isinstance(dual.get("coverage"), dict) else {}
        in_prog = 0 if (
            dual.get("in_progress")
            or (int(cov.get("pages_analyzed") or 0) > 0 and not _dual_review_complete(dual))
        ) else 1
        return (in_prog, priority_fn(o))

    for name in ("small", "medium", "large"):
        tiers[name].sort(key=_tier_key)

    # Fair interleave pattern: 3 small, 1 medium, 1 large (drains unused slots cleanly).
    pattern = ("small", "small", "small", "medium", "large")
    ordered: list[Opportunity] = []
    idx = {"small": 0, "medium": 0, "large": 0}
    total = sum(len(v) for v in tiers.values())
    while len(ordered) < total:
        progressed = False
        for tier_name in pattern:
            pos = idx[tier_name]
            bucket = tiers[tier_name]
            if pos < len(bucket):
                ordered.append(bucket[pos])
                idx[tier_name] = pos + 1
                progressed = True
        if not progressed:
            break
    return ordered


def _dual_openai_focus_eligible(raw: dict[str, Any] | None) -> bool:
    """False when a dual seat must not occupy an OpenAI research slot.

    Parks, reused completes, and reserved-retry-exhausted profiles are excluded.
    Incomplete reviews with local docs remain eligible. Packages with genuinely
    truncated/failed extraction at the current extraction version wait for
    extraction repair instead of burning paid slots.
    """
    raw = raw or {}
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    if not dual:
        return True
    retry = int(dual.get("profile_retry_count") or 0)
    if dual.get("parked_incomplete") and dual.get("openai_reserved_retry_at") and retry >= 2:
        return False
    prep = dual.get("package_prep") if isinstance(dual.get("package_prep"), dict) else {}
    try:
        prep_chars = int(prep.get("char_count") or 0)
    except (TypeError, ValueError):
        prep_chars = 0
    try:
        docs_failed = int(prep.get("documents_failed") or 0)
    except (TypeError, ValueError):
        docs_failed = 0
    if dual.get("coverage_blocker") == "package_extract_incomplete":
        return False
    if dual.get("ambiguous_api_quarantine"):
        # Ambiguous timeout / repeated segment API failure: hold off automated
        # paid retries to prevent uncontrolled duplicate OpenAI spending.
        return False
    if prep.get("truncated") or docs_failed > 0:
        # Extract must succeed before paid dual; extraction worker re-preps.
        return False
    if "char_count" in prep and prep_chars < 40:
        return False
    if _dual_review_complete(dual):
        lines_ok, award_ok, ship_ok = _profile_fields_ok(dual)
        if lines_ok and award_ok and ship_ok:
            return False
        if dual.get("openai_reserved_retry_at") and retry >= 2:
            return False
    return True


def _persisted_prep_pages_total(raw: dict[str, Any] | None) -> int:
    raw = raw or {}
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    prep = dual.get("package_prep") if isinstance(dual.get("package_prep"), dict) else {}
    cov = dual.get("coverage") if isinstance(dual.get("coverage"), dict) else {}
    try:
        return int(
            prep.get("pages_total")
            or cov.get("pages_total")
            or dual.get("pages_total")
            or 0
        )
    except (TypeError, ValueError):
        return 0


_VALUE_GAP_BLOCKERS = frozenset(
    {
        "value_unproven_above_worth_floor",
        "insufficient_commercial_evidence",
        "value_not_above_threshold",
        "value_sources_incomplete",
    }
)
_VALUE_GAP_HOLD_PREFIXES = (
    "audit_demote_unverified_commercial_bench",
    "audit_demote_value_unknown",
    "audit_demote_unverified",
)
_VALUE_PRICING_REQUEUE_MAX = 3
_HIST_FALSE_REOPEN_MAX = 2

# Durable research orchestration status (not readiness_stage / quote-worthy).
# written_quote_required alone is never "research_complete".
RESEARCH_STATUS_PENDING = "pending"
RESEARCH_STATUS_BLOCKED_DOCUMENTS = "blocked_documents"
RESEARCH_STATUS_BLOCKED_NOTICE = "blocked_notice_unresolved"
RESEARCH_STATUS_PRICING_BARREN = "pricing_channels_exhausted"
RESEARCH_STATUS_WRITTEN_QUOTE = "written_quote_required"
RESEARCH_STATUS_COMPLETE = "research_complete"
RESEARCH_STATUS_ELIMINATED = "eliminated"

_TERMINAL_QTY_LOOKUP_STATUSES = frozenset(
    {
        "solicitation_id_missing",
        "solicitation_id_missing_after_detail",
        "sam_notice_outside_api_window",
        "sam_search_budget_blocked",
        "sam_api_blocked_pending_owner_approval",
        "description_no_single_qty",
        "exhausted_public_channels",
        "exhausted",
        "no_quantity_in_sources",
    }
)

_DOC_STATUSES_BLOCK_ACTIVE_CAPACITY = frozenset(
    {
        "classified_hex_unresolved",
        "classified_no_sam_notice_id",
        "classified_sheet_zero_attachments",
        "skipped_not_product_or_out_of_scope",
        "researched_no_attachments",
        "researched_no_extractable_text",
        "researched_no_firm_product_qty",
    }
)


def _pricing_requeue_exhausted(raw: dict[str, Any] | None) -> bool:
    """True when verified-pricing requeues have hit the owner cap."""
    raw = raw or {}
    if raw.get("value_pricing_requeue_exhausted"):
        return True
    try:
        return int(raw.get("value_pricing_requeue_count") or 0) >= _VALUE_PRICING_REQUEUE_MAX
    except (TypeError, ValueError):
        return False


_TERMINAL_RESEARCH_STATUSES = frozenset(
    {
        RESEARCH_STATUS_COMPLETE,
        RESEARCH_STATUS_ELIMINATED,
        RESEARCH_STATUS_BLOCKED_DOCUMENTS,
        RESEARCH_STATUS_BLOCKED_NOTICE,
    }
)


def _parse_iso_utc(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    try:
        dt_val = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt_val if dt_val.tzinfo is not None else dt_val.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _is_terminal_research_status(raw: dict[str, Any] | None) -> bool:
    raw = raw or {}
    if raw.get("funnel_eliminated"):
        return True
    rs = str(raw.get("research_status") or "").strip().lower()
    return rs in _TERMINAL_RESEARCH_STATUSES


def _has_new_evidence_since_status(
    raw: dict[str, Any] | None,
    *,
    db: Session | None = None,
    opp: Opportunity | None = None,
) -> tuple[bool, str | None]:
    """Return ``(True, reason)`` only when new evidence arrived after the terminal stamp.

    Routine reconciliation sweeps must never reopen terminal records without
    new information. Eliminated records are never auto-reopened for pricing.
    """
    raw = raw or {}
    rs = str(raw.get("research_status") or "").strip().lower()
    if rs == RESEARCH_STATUS_ELIMINATED or raw.get("funnel_eliminated"):
        return False, None
    if rs not in _TERMINAL_RESEARCH_STATUSES:
        return False, None

    det = (
        raw.get("research_status_detail")
        if isinstance(raw.get("research_status_detail"), dict)
        else {}
    )
    status_at = _parse_iso_utc(det.get("transitioned_at") or det.get("at"))

    def _is_newer(ts_val: Any) -> bool:
        ts = _parse_iso_utc(ts_val)
        if ts is None:
            return False
        if status_at is None:
            return True
        return ts > status_at

    # Material listing/document change detected after settlement/blocking.
    watch = (
        raw.get("listing_change_watch")
        if isinstance(raw.get("listing_change_watch"), dict)
        else {}
    )
    if watch.get("change_detected") and _is_newer(watch.get("last_change_at")):
        return True, "listing_change_new_evidence"

    # Explicit new pricing evidence timestamp recorded after settlement/blocking.
    if _is_newer(raw.get("new_pricing_evidence_at")):
        return True, "new_pricing_evidence_available"

    pr = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
    cap = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    prep = dual.get("package_prep") if isinstance(dual.get("package_prep"), dict) else {}

    if rs in {RESEARCH_STATUS_BLOCKED_DOCUMENTS, RESEARCH_STATUS_BLOCKED_NOTICE}:
        has_bytes = _has_available_local_package_bytes(raw, db=db, opp=opp)
        if has_bytes and (_is_newer(pr.get("at")) or _is_newer(cap.get("at")) or _is_newer(prep.get("prepared_at"))):
            return True, "new_local_documents_available"
        if str(cap.get("status") or "") == "researched" and _is_newer(cap.get("at")):
            return True, "new_doc_capture_researched"

    if rs == RESEARCH_STATUS_COMPLETE:
        if (
            dual.get("coverage_invalidated_reason") == "package_content_hash_changed"
            and (_is_newer(pr.get("at")) or _is_newer(prep.get("prepared_at")))
        ):
            return True, "package_content_hash_changed"

    return False, None


def reopen_for_new_evidence(
    opp: Opportunity,
    *,
    reason: str,
    target_action: str | None = None,
    reset_pricing_requeue: bool = False,
) -> dict[str, Any]:
    """Controlled evidence-based reopening for blocked or settled records.

    Preserves all prior documents, awards, dual-pass artifacts, and status
    audit history while allowing genuine new evidence to re-enter the pipeline.
    """
    raw = _raw(opp)
    prev_rs = str(raw.get("research_status") or "").strip().lower()
    if prev_rs == RESEARCH_STATUS_ELIMINATED or raw.get("funnel_eliminated"):
        return {
            "ok": False,
            "reopened": False,
            "reason": "terminal_eliminated_requires_explicit_scope_override",
        }
    det = (
        dict(raw.get("research_status_detail") or {})
        if isinstance(raw.get("research_status_detail"), dict)
        else {}
    )
    history = list(raw.get("reopen_history") or [])
    now_iso = _utc()
    history.append(
        {
            "at": now_iso,
            "from_status": prev_rs or None,
            "from_status_at": det.get("at"),
            "reason": str(reason or "new_evidence")[:200],
            "target_action": target_action,
        }
    )
    raw["reopen_history"] = history[-20:]
    if reset_pricing_requeue:
        raw["value_pricing_requeue_exhausted"] = False
        raw["value_pricing_requeue_count"] = 0
        raw["historical_refresh"] = {"requested_at": now_iso, "reason": str(reason)[:200]}
    opp.raw_evidence = raw

    _stamp_research_status(
        opp,
        RESEARCH_STATUS_PENDING,
        reason=f"reopen_new_evidence:{reason}"[:200],
        allow_evidence_reopen=True,
    )

    state = pipeline_state(opp)
    drop: set[str] = {ACTION_WORTH_GATE, ACTION_QUOTE_WORTHY, ACTION_SOURCING}
    if target_action in {ACTION_DOC_CAPTURE, ACTION_PACKAGE}:
        drop |= {ACTION_DOC_CAPTURE, ACTION_PACKAGE, ACTION_DUAL_PASS}
    elif target_action == ACTION_DUAL_PASS:
        drop.add(ACTION_DUAL_PASS)
    elif target_action == ACTION_HISTORICAL:
        drop |= {ACTION_HISTORICAL, ACTION_SUPPLIER, ACTION_VALUE, ACTION_PRELIM_FINANCIAL}
    elif prev_rs in {RESEARCH_STATUS_BLOCKED_DOCUMENTS, RESEARCH_STATUS_BLOCKED_NOTICE}:
        if _has_available_local_package_bytes(_raw(opp)):
            drop.add(ACTION_DUAL_PASS)
        else:
            drop |= {ACTION_DOC_CAPTURE, ACTION_PACKAGE}

    state["completed"] = [c for c in (state.get("completed") or []) if c not in drop]
    state["blocked_reason"] = None
    save_pipeline_state(opp, state)

    nxt = target_action or decide_next_action(opp)
    if nxt in {ACTION_DONE, ACTION_BLOCKED_HUMAN, ""}:
        nxt = ACTION_DUAL_PASS if _has_available_local_package_bytes(_raw(opp)) else ACTION_DOC_CAPTURE
    state = pipeline_state(opp)
    state["next_action"] = nxt
    outstanding = [a for a in (state.get("outstanding") or []) if a != nxt]
    outstanding.insert(0, nxt)
    state["outstanding"] = outstanding
    save_pipeline_state(opp, state)
    try:
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return {
        "ok": True,
        "reopened": True,
        "from_status": prev_rs or None,
        "next_action": nxt,
        "reason": str(reason or "new_evidence")[:200],
    }


def _stamp_research_status(
    opp: Opportunity,
    status: str,
    *,
    reason: str | None = None,
    extra: dict[str, Any] | None = None,
    allow_evidence_reopen: bool = False,
) -> None:
    """Persist orchestration status without wiping evidence, readiness, or original timestamps.

    When ``status`` equals the existing ``research_status`` (routine reconciliation),
    the original transition timestamp (``at``) and ``reason`` are preserved and
    reconciliation metadata is recorded separately in ``last_reconciled_at`` /
    ``last_reconciled_reason`` / ``reconcile_count``.
    """
    raw = _raw(opp)
    prev = str(raw.get("research_status") or "")
    # Never downgrade research_complete / eliminated silently.
    if (
        not allow_evidence_reopen
        and prev == RESEARCH_STATUS_COMPLETE
        and status not in {
            RESEARCH_STATUS_COMPLETE,
            RESEARCH_STATUS_ELIMINATED,
            RESEARCH_STATUS_WRITTEN_QUOTE,
        }
    ):
        return
    if prev == RESEARCH_STATUS_ELIMINATED and status != RESEARCH_STATUS_ELIMINATED:
        return

    now_iso = _utc()
    clean_reason = (reason or "")[:240] or None
    existing_detail = (
        dict(raw.get("research_status_detail") or {})
        if isinstance(raw.get("research_status_detail"), dict)
        else {}
    )
    if prev == status and existing_detail.get("at"):
        # Routine reconciliation: preserve original transition timestamp & reason.
        blob = dict(existing_detail)
        blob["status"] = status
        blob["last_reconciled_at"] = now_iso
        if clean_reason:
            blob["last_reconciled_reason"] = clean_reason
        try:
            blob["reconcile_count"] = int(blob.get("reconcile_count") or 0) + 1
        except (TypeError, ValueError):
            blob["reconcile_count"] = 1
    else:
        # Genuine status transition (or initial stamp).
        blob = {
            "status": status,
            "at": now_iso,
            "transitioned_at": now_iso,
            "previous_status": prev or None,
            "reason": clean_reason,
        }
    if extra:
        blob.update({k: v for k, v in extra.items() if v is not None})
    raw["research_status"] = status
    raw["research_status_detail"] = blob
    opp.raw_evidence = raw

    # Terminal statuses must not keep mid-pipeline next_action or active funnel seats.
    if status in {
        RESEARCH_STATUS_BLOCKED_DOCUMENTS,
        RESEARCH_STATUS_BLOCKED_NOTICE,
        RESEARCH_STATUS_ELIMINATED,
        RESEARCH_STATUS_COMPLETE,
    }:
        state = pipeline_state(opp)
        changed_state = False
        # Evidence-backed completion sync: only record dual_pass_review completed
        # when full-package dual coverage is actually proven in raw_evidence.
        if status == RESEARCH_STATUS_COMPLETE and _dual_package_fully_covered(raw):
            done = list(state.get("completed") or [])
            if ACTION_DUAL_PASS not in done:
                done.append(ACTION_DUAL_PASS)
                state["completed"] = done
                changed_state = True
        na = str(state.get("next_action") or "")
        allowed_na = (
            {ACTION_DONE, ACTION_QUOTE_WORTHY, ACTION_SOURCING, ""}
            if status == RESEARCH_STATUS_COMPLETE
            else {ACTION_DONE, ""}
        )
        if na not in allowed_na:
            state["next_action"] = ACTION_DONE
            changed_state = True
        if status != RESEARCH_STATUS_COMPLETE and state.get("outstanding"):
            state["outstanding"] = []
            changed_state = True
        if changed_state:
            save_pipeline_state(opp, state)
        try:
            from m3.research.funnel_cohort import release_from_funnel

            release_from_funnel(
                opp,
                reason=f"research_status:{status}",
                reopen_eligible=status.startswith("blocked"),
            )
        except Exception:
            pass


def _hist_barren_no_new_channel(raw: dict[str, Any] | None) -> bool:
    """True when another hist pass will not unlock unit $ without a new channel.

    Production (2026-12-14): ~957/959 exhausted award seats lack quantity — totals
    exist; qty lookup is terminal (missing sol id / outside SAM window / keyed
    budget). Re-running the same USAspending merge does not create unit prices.
    """
    raw = raw or {}
    hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    if int(hist.get("usable_unit_prices") or 0) > 0:
        return False
    awards = [a for a in (hist.get("awards") or []) if isinstance(a, dict)]
    if not awards and not hist.get("at"):
        return False
    gap = hist.get("quantity_gap_summary") if isinstance(hist.get("quantity_gap_summary"), dict) else {}
    try:
        not_researched = int(gap.get("not_sufficiently_researched") or 0)
    except (TypeError, ValueError):
        not_researched = 0
    if not_researched > 0:
        return False
    if awards:
        terminal = 0
        pending = 0
        for a in awards:
            qs = str(a.get("quantity_lookup_status") or "").strip()
            if not qs or qs in {"not_attempted_sam_eligible", "needs_usaspending_detail"}:
                pending += 1
            elif qs in _TERMINAL_QTY_LOOKUP_STATUSES or qs.startswith("exhausted"):
                terminal += 1
            else:
                pending += 1
        if pending == 0 and terminal > 0:
            return True
        if int(gap.get("exhausted_public_channels") or 0) > 0 and not_researched == 0:
            return True
    # Already exhausted requeues with hist evidence and still 0 usable unit $.
    if _pricing_requeue_exhausted(raw) and (awards or hist.get("at")):
        return True
    return False


def _doc_status_blocks_active_capacity(raw: dict[str, Any] | None) -> bool:
    """Blocked/terminal doc states must not consume active doc-lane capacity."""
    raw = raw or {}
    dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    st = str(dc.get("status") or "")
    if st in _DOC_STATUSES_BLOCK_ACTIVE_CAPACITY:
        return True
    if st == "researched" and not dc.get("has_pending_files"):
        # Local extract done — do not keep selecting as doc_capture work.
        return True
    return False


def _dual_package_fully_covered(raw: dict[str, Any] | None) -> bool:
    """True only when dual coverage documents full-package OpenAI review.

    Requires pages_analyzed >= pages_total, documents_retrieved >= documents_total,
    complete_document_review, both passes complete, and no prep truncation or
    document failures. Existence of local bytes alone never proves coverage.
    """
    raw = raw or {}
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    if dual.get("coverage_blocker"):
        return False
    prep = dual.get("package_prep") if isinstance(dual.get("package_prep"), dict) else {}
    if prep:
        if prep.get("truncated"):
            return False
        try:
            if int(prep.get("documents_failed") or 0) > 0:
                return False
            if int(prep.get("docs_omitted") or 0) > 0:
                return False
            docs_id = int(prep.get("documents_identified") or 0)
            docs_dl = int(prep.get("documents_downloaded") or 0)
            if docs_id > 0 and docs_dl < docs_id:
                return False
        except (TypeError, ValueError):
            return False
    cov = dual.get("coverage") if isinstance(dual.get("coverage"), dict) else {}
    if not cov.get("complete_document_review"):
        return False
    if not (cov.get("pass1_complete") and cov.get("pass2_complete")):
        return False
    try:
        pages_analyzed = int(cov.get("pages_analyzed") or 0)
        pages_total = int(cov.get("pages_total") or 0)
    except (TypeError, ValueError):
        return False
    if pages_total <= 0 or pages_analyzed < pages_total:
        return False
    try:
        docs_retrieved = int(cov.get("documents_retrieved") or 0)
        docs_total = int(cov.get("documents_total") or 0)
    except (TypeError, ValueError):
        docs_retrieved, docs_total = 0, 0
    if docs_total > 0 and docs_retrieved < docs_total:
        return False
    return True


def _dual_fully_evaluated(raw: dict[str, Any] | None) -> bool:
    """True when dual-pass completed a package evaluation (not a blank stub)."""
    raw = raw or {}
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    if not _dual_review_complete(dual):
        return False
    if _dual_package_fully_covered(raw):
        return True
    cov = dual.get("coverage") if isinstance(dual.get("coverage"), dict) else {}
    # In-progress / partial dual still "evaluated enough to continue ladder",
    # but research_complete requires _dual_package_fully_covered.
    if int(cov.get("pages_analyzed") or 0) > 0:
        return True
    return bool(dual.get("complete") or dual.get("at"))


def _is_research_complete(opp: Opportunity) -> bool:
    """Fully researched ≠ written-quote stamp alone.

    Requires hist + supplier attempted, analyzable package, and documented
    comprehensive dual OpenAI coverage of every retrieved page/document.
    """
    raw = _raw(opp)
    if raw.get("funnel_eliminated"):
        return False
    if str(raw.get("research_status") or "") == RESEARCH_STATUS_ELIMINATED:
        return False
    state = pipeline_state(opp)
    done = set(state.get("completed") or [])
    hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    hist_ok = ACTION_HISTORICAL in done or bool(hist.get("at"))
    supplier_ok = ACTION_SUPPLIER in done
    if not (hist_ok and supplier_ok):
        return False
    if _no_analyzable_local_package(raw):
        # Cannot deep-read package — blocked, not research_complete.
        return False
    if not _dual_package_fully_covered(raw):
        return False
    worth_settled = bool(
        raw.get("worth_reviewing_commercial")
        or raw.get("written_supplier_quote_required")
        or ACTION_WORTH_GATE in done
    )
    return worth_settled


def _continue_when_pricing_exhausted(opp: Opportunity) -> str:
    """Next action after published-pricing requeues are exhausted (no silent idle).

    Preserves hist evidence. Prefers dual deep-eval when local docs exist.
    Stamps blocked/written-quote status explicitly — never pretends complete.
    """
    raw = _raw(opp)
    state = pipeline_state(opp)
    done = set(state.get("completed") or [])
    raw["value_pricing_requeue_exhausted"] = True
    if "value_pricing_requeue_exhausted_at" not in raw:
        raw["value_pricing_requeue_exhausted_at"] = _utc()
    raw.pop("historical_refresh", None)
    hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    opp.raw_evidence = raw
    # Always retire hist from the ladder once pricing requeues are exhausted,
    # including no-result searches that never stamped awards/at cleanly.
    if ACTION_HISTORICAL not in done:
        done_list = list(state.get("completed") or [])
        done_list.append(ACTION_HISTORICAL)
        state["completed"] = done_list
        done = set(done_list)
        save_pipeline_state(opp, state)

    if _hist_barren_no_new_channel(raw):
        _stamp_research_status(
            opp,
            RESEARCH_STATUS_PRICING_BARREN,
            reason="hist_awards_without_resolvable_quantity",
            extra={
                "usable_unit_prices": int(hist.get("usable_unit_prices") or 0),
                "award_count": len(hist.get("awards") or []) if isinstance(hist.get("awards"), list) else 0,
            },
        )
        raw = _raw(opp)

    dc_pre = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    if raw.get("funnel_eliminated") or str(dc_pre.get("status") or "") == "skipped_not_product_or_out_of_scope":
        raw["funnel_eliminated"] = True
        opp.raw_evidence = raw
        _stamp_research_status(
            opp,
            RESEARCH_STATUS_ELIMINATED,
            reason="skipped_not_product_or_out_of_scope",
            extra={"doc_status": str(dc_pre.get("status") or "") or None},
        )
        return ACTION_DONE

    # Depth-first after pricing exhaustion: supplier → value → dual (competitive later).
    if ACTION_SUPPLIER not in done:
        opp.raw_evidence = raw
        return ACTION_SUPPLIER
    if ACTION_VALUE not in done:
        opp.raw_evidence = raw
        return ACTION_VALUE

    if ACTION_DUAL_PASS not in done or not _dual_fully_evaluated(raw):
        if _no_analyzable_local_package(raw):
            dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
            st = str(dc.get("status") or "")
            status = (
                RESEARCH_STATUS_BLOCKED_NOTICE
                if st in {"classified_hex_unresolved", "classified_no_sam_notice_id"}
                else RESEARCH_STATUS_BLOCKED_DOCUMENTS
            )
            _stamp_research_status(
                opp,
                status,
                reason="no_analyzable_package_for_openai_deep_eval",
                extra={"doc_status": st or None},
            )
            # Written-quote may still be needed later — not research_complete.
            opp.raw_evidence = _raw(opp)
            return ACTION_DONE
        _stamp_research_status(
            opp,
            RESEARCH_STATUS_PENDING,
            reason="pricing_exhausted_awaiting_dual_deep_eval",
        )
        opp.raw_evidence = _raw(opp)
        return ACTION_DUAL_PASS
    if ACTION_COMPETITIVE not in done:
        opp.raw_evidence = raw
        return ACTION_COMPETITIVE

    # Dual done, still no published unit $ → written quote flag (always preserved).
    # Evaluate actual completion condition BEFORE stamping an intermediate status
    # so genuinely complete records never bounce research_complete → written_quote → research_complete.
    _stamp_written_quote_pricing_required(opp)
    if _is_research_complete(opp):
        _stamp_research_status(
            opp,
            RESEARCH_STATUS_COMPLETE,
            reason="dual_and_pricing_path_settled",
        )
    else:
        _stamp_research_status(
            opp,
            RESEARCH_STATUS_WRITTEN_QUOTE,
            reason="dual_complete_no_published_unit_price",
        )
    if ACTION_QUOTE_WORTHY not in done:
        return ACTION_QUOTE_WORTHY
    return ACTION_DONE


def _has_value_gap(blockers: list[Any] | None, raw: dict[str, Any] | None = None) -> bool:
    """True when Worth is blocked only because verified unit/$ evidence is missing."""
    bl = [str(b) for b in (blockers or [])]
    if any(b in _VALUE_GAP_BLOCKERS for b in bl):
        return True
    if any(b.startswith("value_unproven") or b.startswith("value_not_") for b in bl):
        return True
    raw = raw or {}
    hold_reason = str(raw.get("owner_worth_hold_reason") or "")
    if any(hold_reason.startswith(p) for p in _VALUE_GAP_HOLD_PREFIXES):
        return True
    value = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
    if (
        str(value.get("class") or "") == "value_unknown"
        and bool(raw.get("documents_read") or _dual_review_complete(raw.get("dual_pass") or {}))
        and not value.get("amount")
    ):
        return True
    return False


def requeue_for_verified_pricing(
    opp: Opportunity,
    *,
    reason: str = "value_gap_need_verified_unit_price",
    allow_evidence_reopen: bool = False,
) -> dict[str, Any]:
    """Send dual-complete / value-gap seats back to hist + supplier for real $.

    Owner rule: never invent commercial benches. When Worth fails for missing
    verified unit/award/catalog price, strip value/hist/supplier/worth completions,
    clear audit value-holds, request historical refresh, and point next_action at
    historical_pricing so the drain keeps working the seat.

    Does NOT re-run barren hist when quantity channels are exhausted — preserves
    awards and routes to supplier/dual instead (fix D).

    Terminal-status records (eliminated, research_complete, blocked_*) are not
    requeued unless genuine new evidence arrived after settlement/blocking.
    """
    raw = _raw(opp)
    rs = str(raw.get("research_status") or "").strip().lower()
    if rs == RESEARCH_STATUS_ELIMINATED or raw.get("funnel_eliminated"):
        return {
            "ok": False,
            "requeued": False,
            "reason": "terminal_eliminated",
            "research_status": rs or RESEARCH_STATUS_ELIMINATED,
        }
    if rs in _TERMINAL_RESEARCH_STATUSES:
        has_new, new_why = _has_new_evidence_since_status(raw)
        if not (has_new or allow_evidence_reopen):
            return {
                "ok": False,
                "requeued": False,
                "reason": f"terminal_status:{rs}",
                "research_status": rs,
            }
        # Controlled evidence-based reopening: record audit trail and move out
        # of terminal status without wiping existing evidence.
        reopen_for_new_evidence(
            opp,
            reason=new_why or reason,
            target_action=ACTION_HISTORICAL,
            reset_pricing_requeue=False,
        )
        raw = _raw(opp)

    prior = int(raw.get("value_pricing_requeue_count") or 0)
    if prior >= _VALUE_PRICING_REQUEUE_MAX:
        raw["value_pricing_requeue_exhausted"] = True
        raw["value_pricing_requeue_exhausted_at"] = _utc()
        opp.raw_evidence = raw
        return {"ok": False, "requeued": False, "reason": "requeue_cap", "count": prior}

    # Stop repeating unsuccessful hist when no new qty channel exists.
    if _hist_barren_no_new_channel(raw):
        raw["value_pricing_requeue_exhausted"] = True
        raw["value_pricing_requeue_exhausted_at"] = _utc()
        raw["value_pricing_requeue_count"] = max(prior, _VALUE_PRICING_REQUEUE_MAX)
        raw.pop("historical_refresh", None)
        opp.raw_evidence = raw
        _stamp_research_status(
            opp,
            RESEARCH_STATUS_PRICING_BARREN,
            reason=f"barren_skip_requeue:{reason}"[:200],
        )
        nxt = _continue_when_pricing_exhausted(opp)
        state = pipeline_state(opp)
        state["next_action"] = nxt
        save_pipeline_state(opp, state)
        return {
            "ok": False,
            "requeued": False,
            "reason": "barren_hist_no_new_channel",
            "count": int(raw.get("value_pricing_requeue_count") or prior),
            "next_action": nxt,
        }

    hold_reason = str(raw.get("owner_worth_hold_reason") or "")
    if raw.get("owner_worth_hold") and any(
        hold_reason.startswith(p) for p in _VALUE_GAP_HOLD_PREFIXES
    ):
        raw["owner_worth_hold"] = False
        raw["owner_worth_hold_cleared_at"] = _utc()
        raw["owner_worth_hold_cleared_reason"] = reason
        raw.pop("owner_worth_hold_reason", None)

    raw["worth_reviewing_commercial"] = False
    raw["owner_pursuit_review"] = False
    raw["value_pricing_requeue_count"] = prior + 1
    raw["value_pricing_requeue"] = {
        "at": _utc(),
        "reason": reason,
        "count": prior + 1,
    }
    raw["historical_refresh"] = {"requested_at": _utc(), "reason": reason}
    # Force supplier catalog pass again — list prices are a valid verified channel.
    raw["supplier_pricing_refresh"] = {"requested_at": _utc(), "reason": reason}
    opp.raw_evidence = raw

    state = pipeline_state(opp)
    drop = {
        ACTION_VALUE,
        ACTION_HISTORICAL,
        ACTION_SUPPLIER,
        ACTION_PRELIM_FINANCIAL,
        ACTION_WORTH_GATE,
        ACTION_QUOTE_WORTHY,
        ACTION_SOURCING,
    }
    # Preserve dual — do not strip OpenAI package evaluation to chase hist again.
    state["completed"] = [c for c in (state.get("completed") or []) if c not in drop]
    outstanding = [a for a in (state.get("outstanding") or []) if a not in drop]
    for need in (ACTION_HISTORICAL, ACTION_SUPPLIER, ACTION_VALUE, ACTION_WORTH_GATE):
        if need not in outstanding:
            outstanding.append(need)
    state["outstanding"] = outstanding
    state["next_action"] = ACTION_HISTORICAL
    state["blocked_reason"] = None
    save_pipeline_state(opp, state)

    # Never bypass the 500-seat funnel capacity cap from a session-less requeue
    # helper; sync_funnel_cohort admits furthest-along candidates under its lock.

    return {
        "ok": True,
        "requeued": True,
        "reason": reason,
        "count": prior + 1,
        "next_action": ACTION_HISTORICAL,
    }


_PUBLISHED_PRICING_QUOTE_REQUIRED = (
    "No published pricing available — written supplier quote required."
)


def _may_advance_without_published_price(
    opp: Opportunity, raw: dict[str, Any], done: set[str] | list[str]
) -> bool:
    """True when hist+commercial research finished with no usable published $."""
    done_set = set(done or [])
    if ACTION_DUAL_PASS not in done_set:
        return False
    hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    cmp_ = (
        raw.get("commercial_market_pricing")
        if isinstance(raw.get("commercial_market_pricing"), dict)
        else {}
    )
    hist_ran = ACTION_HISTORICAL in done_set or bool(hist.get("at"))
    commercial_ran = ACTION_SUPPLIER in done_set or bool(cmp_.get("attempted"))
    if not (hist_ran and commercial_ran):
        return False
    if not _pricing_requeue_exhausted(raw):
        # Still have requeue budget — keep pricing, don't skip to QR yet.
        return False
    # Must not already have a usable published amount.
    value = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
    if value.get("amount") not in (None, "") and str(value.get("class") or "") != "value_unknown":
        return False
    return True


def _stamp_written_quote_pricing_required(opp: Opportunity) -> None:
    raw = _raw(opp)
    raw["published_pricing_status"] = _PUBLISHED_PRICING_QUOTE_REQUIRED
    raw["published_pricing_status_at"] = _utc()
    raw["written_supplier_quote_required"] = True
    raw["value_pricing_requeue_exhausted"] = True
    if "value_pricing_requeue_exhausted_at" not in raw:
        raw["value_pricing_requeue_exhausted_at"] = _utc()
    opp.raw_evidence = raw
    try:
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(opp, "raw_evidence")
    except Exception:
        pass


def retire_exhausted_hist_pricing_loop(opp: Opportunity) -> dict[str, Any]:
    """Stop churning hist after requeue cap — keep evidence, advance the pipeline.

    Never silent-idle incomplete research. Prefer dual deep-eval when docs exist;
    stamp blocked/written-quote explicitly. Does not invent unit prices or wipe
    awards. Never re-enters terminal-status records unless new evidence arrived.
    """
    raw = _raw(opp)
    rs = str(raw.get("research_status") or "").strip().lower()
    if _is_terminal_research_status(raw):
        has_new, _ = _has_new_evidence_since_status(raw)
        if not has_new:
            return {
                "ok": False,
                "retired": False,
                "reason": f"terminal_status:{rs or RESEARCH_STATUS_ELIMINATED}",
                "next_action": pipeline_state(opp).get("next_action"),
                "research_status": rs or None,
            }
    if not _pricing_requeue_exhausted(raw) and not _hist_barren_no_new_channel(raw):
        return {"ok": False, "retired": False, "reason": "not_exhausted"}

    nxt = _continue_when_pricing_exhausted(opp)
    # Guard: never bounce back onto barren hist.
    if nxt == ACTION_HISTORICAL:
        nxt = ACTION_SUPPLIER if ACTION_SUPPLIER not in set(
            (pipeline_state(opp).get("completed") or [])
        ) else ACTION_DUAL_PASS
        if _no_analyzable_local_package(_raw(opp)) and nxt == ACTION_DUAL_PASS:
            nxt = ACTION_DONE
            _stamp_research_status(
                opp,
                RESEARCH_STATUS_BLOCKED_DOCUMENTS,
                reason="exhausted_no_package_for_dual",
            )
    state = pipeline_state(opp)
    state["next_action"] = nxt
    state["blocked_reason"] = None
    save_pipeline_state(opp, state)
    try:
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return {
        "ok": True,
        "retired": True,
        "next_action": nxt,
        "research_status": _raw(opp).get("research_status"),
        "written_quote_required": bool(_raw(opp).get("written_supplier_quote_required")),
    }


def _has_available_local_package_bytes(
    raw: dict[str, Any] | None,
    *,
    db: Session | None = None,
    opp: Opportunity | None = None,
) -> bool:
    """True when local downloaded package bytes are evidenced.

    Existence of local bytes does NOT prove complete document coverage — full
    coverage and extraction completeness are enforced separately by
    ``_dual_package_fully_covered`` and ``_step_dual_pass``.
    """
    raw = raw or {}
    if db is not None and opp is not None:
        try:
            from pathlib import Path
            from m3.models import PackageDocument, SolicitationPackage

            pkg = (
                db.query(SolicitationPackage)
                .filter(SolicitationPackage.opportunity_id == opp.id)
                .order_by(SolicitationPackage.updated_at.desc())
                .first()
            )
            if pkg is not None:
                docs = (
                    db.query(PackageDocument)
                    .filter(PackageDocument.package_id == pkg.id)
                    .all()
                )
                for d in docs:
                    sp = _normalize_storage_path(d.storage_path)
                    if sp:
                        p = Path(sp)
                        if p.is_file() and p.stat().st_size > 0:
                            return True
                return False
        except Exception:
            pass

    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    prep = dual.get("package_prep") if isinstance(dual.get("package_prep"), dict) else {}
    doc_rows = prep.get("document_rows") if isinstance(prep.get("document_rows"), list) else None
    if doc_rows:
        return any(
            isinstance(r, dict)
            and not r.get("missing_blob")
            and (
                str(r.get("download_status") or "") == "downloaded"
                or bool(r.get("content_hash"))
                or int(r.get("char_count") or 0) > 0
            )
            for r in doc_rows
        )

    pr = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
    cap = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    if int(pr.get("downloaded_count") or 0) > 0:
        return True
    if int(cap.get("downloaded_count") or 0) > 0:
        return True
    if int(prep.get("documents_downloaded") or 0) > 0:
        return True
    return False


def _no_analyzable_local_package(
    raw: dict[str, Any],
    *,
    db: Session | None = None,
    opp: Opportunity | None = None,
) -> bool:
    """True when no local document bytes are available for deep package analysis.

    Evaluates available local document bytes BEFORE relying on potentially
    stale ``doc_capture.status`` flags. Returning ``False`` only indicates
    local bytes exist — it never implies complete document coverage.
    """
    cap = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    pr = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
    status = str(cap.get("status") or "")
    # Evaluate available local document bytes first before trusting stale flags.
    if _has_available_local_package_bytes(raw, db=db, opp=opp):
        return False
    if status in {
        "researched_external_portal",
        "researched_no_attachments",
        "researched_no_extractable_text",
        "researched_no_firm_product_qty",
        "skipped_not_product_or_out_of_scope",
    }:
        return True
    if pr.get("external_portal_required") or pr.get("external_portal_only") or pr.get("no_attachments"):
        return True
    return False


def decide_next_action(opp: Opportunity) -> str:
    state = pipeline_state(opp)
    done = set(state.get("completed") or [])
    raw = _raw(opp)
    if state.get("blocked_reason"):
        return ACTION_BLOCKED_HUMAN
    # Terminal research statuses must not re-enter mid-pipeline work or trigger
    # duplicate paid API calls.
    rs_now = str(raw.get("research_status") or "").strip().lower()
    if rs_now in {
        RESEARCH_STATUS_ELIMINATED,
        RESEARCH_STATUS_BLOCKED_DOCUMENTS,
        RESEARCH_STATUS_BLOCKED_NOTICE,
    }:
        return ACTION_DONE
    if rs_now == RESEARCH_STATUS_COMPLETE:
        if ACTION_QUOTE_WORTHY not in done and (
            raw.get("worth_reviewing_commercial") or raw.get("written_supplier_quote_required")
        ):
            return ACTION_QUOTE_WORTHY
        return ACTION_DONE
    # Expired solicitations get no further spend or advancement.
    dl = getattr(opp, "deadline_at", None)
    if dl is not None:
        if dl.tzinfo is None:
            dl = dl.replace(tzinfo=timezone.utc)
        if dl < datetime.now(timezone.utc):
            return ACTION_DONE

    # Decoupled document capture (owner, 2026-12-02): every accessible
    # active product solicitation gets the low-cost document + deterministic
    # extraction pass BEFORE value/promise judgment. Prior code incorrectly
    # ran VALUE→WORTH_GATE first, which burned cycles on unknown-value churn
    # while the PDF queue stalled.
    if ACTION_DOC_CAPTURE not in done:
        return ACTION_DOC_CAPTURE
    cap_now = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    # Parked non-product / no firm buy qty: stop the research ladder.
    if str(cap_now.get("status") or "") == "researched_no_firm_product_qty":
        return ACTION_DONE
    if ACTION_PACKAGE not in done:
        # Package is part of the free document path; do not wait on value first.
        # Terminal doc outcomes with nothing to download should not loop on package.
        if str(cap_now.get("status") or "") not in {
            "researched_external_portal",
            "researched_no_attachments",
            "researched_no_extractable_text",
            "researched_no_firm_product_qty",
            "skipped_not_product_or_out_of_scope",
        }:
            return ACTION_PACKAGE

    # Mid-OpenAI resume only: if coverage already started, finish the package
    # before replaying free commercial. Virgin duals must NOT jump ahead of
    # free value/hist/supplier kills (owner thrift 2026-12-06).
    dual_early = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    cov_early = (
        dual_early.get("coverage") if isinstance(dual_early.get("coverage"), dict) else {}
    )
    mid_openai = bool(
        int(cov_early.get("pages_analyzed") or 0) > 0
        or dual_early.get("budget_resume_at")
        or (
            isinstance(dual_early.get("coverage"), dict)
            and dual_early.get("queued_for_budget")
            and int(cov_early.get("pages_analyzed") or 0) > 0
        )
    )
    if (
        mid_openai
        and ACTION_DUAL_PASS not in done
        and not _dual_review_complete(dual_early)
        and not _no_analyzable_local_package(raw)
    ):
        return ACTION_DUAL_PASS

    if ACTION_VALUE not in done:
        return ACTION_VALUE
    hist_blob = (
        raw.get("historical_research")
        if isinstance(raw.get("historical_research"), dict)
        else {}
    )
    if ACTION_HISTORICAL not in done:
        # Exhausted requeues must never keep next=hist — even when hist.at/awards
        # are thin (search_complete_no_relevant_results). Acceptance bounce 2026-12-15.
        if _pricing_requeue_exhausted(raw) or _hist_barren_no_new_channel(raw):
            return _continue_when_pricing_exhausted(opp)
        return ACTION_HISTORICAL
    if _historical_refresh_pending(opp):
        return ACTION_HISTORICAL
    if ACTION_COMPETITIVE not in done:
        return ACTION_COMPETITIVE
    if ACTION_SUPPLIER not in done:
        return ACTION_SUPPLIER
    if ACTION_PRELIM_FINANCIAL not in done:
        return ACTION_PRELIM_FINANCIAL
    if ACTION_WORTH_GATE not in done:
        return ACTION_WORTH_GATE

    # Commercial promise decides the final Worth flag; OpenAI dual-pass runs on
    # base criteria — product-verified, open, in-scope — because quantities /
    # pricing often exist only in docs. Worth Reviewing is only set after dual-pass.
    promise = raw.get("commercial_promise")
    if isinstance(promise, dict):
        promising = bool(promise.get("promising"))
    else:
        # Legacy rows gated under the old order: prior flag counts as promise.
        promising = bool(raw.get("worth_reviewing_commercial") or raw.get("owner_pursuit_review"))
    doc_elig = raw.get("doc_research")
    if isinstance(doc_elig, dict):
        base_eligible = bool(doc_elig.get("eligible"))
    else:
        base_eligible = promising
    # Hard stop before OpenAI: service/construction titles must not burn dual
    # budget even when mis-tagged product_supply / base_eligible (funnel 2026-12-06
    # was ~80% custodial/roof/MAPS/janitorial sitting on dual_pass_review).
    title_block = _title_non_product_blocker(opp)
    scope_blocks = _scope_and_license_blockers(opp)
    dc_scope = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    if (
        title_block
        or scope_blocks
        or raw.get("funnel_eliminated")
        or str(dc_scope.get("status") or "") == "skipped_not_product_or_out_of_scope"
    ):
        raw["funnel_eliminated"] = True
        raw["worth_reviewing_commercial"] = False
        raw["worth_reviewing_blockers"] = list(
            dict.fromkeys(
                list(raw.get("worth_reviewing_blockers") or [])
                + ([title_block] if title_block else [])
                + list(scope_blocks)
            )
        )
        dc = dict(raw.get("doc_capture") or {}) if isinstance(raw.get("doc_capture"), dict) else {}
        dc["status"] = "skipped_not_product_or_out_of_scope"
        dc["at"] = _utc()
        raw["doc_capture"] = dc
        opp.raw_evidence = raw
        _stamp_research_status(
            opp,
            RESEARCH_STATUS_ELIMINATED,
            reason=title_block or ",".join(scope_blocks) or "skipped_not_product_or_out_of_scope",
        )
        try:
            from m3.research.funnel_cohort import release_from_funnel

            release_from_funnel(opp, reason="hard_eliminated_non_product")
        except Exception:
            pass
        return ACTION_DONE

    # Fix A: never silent-idle incomplete research. Not-promising still needs dual
    # deep-eval when a local package exists; otherwise stamp blocked (not complete).
    if not (promising or base_eligible):
        if _pricing_requeue_exhausted(raw) or _hist_barren_no_new_channel(raw):
            return _continue_when_pricing_exhausted(opp)
        if ACTION_DUAL_PASS not in done and not _no_analyzable_local_package(raw):
            _stamp_research_status(
                opp,
                RESEARCH_STATUS_PENDING,
                reason="not_promising_awaiting_dual_deep_eval",
            )
            return ACTION_DUAL_PASS
        if ACTION_DUAL_PASS not in done and _no_analyzable_local_package(raw):
            dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
            st = str(dc.get("status") or "")
            _stamp_research_status(
                opp,
                RESEARCH_STATUS_BLOCKED_NOTICE
                if st in {"classified_hex_unresolved", "classified_no_sam_notice_id"}
                else RESEARCH_STATUS_BLOCKED_DOCUMENTS,
                reason="not_promising_no_analyzable_package",
                extra={"doc_status": st or None},
            )
            return ACTION_DONE
        if not _dual_fully_evaluated(raw) and not _no_analyzable_local_package(raw):
            return ACTION_DUAL_PASS
        _stamp_research_status(
            opp,
            RESEARCH_STATUS_PENDING,
            reason="not_promising_pipeline_settling",
        )
        # Dual already evaluated — allow downstream worth/QW settlement, not fake complete.
        if ACTION_QUOTE_WORTHY not in done and (
            raw.get("written_supplier_quote_required") or _may_advance_without_published_price(opp, raw, done)
        ):
            if _may_advance_without_published_price(opp, raw, done):
                _stamp_written_quote_pricing_required(opp)
            return ACTION_QUOTE_WORTHY
        return ACTION_DONE

    if ACTION_DUAL_PASS not in done and not _dual_package_fully_covered(raw):
        # External-portal / empty listings have no local pages — never queue
        # OpenAI dual-pass (burns focus + budget on zero-byte packages).
        if _no_analyzable_local_package(raw):
            dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
            st = str(dc.get("status") or "")
            _stamp_research_status(
                opp,
                RESEARCH_STATUS_BLOCKED_NOTICE
                if st in {"classified_hex_unresolved", "classified_no_sam_notice_id"}
                else RESEARCH_STATUS_BLOCKED_DOCUMENTS,
                reason="no_analyzable_package_for_openai_deep_eval",
                extra={"doc_status": st or None},
            )
            return ACTION_DONE
        return ACTION_DUAL_PASS
    # Dual-pass ran but buying-profile extraction failed (blank line items /
    # shipping / award basis). Answers are likely in the docs — retry, don't stop.
    # Free deterministic recovery can still fill blanks even after OpenAI retries
    # are exhausted; never idle a blank profile while local docs exist.
    dual_now = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    lines_ok, award_ok, ship_ok = _profile_fields_ok(dual_now) if dual_now else (False, False, False)
    if dual_now and not (lines_ok and award_ok and ship_ok):
        retry = int(dual_now.get("profile_retry_count") or 0)
        cov = dual_now.get("coverage") if isinstance(dual_now.get("coverage"), dict) else {}
        # Sticky pause from a prior exhausted day must not permanently idle the
        # row. Free passes still skip via priority (dual_waiting_budget); the
        # OpenAI lane clears the stamp when daily budget remains.
        if cov.get("budget_paused") and int(cov.get("pages_analyzed") or 0) <= 0:
            if dual_now.get("queued_for_budget"):
                return ACTION_DUAL_PASS
            return ACTION_DONE
        # After free retries + reserved OpenAI retry, stop re-entering dual_pass
        # (that starved PDF downloads and froze overnight OpenAI spend).
        exhausted = bool(dual_now.get("openai_reserved_retry_at")) and retry >= 3
        if not exhausted:
            if retry < 2 or not dual_now.get("deterministic_applied_at"):
                return ACTION_DUAL_PASS
            from m3.research.research_complete import evaluate_research_completion

            if evaluate_research_completion(opp).get("needs_profile_retry") and not dual_now.get(
                "openai_reserved_retry_at"
            ):
                return ACTION_DUAL_PASS
    if not raw.get("worth_reviewing_commercial"):
        # Late refresh: early commercial_promise ran before docs. A complete
        # buying profile extracted from attachments can unlock Worth Reviewing.
        late = evaluate_worth_reviewing(opp)
        if late.get("worth_reviewing"):
            apply_worth_reviewing_flag(opp)
            raw = _raw(opp)
        else:
            # Value gap after docs: send back for verified hist/catalog $ — do not idle.
            if _has_value_gap(list(late.get("blockers") or []), raw):
                rq = requeue_for_verified_pricing(
                    opp, reason="worth_gate_value_unproven_auto"
                )
                if rq.get("requeued"):
                    return ACTION_HISTORICAL
                if rq.get("reason") in {"barren_hist_no_new_channel", "requeue_cap"}:
                    return str(rq.get("next_action") or _continue_when_pricing_exhausted(opp))
                # Exhausted published pricing after dual: written-quote flag + settle.
                if _may_advance_without_published_price(opp, raw, done):
                    _stamp_written_quote_pricing_required(opp)
                    if _is_research_complete(opp):
                        _stamp_research_status(
                            opp,
                            RESEARCH_STATUS_COMPLETE,
                            reason="worth_gap_after_dual_settled",
                        )
                    else:
                        _stamp_research_status(
                            opp,
                            RESEARCH_STATUS_WRITTEN_QUOTE,
                            reason="worth_gap_after_dual_no_published_price",
                        )
                    raw = _raw(opp)
                    if ACTION_QUOTE_WORTHY not in done:
                        return ACTION_QUOTE_WORTHY
            elif _may_advance_without_published_price(opp, raw, done):
                _stamp_written_quote_pricing_required(opp)
                if _is_research_complete(opp):
                    _stamp_research_status(
                        opp,
                        RESEARCH_STATUS_COMPLETE,
                        reason="published_pricing_exhausted_after_dual_settled",
                    )
                else:
                    _stamp_research_status(
                        opp,
                        RESEARCH_STATUS_WRITTEN_QUOTE,
                        reason="published_pricing_exhausted_after_dual",
                    )
                if ACTION_QUOTE_WORTHY not in done:
                    return ACTION_QUOTE_WORTHY
            else:
                if not _dual_fully_evaluated(raw) and not _no_analyzable_local_package(raw):
                    return ACTION_DUAL_PASS
                return ACTION_DONE
    if ACTION_QUOTE_WORTHY not in done:
        return ACTION_QUOTE_WORTHY
    if ACTION_SOURCING not in done and (opp.readiness_stage or "") in {
        "quote_worthy",
        "commercially_verified",
        "financeable_candidate",
        "bid_ready",
        "owner_approved",
    }:
        return ACTION_SOURCING
    if _is_research_complete(opp):
        _stamp_research_status(opp, RESEARCH_STATUS_COMPLETE, reason="pipeline_settled")
    return ACTION_DONE


def _mark_done(state: dict[str, Any], action: str) -> None:
    completed = list(state.get("completed") or [])
    if action not in completed:
        completed.append(action)
    state["completed"] = completed
    outstanding = [a for a in (state.get("outstanding") or []) if a != action]
    state["outstanding"] = outstanding


def _step_value_research(opp: Opportunity) -> dict[str, Any]:
    raw = _raw(opp)
    hist = raw.get("historical_research")
    classification = _value_class_from_evidence(opp, hist if isinstance(hist, dict) else None)
    raw["value_research"] = {**classification, "at": _utc()}
    # Mirror supported estimate onto opportunity fields when we have one.
    # Auto-generated mirrors may refresh as better sources land; operator /
    # published figures already on the record are never overwritten.
    if classification.get("amount") is not None and classification.get("class") in {
        "supported_preliminary_estimate",
        "verified_current_committed",
        # A sourced ballpark below the pursuit threshold is still a real
        # estimate — the slider and list must show it, labeled by class.
        "confirmed_below_threshold",
        "potentially_above_insufficient",
    }:
        amt = float(classification["amount"])
        refreshable = opp.estimated_value_min is None or _is_auto_value_method(
            opp.value_estimate_method
        )
        if refreshable:
            opp.estimated_value_min = amt
            # Keep a published range's high end when the ballpark came from it.
            ballpark = classification.get("ballpark") or {}
            hi = None
            for s in classification.get("signals") or []:
                if s.get("kind") == "buyer_published" and s.get("amount") == amt:
                    hi = s.get("amount_max")
                    break
            opp.estimated_value_max = float(hi) if hi else amt
            opp.value_estimate_method = str(classification.get("source") or "auto_pipeline")[:128]
        opp.estimated_value_unknown = False
    elif _is_auto_value_method(opp.value_estimate_method):
        # Our own earlier mirror lost its support: show unknown, not a stale $.
        opp.estimated_value_min = None
        opp.estimated_value_max = None
        opp.value_estimate_method = None
        opp.estimated_value_unknown = True
    opp.raw_evidence = raw
    return {"ok": True, "action": ACTION_VALUE, "result": classification}


def _stamp_qty_lookup(award: dict[str, Any], status: str, **extra: Any) -> None:
    """Honest quantity-research status — never confuse 'not tried' with 'unavailable'."""
    row = {
        "status": status,
        "at": _utc(),
        **{k: v for k, v in extra.items() if v is not None},
    }
    award["quantity_lookup_status"] = status
    prior = award.get("quantity_lookup_attempts")
    attempts = list(prior) if isinstance(prior, list) else []
    attempts.append(row)
    award["quantity_lookup_attempts"] = attempts[-8:]


# Public free/API channels truly finished with no qty found.
_EXHAUSTED_QTY_STATUSES = frozenset(
    {
        "description_no_single_qty",
        "description_empty",
        "solicitation_id_missing",
        "solicitation_id_missing_after_detail",
        "sam_notice_not_found",
        "sam_notice_lookup_error",
    }
)
# SAM Opportunities API cannot finish the job; schedule/PDF/archive still open.
_ALTERNATE_DOC_QTY_STATUSES = frozenset(
    {
        "sam_notice_outside_api_window",
        "sam_notice_found_no_qty_in_text",
        "needs_award_schedule_or_attachment",
    }
)
_BLOCKED_QTY_STATUSES = frozenset(
    {
        "sam_search_budget_blocked",
        "sam_lookup_cap_reached",
        "sam_api_blocked_pending_owner_approval",
        "not_attempted_lookup_cap",
        "not_attempted_no_lookups",
        "not_attempted_sam_eligible",
        "needs_usaspending_detail",
        "has_solicitation_qty_not_resolved",
        "detail_fetch_failed",
    }
)


def _historical_quantity_gap_summary(awards: list[dict[str, Any]]) -> dict[str, Any]:
    """Classify exact/verified awards: usable / not researched / alt docs / exhausted."""
    from collections import Counter

    by_status: Counter[str] = Counter()
    exact = 0
    usable = 0
    exhausted = 0
    not_researched = 0
    needs_alt_docs = 0
    for a in awards or []:
        if not isinstance(a, dict):
            continue
        mc = str(a.get("match_class") or "").upper()
        if not (mc.startswith("EXACT") or mc.startswith("VERIFIED_")):
            continue
        exact += 1
        status = str(a.get("quantity_lookup_status") or "")
        if a.get("unit_price") not in (None, "", "null") and (
            a.get("unit_price_derived")
            or a.get("quantity_verified")
            or a.get("quantity_source")
        ):
            usable += 1
            by_status["usable_unit_price"] += 1
            continue
        if not status:
            status = "not_attempted"
        by_status[status] += 1
        if status in _ALTERNATE_DOC_QTY_STATUSES:
            needs_alt_docs += 1
        elif status in _EXHAUSTED_QTY_STATUSES:
            exhausted += 1
        else:
            # Blocked, capped, unstamped, or any status we have not finished.
            not_researched += 1
    return {
        "exact_or_verified_awards": exact,
        "usable_unit_prices": usable,
        "exhausted_public_channels": exhausted,
        "needs_alternate_document_channel": needs_alt_docs,
        "not_sufficiently_researched": not_researched,
        "by_status": dict(by_status),
        "note": (
            "Do not treat historical pricing as unavailable until "
            "not_sufficiently_researched is zero and alternate document channels "
            "(archived notice / award schedule / attachments) are exhausted. "
            "SAM Opportunities API outside_api_window is NOT final unavailability."
        ),
    }


def _original_contract_quantity_lookups(opp: Opportunity) -> list:
    """Quantity lookups for historical awards: go back to the SOURCE.

    Chain: award total → solicitation_id → original notice text → single qty
    → unit price. SAM notice search uses the SEARCH budget (not PDF). PDF
    downloads of historical attachments are a separate, budgeted step only
    when a live notice is found and synopsis text has no qty.
    """
    _ = opp
    from m3.research.historical_quantity import extract_single_quantity_from_text, solicitation_id_of

    def description_lookup(award: dict[str, Any]) -> dict[str, Any] | None:
        """Free channel: qty printed on USAspending award / detail text."""
        blobs = [
            award.get("description"),
            award.get("quantity_evidence"),
            (award.get("award_detail") or {}).get("description")
            if isinstance(award.get("award_detail"), dict)
            else None,
        ]
        text = " | ".join(str(b).strip() for b in blobs if b and str(b).strip())
        if not text:
            _stamp_qty_lookup(award, "description_empty")
            return None
        found = extract_single_quantity_from_text(text)
        if not found:
            _stamp_qty_lookup(award, "description_no_single_qty")
            return None
        _stamp_qty_lookup(award, "resolved_from_description")
        return {
            **found,
            "quantity_source": "usaspending_award_description_lookup",
            "single_product": True,
            "solicitation_id": solicitation_id_of(award),
        }

    sam_attempts = {"n": 0}

    def _sam_search_remaining() -> int:
        try:
            from m3.research import sam_budget as sb

            snap = sb.search_snapshot() or {}
            return int(snap.get("remaining") or 0)
        except Exception:
            return 0

    def sam_lookup(award: dict[str, Any]) -> dict[str, Any] | None:
        # Owner rule: historical pricing must not spend SAM API by default.
        # Free channels (USAspending, archive extract, public notice HTML) first.
        if not _hist_sam_api_allowed():
            _stamp_qty_lookup(
                award,
                "sam_api_blocked_pending_owner_approval",
                note=(
                    "Historical qty research will not consume SAM Opportunities "
                    "API credits until hist_sam_api_enabled is owner-approved "
                    "after free sources are exhausted."
                ),
                solicitation_id=solicitation_id_of(award) or None,
            )
            return None
        # Cap raised so several exact matches on one opp can be researched.
        if sam_attempts["n"] >= 8:
            _stamp_qty_lookup(award, "sam_lookup_cap_reached", cap=8)
            return None
        sol = solicitation_id_of(award)
        if not sol:
            _stamp_qty_lookup(award, "solicitation_id_missing")
            return None
        # Pre-check API window without spending a search credit.
        award_dt = award.get("award_date") or award.get("award_date_signed")
        if award_dt:
            try:
                from datetime import date, datetime, timedelta, timezone

                if isinstance(award_dt, datetime):
                    ad = award_dt.date()
                elif isinstance(award_dt, date):
                    ad = award_dt
                else:
                    ad = datetime.fromisoformat(str(award_dt)[:10]).date()
                if ad < (datetime.now(timezone.utc).date() - timedelta(days=370)):
                    _stamp_qty_lookup(
                        award,
                        "sam_notice_outside_api_window",
                        solicitation_id=sol,
                        award_date=str(ad),
                    )
                    return None
            except Exception:
                pass
        remaining = _sam_search_remaining()
        if remaining <= 0:
            _stamp_qty_lookup(
                award,
                "sam_search_budget_blocked",
                note="Quantity hunt uses SAM search credits, not PDF credits.",
            )
            return None
        sam_attempts["n"] += 1
        from m3.research.sam_client import (
            fetch_notice_description,
            find_notice_by_solicitation_number,
        )

        res = find_notice_by_solicitation_number(sol, award_date=award_dt)
        if res.get("error") == "outside_api_window":
            _stamp_qty_lookup(
                award,
                "sam_notice_outside_api_window",
                solicitation_id=sol,
                note=res.get("note"),
            )
            return None
        if not res.get("ok") and res.get("error"):
            err = str(res.get("error") or "")
            status = (
                "sam_search_budget_blocked"
                if "BudgetExhausted" in err
                else "sam_notice_lookup_error"
            )
            _stamp_qty_lookup(award, status, solicitation_id=sol, error=err[:160])
            return None
        if not res.get("found"):
            _stamp_qty_lookup(
                award,
                "sam_notice_not_found",
                solicitation_id=sol,
                active_tried=res.get("active_tried"),
            )
            return None
        text = res.get("description_text")
        if not text and res.get("notice_id"):
            desc = fetch_notice_description(str(res["notice_id"]), res.get("description_url"))
            text = desc.get("text") if desc.get("ok") else None
        found = extract_single_quantity_from_text(text)
        if found:
            _stamp_qty_lookup(
                award,
                "resolved_from_sam_notice",
                solicitation_id=sol,
                notice_id=res.get("notice_id"),
            )
            return {
                **found,
                "quantity_source": "sam_original_notice",
                "single_product": True,
                "solicitation_id": sol,
            }
        # Notice exists but synopsis has no single qty — try public notice HTML
        # (free) before declaring schedule/attachment work still required.
        official = res.get("official_url") or (
            f"https://sam.gov/opp/{res.get('notice_id')}/view" if res.get("notice_id") else None
        )
        if official:
            try:
                from m3.research.http_util import fetch_text

                status, _final, html = fetch_text(str(official), timeout=20.0)
                if status < 400 and html:
                    found_html = extract_single_quantity_from_text(html)
                    if found_html:
                        _stamp_qty_lookup(
                            award,
                            "resolved_from_sam_notice_html",
                            solicitation_id=sol,
                            notice_id=res.get("notice_id"),
                            official_url=official,
                        )
                        return {
                            **found_html,
                            "quantity_source": "sam_original_notice_html",
                            "single_product": True,
                            "solicitation_id": sol,
                        }
            except Exception as exc:  # noqa: BLE001
                _stamp_qty_lookup(
                    award,
                    "sam_notice_html_fetch_failed",
                    solicitation_id=sol,
                    error=str(exc)[:120],
                )
        _stamp_qty_lookup(
            award,
            "sam_notice_found_no_qty_in_text",
            solicitation_id=sol,
            notice_id=res.get("notice_id"),
            official_url=official,
            note=(
                "Original notice located; synopsis/HTML lack a single unambiguous "
                "quantity. Awarded purchasing schedule / attachments still required."
            ),
        )
        return None

    def sam_archive_lookup(award: dict[str, Any]) -> dict[str, Any] | None:
        """Free public falextracts (archived + daily CSV) — no Opportunities API."""
        sol = solicitation_id_of(award)
        if not sol:
            return None
        try:
            from m3.research.sam_archive_extract import lookup_quantity_for_award

            found = lookup_quantity_for_award(award)
        except Exception as exc:  # noqa: BLE001
            _stamp_qty_lookup(
                award,
                "sam_archive_lookup_error",
                solicitation_id=sol,
                error=str(exc)[:160],
            )
            return None
        if not found:
            # Only stamp miss when we already tried API / description — keep
            # status if a stronger stamp exists.
            if not award.get("quantity_lookup_status") or str(
                award.get("quantity_lookup_status")
            ).startswith("not_attempted"):
                _stamp_qty_lookup(
                    award,
                    "sam_archive_not_cached",
                    solicitation_id=sol,
                    note="Run hist-archive-qty job to scan public FY extracts.",
                )
            return None
        _stamp_qty_lookup(
            award,
            "resolved_from_sam_archive_extract",
            solicitation_id=sol,
            notice_id=found.get("archive_notice_id") or found.get("notice_id"),
            link=found.get("archive_link") or found.get("notice_link"),
        )
        return found

    def archive_public_html_lookup(award: dict[str, Any]) -> dict[str, Any] | None:
        """Free public sam.gov HTML via cached archive notice links — no API key."""
        sol = solicitation_id_of(award)
        if not sol:
            return None
        links: list[str] = []
        for att in award.get("quantity_lookup_attempts") or []:
            if isinstance(att, dict) and att.get("link"):
                links.append(str(att["link"]))
        try:
            from m3.research.sam_archive_extract import cached_public_notice_links

            links.extend(cached_public_notice_links(sol))
        except Exception:
            pass
        # De-dupe preserve order
        seen: set[str] = set()
        ordered: list[str] = []
        for u in links:
            u = str(u or "").strip()
            if not u or u in seen or "sam.gov" not in u.lower():
                continue
            seen.add(u)
            ordered.append(u)
        if not ordered:
            return None
        from m3.research.http_util import fetch_text

        for url in ordered[:3]:
            try:
                status, _final, html = fetch_text(str(url), timeout=20.0)
            except Exception as exc:  # noqa: BLE001
                _stamp_qty_lookup(
                    award,
                    "archive_public_html_fetch_failed",
                    solicitation_id=sol,
                    link=url,
                    error=str(exc)[:120],
                )
                continue
            if status >= 400 or not html:
                continue
            found_html = extract_single_quantity_from_text(html)
            if not found_html:
                continue
            _stamp_qty_lookup(
                award,
                "resolved_from_archive_public_html",
                solicitation_id=sol,
                link=url,
            )
            return {
                **found_html,
                "quantity_source": "sam_archive_public_notice_html",
                "single_product": True,
                "solicitation_id": sol,
            }
        _stamp_qty_lookup(
            award,
            "archive_public_html_no_qty",
            solicitation_id=sol,
            tried=len(ordered),
        )
        return None

    # Free-first: USAspending text → falextract cache → public HTML → (gated) SAM API.
    return [
        description_lookup,
        sam_archive_lookup,
        archive_public_html_lookup,
        sam_lookup,
    ]


def _archive_only_quantity_lookups(opp: Opportunity) -> list:
    """Free archive paths only — never SAM Opportunities API."""
    full = _original_contract_quantity_lookups(opp)
    # description, archive extract, public HTML — drop gated SAM API slot.
    return list(full[:3])


def apply_external_portal_evidence(
    opp: Opportunity,
    links: list | None = None,
) -> dict[str, Any]:
    """Follow public portal links (NECO etc.) — no SAM API credits.

    Replaces the old terminal ``researched_external_portal`` dead-end: a link is
    evidence to retrieve, not a reason to stop.
    """
    from m3.research.external_portal import (
        neco_url_from_solicitation,
        research_external_portal_links,
    )

    raw = _raw(opp)
    link_list = list(links or [])
    if not link_list:
        dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
        pr = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
        sd = raw.get("sam_documents") if isinstance(raw.get("sam_documents"), dict) else {}
        for blob in (
            dc.get("external_attachment_links"),
            pr.get("external_attachment_links"),
            sd.get("external_attachment_links"),
            raw.get("external_attachment_links"),
            raw.get("document_urls"),
        ):
            if isinstance(blob, list) and blob:
                link_list.extend(blob)
            elif isinstance(blob, str) and blob.startswith("http"):
                link_list.append(blob)
    # Navy solicitations: synthesize NECO deep-link when SAM gave no URL.
    if not link_list:
        built = neco_url_from_solicitation(opp.solicitation_number)
        if built:
            link_list.append({"url": built, "portal": "www.neco.navy.mil", "synthesized": True})

    prior_dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    prior_portal_failed = str(prior_dc.get("status") or "") == "external_portal_fetch_failed"
    prior_fail_count = int(prior_dc.get("portal_fail_count") or 0)

    research = research_external_portal_links(
        link_list,
        solicitation_number=str(opp.solicitation_number or "") or None,
    )
    # Fail → instant same-call retry (no drain-interval wait). Second miss ejects seat.
    if not bool(research.get("ok")):
        research = research_external_portal_links(
            link_list,
            solicitation_number=str(opp.solicitation_number or "") or None,
        )
    result = research.get("result") if isinstance(research.get("result"), dict) else {}
    evidence = str(result.get("evidence_text") or "")
    qty = result.get("quantity")
    addl = result.get("additional_documents") if isinstance(result.get("additional_documents"), dict) else {}
    saved_docs = list(addl.get("saved") or [])
    doc_rows: list[dict[str, Any]] = []
    for s in saved_docs:
        doc_rows.append(
            {
                "name": s.get("name"),
                "chars": 0,
                "format": "pdf" if str(s.get("name") or "").lower().endswith(".pdf") else "bin",
                "extraction": "pending",
                "download_status": "downloaded",
                "source_url": s.get("url"),
                "path": s.get("path"),
                "bytes": s.get("bytes"),
                "sha256": s.get("sha256"),
                "provenance": "neco_additional_documents",
            }
        )
    # Register Additional Documents PDFs into the solicitation package (durable).
    if saved_docs:
        try:
            from pathlib import Path

            from sqlalchemy.orm import object_session

            from m3.research.package import acquire_solicitation_package

            db = object_session(opp)
            uploads: list[dict[str, Any]] = []
            for s in saved_docs:
                path = Path(str(s.get("path") or ""))
                if not path.is_file():
                    continue
                data = path.read_bytes()
                if not data:
                    continue
                digest = str(s.get("sha256") or "")[:12] or "portal"
                fname = f"{digest}_{s.get('name') or path.name}"
                uploads.append(
                    {
                        "filename": fname,
                        "data": data,
                        "content_type": s.get("content_type") or "application/pdf",
                        "title": str(s.get("name") or fname),
                    }
                )
                # Prefer PDF text for evidence when HTML qty is thin.
                try:
                    from m3.research.documents import extract_pdf_text

                    if data[:4] == b"%PDF":
                        ex = extract_pdf_text(data, allow_ocr=False, max_chars=80_000)
                        pdf_text = str(ex.get("text") or "").strip()
                        if pdf_text:
                            for row in doc_rows:
                                if row.get("path") == str(path):
                                    row["chars"] = len(pdf_text)
                                    row["extraction"] = "ok"
                            evidence = (evidence + "\n\n--- NECO ADDITIONAL DOCUMENT ---\n" + pdf_text[:40_000]).strip()
                except Exception:
                    pass
            if db is not None and uploads:
                item = {
                    "external_key": opp.external_key,
                    "title": opp.title,
                    "solicitation_number": opp.solicitation_number,
                    "official_url": opp.official_url,
                    "source_key": opp.source_key,
                    "document_urls": [],
                }
                acquire_solicitation_package(
                    db,
                    item,
                    opportunity_id=opp.id,
                    refresh=False,
                    mode="full",
                    uploaded_files=uploads,
                )
        except Exception as exc:  # noqa: BLE001
            capture_note = f"portal_doc_register_error:{type(exc).__name__}"
        else:
            capture_note = None
    else:
        capture_note = None

    from m3.research.external_portal import PORTAL_ATTACH_PASS

    research_ok = bool(research.get("ok"))
    # Persist attachments-pass record only after a successful HTML fetch + chase.
    # Failed fetches must NOT stamp the pass — otherwise we permanently skip them.
    addl_record = (
        addl
        if addl
        else (
            {
                "index_urls": [],
                "saved": [],
                "failed": [],
                "identified_count": 0,
                "downloaded_count": 0,
            }
            if research_ok
            else None
        )
    )
    capture = {
        "at": _utc(),
        "status": "researched_external_portal_html"
        if research_ok
        else "external_portal_fetch_failed",
        "downloaded_count": len(saved_docs),
        "identified_count": max(
            len(link_list),
            int((addl_record or {}).get("identified_count") or 0),
            len(saved_docs),
        ),
        "text_chars": len(evidence) if evidence else int(result.get("text_chars") or 0),
        "documents": doc_rows,
        "external_attachment_links": link_list[:12],
        "additional_documents": addl_record,
        "external_portal_research": {
            "ok": research_ok,
            "tried": research.get("tried"),
            "attempts": research.get("attempts"),
            "source": result.get("source"),
            "source_url": result.get("source_url"),
            "parsed_fields": result.get("parsed_fields") or {},
            "note": research.get("note"),
            "register_note": capture_note,
        },
        "failure_reason": None
        if research_ok
        else "external_portal_html_fetch_failed",
    }
    if research_ok:
        capture["portal_addl_docs_pass"] = PORTAL_ATTACH_PASS
    else:
        # Clear any prior false stamp so the portal lane retries after SSL/curl fixes.
        capture.pop("portal_addl_docs_pass", None)
    if qty is not None:
        try:
            qf = float(qty)
            capture["quantity"] = qf
            capture["quantity_unit"] = result.get("unit_of_measure") or "EA"
            capture["quantity_kind"] = "firm"
            capture["quantity_source"] = str(result.get("source") or "external_portal_html")
            opp.quantity = str(int(qf) if qf == int(qf) else qf)
            raw["quantity"] = opp.quantity
        except Exception:
            pass
    if result.get("nsn") and not raw.get("nsn"):
        raw["nsn"] = str(result["nsn"])[:32]
        capture["nsn"] = raw["nsn"]
    if evidence:
        capture["extracted_text"] = evidence[:20000]
        raw["what_they_want"] = (
            str(result.get("nomenclature") or "")[:160]
            or str(raw.get("what_they_want") or "")[:160]
        )
        # Seed dual_pass-lite line so valuation can use qty x hist unit.
        if qty is not None:
            raw.setdefault(
                "line_items",
                [
                    {
                        "description": str(
                            result.get("nomenclature")
                            or opp.display_title
                            or opp.title
                            or ""
                        )[:160],
                        "quantity": float(qty),
                        "uom": result.get("unit_of_measure") or "EA",
                        "nsn": result.get("nsn"),
                        "source": "neco_portal_html",
                    }
                ],
            )
    if result.get("fob_point") or result.get("shipment_payment"):
        raw["shipping_terms"] = {
            "fob_point": result.get("fob_point"),
            "shipment_payment": result.get("shipment_payment"),
            "source": "neco_portal_html",
        }
    if research_ok:
        capture["portal_fail_count"] = 0
    else:
        fail_count = prior_fail_count + 1
        capture["portal_fail_count"] = fail_count
        # Already failed before (or this is the post-instant-retry miss): free the
        # funnel seat instead of re-chewing dead NECO/portal URLs every drain.
        if prior_portal_failed or fail_count >= 2:
            capture["portal_exhausted"] = True
            capture["portal_exhausted_at"] = _utc()
            raw["doc_capture"] = capture
            opp.raw_evidence = raw
            try:
                from m3.research.funnel_cohort import release_from_funnel

                release_from_funnel(opp, reason="portal_fetch_exhausted")
            except Exception:
                pass
            return {
                "ok": False,
                "action": ACTION_DOC_CAPTURE,
                "status": capture["status"],
                "released_funnel": True,
                "portal_fail_count": fail_count,
                "sam_api_credits_used": 0,
                "portal": research,
            }

    raw["doc_capture"] = capture
    opp.raw_evidence = raw

    # Identity from portal text when present.
    try:
        from m3.research.extract_fields import extract_identity_fields

        ident = extract_identity_fields(
            evidence[:8000],
            title=str(opp.title or opp.display_title or ""),
        )
        mpn = ident.get("manufacturer_part_number")
        if mpn and not (raw.get("mpn") or raw.get("part_number")):
            raw["mpn"] = str(mpn)[:64]
            raw["part_number"] = str(mpn)[:64]
            opp.raw_evidence = raw
    except Exception:
        pass

    if evidence:
        parked = _park_hard_to_source_from_free_docs(
            opp,
            doc_text=str(evidence),
            delivery_location=str(
                (result.get("ship_to") or result.get("delivery_location") or "")
            ),
        )
        if parked:
            parked["sam_api_credits_used"] = 0
            parked["portal"] = research
            return parked

    # Rebuild hist profile + value from existing unit $ now that qty may exist.
    hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    if int(hist.get("usable_unit_prices") or 0) > 0:
        sync_historical_pricing_into_opportunity(opp, reopen_downstream=True)
    else:
        _step_value_research(opp)

    return {
        "ok": bool(research.get("ok")),
        "action": ACTION_DOC_CAPTURE,
        "status": capture["status"],
        "quantity": capture.get("quantity"),
        "text_chars": capture.get("text_chars"),
        "estimated_value_min": (
            float(opp.estimated_value_min) if opp.estimated_value_min is not None else None
        ),
        "sam_api_credits_used": 0,
        "portal": research,
    }


def scrub_boolean_quantities(
    db: Session,
    *,
    limit: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Clear bool / 'True'/'False' quantity pollution so firm-qty paths work."""
    from m3.provenance import ACTIVE_OPP_STATUSES
    from sqlalchemy.orm.attributes import flag_modified

    scanned = 0
    cleared = 0
    samples: list[dict[str, Any]] = []
    cap = int(limit) if limit is not None and int(limit) > 0 else None
    for opp in (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(list(ACTIVE_OPP_STATUSES)))
        .yield_per(200)
    ):
        raw = _raw(opp)
        dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
        touched = False
        before = opp.quantity
        if _is_bogus_quantity(opp.quantity):
            opp.quantity = None
            touched = True
        if _is_bogus_quantity(raw.get("quantity")):
            raw.pop("quantity", None)
            touched = True
        if isinstance(dc, dict) and _is_bogus_quantity(dc.get("quantity")):
            dc = dict(dc)
            dc["quantity"] = None
            dc["quantity_bogus_cleared_at"] = _utc()
            raw["doc_capture"] = dc
            touched = True
        scanned += 1
        if not touched:
            continue
        opp.raw_evidence = raw
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)
        cleared += 1
        if len(samples) < 12:
            samples.append(
                {
                    "sol": opp.solicitation_number,
                    "before": before,
                    "dc_before": (dc or {}).get("quantity") if isinstance(dc, dict) else None,
                }
            )
        if cap is not None and cleared >= cap:
            break
    if commit and cleared:
        db.commit()
    return {
        "ok": True,
        "scanned": scanned,
        "cleared": cleared,
        "samples": samples,
        "note": "Boolean quantity pollution cleared.",
    }


def scrub_funnel_non_product_duals(
    db: Session,
    *,
    limit: int | None = 200,
    commit: bool = True,
) -> dict[str, Any]:
    """Release funnel seats held by service/construction duals mis-tagged product_supply.

    OpenAI focus was burning wall-clock on custodial/roof/MAPS/janitorial rows
    while real product duals waited (owner audit 2026-12-06).
    """
    from sqlalchemy.orm.attributes import flag_modified

    from m3.research.funnel_cohort import release_from_funnel

    scanned = 0
    released = 0
    skipped_active_dual = 0
    skipped_claimed = 0
    samples: list[dict[str, Any]] = []
    cap = int(limit) if limit is not None and int(limit) > 0 else None
    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .yield_per(100)
    )
    for opp in rows:
        raw = _raw(opp)
        fm = raw.get("funnel_member") if isinstance(raw.get("funnel_member"), dict) else {}
        if not fm.get("active"):
            continue
        pipe = raw.get(PIPELINE_KEY) if isinstance(raw.get(PIPELINE_KEY), dict) else {}
        na = str(pipe.get("next_action") or "")
        if na not in {ACTION_DUAL_PASS, ACTION_WORTH_GATE, ACTION_QUOTE_WORTHY, ""}:
            # Still scrub active dual-path members; also catch dual outstanding.
            outstanding = set(pipe.get("outstanding") or [])
            if ACTION_DUAL_PASS not in outstanding and na != ACTION_DUAL_PASS:
                continue
        scanned += 1
        # Wave S1 guard: never scrub/eliminate an opportunity while dual-pass
        # segments are still running or while another worker owns its lease.
        if _dual_pass_in_progress(raw):
            skipped_active_dual += 1
            continue
        opp_key = str(getattr(opp, "id", "") or "")
        if opp_key and not claim_opportunity_work(
            opp_key, lane="scrub_non_product", ttl_sec=60.0
        ):
            skipped_claimed += 1
            continue
        try:
            title_block = _title_non_product_blocker(opp)
            scope_blocks = _scope_and_license_blockers(opp)
            if not title_block and not scope_blocks:
                continue
            raw = dict(raw)
            raw["funnel_eliminated"] = True
            raw["worth_reviewing_commercial"] = False
            raw["worth_reviewing_blockers"] = list(
                dict.fromkeys(
                    list(raw.get("worth_reviewing_blockers") or [])
                    + ([title_block] if title_block else [])
                    + list(scope_blocks)
                )
            )
            dc = dict(raw.get("doc_capture") or {}) if isinstance(raw.get("doc_capture"), dict) else {}
            dc["status"] = "skipped_not_product_or_out_of_scope"
            dc["at"] = _utc()
            raw["doc_capture"] = dc
            state = dict(pipe)
            state["next_action"] = ACTION_DONE
            state["outstanding"] = []
            completed = list(state.get("completed") or [])
            if ACTION_DONE not in completed:
                completed.append(ACTION_DONE)
            state["completed"] = completed
            raw[PIPELINE_KEY] = state
            opp.raw_evidence = raw
            try:
                flag_modified(opp, "raw_evidence")
            except Exception:
                pass
            release_from_funnel(opp, reason="hard_eliminated_non_product")
            db.add(opp)
            released += 1
            if len(samples) < 15:
                samples.append(
                    {
                        "sol": opp.solicitation_number,
                        "title": (opp.title or "")[:80],
                        "block": title_block or (scope_blocks[0] if scope_blocks else None),
                    }
                )
            if cap is not None and released >= cap:
                break
        finally:
            if opp_key:
                release_opportunity_work(opp_key)
    if commit and released:
        db.commit()
    return {
        "ok": True,
        "scanned": scanned,
        "released": released,
        "skipped_active_dual": skipped_active_dual,
        "skipped_claimed": skipped_claimed,
        "samples": samples,
        "note": "Non-product funnel duals hard-eliminated.",
    }


def reopen_fake_dual_pass_completions(
    db: Session,
    *,
    limit: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Clear deterministic / bare review_complete stamps; requeue for real OpenAI.

    Owner: document understanding requires OpenAI dual-pass coverage. Fake
    completes starve the AI lane and block Worth.
    """
    from m3.provenance import ACTIVE_OPP_STATUSES
    from sqlalchemy.orm.attributes import flag_modified

    scanned = 0
    reopened = 0
    healed = 0
    samples: list[dict[str, Any]] = []
    cap = int(limit) if limit is not None and int(limit) > 0 else None
    for opp in (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(list(ACTIVE_OPP_STATUSES)))
        .yield_per(200)
    ):
        raw = _raw(opp)
        dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
        if not dual:
            continue
        scanned += 1
        dual = dict(dual)
        method = str(dual.get("document_understanding_method") or "")
        cov = dual.get("coverage") if isinstance(dual.get("coverage"), dict) else {}
        cov_openai_shaped = bool(
            int(cov.get("pages_analyzed") or 0) > 0
            and cov.get("pass1_complete")
            and cov.get("pass2_complete")
        )
        # Heal older OpenAI rows that forgot the method stamp (do not re-buy).
        if cov_openai_shaped and method not in {
            "openai_dual_pass",
            "openai",
            "openai_four_phase",
        }:
            dual["document_understanding_method"] = "openai_dual_pass"
            if not dual.get("analyzed_at"):
                dual["analyzed_at"] = dual.get("at") or _utc()
            raw["dual_pass"] = dual
            opp.raw_evidence = raw
            try:
                flag_modified(opp, "raw_evidence")
            except Exception:
                pass
            db.add(opp)
            healed += 1
            if len(samples) < 12:
                samples.append(
                    {
                        "sol": opp.solicitation_number,
                        "healed_method": True,
                    }
                )
            continue
        # Only clear stamps that claim document understanding is done without
        # OpenAI-shaped coverage (deterministic leftovers).
        stamped = bool(
            dual.get("review_complete") is True or dual.get("complete") is True
        )
        if not stamped:
            continue
        if _dual_review_complete(dual):
            continue
        dual["review_complete"] = False
        dual["complete"] = False
        dual["ok"] = False
        dual["fake_complete_cleared_at"] = _utc()
        dual["fake_complete_reason"] = "review_complete_without_openai_coverage"
        if method in {"deterministic", "deterministic_assist_only", ""}:
            dual["document_understanding_method"] = "deterministic_assist_only"
        dual.pop("openai_skipped_reason", None)
        raw["dual_pass"] = dual
        state = pipeline_state(opp)
        completed = [a for a in (state.get("completed") or []) if a != ACTION_DUAL_PASS]
        state["completed"] = completed
        state["next_action"] = ACTION_DUAL_PASS
        outstanding = list(state.get("outstanding") or [])
        if ACTION_DUAL_PASS not in outstanding:
            outstanding.insert(0, ACTION_DUAL_PASS)
        state["outstanding"] = outstanding
        opp.raw_evidence = raw
        save_pipeline_state(opp, state)
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)
        reopened += 1
        if len(samples) < 12:
            samples.append(
                {
                    "sol": opp.solicitation_number,
                    "method": method or None,
                    "had_review_complete": True,
                }
            )
        if cap is not None and reopened >= cap:
            break
    if commit and (reopened or healed):
        db.commit()
    return {
        "ok": True,
        "scanned": scanned,
        "reopened": reopened,
        "healed_method": healed,
        "samples": samples,
        "note": "Fake dual-pass completes cleared; OpenAI method stamps healed.",
    }


def resume_openai_budget_paused_dual_pass(
    db: Session,
    *,
    limit: int = 40,
    min_remaining_usd: float = 0.05,
    commit: bool = True,
) -> dict[str, Any]:
    """Clear sticky dual-pass budget pauses when today's OpenAI ceiling has room.

    Yesterday's exhausted-day stamps left ~100 product rows queued forever even
    after the daily cap reset — including $100k+ packages with local PDFs ready.
    Prefer small, high-value product packages so remaining dollars finish Worth.
    """
    from m3.provenance import ACTIVE_OPP_STATUSES
    from m3.research.budget import spending_snapshot
    from sqlalchemy.orm.attributes import flag_modified

    snap = spending_snapshot(db) or {}
    remaining = float(snap.get("today_remaining_usd") or 0.0)
    if remaining < float(min_remaining_usd) or not snap.get("paid_research_enabled"):
        return {
            "ok": True,
            "skipped": "openai_budget_unavailable",
            "remaining_usd": remaining,
            "resumed": 0,
        }

    cap = max(1, int(limit or 40))
    candidates: list[tuple[float, int, Opportunity, dict[str, Any]]] = []
    for opp in (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(list(ACTIVE_OPP_STATUSES)))
        .yield_per(200)
    ):
        raw = _raw(opp)
        dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
        if not dual:
            continue
        cov = dual.get("coverage") if isinstance(dual.get("coverage"), dict) else {}
        waiting = bool(dual.get("queued_for_budget") or cov.get("budget_paused"))
        if not waiting:
            continue
        if int(cov.get("pages_analyzed") or 0) > 0 and not cov.get("budget_paused"):
            # Mid-package progress without a pause stamp — leave alone.
            if not dual.get("queued_for_budget"):
                continue
        req = (opp.requirement_class or "").lower()
        if req in {"services", "service", "construction"}:
            continue
        if _title_non_product_blocker(opp) or _scope_and_license_blockers(opp):
            continue
        vr = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
        try:
            amount = float(vr.get("amount") or 0)
        except Exception:
            amount = 0.0
        pages = int(cov.get("pages_total") or dual.get("pages_total") or 99)
        # Rank: known $10k+ first, then smaller packages (cheaper to finish).
        value_rank = amount if amount >= 10_000 else (1.0 if raw.get("high_value_priority") else 0.0)
        candidates.append((value_rank, pages, opp, raw))

    candidates.sort(key=lambda row: (-row[0], row[1]))
    resumed = 0
    samples: list[dict[str, Any]] = []
    for value_rank, pages, opp, raw in candidates[:cap]:
        dual = dict(raw.get("dual_pass") or {})
        cov = dict(dual.get("coverage") or {})
        cov["budget_paused"] = False
        cov.pop("pause_reason", None)
        dual["coverage"] = cov
        dual.pop("queued_for_budget", None)
        dual["budget_resume_at"] = _utc()
        dual["budget_resume_remaining_usd"] = remaining
        dual["complete"] = False
        dual["review_complete"] = False
        raw["dual_pass"] = dual
        raw["queued_for_openai_resume"] = True
        if value_rank >= 10_000 or raw.get("high_value_priority"):
            raw["high_value_priority"] = True
        opp.raw_evidence = raw
        state = pipeline_state(opp)
        completed = [a for a in (state.get("completed") or []) if a != ACTION_DUAL_PASS]
        state["completed"] = completed
        state["next_action"] = ACTION_DUAL_PASS
        outstanding = [a for a in (state.get("outstanding") or []) if a != ACTION_DUAL_PASS]
        outstanding.insert(0, ACTION_DUAL_PASS)
        state["outstanding"] = outstanding
        save_pipeline_state(opp, state)
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)
        resumed += 1
        if len(samples) < 15:
            samples.append(
                {
                    "sol": opp.solicitation_number,
                    "amount": value_rank or None,
                    "pages": pages,
                    "title": (opp.title or "")[:60],
                }
            )
    if commit and resumed:
        db.commit()
    return {
        "ok": True,
        "remaining_usd": remaining,
        "candidates": len(candidates),
        "resumed": resumed,
        "samples": samples,
        "note": "Sticky OpenAI budget pauses cleared for dual-pass resume.",
    }


def reopen_portal_attachment_debt(
    db: Session,
    *,
    limit: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Queue every pre-change portal/HTML row for an attachments double-check.

    Free (no SAM credits). Clears doc_capture completion so the portal lane
    re-fetches each page and chases Additional Documents / file links.
    """
    from m3.provenance import ACTIVE_OPP_STATUSES
    from m3.research.external_portal import portal_html_missing_additional_docs
    from sqlalchemy.orm.attributes import flag_modified

    scanned = 0
    reopened = 0
    by_status: dict[str, int] = {}
    samples: list[dict[str, Any]] = []
    cap = int(limit) if limit is not None and int(limit) > 0 else None
    for opp in (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(list(ACTIVE_OPP_STATUSES)))
        .yield_per(200)
    ):
        raw = _raw(opp)
        dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
        st = str(dc.get("status") or "")
        if st not in {
            "researched_external_portal_html",
            "researched_external_portal",
            "external_portal_fetch_failed",
        }:
            continue
        scanned += 1
        if not portal_html_missing_additional_docs(dc):
            continue
        state = pipeline_state(opp)
        completed = [
            a
            for a in (state.get("completed") or [])
            if a not in {ACTION_DOC_CAPTURE, ACTION_PACKAGE}
        ]
        state["completed"] = completed
        state["next_action"] = ACTION_DOC_CAPTURE
        outstanding = list(state.get("outstanding") or [])
        if ACTION_DOC_CAPTURE not in outstanding:
            outstanding.insert(0, ACTION_DOC_CAPTURE)
        state["outstanding"] = outstanding
        raw["portal_attach_reopen"] = {
            "at": _utc(),
            "reason": "pre_attach_chase_double_check",
            "from_status": st,
            "had_additional_documents": isinstance(dc.get("additional_documents"), dict),
            "prior_downloaded_count": int(dc.get("downloaded_count") or 0),
        }
        # Keep status so the isolated doc worker hits the terminal+missing path
        # and re-runs apply_external_portal_evidence (attachment chase).
        opp.raw_evidence = raw
        save_pipeline_state(opp, state)
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)
        reopened += 1
        by_status[st] = int(by_status.get(st) or 0) + 1
        if len(samples) < 12:
            epr = (
                dc.get("external_portal_research")
                if isinstance(dc.get("external_portal_research"), dict)
                else {}
            )
            samples.append(
                {
                    "sol": opp.solicitation_number,
                    "from_status": st,
                    "url": epr.get("source_url"),
                }
            )
        if cap is not None and reopened >= cap:
            break
    if commit and reopened:
        db.commit()
    return {
        "ok": True,
        "scanned": scanned,
        "reopened": reopened,
        "by_status": by_status,
        "samples": samples,
        "note": "Portal HTML attachment double-check queued (free).",
    }


def _notice_id_from_opp(opp: Opportunity) -> str | None:
    """Return a real SAM 32-hex notice id only — never sol-style sheet IDs.

    Contract_Notice_Details ``Notice ID`` is often a solicitation number
    (e.g. SPE7M527Q0276). Passing that to listResources fails every time and
    stalls the CSV backlog. Hex resolve lives in ``notice_resolve``.
    """
    import re

    from m3.research.notice_resolve import extract_hex_from_opportunity, normalize_hex_notice_id

    hx = extract_hex_from_opportunity(opp)
    if hx:
        return hx

    raw = _raw(opp) or {}
    for candidate in (
        getattr(opp, "official_url", None),
        raw.get("official_url"),
        raw.get("ui_link"),
        raw.get("notice_link"),
        getattr(opp, "external_key", None),
    ):
        s = str(candidate or "").strip()
        if not s:
            continue
        m = re.search(r"(?i)/opp/([0-9a-f]{32})(?:/|$)", s)
        if m:
            return m.group(1).lower()
        m = re.search(
            r"(?i)/opp/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:/|$)",
            s,
        )
        if m:
            return normalize_hex_notice_id(m.group(1))
        # sam:<hex> only — never sam:<solicitation>
        if s.lower().startswith("sam:"):
            return normalize_hex_notice_id(s.split(":", 1)[1].strip())
    return None


def apply_notice_description_evidence(opp: Opportunity) -> dict[str, Any]:
    """Use SAM notice synopsis as evidence when attachments are missing/useless.

    Many DLA/CG listings put firm qty (``Total Line-Item Quantity``, ``QTY: N``)
    in the synopsis HTML — not in a downloadable file. Costs at most 1 search
    credit (paid=kept + local reuse); never spends PDF budget.
    """
    from m3.research.extract_fields import extract_identity_fields, extract_quantity_fields
    from m3.research.sam_client import fetch_notice_description

    raw = _raw(opp)
    notice_id = _notice_id_from_opp(opp)
    if not notice_id:
        return {
            "ok": False,
            "action": ACTION_DOC_CAPTURE,
            "status": "researched_no_attachments",
            "error": "notice_id_missing",
            "sam_api_credits_used": 0,
        }

    try:
        fetched = fetch_notice_description(notice_id)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "action": ACTION_DOC_CAPTURE,
            "status": "notice_description_fetch_failed",
            "error": f"{type(exc).__name__}:{exc}"[:200],
            "sam_api_credits_used": 0,
        }

    text = str(fetched.get("text") or "").strip()
    reused = bool(fetched.get("reused"))
    qty = extract_quantity_fields(text, title=str(opp.title or opp.display_title or "")) if text else {}
    ident = extract_identity_fields(text[:8000], title=str(opp.title or "")) if text else {}

    capture = {
        "at": _utc(),
        "status": "researched_notice_description"
        if text
        else "researched_no_attachments",
        "downloaded_count": 0,
        "identified_count": 0,
        "text_chars": len(text),
        "documents": [],
        "notice_id": notice_id,
        "description_source": "sam_noticedesc",
        "description_reused": reused,
        "failure_reason": None if text else "notice_description_empty",
        "extracted_text": text[:20000] if text else None,
    }
    qty_scalar = qty.get("quantity")
    if (
        qty.get("quantity_extracted")
        and qty.get("quantity_is_ordered")
        and qty_scalar is not None
        and _parse_qty(qty_scalar) is not None
    ):
        qf = float(_parse_qty(qty_scalar))
        capture["quantity"] = qf
        capture["quantity_unit"] = qty.get("quantity_unit")
        capture["quantity_kind"] = qty.get("quantity_kind") or "firm"
        capture["quantity_source"] = "sam_notice_description"
        if not (opp.quantity or "").strip():
            opp.quantity = str(int(qf) if qf == int(qf) else qf)
            raw["quantity"] = opp.quantity
        raw.setdefault(
            "line_items",
            [
                {
                    "description": str(opp.display_title or opp.title or "")[:160],
                    "quantity": qf,
                    "uom": qty.get("quantity_unit") or "EA",
                    "source": "sam_notice_description",
                }
            ],
        )
    nsn = ident.get("nsn") or None
    if nsn and not raw.get("nsn"):
        raw["nsn"] = str(nsn)[:32]
        capture["nsn"] = raw["nsn"]
    mpn = ident.get("manufacturer_part_number")
    if mpn and not (raw.get("mpn") or raw.get("part_number")):
        raw["mpn"] = str(mpn)[:64]
        raw["part_number"] = str(mpn)[:64]
    if text and not raw.get("what_they_want"):
        raw["what_they_want"] = text[:160]

    if text:
        capture["extracted_text"] = text[:20000]
    raw["doc_capture"] = capture
    raw["notice_description"] = {
        "at": _utc(),
        "notice_id": notice_id,
        "ok": bool(text),
        "reused": reused,
        "text_chars": len(text),
        "store": fetched.get("store"),
    }
    opp.raw_evidence = raw
    if text:
        parked = _park_hard_to_source_from_free_docs(
            opp,
            doc_text=text,
            delivery_location=str(ident.get("delivery_location_extracted") or ""),
        )
        if parked:
            return parked

    hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    if int(hist.get("usable_unit_prices") or 0) > 0:
        sync_historical_pricing_into_opportunity(opp, reopen_downstream=True)
    else:
        _step_value_research(opp)

    return {
        "ok": bool(text),
        "action": ACTION_DOC_CAPTURE,
        "status": capture["status"],
        "quantity": capture.get("quantity"),
        "text_chars": capture.get("text_chars"),
        "estimated_value_min": (
            float(opp.estimated_value_min) if opp.estimated_value_min is not None else None
        ),
        "sam_api_credits_used": 0 if reused else 1,
        "description": fetched,
    }


def _step_historical(opp: Opportunity) -> dict[str, Any]:
    from m3.research.historical_intelligence import research_historical_for_item
    from m3.research.research_outcome import (
        PARTIAL,
        SEARCH_NO_RESULTS,
        TECH_FAILURE,
        USABLE_EVIDENCE,
        mark_complete_for_outcome,
        stamp,
    )

    raw0 = _raw(opp)
    prior_hist0 = (
        raw0.get("historical_research")
        if isinstance(raw0.get("historical_research"), dict)
        else {}
    )
    # Stop burning free workers on exhausted pricing seats (preserve evidence).
    if _pricing_requeue_exhausted(raw0) or _hist_barren_no_new_channel(raw0):
        raw0.pop("historical_refresh", None)
        opp.raw_evidence = raw0
        # Advance pointer now — mark_complete alone left next_action sticky on hist.
        nxt = _continue_when_pricing_exhausted(opp)
        state = pipeline_state(opp)
        state["next_action"] = nxt if nxt != ACTION_HISTORICAL else ACTION_DONE
        save_pipeline_state(opp, state)
        return {
            "ok": True,
            "action": ACTION_HISTORICAL,
            "skipped": "pricing_requeue_exhausted_preserve_evidence",
            "research_outcome": prior_hist0.get("research_outcome") or SEARCH_NO_RESULTS,
            "usable_unit_prices": int(prior_hist0.get("usable_unit_prices") or 0),
            "mark_complete": True,
            "preserved_evidence": True,
            "next_action": state.get("next_action"),
        }
    dual0 = raw0.get("dual_pass") if isinstance(raw0.get("dual_pass"), dict) else {}
    mfr = raw0.get("manufacturer") or raw0.get("brand")
    line_items = [ln for ln in (dual0.get("line_items") or []) if isinstance(ln, dict)]
    if not mfr:
        for line in line_items:
            if line.get("manufacturer"):
                mfr = line.get("manufacturer")
                break
    profile = dual0.get("buying_profile") if isinstance(dual0.get("buying_profile"), dict) else {}
    item = {
        "title": opp.display_title or opp.title,
        "buyer": opp.buyer_name,
        "buyer_name": opp.buyer_name,
        "agency": opp.buyer_name,
        "quantity": opp.quantity or dual0.get("quantity") or profile.get("quantity"),
        "nsn": (
            raw0.get("nsn")
            or raw0.get("NSN")
            or dual0.get("nsn")
            or next((ln.get("nsn") for ln in line_items if ln.get("nsn")), None)
        ),
        "mpn": _opportunity_mpn(opp),
        "manufacturer": mfr,
        "solicitation_number": opp.solicitation_number,
        "line_items": line_items,
        "product_description": profile.get("product")
        or profile.get("what_they_want")
        or dual0.get("product_summary"),
        "what_they_want": raw0.get("what_they_want") or profile.get("what_they_want"),
        "body_text": (raw0.get("description") or "")[:2000],
    }
    # Backfill solicitation_id on prior EXACT awards that never got detail enrichment.
    prior0 = raw0.get("historical_research") if isinstance(raw0.get("historical_research"), dict) else {}
    prior_awards0 = [a for a in (prior0.get("awards") or []) if isinstance(a, dict)]
    try:
        from m3.research.historical_usaspending import enrich_award_with_usaspending_detail

        enriched_n = 0
        for a in prior_awards0:
            mc = str(a.get("match_class") or "").upper()
            if not mc.startswith("EXACT"):
                continue
            if a.get("solicitation_id") and a.get("quantity") not in (None, "", "null"):
                continue
            if a.get("generated_internal_id") or a.get("award_id"):
                if not a.get("generated_internal_id") and a.get("award_id"):
                    # USAspending detail needs generated_internal_id; skip bare PIID.
                    continue
                enrich_award_with_usaspending_detail(a)
                enriched_n += 1
            if enriched_n >= 15:
                break
        if enriched_n and prior_awards0:
            raw0 = _raw(opp)
            hist_prior = dict(raw0.get("historical_research") or {})
            hist_prior["awards"] = prior_awards0
            hist_prior["detail_enrichment_at"] = _utc()
            hist_prior["detail_enrichment_count"] = enriched_n
            raw0["historical_research"] = hist_prior
            opp.raw_evidence = raw0
    except Exception:
        pass

    hist = research_historical_for_item(
        item,
        live_usaspending=True,
        limit=15,
        quantity_lookups=_original_contract_quantity_lookups(opp),
    )
    # Free open-data PO / funding lines (Austin, CA SCPRS, USAC) — no SAM API.
    opendata_blob: dict[str, Any] = {}
    try:
        from m3.research.historical_opendata import run_opendata_historical

        opendata_blob = run_opendata_historical(item, limit_per_source=5)
        od_awards = [a for a in (opendata_blob.get("awards") or []) if isinstance(a, dict)]
        if od_awards:
            hist = dict(hist)
            merged = list(hist.get("awards") or []) + od_awards
            # Prefer rows that already carry unit $.
            hist["awards"] = merged[:18]
            hist["opendata_sources_ok"] = opendata_blob.get("sources_ok") or []
            hist["opendata_source_results"] = opendata_blob.get("source_results") or {}
            hist["usable_unit_prices"] = max(
                int(hist.get("usable_unit_prices") or 0),
                sum(
                    1
                    for a in od_awards
                    if a.get("unit_price") not in (None, "", "null")
                    and str(a.get("source") or "")
                    in {"austin_po_lines", "california_scprs"}
                ),
            )
    except Exception as _od_exc:  # noqa: BLE001
        opendata_blob = {"ok": False, "error": f"{type(_od_exc).__name__}"[:80]}
    outcome = str(hist.get("research_outcome") or SEARCH_NO_RESULTS)
    if (
        outcome in {SEARCH_NO_RESULTS, PARTIAL, ""}
        and int(hist.get("usable_unit_prices") or 0) > 0
    ):
        outcome = USABLE_EVIDENCE
    raw = _raw(opp)
    prior_hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    prior_awards = [a for a in (prior_hist.get("awards") or []) if isinstance(a, dict)]
    new_awards = [a for a in (hist.get("awards") or []) if isinstance(a, dict)]
    # Never wipe previously captured historical awards when a refresh returns empty
    # (keyword churn / temporary API gaps). Merge by award_id, prefer richer rows.
    if prior_awards and not new_awards:
        hist = dict(hist)
        hist["awards"] = prior_awards
        hist["usable_unit_prices"] = max(
            int(hist.get("usable_unit_prices") or 0),
            int(prior_hist.get("usable_unit_prices") or 0),
        )
        hist["preserved_prior_awards"] = True
        if outcome in {SEARCH_NO_RESULTS, ""} and int(prior_hist.get("usable_unit_prices") or 0) > 0:
            outcome = USABLE_EVIDENCE if prior_hist.get("research_usable") else PARTIAL
        elif outcome in {SEARCH_NO_RESULTS, ""} and prior_awards:
            outcome = str(prior_hist.get("research_outcome") or PARTIAL)
    elif prior_awards and new_awards:
        by_id: dict[str, dict[str, Any]] = {}
        for a in prior_awards + new_awards:
            key = str(a.get("award_id") or a.get("generated_internal_id") or "")
            if not key:
                key = f"anon:{len(by_id)}"
            prev = by_id.get(key)
            if prev is None:
                by_id[key] = a
                continue
            # Prefer row with verified unit price / quantity.
            prev_score = int(bool(prev.get("unit_price"))) + int(bool(prev.get("quantity_verified")))
            new_score = int(bool(a.get("unit_price"))) + int(bool(a.get("quantity_verified")))
            if new_score >= prev_score:
                by_id[key] = {**prev, **a}
        hist = dict(hist)
        hist["awards"] = list(by_id.values())[:12]
        hist["usable_unit_prices"] = max(
            int(hist.get("usable_unit_prices") or 0),
            sum(
                1
                for a in hist["awards"]
                if a.get("unit_price") not in (None, "", "null")
                and (
                    a.get("unit_price_derived")
                    or a.get("quantity_verified")
                    or a.get("quantity_source")
                )
            ),
        )
        hist["merged_with_prior_awards"] = True
    raw.pop("historical_refresh", None)  # one-time refresh consumed by this run
    awards_for_gap = list(hist.get("awards") or [])
    try:
        from m3.research.historical_quantity import triage_exact_award_quantity_gaps

        triage_stats = triage_exact_award_quantity_gaps(awards_for_gap)
    except Exception:
        triage_stats = {}
    qty_gap = _historical_quantity_gap_summary(awards_for_gap)
    hist_blob = stamp(
        {
            "ok": hist.get("ok"),
            "usable_unit_prices": hist.get("usable_unit_prices"),
            "exact_product_matches": hist.get("exact_product_matches"),
            "derived_unit_prices": hist.get("derived_unit_prices"),
            "quantity_resolution": hist.get("quantity_resolution"),
            "quantity_gap_triage": triage_stats,
            "quantity_gap_summary": qty_gap,
            "market_context_only": hist.get("market_context_only"),
            "awards": awards_for_gap[:12],
            "pricing_profile": hist.get("pricing_profile"),
            "research_plan": hist.get("research_plan"),
            "keywords": hist.get("keywords"),
            "keywords_searched": hist.get("keywords_searched"),
            "cache_hits": hist.get("cache_hits"),
            "preserved_prior_awards": hist.get("preserved_prior_awards"),
            "merged_with_prior_awards": hist.get("merged_with_prior_awards"),
            "opendata_sources_ok": hist.get("opendata_sources_ok") or opendata_blob.get("sources_ok"),
            "opendata_source_results": hist.get("opendata_source_results")
            or opendata_blob.get("source_results"),
            "errors": list(hist.get("errors") or []) + list(opendata_blob.get("errors") or []),
            "at": _utc(),
            "source": hist.get("mode") or hist.get("source") or "usaspending",
            "note": (
                "Chain: award → solicitation → schedule/qty → unit $. "
                "Also Austin/CA/USAC open-data PO/funding lines (free, targeted). "
                "quantity_gap_summary separates not-researched, alternate-doc "
                "(archive/schedule), and exhausted free API channels."
            ),
        },
        outcome=outcome,
        usable=bool(hist.get("research_usable")) or int(hist.get("usable_unit_prices") or 0) > 0,
        detail=str(hist.get("pricing_note") or "")[:200],
    )
    raw["historical_research"] = hist_blob
    # Seed competitive crumbs; full classification runs in _step_competitive.
    winners = []
    for a in hist.get("awards") or []:
        w = a.get("awardee") or a.get("recipient") or a.get("vendor")
        if w and w not in winners:
            winners.append(w)
    if winners:
        ci = dict(raw.get("competitive_intel") or {})
        ci["prior_winners"] = winners[:20]
        ci["at"] = _utc()
        ci["source"] = "historical_awards"
        raw["competitive_intel"] = ci
    opp.raw_evidence = raw
    # Always rebuild profile + value from whatever usable unit $ we now have.
    sync_historical_pricing_into_opportunity(
        opp,
        reopen_downstream=int(hist_blob.get("usable_unit_prices") or 0) > 0,
    )
    return {
        "ok": outcome != TECH_FAILURE,
        "action": ACTION_HISTORICAL,
        "usable_unit_prices": hist.get("usable_unit_prices"),
        "research_outcome": outcome,
        "mark_complete": mark_complete_for_outcome(outcome)
        or outcome in {SEARCH_NO_RESULTS, PARTIAL, USABLE_EVIDENCE},
        # PARTIAL stays reopenable via refresh but retires the step so drain moves;
        # quantity re-resolve happens after docs/dual-pass via historical_refresh.
        "cache_hits": hist.get("cache_hits"),
    }


def _classify_winner_role(
    awardee: str,
    *,
    manufacturer: str | None,
    match_class: str | None,
) -> dict[str, Any]:
    """Heuristic winner role — never assume exact product ⇒ independent reseller."""
    from m3.research.research_outcome import is_exact_or_verified_match

    name = str(awardee or "").strip()
    mfr = str(manufacturer or "").strip()
    low = name.lower()
    mfr_low = mfr.lower()
    evidence: list[str] = []
    role = "unknown"
    if not name:
        return {"role": "unknown", "evidence": ["missing_awardee"], "independent_reseller": False}
    if mfr_low and (mfr_low in low or low in mfr_low or mfr_low.split()[0] in low):
        role = "manufacturer_or_oem"
        evidence.append("awardee_name_matches_manufacturer")
    elif any(tok in low for tok in ("distrib", "supply", "reseller", "solutions", "technologies")):
        role = "likely_reseller_or_distributor"
        evidence.append("awardee_name_suggests_distributor_or_reseller")
    elif any(tok in low for tok in ("inc", "llc", "ltd", "corp", "company", "co.")):
        role = "possible_reseller"
        evidence.append("corporate_awardee_distinct_from_manufacturer")
    else:
        role = "unclassified_awardee"
        evidence.append("insufficient_role_evidence")
    # Exact product match alone does NOT prove independent reseller competition.
    independent = role in {"likely_reseller_or_distributor", "possible_reseller"} and is_exact_or_verified_match(
        match_class
    )
    if independent:
        evidence.append("exact_or_verified_product_match_plus_non_oem_awardee")
    else:
        evidence.append("exact_match_alone_does_not_prove_independent_reseller")
    return {
        "role": role,
        "evidence": evidence,
        "independent_reseller": independent,
        "awardee": name,
        "match_class": match_class,
    }


def _step_competitive(opp: Opportunity) -> dict[str, Any]:
    """Competitive packaging from stored historical evidence (no paid web)."""
    from m3.research.research_outcome import (
        SEARCH_NO_RESULTS,
        USABLE_EVIDENCE,
        is_exact_or_verified_match,
        mark_complete_for_outcome,
        stamp,
    )

    raw = _raw(opp)
    ci = dict(raw.get("competitive_intel") or {})
    hist = dict(raw.get("historical_research") or {})
    awards = list(hist.get("awards") or [])
    mfr = str(raw.get("manufacturer") or raw.get("brand") or "")
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    if not mfr:
        for line in dual.get("line_items") or []:
            if isinstance(line, dict) and line.get("manufacturer"):
                mfr = str(line.get("manufacturer"))
                break

    winner_rows: list[dict[str, Any]] = []
    winners: list[str] = []
    bidder_counts: list[int] = []
    exact_awards = 0
    independent_hits = 0
    for a in awards:
        if not isinstance(a, dict):
            continue
        mc = a.get("match_class")
        if is_exact_or_verified_match(mc):
            exact_awards += 1
        w = str(a.get("awardee") or a.get("recipient") or a.get("vendor") or "").strip()
        if not w:
            continue
        if w not in winners:
            winners.append(w)
        role = _classify_winner_role(w, manufacturer=mfr or None, match_class=str(mc or ""))
        winner_rows.append(
            {
                "awardee": w,
                "match_class": mc,
                "role": role["role"],
                "independent_reseller": role["independent_reseller"],
                "evidence": role["evidence"],
                "bidder_count": a.get("bidder_count")
                or (a.get("award_detail") or {}).get("number_of_offers_received"),
            }
        )
        if role["independent_reseller"]:
            independent_hits += 1
        bc = a.get("bidder_count") or (a.get("award_detail") or {}).get("number_of_offers_received")
        try:
            if bc is not None:
                bidder_counts.append(int(bc))
        except Exception:
            pass

    # Repeat vs different winners
    from collections import Counter

    counts = Counter(winners)
    repeat_winners = [w for w, n in counts.items() if n > 1]
    distinct_reseller_winners = [
        r["awardee"] for r in winner_rows if r.get("independent_reseller")
    ]

    # Independent reseller signal requires supporting evidence — not exact match alone.
    independent_signal = independent_hits >= 1 and len(set(distinct_reseller_winners)) >= 1
    award_samples = []
    for a in awards[:12]:
        if not isinstance(a, dict):
            continue
        award_samples.append(
            {
                "award_id": a.get("award_id"),
                "awardee": a.get("awardee") or a.get("recipient"),
                "match_class": a.get("match_class"),
                "total_award_value": a.get("total_award_value") or a.get("amount"),
                "unit_price": a.get("unit_price"),
                "quantity": a.get("quantity"),
                "quantity_verified": a.get("quantity_verified"),
                "quantity_source": a.get("quantity_source"),
                "bidder_count": a.get("bidder_count")
                or (a.get("award_detail") or {}).get("number_of_offers_received"),
            }
        )
    ci.update(
        {
            "award_count_observed": len(awards),
            "exact_or_verified_award_count": exact_awards,
            "prior_winners": winners[:20],
            "winner_classifications": winner_rows[:20],
            "awards": award_samples,
            "repeat_winners": repeat_winners[:10],
            "distinct_independent_reseller_winners": list(dict.fromkeys(distinct_reseller_winners))[:15],
            "bidder_counts_observed": bidder_counts[:15],
            "max_bidders_observed": max(bidder_counts) if bidder_counts else None,
            "independent_reseller_signal": bool(independent_signal),
            "independent_reseller_evidence_count": independent_hits,
            "note": (
                "Derived from free historical awards. Exact product match alone does not "
                "prove independent reseller competition — awardee role evidence required. "
                "Paid web competitive search remains disabled."
            ),
            "at": _utc(),
            "source": "historical_awards_reclassified",
        }
    )
    outcome = USABLE_EVIDENCE if independent_signal or winners else SEARCH_NO_RESULTS
    ci = stamp(ci, outcome=outcome, usable=bool(independent_signal or exact_awards))
    raw["competitive_intel"] = ci
    opp.raw_evidence = raw
    return {
        "ok": True,
        "action": ACTION_COMPETITIVE,
        "result": ci,
        "research_outcome": outcome,
        "mark_complete": mark_complete_for_outcome(outcome),
    }


def _step_supplier(db: Session, opp: Opportunity) -> dict[str, Any]:
    from m3.models import CatalogProduct, Supplier
    from m3.ops.matching import match_suppliers_for_opportunity
    from m3.research.dual_discovery import attach_catalog_matches_to_item
    from m3.research.research_outcome import (
        PARTIAL,
        SEARCH_NO_RESULTS,
        TECH_FAILURE,
        USABLE_EVIDENCE,
        mark_complete_for_outcome,
        stamp,
    )
    from m3.research.supplier_site_search import search_suppliers_for_lines

    matches = match_suppliers_for_opportunity(db, opp, limit=20)
    raw = _raw(opp)
    prior_winner_exclusions: dict[str, Any] | None = None
    # Prior award winners are competitive intel only — never outreach / quote targets.
    try:
        from m3.research.historical_comparison_policy import (
            collect_prior_award_winners,
            filter_suppliers_excluding_prior_winners,
        )

        hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
        competitive = (
            raw.get("competitive_intel") if isinstance(raw.get("competitive_intel"), dict) else {}
        )
        winners = collect_prior_award_winners(
            hist,
            competitive,
            raw.get("historical_pricing") if isinstance(raw.get("historical_pricing"), dict) else {},
        )
        filtered = filter_suppliers_excluding_prior_winners(matches, winners)
        matches = [m for m in (filtered.get("suppliers") or []) if isinstance(m, dict)]
        prior_winner_exclusions = {
            "excluded": filtered.get("excluded") or [],
            "excluded_count": int(filtered.get("excluded_count") or 0),
            "policy": filtered.get("policy"),
        }
    except Exception:
        pass
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    line_items = [ln for ln in (dual.get("line_items") or []) if isinstance(ln, dict)]
    mpn = _opportunity_mpn(opp)
    item = {
        "title": opp.title,
        "mpn": mpn,
        "nsn": raw.get("nsn") or (raw.get("doc_capture") or {}).get("nsn"),
        "what_they_want": raw.get("what_they_want"),
    }
    if not line_items and mpn:
        line_items = [{"mpn": mpn, "description": opp.display_title or opp.title or ""}]
    try:
        enriched = attach_catalog_matches_to_item(db, item)
        catalog = (enriched.get("evidence") or {}).get("catalog_matches") or {}
    except Exception:
        catalog = {"matches": []}
    online_sources: list[dict[str, Any]] = []
    for m in matches[:15]:
        url = (m.get("catalog_url") or "").strip()
        if not url:
            continue
        online_sources.append(
            {
                "supplier_id": m.get("org_id") or m.get("supplier_id"),
                "name": m.get("name"),
                "catalog_url": url,
                "catalog_login_required": bool(m.get("catalog_login_required")),
            }
        )
    api_sources: list[dict[str, Any]] = []
    api_suppliers: list[Any] = (
        db.query(Supplier)
        .filter(Supplier.api_enabled.is_(True))
        .filter(Supplier.api_key.isnot(None))
        .filter(Supplier.api_key != "")
        .order_by(Supplier.updated_at.desc())
        .limit(25)
        .all()
    )
    for s in api_suppliers:
        chk = dict(s.api_last_check or {})
        api_sources.append(
            {
                "supplier_id": str(s.id),
                "name": s.name,
                "api_configured": True,
                "api_base_url": s.api_base_url,
                "api_account_id": s.api_account_id,
                "api_check_status": chk.get("status"),
                "auth_ok": chk.get("auth_ok"),
                "hardware_pa_ok": chk.get("hardware_pa_ok"),
            }
        )
    # Live API price — attempt TD even when prior probe lacked hardware_pa_ok
    # so we discover entitlement failures instead of silently skipping.
    # Try every distinct line-item MPN (bounded), not only a truncated opp-level stem.
    api_price_hits: list[dict[str, Any]] = []
    mpn_candidates = _line_item_mpns(line_items)
    if mpn and str(mpn).strip():
        stem = str(mpn).strip()
        if stem.upper() not in {m.upper() for m in mpn_candidates}:
            mpn_candidates.append(stem)
    mpn_candidates = mpn_candidates[:8]
    # Release the step's DB transaction before any HTTP wait. A checked-out
    # session across TD SYNNEX / site HTTP calls drained the per-process pool
    # (QueuePool timeouts on 2026-12-18 05:11Z). Later reads re-check-out briefly.
    _release_db_txn_before_io(db)
    if mpn_candidates:
        from m3.research.supplier_api import (
            credentials_from_supplier,
            is_td_synnex_supplier,
            lookup_td_synnex_price,
        )

        for s in api_suppliers[:5]:
            if not is_td_synnex_supplier(s.name, s.api_base_url):
                continue
            creds = credentials_from_supplier(s)
            if not creds:
                api_price_hits.append(
                    {
                        "supplier_id": str(s.id),
                        "name": s.name,
                        "mpn": mpn_candidates[0],
                        "ok": False,
                        "error": "missing_credentials",
                    }
                )
                continue
            priced_ok = False
            for part in mpn_candidates:
                hit = lookup_td_synnex_price(creds, part)
                api_price_hits.append(
                    {
                        "supplier_id": str(s.id),
                        "name": s.name,
                        "mpn": part,
                        **{
                            k: hit.get(k)
                            for k in (
                                "ok",
                                "unit_price",
                                "error",
                                "path",
                                "source",
                                "availability_status",
                                "mfg_pn",
                                "synnex_sku",
                            )
                        },
                    }
                )
                if hit.get("ok"):
                    priced_ok = True
                    break
                # Product not carried — try next MPN; auth/entitlement failures stop the supplier.
                if hit.get("error") in {"auth_failed", "unauthorized", "hardware_pa_not_entitled"}:
                    break
            if priced_ok:
                break

    if not online_sources:
        for s in (
            db.query(Supplier)
            .filter(Supplier.catalog_url.isnot(None))
            .filter(Supplier.catalog_url != "")
            .order_by(Supplier.updated_at.desc())
            .limit(25)
            .all()
        ):
            online_sources.append(
                {
                    "supplier_id": str(s.id),
                    "name": s.name,
                    "catalog_url": s.catalog_url,
                    "catalog_login_required": bool(s.catalog_login_required),
                }
            )

    # Activate public supplier website research on the auto production path.
    # Bound tightly so the step finishes inside the commercial watchdog leash.
    site_suppliers = [
        s
        for s in (
            db.query(Supplier)
            .filter(Supplier.catalog_url.isnot(None))
            .filter(Supplier.catalog_url != "")
            .order_by(Supplier.updated_at.desc())
            .limit(12)
            .all()
        )
        if not _is_synth_or_invalid_supplier(s)
    ][:4]
    # Manufacturer-named homes + always-on distributors when MPN/NSN exists.
    # Without the latter, commercial lane stays at 0 (prod had 2 catalog URLs,
    # one robots-blocked; DigiKey/Newark never searched).
    site_suppliers.extend(_manufacturer_public_search_targets(opp, line_items)[:2])
    site_suppliers.extend(_default_public_distributor_targets(opp, line_items)[:4])
    deduped_sites: list[Any] = []
    seen_hosts: set[str] = set()
    for s in site_suppliers:
        url = str(getattr(s, "catalog_url", None) or getattr(s, "website", None) or "")
        try:
            from urllib.parse import urlparse

            host = (urlparse(url).hostname or "").lower()
        except Exception:
            host = url.lower()[:40]
        if not host or host in seen_hosts:
            continue
        seen_hosts.add(host)
        deduped_sites.append(s)
    site_suppliers = deduped_sites[:8]

    def _catalog_lookup(part: str) -> list[Any]:
        from m3.db import SessionLocal as _CatalogSessionLocal
        from m3.models import CatalogProduct as CP

        # Short-lived session: never pin the step's connection across HTTP waits.
        # CatalogProduct rows are scalar columns only, so detaching is safe.
        cdb = _CatalogSessionLocal()
        try:
            return (
                cdb.query(CP)
                .filter(CP.mpn.ilike(str(part)))
                .limit(8)
                .all()
            )
        finally:
            cdb.close()

    def _api_lookup(supplier: Any, part: str) -> dict[str, Any]:
        from m3.research.supplier_api import (
            credentials_from_supplier,
            is_td_synnex_supplier,
            lookup_td_synnex_price,
        )

        if not is_td_synnex_supplier(getattr(supplier, "name", None), getattr(supplier, "api_base_url", None)):
            return {"ok": False, "error": "not_td_synnex"}
        creds = credentials_from_supplier(supplier)
        if not creds:
            return {"ok": False, "error": "missing_credentials"}
        return lookup_td_synnex_price(creds, part)

    # Public site GETs are required — without fetch_text every catalog URL is a
    # false "searched" lead. Wire the same SSRF-safe client used elsewhere.
    from m3.research.http_util import fetch_text as _live_fetch_text

    def _bounded_fetch(url: str) -> tuple[int, str, str]:
        try:
            from m3.research.drain_watchdog import beat as _wd_beat

            _wd_beat("supplier_fetch", str(url)[:80])
        except Exception:
            pass
        return _live_fetch_text(url, timeout=8.0)

    site_result: dict[str, Any] = {}
    _release_db_txn_before_io(db)
    try:
        site_result = search_suppliers_for_lines(
            lines=line_items[:4],
            suppliers=site_suppliers,
            fetch_text=_bounded_fetch,
            catalog_lookup=_catalog_lookup,
            api_lookup=_api_lookup if api_suppliers else None,
        )
    except Exception as exc:  # noqa: BLE001
        site_result = {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:160], "prices_found": 0, "hits": []}

    imported_product_count = db.query(CatalogProduct).count()
    catalog_matches = (
        list((catalog.get("matches") or [])[:15]) if isinstance(catalog, dict) else []
    )
    prices_found = int(site_result.get("prices_found") or 0)
    api_ok = sum(1 for h in api_price_hits if h.get("ok"))
    site_hits = [h for h in (site_result.get("hits") or []) if isinstance(h, dict)]
    # Promote live public/API unit $ into catalog_matches so valuation + Worth
    # see published_price (not only dual.commercial_prices).
    for h in site_hits:
        if h.get("unit_price") in (None, ""):
            continue
        catalog_matches.append(
            {
                "mpn": h.get("query") or h.get("mpn"),
                "published_price": h.get("unit_price"),
                "price_basis": h.get("pricing_tier") or "public_list",
                "source": h.get("source") or "public_supplier_site",
                "supplier": h.get("supplier"),
                "source_url": h.get("url"),
                "match_class": h.get("match_class"),
            }
        )
    for h in api_price_hits:
        if not (h.get("ok") and h.get("unit_price") not in (None, "")):
            continue
        catalog_matches.append(
            {
                "mpn": h.get("mpn"),
                "published_price": h.get("unit_price"),
                "price_basis": "api_list",
                "source": h.get("source") or "td_synnex_api",
                "supplier": h.get("name"),
                "match_class": "exact_mpn",
            }
        )
    priced = prices_found > 0 or api_ok > 0 or any(
        isinstance(c, dict) and c.get("published_price") not in (None, "")
        for c in catalog_matches
    )
    identified_only = len(matches) > 0 and not priced

    if priced:
        outcome = USABLE_EVIDENCE
    elif site_result.get("error"):
        # Wave S1: an external site-search failure without pricing is an honest
        # TECH_FAILURE even when local catalog matches exist — do not falsely
        # retire ACTION_SUPPLIER as complete.
        outcome = TECH_FAILURE
    elif identified_only or matches or catalog_matches or online_sources:
        outcome = PARTIAL  # supplier ID without price ≠ completed pricing research
    else:
        outcome = SEARCH_NO_RESULTS

    sr_payload = stamp(
        {
            "match_count": len(matches),
            "matches": [
                {
                    "supplier_id": m.get("org_id") or m.get("supplier_id"),
                    "name": m.get("name"),
                    "score": m.get("score"),
                    "catalog_url": m.get("catalog_url"),
                }
                for m in matches[:15]
            ],
            "catalog_matches": catalog_matches,
            "online_catalog_sources": online_sources[:15],
            "online_catalog_urls_are_leads_only": True,
            "api_pricing_sources": api_sources[:15],
            "api_price_lookups": api_price_hits[:8],
            "api_price_ok_count": api_ok,
            "site_search": {
                "attempted_count": site_result.get("attempted_count"),
                "prices_found": prices_found,
                "hits": site_hits[:15],
                "blockers": (site_result.get("blockers") or [])[:10],
                "note": site_result.get("note"),
                "error": site_result.get("error"),
            },
            "public_prices_obtained": prices_found,
            "supplier_identified_without_price": identified_only,
            "imported_catalog_product_count": imported_product_count,
            "at": _utc(),
            "contacted": False,
            "note": (
                "Supplier identification ≠ product availability or pricing. "
                "Catalog URLs alone are not completed pricing research. "
                "Public site search + API lookups run on the auto drain path."
            ),
        },
        outcome=outcome,
        usable=priced,
        detail="priced" if priced else ("identified_only" if identified_only else outcome),
    )
    # Promote live prices into dual_pass commercial_prices for value research.
    # Public/API/catalog prices are market **benchmarks**, not acquisition costs.
    from m3.research.commercial_market_pricing import (
        commercial_research_stamp,
        label_as_benchmark,
        merge_cached_into_hits,
        persist_benchmark_hit,
    )
    from m3.research.raw_evidence import merge_raw_evidence_keys

    commercial = list(dual.get("commercial_prices") or []) if isinstance(dual, dict) else []
    mpns_seen: list[str] = []
    for h in site_hits:
        if h.get("unit_price") in (None, ""):
            continue
        mpn = str(h.get("query") or h.get("mpn") or "")
        if mpn:
            mpns_seen.append(mpn)
        row = label_as_benchmark(
            {
                "unit_price": h.get("unit_price"),
                "source": h.get("source") or "public_supplier_site",
                "supplier": h.get("supplier"),
                "mpn": mpn or None,
                "url": h.get("url"),
                "channel": "public_distributor_pricing",
                "at": _utc(),
            }
        )
        commercial.append(row)
        if mpn:
            persist_benchmark_hit(
                mpn=mpn,
                unit_price=h.get("unit_price"),
                source=str(row.get("source") or ""),
                supplier=str(h.get("supplier") or "") or None,
                url=str(h.get("url") or "") or None,
                channel="public_distributor_pricing",
            )
    for h in api_price_hits:
        if h.get("ok") and h.get("unit_price") not in (None, ""):
            mpn = str(h.get("mpn") or "")
            if mpn:
                mpns_seen.append(mpn)
            row = label_as_benchmark(
                {
                    "unit_price": h.get("unit_price"),
                    "source": h.get("source") or "td_synnex_api",
                    "supplier": h.get("name"),
                    "mpn": mpn or None,
                    "channel": "existing_supplier_catalog",
                    "at": _utc(),
                }
            )
            commercial.append(row)
            if mpn:
                persist_benchmark_hit(
                    mpn=mpn,
                    unit_price=h.get("unit_price"),
                    source=str(row.get("source") or ""),
                    supplier=str(h.get("name") or "") or None,
                    channel="existing_supplier_catalog",
                )
    # Reuse prior opp benchmarks for same MPNs (small cache, not a bulk catalog).
    if mpns_seen or commercial:
        commercial = merge_cached_into_hits(mpns=mpns_seen, existing=commercial)
    priced = priced or any(c.get("unit_price") not in (None, "") for c in commercial)
    prices_found = sum(1 for c in commercial if c.get("unit_price") not in (None, ""))
    channels_tried = []
    if catalog_matches:
        channels_tried.append("existing_supplier_catalog")
    if api_price_hits:
        channels_tried.append("existing_supplier_catalog")
    if site_hits:
        channels_tried.append("public_distributor_pricing")
    if online_sources:
        channels_tried.append("public_manufacturer_website")
    cmp_stamp = commercial_research_stamp(
        attempted=True,
        prices_found=prices_found,
        channels_tried=channels_tried,
    )
    # Refresh supplier_research note when exhausted without prices — not a reject.
    sr = dict(sr_payload) if isinstance(sr_payload, dict) else {}
    sr["commercial_market_pricing"] = cmp_stamp
    if cmp_stamp.get("commercial_pricing_unavailable"):
        sr["limitation"] = cmp_stamp.get("limitation")
        sr["do_not_auto_reject_when_unavailable"] = True
    # Wave S1: refresh from DB and merge ONLY supplier/pricing keys so concurrent
    # dual_pass segment writes performed during our HTTP I/O are never clobbered.
    top_updates: dict[str, Any] = {
        "supplier_research": sr,
        "commercial_market_pricing": cmp_stamp,
    }
    if prior_winner_exclusions is not None:
        top_updates["_supplier_prior_winner_exclusions"] = prior_winner_exclusions
    nested = {"dual_pass": {"commercial_prices": commercial[:30]}} if commercial else None
    merge_raw_evidence_keys(db, opp, top_updates, nested_merges=nested, refresh=True)
    return {
        "ok": outcome != TECH_FAILURE,
        "action": ACTION_SUPPLIER,
        "match_count": len(matches),
        "catalog_match_count": len(catalog_matches),
        "online_catalog_sources": len(online_sources),
        "api_pricing_sources": len(api_sources),
        "api_price_lookups": len(api_price_hits),
        "api_price_ok_count": api_ok,
        "public_prices_obtained": prices_found,
        "benchmark_only": True,
        "commercial_pricing_unavailable": cmp_stamp.get("commercial_pricing_unavailable"),
        "research_outcome": outcome,
        "mark_complete": outcome != TECH_FAILURE
        and (
            mark_complete_for_outcome(outcome)
            or outcome in {PARTIAL, SEARCH_NO_RESULTS, USABLE_EVIDENCE}
        ),
    }


def _step_prelim_financial(opp: Opportunity) -> dict[str, Any]:
    from m3.ops.pricing import evaluate_bid_economics

    raw = _raw(opp)
    value = dict(raw.get("value_research") or {})
    revenue = value.get("amount")
    if revenue is None:
        raw["prelim_financial"] = {
            "ok": False,
            "reason": "no_supported_revenue_estimate",
            "at": _utc(),
        }
        opp.raw_evidence = raw
        return {"ok": True, "action": ACTION_PRELIM_FINANCIAL, "skipped": "no_revenue"}

    # Hypothetical target costs at policy margin — not verified supplier quotes.
    max_landed = float(revenue) * 0.80
    econ = evaluate_bid_economics(
        proposed_bid_value=revenue,
        product_cost=max_landed,  # planning ceiling as merchandise+fulfillment target
        owner_cash_required=0,
        use_preliminary_financing_pct=True,
    )
    raw["prelim_financial"] = {
        "ok": True,
        "proposed_revenue": revenue,
        "max_total_landed_cost": max_landed,
        "max_landed_per_unit": (
            max_landed / float(value["quantity"])
            if value.get("quantity")
            else None
        ),
        "economics": econ,
        "hypothetical_target_costs": True,
        "verified_supplier_quote": False,
        "at": _utc(),
    }
    opp.raw_evidence = raw
    return {"ok": True, "action": ACTION_PRELIM_FINANCIAL, "revenue": revenue}


def _bridge_package_quantity(db: Session, opp: Opportunity) -> bool:
    """Copy firm quantity extracted from downloaded documents onto the opp.

    Package acquisition extracts quantities from document text but stores them
    on the package; value research reads ``opp.quantity``. Bridging makes the
    doc-verified quantity available to the final Worth gate (never invented —
    only copied when extraction found one).
    """
    if _parse_qty(opp.quantity) is not None:
        return False
    from m3.models import SolicitationPackage

    pkg = (
        db.query(SolicitationPackage)
        .filter(SolicitationPackage.opportunity_id == opp.id)
        .order_by(SolicitationPackage.updated_at.desc())
        .first()
    )
    if not pkg:
        return False
    hint = pkg.classification_hint if isinstance(pkg.classification_hint, dict) else {}
    detail = pkg.detail_fields if isinstance(pkg.detail_fields, dict) else {}
    qty = hint.get("quantity") or detail.get("extracted_quantity")
    if qty in (None, "") or _is_bogus_quantity(qty):
        return False
    return _assign_firm_quantity(opp, qty)


def _refresh_display_title(opp: Opportunity) -> None:
    """Keep the stored UI title as NUMBER + PRODUCT with the freshest facts."""
    try:
        from m3.web.titles import ui_list_title

        raw = _raw(opp)
        dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
        title = ui_list_title(
            line_items=dual.get("line_items"),
            quantity=opp.quantity,
            what_they_want=raw.get("what_they_want"),
            official_title=opp.title,
            solicitation_number=opp.solicitation_number,
        )
        if title and title != "Untitled":
            opp.display_title = title[:512]
    except Exception:
        pass


_SAM_NOTICE_ID_RE = re.compile(r"(?i)^[0-9a-f]{32}$")


def _sam_notice_id(opp: Opportunity) -> str:
    """Return a validated SAM notice UUID (32 hex). Never a solicitation number."""
    raw = _raw(opp)
    candidates = [
        raw.get("notice_id"),
        raw.get("sam_notice_id"),
        (str(opp.external_key or "")[4:] if str(opp.external_key or "").startswith("sam:") else None),
    ]
    for cand in candidates:
        val = str(cand or "").strip()
        if _SAM_NOTICE_ID_RE.fullmatch(val):
            return val.lower()
    return ""


def _promote_identity_from_dual_pass(opp: Opportunity) -> bool:
    """Copy dual-pass / doc-capture MPNs onto canonical raw keys. Returns True if new."""
    raw = _raw(opp)
    before = str(raw.get("mpn") or raw.get("part_number") or "").strip().lower()
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    found: str | None = None
    for line in dual.get("line_items") or []:
        if not isinstance(line, dict):
            continue
        for key in ("mpn", "manufacturer_part_number", "part_number", "model"):
            cand = str(line.get(key) or "").strip()
            if cand:
                found = cand
                break
        if found:
            break
    if not found:
        found = _opportunity_mpn(opp)
    if not found:
        return False
    # Reject solicitation-shaped leftovers if any slipped through.
    try:
        from m3.research.extract_fields import _clean_mpn_candidate

        cleaned = _clean_mpn_candidate(found)
        if not cleaned:
            return False
        found = cleaned
    except Exception:
        pass
    if found.lower() == before:
        return False
    raw["mpn"] = found[:64]
    raw["part_number"] = found[:64]
    opp.raw_evidence = raw
    return True


def _refresh_supplier_then_value(db: Session, opp: Opportunity) -> None:
    """After new identity appears, re-run historical + supplier + valuation."""
    try:
        _step_historical(opp)
    except Exception:
        pass
    try:
        _step_supplier(db, opp)
    except Exception:
        pass
    _step_value_research(opp)


def _non_product_no_qty_reason(opp: Opportunity, text: str = "") -> str | None:
    """Title/class blocker, or clear RFI/SOW/service language in retained docs."""
    block = _title_non_product_blocker(opp)
    if block:
        return block
    blob = " ".join(
        [
            str(getattr(opp, "title", None) or ""),
            str(getattr(opp, "display_title", None) or ""),
            (text or "")[:3500],
        ]
    )
    if not blob.strip():
        return None
    if service_shape_hit(blob, str(getattr(opp, "title", None) or "")):
        return "doc_requirement_non_product_shape"
    # Explicit market-research / RFI markers even if regex missed a variant.
    if re.search(
        r"(?i)\b(this\s+is\s+(?:a\s+)?(?:sources\s+sought|request\s+for\s+information|rfi)\b|"
        r"market\s+research\s+only|no\s+award\s+will\s+be\s+made)\b",
        blob,
    ):
        return "doc_requirement_market_research"
    return None


def _park_no_firm_product_qty(opp: Opportunity, *, reason: str, text_chars: int = 0) -> None:
    """Stop retrying qty on researched non-buys (RFI / SOW / services)."""
    raw = _raw(opp)
    cap = dict(raw.get("doc_capture") or {})
    cap.update(
        {
            "at": _utc(),
            "status": "researched_no_firm_product_qty",
            "failure_reason": reason[:200],
            "text_chars": text_chars or cap.get("text_chars") or 0,
            "parked_at": _utc(),
        }
    )
    raw["doc_capture"] = cap
    state = pipeline_state(opp)
    for done_a in (ACTION_DOC_CAPTURE, ACTION_PACKAGE, ACTION_DUAL_PASS):
        _mark_done(state, done_a)
    state["outstanding"] = [
        a
        for a in (state.get("outstanding") or [])
        if a
        not in {
            ACTION_DOC_CAPTURE,
            ACTION_PACKAGE,
            ACTION_DUAL_PASS,
            ACTION_QUOTE_WORTHY,
            ACTION_SOURCING,
        }
    ]
    state["next_action"] = ACTION_DONE
    state["blocked_reason"] = None
    state["last_error"] = reason[:200]
    save_pipeline_state(opp, state)
    opp.raw_evidence = raw


def reparse_doc_capture_from_package(db: Session, opp: Opportunity) -> dict[str, Any]:
    """Re-run deterministic qty/identity extract on already-downloaded docs.

    Used when docs landed but extract missed CLIN schedule qty (or UI went stale).
    No SAM download credits.
    """
    extracted = _extract_package_text(db, opp)
    text = extracted.get("text") or ""
    if not extracted.get("ok") or len(text) < 80:
        return {"ok": False, "reason": extracted.get("reason") or "no_text"}
    from m3.research.extract_fields import extract_identity_fields, extract_quantity_fields
    from m3.research.valuation import extract_published_estimates

    qty = extract_quantity_fields(text, title=str(opp.title or ""))
    ident = extract_identity_fields(text, title=str(opp.title or opp.display_title or ""))
    estimates = extract_published_estimates(text, source="solicitation_documents")
    raw = _raw(opp)
    prior = dict(raw.get("doc_capture") or {})
    capture = {
        **prior,
        "at": _utc(),
        "status": "researched",
        "text_chars": len(text),
        "documents": extracted.get("docs") or prior.get("documents") or [],
        "failure_reason": None,
        "quantity": (
            None
            if _is_bogus_quantity(qty.get("quantity"))
            else qty.get("quantity")
        ),
        "quantity_unit": qty.get("quantity_unit"),
        "quantity_kind": qty.get("quantity_kind"),
        "quantity_semantic": qty.get("quantity_semantic"),
        "quantity_extracted": bool(qty.get("quantity_extracted")),
        "line_items": (qty.get("line_items") or [])[:40],
        "manufacturer_part_number": ident.get("manufacturer_part_number")
        or prior.get("manufacturer_part_number"),
        "nsn": ident.get("nsn") or prior.get("nsn"),
        "set_aside_extracted": ident.get("set_aside_extracted")
        or prior.get("set_aside_extracted"),
        "delivery_location": ident.get("delivery_location_extracted")
        or prior.get("delivery_location"),
        "published_estimates": estimates,
        "reparsed_at": _utc(),
        "reparse_reason": "clin_kt_units_v2",
    }
    raw["doc_capture"] = capture
    if estimates:
        raw["published_estimates"] = estimates
    mpn = ident.get("manufacturer_part_number")
    if mpn and not (raw.get("mpn") or raw.get("part_number")):
        raw["mpn"] = str(mpn)[:64]
        raw["part_number"] = str(mpn)[:64]
    if ident.get("nsn") and not raw.get("nsn"):
        raw["nsn"] = str(ident["nsn"])[:32]
    qty_scalar = qty.get("quantity")
    if (
        qty.get("quantity_extracted")
        and qty.get("quantity_is_ordered")
        and qty_scalar not in (None, "")
        and not isinstance(qty_scalar, bool)
        and not _is_bogus_quantity(qty_scalar)
        and (
            not (opp.quantity or "").strip()
            or _is_bogus_quantity(opp.quantity)
        )
    ):
        _assign_firm_quantity(opp, qty_scalar)
    dual = dict(raw.get("dual_pass") or {})
    if dual.get("reason") == "no_extracted_text_yet":
        dual.update(
            {
                "reason": "docs_text_ready_pending_dual_pass",
                "text_chars": len(text),
                "at": _utc(),
            }
        )
        raw["dual_pass"] = dual
    opp.raw_evidence = raw
    _refresh_display_title(opp)
    _refresh_ui_fields_after_docs(opp)

    # No firm product qty after docs: park RFIs/services so drain stops retrying.
    non_product = (
        _non_product_no_qty_reason(opp, text) if qty_scalar in (None, "") else None
    )
    if non_product:
        _park_no_firm_product_qty(
            opp,
            reason=str(non_product),
            text_chars=len(text),
        )
        return {
            "ok": True,
            "parked": True,
            "quantity": None,
            "text_chars": len(text),
            "reason": "parked_non_product_no_qty",
        }

    try:
        _step_value_research(opp)
    except Exception:
        pass
    try:
        apply_worth_reviewing_flag(opp)
    except Exception:
        pass
    return {
        "ok": True,
        "quantity": capture.get("quantity"),
        "quantity_semantic": capture.get("quantity_semantic"),
        "text_chars": len(text),
        "worth": bool((_raw(opp) or {}).get("worth_reviewing_commercial")),
    }


def _refresh_ui_fields_after_docs(opp: Opportunity) -> None:
    """Scrub stale unavailable_reasons after doc_capture finds real evidence."""
    from m3.research.enrich import enrich_opportunity_fields

    raw = _raw(opp)
    item = {
        "title": opp.title,
        "deadline_at": opp.deadline_at.isoformat() if opp.deadline_at else None,
        "deadline_timezone": raw.get("deadline_timezone"),
        "geo_state": opp.geo_state,
        "geo_city": raw.get("geo_city"),
        "quantity": opp.quantity,
        "set_aside": opp.set_aside,
        "set_aside_verified": opp.set_aside_verified,
        "solicitation_number": opp.solicitation_number,
        "buyer_name": opp.buyer_name,
        "product_category": opp.product_category,
        "official_url": opp.official_url,
        "documents_available": opp.documents_available,
        "estimated_value_min": opp.estimated_value_min,
        "estimated_value_max": opp.estimated_value_max,
        "estimated_value_unknown": opp.estimated_value_unknown,
        "manufacturer": raw.get("manufacturer"),
        "evidence": raw,
    }
    out = enrich_opportunity_fields(item)
    new_raw = dict(out.get("evidence") or raw)
    new_raw["field_status"] = out.get("field_status") or {}
    new_raw["unavailable_reasons"] = out.get("unavailable_reasons") or {}
    if out.get("geo_city"):
        new_raw["geo_city"] = out["geo_city"]
    if out.get("geo_state") and not (opp.geo_state or "").strip():
        opp.geo_state = str(out["geo_state"])[:8]
    if out.get("quantity") and not (opp.quantity or "").strip():
        opp.quantity = str(out["quantity"])[:120]
    if out.get("set_aside") and not (opp.set_aside or "").strip():
        opp.set_aside = str(out["set_aside"])[:80]
    if out.get("documents_available"):
        opp.documents_available = str(out["documents_available"])[:32]
    opp.raw_evidence = new_raw


def _extract_package_text(db: Session, opp: Opportunity) -> dict[str, Any]:
    """Deterministic text extraction over already-downloaded package docs.

    No AI, no network: reads stored document bytes and runs the existing
    deterministic extractors. Returns combined text + per-doc status so
    failures are documented, never silent.
    """
    from pathlib import Path

    from m3.models import PackageDocument, SolicitationPackage
    from m3.research.documents import (
        extract_csv_or_txt,
        extract_docx_text,
        extract_pdf_text,
        extract_xlsx_text,
        guess_format,
    )

    pkg = (
        db.query(SolicitationPackage)
        .filter(SolicitationPackage.opportunity_id == opp.id)
        .order_by(SolicitationPackage.updated_at.desc())
        .first()
    )
    if not pkg:
        return {"ok": False, "reason": "package_missing", "text": "", "docs": []}
    docs = (
        db.query(PackageDocument)
        .filter(PackageDocument.package_id == pkg.id)
        .order_by(PackageDocument.created_at.asc())
        .all()
    )
    parts: list[str] = []
    doc_status: list[dict[str, Any]] = []
    total_chars = 0
    for d in docs:
        entry: dict[str, Any] = {
            "name": (d.original_filename or d.document_title or "")[:120],
            "download_status": d.download_status,
            "format": d.file_format,
        }
        excerpt = str(d.extracted_excerpt or "").strip()
        if d.download_status != "downloaded" or not d.storage_path:
            if excerpt:
                entry["extraction"] = "ok_excerpt"
                entry["chars"] = len(excerpt)
                if total_chars < 240_000:
                    parts.append(f"\n--- DOCUMENT: {entry['name']} ---\n{excerpt[:80_000]}")
                    total_chars += len(excerpt)
            else:
                entry["extraction"] = "not_downloaded"
            doc_status.append(entry)
            continue
        path = Path(str(d.storage_path))
        if not path.is_file():
            if excerpt:
                entry["extraction"] = "ok_excerpt"
                entry["chars"] = len(excerpt)
                if total_chars < 240_000:
                    parts.append(f"\n--- DOCUMENT: {entry['name']} ---\n{excerpt[:80_000]}")
                    total_chars += len(excerpt)
            else:
                entry["extraction"] = "file_missing_on_volume"
            doc_status.append(entry)
            continue
        try:
            data = path.read_bytes()
            fmt = guess_format(str(d.source_url or ""), "", data[:8])
            # Stored format / magic can disagree (SAM attachments often lack
            # extensions). Prefer container-aware extractors for Office files.
            if fmt == "unknown" and data[:2] == b"PK":
                xlsx = extract_xlsx_text(data)
                if str(xlsx.get("text") or "").strip():
                    fmt, res = "xlsx", xlsx
                else:
                    docx = extract_docx_text(data)
                    if str(docx.get("text") or "").strip():
                        fmt, res = "docx", docx
                    else:
                        res = {"text": "", "reason": "office_container_empty"}
            elif fmt == "pdf" or data[:4] == b"%PDF":
                # Research needs the schedule, not the 12k classification clip.
                res = extract_pdf_text(data, allow_ocr=False, max_chars=120_000)
                fmt = "pdf"
            elif fmt == "docx":
                res = extract_docx_text(data)
            elif fmt in {"xlsx", "xls"}:
                res = extract_xlsx_text(data)
            else:
                res = extract_csv_or_txt(data)
            text = str(res.get("text") or "")
            # Prefer fuller file text over a short acquisition excerpt.
            if excerpt and len(text.strip()) < len(excerpt):
                text = excerpt
                entry["extraction"] = "ok_excerpt"
            else:
                entry["extraction"] = "ok" if text.strip() else (res.get("reason") or "empty_text")
            entry["chars"] = len(text)
            entry["format"] = fmt or d.file_format
            if text.strip() and total_chars < 240_000:
                parts.append(f"\n--- DOCUMENT: {entry['name']} ---\n{text[:80_000]}")
                total_chars += len(text)
        except Exception as exc:  # noqa: BLE001
            entry["extraction"] = f"error:{type(exc).__name__}"[:80]
            if excerpt:
                entry["extraction"] = "ok_excerpt_fallback"
                entry["chars"] = len(excerpt)
                if total_chars < 240_000:
                    parts.append(f"\n--- DOCUMENT: {entry['name']} ---\n{excerpt[:80_000]}")
                    total_chars += len(excerpt)
        doc_status.append(entry)
    return {
        "ok": bool(parts),
        "reason": None if parts else "no_extractable_text",
        "text": "\n".join(parts),
        "docs": doc_status,
        "downloaded_count": int(pkg.downloaded_count or 0),
        "identified_count": int(pkg.identified_count or 0),
    }


def _step_doc_capture(db: Session, opp: Opportunity) -> dict[str, Any]:
    """Low-cost document capture + deterministic extraction (no AI).

    Independent stage: runs for every active product solicitation whether
    or not value is known. Downloads go through the existing package engine
    (SAM attachments via the existing PDF-budgeted bridge — budget
    exhaustion queues for the next day, never fails the contract).
    Extraction is deterministic; every field keeps its evidence. Results
    feed valuation immediately.
    """
    base = doc_research_base_criteria(opp)
    if not base.get("eligible"):
        raw = _raw(opp)
        raw["doc_capture"] = {
            "at": _utc(),
            "status": "skipped_not_product_or_out_of_scope",
            "blockers": base.get("blockers") or [],
        }
        opp.raw_evidence = raw
        return {"ok": True, "action": ACTION_DOC_CAPTURE, "skipped": True}

    raw = _raw(opp)
    pr = raw.get("package_retrieval") or {}
    if not (pr.get("ok") and int(pr.get("downloaded_count") or 0) > 0):
        # Empty attachment list is not the end — synopsis often has firm qty.
        if pr.get("ok") and pr.get("no_attachments"):
            desc_res = apply_notice_description_evidence(opp)
            if desc_res.get("ok") and desc_res.get("quantity") is not None:
                return desc_res
            if desc_res.get("ok") and int(desc_res.get("text_chars") or 0) > 0:
                return desc_res
            raw = _raw(opp)
            raw["doc_capture"] = {
                "at": _utc(),
                "status": "researched_no_attachments",
                "downloaded_count": 0,
                "identified_count": int(pr.get("identified_count") or 0),
                "text_chars": int(desc_res.get("text_chars") or 0),
                "documents": [],
                "failure_reason": "sam_or_portal_listed_no_downloadable_attachments",
                "description_attempt": {
                    "ok": bool(desc_res.get("ok")),
                    "error": desc_res.get("error"),
                    "status": desc_res.get("status"),
                },
            }
            opp.raw_evidence = raw
            return {
                "ok": True,
                "action": ACTION_DOC_CAPTURE,
                "status": "researched_no_attachments",
                "text_chars": 0,
            }
        # SAM listed external portal links — follow them (free). A link is evidence.
        if pr.get("ok") and pr.get("external_portal_required"):
            links = pr.get("external_attachment_links") or _raw(opp).get(
                "external_attachment_links"
            ) or []
            _release_db_txn_before_io(db)
            return apply_external_portal_evidence(opp, links)
        pkg_res = _step_package(db, opp)
        if not pkg_res.get("ok"):
            # Budget-blocked or retrieval failure: stay queued, reason kept.
            raw = _raw(opp)
            cap = dict(raw.get("doc_capture") or {})
            cap.update(
                {
                    "at": _utc(),
                    "status": "queued_retrieval_pending",
                    "reason": str(pkg_res.get("error") or "package_failed")[:200],
                }
            )
            raw["doc_capture"] = cap
            opp.raw_evidence = raw
            return {
                "ok": False,
                "action": ACTION_DOC_CAPTURE,
                "queued": True,
                "error": cap["reason"],
            }
        raw = _raw(opp)
        pr = raw.get("package_retrieval") or {}
        # Package step succeeded but still zero bytes: never fake "researched".
        if int(pr.get("downloaded_count") or 0) <= 0:
            if pr.get("external_portal_required"):
                links = pr.get("external_attachment_links") or []
                _release_db_txn_before_io(db)
                return apply_external_portal_evidence(opp, links)
            if pr.get("no_attachments"):
                desc_res = apply_notice_description_evidence(opp)
                if desc_res.get("ok") and (
                    desc_res.get("quantity") is not None
                    or int(desc_res.get("text_chars") or 0) > 0
                ):
                    return desc_res
            status = (
                "researched_no_attachments"
                if pr.get("no_attachments")
                else "queued_retrieval_pending"
            )
            reason = (
                "sam_or_portal_listed_no_downloadable_attachments"
                if pr.get("no_attachments")
                else str(pkg_res.get("error") or "empty_package_after_retrieval")[:200]
            )
            raw["doc_capture"] = {
                "at": _utc(),
                "status": status,
                "reason": reason,
                "downloaded_count": 0,
                "identified_count": int(pr.get("identified_count") or 0),
                "text_chars": 0,
                "documents": [],
                "failure_reason": reason,
            }
            opp.raw_evidence = raw
            if status == "queued_retrieval_pending":
                return {
                    "ok": False,
                    "action": ACTION_DOC_CAPTURE,
                    "queued": True,
                    "error": reason,
                }
            return {
                "ok": True,
                "action": ACTION_DOC_CAPTURE,
                "status": status,
                "text_chars": 0,
            }

    extracted = _extract_package_text(db, opp)
    from m3.research.extract_fields import extract_identity_fields, extract_quantity_fields
    from m3.research.valuation import extract_published_estimates

    text = extracted.get("text") or ""
    # Scanned/wrong attachment (e.g. MIL-STD only): synopsis is often the real schedule.
    if not extracted.get("ok") or not str(text).strip():
        desc_res = apply_notice_description_evidence(opp)
        if desc_res.get("ok") and (
            desc_res.get("quantity") is not None or int(desc_res.get("text_chars") or 0) > 200
        ):
            return desc_res
    qty = extract_quantity_fields(text, title=str(opp.title or "")) if text else {}
    ident = (
        extract_identity_fields(text, title=str(opp.title or opp.display_title or ""))
        if text
        else extract_identity_fields("", title=str(opp.title or opp.display_title or ""))
    )
    estimates = (
        extract_published_estimates(text, source="solicitation_documents") if text else []
    )
    capture: dict[str, Any] = {
        "at": _utc(),
        "status": "researched" if extracted.get("ok") else "researched_no_extractable_text",
        "downloaded_count": extracted.get("downloaded_count"),
        "identified_count": extracted.get("identified_count"),
        "text_chars": len(text),
        "documents": extracted.get("docs") or [],
        "failure_reason": None if extracted.get("ok") else extracted.get("reason"),
        "quantity": qty.get("quantity"),
        "quantity_unit": qty.get("quantity_unit"),
        "quantity_kind": qty.get("quantity_kind"),
        "quantity_semantic": qty.get("quantity_semantic"),
        "quantity_extracted": bool(qty.get("quantity_extracted")),
        "line_items": (qty.get("line_items") or [])[:40],
        "manufacturer_part_number": ident.get("manufacturer_part_number"),
        "nsn": ident.get("nsn"),
        "submission_instructions": ident.get("submission_instructions_extracted"),
        "set_aside_extracted": ident.get("set_aside_extracted"),
        "delivery_location": ident.get("delivery_location_extracted"),
        "published_estimates": estimates,
    }
    if text:
        capture["extracted_text"] = text[:20000]
    raw = _raw(opp)
    raw["doc_capture"] = capture
    if estimates:
        raw["published_estimates"] = estimates
    # Promote identity onto canonical raw keys used by historical/supplier/value.
    mpn = ident.get("manufacturer_part_number")
    if mpn and not (raw.get("mpn") or raw.get("part_number")):
        raw["mpn"] = str(mpn)[:64]
        raw["part_number"] = str(mpn)[:64]
        if ident.get("mpn_evidence"):
            raw["mpn_evidence"] = str(ident["mpn_evidence"])[:160]
    if ident.get("nsn") and not raw.get("nsn"):
        raw["nsn"] = str(ident["nsn"])[:32]
    if ident.get("set_aside_extracted") and not (opp.set_aside or "").strip():
        opp.set_aside = str(ident["set_aside_extracted"])[:80]
    # Bridge a verified single quantity onto the opportunity (never
    # overwrite an existing quantity, never collapse multi-line buys).
    # quantity_extracted is a bool flag — the scalar lives in quantity.
    qty_scalar = qty.get("quantity")
    if (
        qty.get("quantity_extracted")
        and qty.get("quantity_is_ordered")
        and qty_scalar not in (None, "")
        and not isinstance(qty_scalar, bool)
        and not _is_bogus_quantity(qty_scalar)
        and (
            not (opp.quantity or "").strip()
            or _is_bogus_quantity(opp.quantity)
        )
    ):
        _assign_firm_quantity(opp, qty_scalar)
    # Docs arrived with text: clear sticky dual_pass "no text" so drain advances.
    dual = dict(raw.get("dual_pass") or {})
    if len(text) > 200 and dual.get("reason") == "no_extracted_text_yet":
        dual.update(
            {
                "reason": "docs_text_ready_pending_dual_pass",
                "ok": False,
                "complete": False,
                "text_chars": len(text),
                "at": _utc(),
            }
        )
        raw["dual_pass"] = dual
    opp.raw_evidence = raw
    # Free PDF pass: catch hard-to-source / overseas that title screen missed.
    parked = _park_hard_to_source_from_free_docs(
        opp,
        doc_text=text,
        delivery_location=str(ident.get("delivery_location_extracted") or ""),
    )
    if parked:
        return parked
    _refresh_display_title(opp)
    _refresh_ui_fields_after_docs(opp)
    # Docs researched but no firm product qty:
    # 1) non-buy shape → park; 2) product-shaped blank SF-1449 → try synopsis once.
    if qty_scalar in (None, "") and extracted.get("ok") and len(text) > 200:
        non_product = _non_product_no_qty_reason(opp, text)
        if non_product:
            _park_no_firm_product_qty(
                opp, reason=str(non_product), text_chars=len(text)
            )
            return {
                "ok": True,
                "action": ACTION_DOC_CAPTURE,
                "status": "researched_no_firm_product_qty",
                "text_chars": len(text),
                "quantity": None,
                "parked": True,
                "reason": non_product,
            }
        blank_form = bool(
            re.search(r"(?i)\bSF[\s\-]?1449\b|SOLICITATION/CONTRACT/ORDER\s+FOR\s+COMMERCIAL", text[:2500])
        ) and not re.search(r"(?i)\b\d{1,7}\s*(EA|EACH|KT|KITS?)\b", text)
        already_synopsis = str(capture.get("status") or "").startswith("researched_notice")
        if blank_form and not already_synopsis and not raw.get("notice_description_tried_for_blank_form"):
            raw["notice_description_tried_for_blank_form"] = True
            opp.raw_evidence = raw
            desc_res = apply_notice_description_evidence(opp)
            if desc_res.get("quantity") not in (None, ""):
                return desc_res
    # Docs often reveal MPN/qty after the first supplier/value pass — refresh both.
    try:
        _step_supplier(db, opp)
    except Exception:
        pass
    _step_value_research(opp)
    # Re-run worth gate when qty/docs just landed.
    try:
        apply_worth_reviewing_flag(opp)
    except Exception:
        pass
    return {
        "ok": True,
        "action": ACTION_DOC_CAPTURE,
        "status": capture["status"],
        "text_chars": len(text),
        "quantity": capture["quantity"],
        "published_estimates": len(estimates),
    }


def _release_db_txn_before_io(db: Session) -> None:
    """Commit/rollback so HTTP waits are not Postgres 'idle in transaction'.

    Parallel doc workers were holding open transactions across SAM/portal
    downloads; with idle_in_transaction_session_timeout the server killed the
    connection mid-wait and the batch logged hundreds of OperationalErrors.
    """
    try:
        if db.in_transaction():
            db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def _step_package(db: Session, opp: Opportunity) -> dict[str, Any]:
    from m3.research.package import acquire_solicitation_package

    item = {
        "external_key": opp.external_key,
        "title": opp.title,
        "solicitation_number": opp.solicitation_number,
        "official_url": opp.official_url,
        "source_key": opp.source_key,
        "document_urls": (_raw(opp).get("document_urls") or []),
    }
    try:
        pkg = acquire_solicitation_package(
            db,
            item,
            opportunity_id=opp.id,
            refresh=False,
            mode="full",
        )
        sam_budget_blocked = False
        sam_failed: list[dict[str, Any]] = []
        sam_saved_n = 0
        sam_attempted = False
        sam_external_links: list[dict[str, Any]] = []
        # Phantom rows (downloaded_count>0 but bytes missing on /data) must
        # still hit SAM — otherwise dual loops forever on empty packages.
        _real_pkg_bytes = False
        try:
            from pathlib import Path as _Path

            from m3.models import PackageDocument as _PkgDoc
            from m3.research.package import _resolve_doc_storage_path as _resolve_blob

            for _d in (
                db.query(_PkgDoc).filter(_PkgDoc.package_id == pkg.id).limit(40).all()
            ):
                _resolved = _resolve_blob(_d.storage_path)
                if _resolved is not None and _resolved.is_file():
                    _real_pkg_bytes = True
                    break
                _sp = str(_d.storage_path or "").replace("\\", "/")
                if _sp and _Path(_sp).is_file():
                    _real_pkg_bytes = True
                    break
        except Exception:
            _real_pkg_bytes = bool(pkg.downloaded_count or 0)
        from m3.research.federal_intake import (
            record_sam_attachment_fallback,
            resolve_notice_id_for_sam_attachments,
            should_attempt_sam_attachment_fallback,
        )

        _use_sam_docs = should_attempt_sam_attachment_fallback(
            opp, has_real_package_bytes=_real_pkg_bytes
        )
        if _use_sam_docs:
            # Federal rows (SAM / NextBid / FedSift) with no durable attachment
            # bytes: pull via SAM.gov API (PDF-budgeted). NextBid/FedSift may
            # discover a notice without files — SAM is the attachment backfill.
            #
            # If we already have a stored resources listing that is link-only
            # (or stored portal URLs and no pending SAM files), do not call
            # SAM again just to re-fetch those web links.
            from pathlib import Path

            from m3.research.sam_documents import download_docs_for_pipeline_item

            # Persist package row work, then drop the txn before HTTP.
            _release_db_txn_before_io(db)
            notice_id = _sam_notice_id(opp)
            if not notice_id:
                # NextBid/FedSift often only carry solicitation # — resolve hex.
                resolved = resolve_notice_id_for_sam_attachments(
                    opp, allow_network=True
                )
                notice_id = str(resolved.get("notice_id") or "").strip()
            raw0 = _raw(opp)
            primary_src = str(opp.source_key or "federal").strip().lower() or "federal"
            sam_item = {
                **item,
                "notice_id": notice_id,
                "document_urls": list(raw0.get("document_urls") or item.get("document_urls") or []),
                "external_attachment_links": list(
                    raw0.get("external_attachment_links") or []
                ),
                "sam_documents": raw0.get("sam_documents")
                if isinstance(raw0.get("sam_documents"), dict)
                else {},
                "package_retrieval": raw0.get("package_retrieval")
                if isinstance(raw0.get("package_retrieval"), dict)
                else {},
                "docs_fetch_gate": {
                    "authorized": True,
                    "reason": (
                        "auto_pipeline_sam_attachment_fallback"
                        if primary_src in {"nextbid", "fedsift"}
                        else "auto_pipeline_product_verified"
                    ),
                },
            }
            # Always go through download_docs_for_pipeline_item: it is
            # cache-first (no re-list for link-only) and reuses sam_keep bytes
            # so we do not leave packages empty while files already sit on disk.
            sam_attempted = True
            if not notice_id:
                dl = {
                    "ok": False,
                    "saved_documents": [],
                    "failed_documents": [
                        {"error": "sam_attachment_fallback_hex_unresolved"}
                    ],
                    "pending": True,
                }
            else:
                dl = download_docs_for_pipeline_item(sam_item)
            if primary_src in {"nextbid", "fedsift"} or primary_src != "sam_gov":
                try:
                    record_sam_attachment_fallback(
                        opp,
                        primary_source=primary_src,
                        notice_id=notice_id,
                        result=dl if isinstance(dl, dict) else {},
                        reason="source_lacked_attachments",
                    )
                except Exception:
                    pass
            sam_failed = [
                f for f in (dl.get("failed_documents") or []) if isinstance(f, dict)
            ]
            sam_saved_n = len(dl.get("saved_documents") or [])
            sam_external_links = [
                l
                for l in (dl.get("external_attachment_links") or [])
                if isinstance(l, dict) and str(l.get("url") or "").startswith("http")
            ]
            sam_budget_blocked = any(
                any(
                    tok in str(f.get("error") or "")
                    for tok in (
                        "pdf_budget",
                        "unkeyed_attachment_cap",
                        "unkeyed_attachment_operational",
                    )
                )
                for f in sam_failed
            )
            uploads: list[dict[str, Any]] = []
            seen_upload_names: set[str] = set()
            for saved in dl.get("saved_documents") or []:
                path = Path(str(saved.get("blob") or saved.get("path") or ""))
                if not path.is_file():
                    continue
                # Unique per content: manual-upload URLs key on filename, and
                # SAM notices can carry same-named files with different bytes.
                digest = str(saved.get("sha256") or "")[:12] or "doc"
                fname = f"{digest}_{saved.get('name') or path.name}"
                if fname in seen_upload_names:
                    continue
                seen_upload_names.add(fname)
                uploads.append(
                    {
                        "filename": fname,
                        "data": path.read_bytes(),
                        "content_type": saved.get("content_type"),
                    }
                )
            if uploads:
                pkg = acquire_solicitation_package(
                    db,
                    item,
                    opportunity_id=opp.id,
                    refresh=False,
                    mode="full",
                    uploaded_files=uploads,
                )
            raw_dl = _raw(opp)
            raw_dl["sam_documents"] = {
                "saved": sam_saved_n,
                "failed": len(sam_failed),
                "budget_blocked": sam_budget_blocked,
                "listing_from_cache": bool(dl.get("listing_from_cache")),
                "skipped_live_sam": bool(dl.get("skipped_live_sam")),
                "external_attachment_links": [
                    {
                        "url": str(l.get("url") or "")[:300],
                        "portal": l.get("portal"),
                        "description": str(l.get("description") or "")[:160],
                        "type": l.get("type"),
                    }
                    for l in sam_external_links[:12]
                ],
                # Persist why downloads miss — counts alone made 6k rows opaque.
                "failed_documents": [
                    {
                        "error": str(f.get("error") or "")[:160],
                        "resource_id": f.get("resource_id"),
                        "status": f.get("status"),
                    }
                    for f in sam_failed[:12]
                ],
                "at": _utc(),
            }
            if sam_external_links:
                raw_dl["external_attachment_links"] = [
                    {
                        "url": str(l.get("url") or "")[:300],
                        "portal": l.get("portal"),
                        "description": str(l.get("description") or "")[:160],
                        "type": l.get("type"),
                    }
                    for l in sam_external_links[:12]
                ]
                # Keep portal URLs visible for owner / next retrieval adapter.
                prior = [
                    u
                    for u in (raw_dl.get("document_urls") or [])
                    if isinstance(u, str) and u.startswith("http")
                ]
                for l in sam_external_links:
                    u = str(l.get("url") or "")
                    if u.startswith("http") and u not in prior:
                        prior.append(u)
                raw_dl["document_urls"] = prior[:30]
            opp.raw_evidence = raw_dl
        raw = _raw(opp)
        if not sam_external_links:
            sam_external_links = [
                l
                for l in (raw.get("external_attachment_links") or [])
                if isinstance(l, dict)
            ]
        downloaded = int(pkg.downloaded_count or 0)
        external_portal_only = bool(
            sam_attempted
            and downloaded <= 0
            and sam_saved_n <= 0
            and sam_external_links
            and not sam_budget_blocked
        )
        no_attachments = bool(
            sam_attempted
            and downloaded <= 0
            and sam_saved_n <= 0
            and not sam_failed
            and not sam_budget_blocked
            and not sam_external_links
        )
        raw["package_retrieval"] = {
            "ok": downloaded > 0 or no_attachments or external_portal_only,
            "package_id": str(pkg.id),
            "package_status": pkg.package_status,
            "downloaded_count": downloaded,
            "identified_count": pkg.identified_count,
            "no_attachments": no_attachments,
            "external_portal_required": external_portal_only,
            "external_attachment_links": [
                {"url": str(l.get("url") or "")[:300], "portal": l.get("portal")}
                for l in sam_external_links[:8]
            ],
            "at": _utc(),
        }
        if sam_budget_blocked and downloaded <= 0:
            # PDF budget spent for today: do not mark package complete —
            # the funnel resumes tomorrow instead of stranding the row.
            opp.raw_evidence = raw
            return {
                "ok": False,
                "action": ACTION_PACKAGE,
                "error": "unkeyed_attachment_cap_retry_later",
                "queued": True,
            }
        if downloaded <= 0 and not no_attachments and not external_portal_only:
            # Download errors / empty portal package: stay queued so drain
            # retries instead of marking doc_capture "researched" with 0 bytes.
            err = "sam_document_download_failed"
            if sam_failed:
                err = str(sam_failed[0].get("error") or err)[:200]
            elif not _use_sam_docs:
                err = "package_downloaded_count_zero"
            raw["package_retrieval"]["ok"] = False
            raw["package_retrieval"]["error"] = err
            opp.raw_evidence = raw
            return {
                "ok": False,
                "action": ACTION_PACKAGE,
                "error": err,
                "queued": True,
            }
        _bridge_package_quantity(db, opp)
        # Keep doc_capture counters honest so lanes do not re-queue package forever.
        cap = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
        if isinstance(cap, dict):
            if downloaded > 0:
                cap["downloaded_count"] = max(int(cap.get("downloaded_count") or 0), downloaded)
            try:
                ident_n = int(pkg.identified_count or cap.get("identified_count") or 0)
            except Exception:
                ident_n = int(cap.get("identified_count") or 0)
            if ident_n:
                cap["identified_count"] = max(int(cap.get("identified_count") or 0), ident_n)
            raw["doc_capture"] = cap
            _clear_sticky_pending_if_downloaded(raw)
        opp.raw_evidence = raw
        return {
            "ok": True,
            "action": ACTION_PACKAGE,
            "package_status": pkg.package_status,
            "downloaded_count": downloaded,
            "sam_saved": sam_saved_n,
            "no_attachments": no_attachments,
            "status": (
                "researched_no_attachments"
                if no_attachments
                else ("researched_external_portal" if external_portal_only else "package_ok")
            ),
        }
    except Exception as exc:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:
            pass
        raw = _raw(opp)
        raw["package_retrieval"] = {
            "ok": False,
            "error": f"{type(exc).__name__}:{exc}"[:240],
            "at": _utc(),
        }
        opp.raw_evidence = raw
        return {"ok": False, "action": ACTION_PACKAGE, "error": str(exc)[:200]}


def bulk_reopen_empty_dual_pass_for_docs(
    db: Session, *, limit: int = 250
) -> dict[str, Any]:
    """Cheap DB-only reopen: dual_pass_review with no downloads → doc_capture.

    Avoids spending a full drain cycle discovering empty packages one-by-one.
    Does not download; the next worth-path pass pulls PDFs under SAM budget.
    """
    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .filter(
            Opportunity.raw_evidence.contains(
                {"auto_pipeline": {"next_action": ACTION_DUAL_PASS}}
            )
        )
        .order_by(Opportunity.deadline_at.asc().nulls_last())
        .limit(max(1, int(limit)) * 3)
        .all()
    )
    reopened = 0
    scanned = 0
    for opp in rows:
        if reopened >= max(1, int(limit)):
            break
        scanned += 1
        raw = _raw(opp)
        pr = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
        dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
        empty = (
            dual.get("reason") == "no_extracted_text_yet"
            or int(pr.get("downloaded_count") or 0) <= 0
        )
        # Confirmed no-attachment notices are terminal for PDF path — reopening
        # them starves real downloads in the worth-path focus batch.
        if pr.get("no_attachments") or str(
            (_raw(opp).get("doc_capture") or {}).get("status") or ""
        ) == "researched_no_attachments":
            empty = False
        if not empty:
            continue
        _reopen_doc_pipeline_for_empty_package(opp)
        enqueue_auto_pipeline(opp, reason="bulk_reopen_empty_dual_for_docs")
        db.add(opp)
        reopened += 1
    if reopened:
        db.commit()
    return {"ok": True, "scanned": scanned, "reopened": reopened}


def _clear_sticky_pending_if_downloaded(raw: dict[str, Any]) -> bool:
    """Clear has_pending_files when downloads already cover identified files.

    Sticky pending=true after a successful pull kept PDF/worth-path lanes
    re-selecting package_retrieval forever even when package was completed.
    """
    cap = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else None
    if not isinstance(cap, dict):
        return False
    try:
        dl = int(cap.get("downloaded_count") or 0)
        ident = int(cap.get("identified_count") or 0)
        pending_n = int(cap.get("pending_file_count") or 0)
    except Exception:
        return False
    docs = cap.get("documents") if isinstance(cap.get("documents"), list) else []
    changed = False
    # Downloaded covers identified, or we have a full document list on disk.
    covered = (ident > 0 and dl >= ident) or (dl > 0 and docs and len(docs) >= max(ident, dl))
    if covered and (cap.get("has_pending_files") or pending_n > 0):
        cap["has_pending_files"] = False
        # Keep pending_file_count honest: remaining owed, not "ever listed".
        cap["pending_file_count"] = max(0, ident - dl) if ident else 0
        cap["pending_cleared_at"] = _utc()
        raw["doc_capture"] = cap
        changed = True
    return changed


def bulk_repair_stale_package_next_action(
    db: Session, *, limit: int = 800
) -> dict[str, Any]:
    """Unstick seats whose package step is done but next_action never advanced.

    Owner failure mode (2026-12-13): hundreds sat on ``package_retrieval`` with
    ``package_retrieval`` already in ``completed`` while ``decide_next_action``
    correctly returned ``value_research``. PDF lane kept re-selecting them via
    sticky ``has_pending_files``. Cheap DB-only pointer repair.
    """
    from sqlalchemy.orm.attributes import flag_modified

    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .filter(
            Opportunity.raw_evidence.contains(
                {"auto_pipeline": {"next_action": ACTION_PACKAGE}}
            )
        )
        .order_by(Opportunity.deadline_at.asc().nulls_last())
        .limit(max(1, int(limit)) * 2)
        .all()
    )
    repaired = 0
    scanned = 0
    pending_cleared = 0
    for opp in rows:
        if repaired >= max(1, int(limit)):
            break
        scanned += 1
        state = pipeline_state(opp)
        completed = set(state.get("completed") or [])
        raw = _raw(opp)
        if _clear_sticky_pending_if_downloaded(raw):
            pending_cleared += 1
            opp.raw_evidence = raw
        # Package already done → must leave package pointer.
        if ACTION_PACKAGE not in completed:
            # Also advance researched terminals that never marked package done
            # but already have downloads on the capture blob.
            cap = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
            st = str(cap.get("status") or "")
            dl = int(cap.get("downloaded_count") or 0)
            if st.startswith("researched") and dl > 0:
                _mark_done(state, ACTION_DOC_CAPTURE)
                _mark_done(state, ACTION_PACKAGE)
            else:
                continue
        nxt = decide_next_action(opp)
        if nxt == ACTION_PACKAGE:
            # decide still wants package — leave for real retrieval work.
            if pending_cleared:
                try:
                    flag_modified(opp, "raw_evidence")
                except Exception:
                    pass
                db.add(opp)
            continue
        state["next_action"] = nxt
        # Drop package from outstanding so worth-path stops re-focusing it.
        state["outstanding"] = [
            a for a in (state.get("outstanding") or []) if a != ACTION_PACKAGE
        ]
        save_pipeline_state(opp, state)
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)
        repaired += 1
    if repaired or pending_cleared:
        db.commit()
    return {
        "ok": True,
        "scanned": scanned,
        "repaired": repaired,
        "pending_cleared": pending_cleared,
    }


def bulk_requeue_idle_dual_value_gap(
    db: Session, *, limit: int = 200
) -> dict[str, Any]:
    """Wake dual-complete seats that idled on value_unknown instead of pricing.

    Owner failure mode: dual finishes with line items, Worth never stamps,
    ``next_action=idle`` — lanes never re-call ``decide_next_action``, so the
    in-decide value-gap requeue never fires. Sync qty, strip value completions,
    point at historical_pricing.
    """
    from sqlalchemy.orm.attributes import flag_modified

    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .filter(
            Opportunity.raw_evidence.contains(
                {"auto_pipeline": {"next_action": ACTION_DONE}}
            )
        )
        .order_by(Opportunity.deadline_at.asc().nulls_last())
        .limit(max(1, int(limit)) * 3)
        .all()
    )
    scanned = 0
    requeued = 0
    advanced_exhausted = 0
    synced = 0
    skipped_cap = 0
    skipped_terminal = 0
    skipped_other = 0
    for opp in rows:
        if requeued + advanced_exhausted >= max(1, int(limit)):
            break
        scanned += 1
        raw = _raw(opp)
        if _is_terminal_research_status(raw):
            has_new, _ = _has_new_evidence_since_status(raw, db=db, opp=opp)
            if not has_new:
                skipped_terminal += 1
                continue
        if raw.get("worth_reviewing_commercial"):
            skipped_other += 1
            continue
        state = pipeline_state(opp)
        completed = set(state.get("completed") or [])
        if ACTION_DUAL_PASS not in completed:
            skipped_other += 1
            continue
        dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
        if not _dual_review_complete(dual):
            skipped_other += 1
            continue
        blockers = list(raw.get("worth_reviewing_blockers") or [])
        value = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
        if not _has_value_gap(blockers, raw) and str(value.get("class") or "") != "value_unknown":
            skipped_other += 1
            continue
        sync = _sync_dual_line_items_into_capture(opp)
        if sync.get("synced"):
            synced += 1
            _step_value_research(opp)
        raw = _raw(opp)
        # Cap is hard: do not clear exhausted and re-churn hist forever.
        if _pricing_requeue_exhausted(raw):
            retired = retire_exhausted_hist_pricing_loop(opp)
            if retired.get("retired"):
                advanced_exhausted += 1
                db.add(opp)
            else:
                skipped_cap += 1
            continue
        rq = requeue_for_verified_pricing(opp, reason="bulk_idle_dual_value_gap")
        if not rq.get("requeued"):
            skipped_cap += 1
            continue
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)
        requeued += 1
    if requeued or synced or advanced_exhausted:
        db.commit()
    return {
        "ok": True,
        "scanned": scanned,
        "requeued": requeued,
        "advanced_exhausted": advanced_exhausted,
        "synced": synced,
        "skipped_cap": skipped_cap,
        "skipped_terminal": skipped_terminal,
        "skipped_other": skipped_other,
    }


def bulk_repair_stale_next_action_docs_first(
    db: Session, *, limit: int = 400
) -> dict[str, Any]:
    """Fix rows still parked on value_* after the docs-first order change.

    ~8k opportunities kept ``next_action=value_research`` without ``doc_capture``
    in completed — they never enter the parallel doc batch. Cheap DB-only repair.
    """
    from sqlalchemy.orm.attributes import flag_modified

    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .filter(
            or_(
                Opportunity.raw_evidence.contains(
                    {"auto_pipeline": {"next_action": ACTION_VALUE}}
                ),
                Opportunity.raw_evidence.contains(
                    {"auto_pipeline": {"next_action": ACTION_HISTORICAL}}
                ),
                Opportunity.raw_evidence.contains(
                    {"auto_pipeline": {"next_action": "competitive_intel"}}
                ),
                Opportunity.raw_evidence.contains(
                    {"auto_pipeline": {"next_action": "supplier_research"}}
                ),
                Opportunity.raw_evidence.contains(
                    {"auto_pipeline": {"next_action": "prelim_financial"}}
                ),
                Opportunity.raw_evidence.contains(
                    {"auto_pipeline": {"next_action": "worth_reviewing_gate"}}
                ),
            )
        )
        .order_by(Opportunity.deadline_at.asc().nulls_last())
        .limit(max(1, int(limit)) * 2)
        .all()
    )
    repaired = 0
    scanned = 0
    for opp in rows:
        if repaired >= max(1, int(limit)):
            break
        scanned += 1
        state = pipeline_state(opp)
        completed = set(state.get("completed") or [])
        if ACTION_DOC_CAPTURE in completed:
            continue
        nxt = decide_next_action(opp)
        if nxt == state.get("next_action"):
            continue
        state["next_action"] = nxt
        save_pipeline_state(opp, state)
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)
        repaired += 1
    if repaired:
        db.commit()
    return {"ok": True, "scanned": scanned, "repaired": repaired}


def bulk_reopen_false_research_completions(
    db: Session,
    *,
    limit: int = 500,
    prefer_dual_pass_complete: bool = True,
) -> dict[str, Any]:
    """Reopen falsely completed hist/supplier/competitive/value research.

    Prefer opportunities that already have dual-pass / local package analysis so
    free commercial research can produce Worth without waiting on SAM PDF.
    Reuses stored awards/docs; does not re-buy OpenAI.
    """
    from sqlalchemy.orm.attributes import flag_modified

    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .order_by(Opportunity.deadline_at.asc().nulls_last())
        .limit(max(2000, int(limit) * 8))
        .all()
    )

    def _priority(o: Opportunity) -> tuple:
        raw = _raw(o)
        dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
        dual_ok = bool(dual.get("complete") or dual.get("line_items"))
        worth = bool(raw.get("worth_reviewing_commercial"))
        return (0 if dual_ok and prefer_dual_pass_complete else 1, 0 if worth else 1)

    reopened = 0
    reclassified = 0
    skipped_exhausted = 0
    skipped_reopen_cap = 0
    scanned = 0
    for opp in sorted(rows, key=_priority):
        if reopened >= max(1, int(limit)):
            break
        scanned += 1
        raw = _raw(opp)
        state = pipeline_state(opp)
        completed = list(state.get("completed") or [])
        hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
        supplier = raw.get("supplier_research") if isinstance(raw.get("supplier_research"), dict) else {}

        hist_false = ACTION_HISTORICAL in completed and int(hist.get("usable_unit_prices") or 0) <= 0
        # Hard stop: exhausted / barren pricing must not be stripped back onto hist.
        if hist_false and (
            _pricing_requeue_exhausted(raw) or _hist_barren_no_new_channel(raw)
        ):
            hist_false = False
            skipped_exhausted += 1
        try:
            prior_reopens = int(raw.get("historical_false_reopen_count") or 0)
        except (TypeError, ValueError):
            prior_reopens = 0
        if hist_false and prior_reopens >= _HIST_FALSE_REOPEN_MAX:
            hist_false = False
            skipped_reopen_cap += 1
        supplier_false = ACTION_SUPPLIER in completed and int(
            supplier.get("api_price_ok_count") or supplier.get("public_prices_obtained") or 0
        ) <= 0 and not supplier.get("research_usable")
        # Always reclassify competitive when awards exist (match_class bug).
        awards = hist.get("awards") if isinstance(hist.get("awards"), list) else []
        needs_competitive = bool(awards)

        if not (hist_false or supplier_false or needs_competitive):
            continue

        touched = False
        if needs_competitive:
            try:
                _step_competitive(opp)
                raw = _raw(opp)  # refresh after in-place competitive write
                reclassified += 1
                touched = True
            except Exception:
                pass

        drop: set[str] = set()
        if hist_false:
            drop.add(ACTION_HISTORICAL)
            drop.add(ACTION_COMPETITIVE)
            # Force a fresh historical pass with improved keywords / cache.
            raw["historical_refresh"] = {
                "requested_at": _utc(),
                "reason": "false_complete_no_usable_unit_price",
            }
            raw["historical_false_reopen_count"] = prior_reopens + 1
        if supplier_false and not _pricing_requeue_exhausted(raw):
            drop.add(ACTION_SUPPLIER)
            drop.add(ACTION_VALUE)
        if drop:
            state = pipeline_state(opp)
            completed = list(state.get("completed") or [])
            state["completed"] = [c for c in completed if c not in drop]
            outstanding = set(state.get("outstanding") or []) | drop
            # Prefer supplier when dual-pass identity exists; else historical.
            dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
            if ACTION_SUPPLIER in drop and (dual.get("complete") or _opportunity_mpn(opp)):
                state["next_action"] = ACTION_SUPPLIER
            elif ACTION_HISTORICAL in drop:
                state["next_action"] = ACTION_HISTORICAL
            else:
                state["next_action"] = decide_next_action(opp)
            state["outstanding"] = list(outstanding)
            raw["research_reopen"] = {
                "at": _utc(),
                "dropped": sorted(drop),
                "reason": "efficiency_audit_false_completion",
            }
            opp.raw_evidence = raw
            save_pipeline_state(opp, state)
            reopened += 1
            touched = True
        elif touched:
            # Competitive-only refresh — persist without dropping completed steps.
            try:
                flag_modified(opp, "raw_evidence")
            except Exception:
                pass
            db.add(opp)

        if drop:
            try:
                flag_modified(opp, "raw_evidence")
            except Exception:
                pass
            db.add(opp)

    if reopened or reclassified:
        db.commit()
    return {
        "ok": True,
        "scanned": scanned,
        "reopened": reopened,
        "competitive_reclassified": reclassified,
        "skipped_exhausted": skipped_exhausted,
        "skipped_reopen_cap": skipped_reopen_cap,
    }


def bulk_retire_exhausted_hist_pricing(
    db: Session, *, limit: int = 1200
) -> dict[str, Any]:
    """Watchdog: pull exhausted/barren pricing seats off hist churn — preserve evidence."""
    from sqlalchemy.orm.attributes import flag_modified

    # Prefer seats currently sitting on hist so the scan is not starved by
    # unrelated deadline-ordered rows (acceptance 2026-12-15: 274 stuck).
    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .filter(
            Opportunity.raw_evidence.contains(
                {"auto_pipeline": {"next_action": ACTION_HISTORICAL}}
            )
        )
        .order_by(Opportunity.deadline_at.asc().nulls_last())
        .limit(max(2000, int(limit) * 3))
        .all()
    )
    if len(rows) < max(1, int(limit)):
        extra = (
            db.query(Opportunity)
            .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
            .order_by(Opportunity.deadline_at.asc().nulls_last())
            .limit(max(2000, int(limit) * 2))
            .all()
        )
        seen = {str(o.id) for o in rows}
        for o in extra:
            if str(o.id) not in seen:
                rows.append(o)
                seen.add(str(o.id))
    scanned = 0
    retired = 0
    skipped = 0
    next_counts: dict[str, int] = {}
    for opp in rows:
        if retired >= max(1, int(limit)):
            break
        scanned += 1
        raw = _raw(opp)
        state = pipeline_state(opp)
        na = str(state.get("next_action") or "")
        if _is_terminal_research_status(raw) and na != ACTION_HISTORICAL:
            has_new, _ = _has_new_evidence_since_status(raw, db=db, opp=opp)
            if not has_new:
                skipped += 1
                continue
        if not (
            _pricing_requeue_exhausted(raw)
            or (_hist_barren_no_new_channel(raw) and na == ACTION_HISTORICAL)
        ):
            skipped += 1
            continue
        refresh = bool(raw.get("historical_refresh"))
        # Also catch silent-idle / stale piles that are exhausted without dual.
        needs = (
            na == ACTION_HISTORICAL
            or refresh
            or (
                na in {ACTION_DONE, ACTION_VALUE, ACTION_WORTH_GATE}
                and not _dual_fully_evaluated(raw)
            )
        )
        if not needs:
            skipped += 1
            continue
        out = retire_exhausted_hist_pricing_loop(opp)
        if not out.get("retired"):
            skipped += 1
            continue
        nxt = str(out.get("next_action") or "")
        next_counts[nxt] = next_counts.get(nxt, 0) + 1
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)
        retired += 1
    if retired:
        db.commit()
    return {
        "ok": True,
        "scanned": scanned,
        "retired": retired,
        "skipped": skipped,
        "next_action_counts": next_counts,
    }


def bulk_repair_stale_next_actions(
    db: Session, *, limit: int = 1500
) -> dict[str, Any]:
    """Fix B: reconcile next_action against completed stages — no evidence wipe."""
    from sqlalchemy.orm.attributes import flag_modified

    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .order_by(Opportunity.deadline_at.asc().nulls_last())
        .limit(max(3000, int(limit) * 3))
        .all()
    )
    scanned = 0
    repaired = 0
    by_from_to: dict[str, int] = {}
    terminal_rs_set = {
        RESEARCH_STATUS_COMPLETE,
        RESEARCH_STATUS_BLOCKED_DOCUMENTS,
        RESEARCH_STATUS_BLOCKED_NOTICE,
        RESEARCH_STATUS_ELIMINATED,
    }
    for opp in rows:
        if repaired >= max(1, int(limit)):
            break
        scanned += 1
        state = pipeline_state(opp)
        na = str(state.get("next_action") or "")
        done_list = list(state.get("completed") or [])
        done = set(done_list)
        raw = _raw(opp)
        rs = str(raw.get("research_status") or "").strip().lower()
        stale = False
        completed_updated = False
        # Evidence-backed completion sync: if full-package dual coverage is
        # proven, ensure dual_pass_review is recorded in completed so it cannot
        # re-enter dual_pass_review and trigger duplicate paid calls.
        if ACTION_DUAL_PASS not in done and _dual_package_fully_covered(raw):
            done_list.append(ACTION_DUAL_PASS)
            done.add(ACTION_DUAL_PASS)
            state["completed"] = done_list
            completed_updated = True
            if na == ACTION_DUAL_PASS:
                stale = True
        if na and na in done and na not in {ACTION_DONE, ACTION_BLOCKED_HUMAN}:
            stale = True
        if na == ACTION_DOC_CAPTURE and _doc_status_blocks_active_capacity(raw):
            stale = True
        if rs in terminal_rs_set:
            allowed_na = (
                {ACTION_DONE, ACTION_QUOTE_WORTHY, ACTION_SOURCING, ""}
                if rs == RESEARCH_STATUS_COMPLETE
                else {ACTION_DONE, ""}
            )
            if na not in allowed_na:
                stale = True
        if na == ACTION_WORTH_GATE:
            promise = raw.get("commercial_promise") if isinstance(raw.get("commercial_promise"), dict) else {}
            if promise.get("promising") is False and ACTION_WORTH_GATE in done:
                stale = True
        if not stale and not completed_updated:
            continue
        if completed_updated:
            save_pipeline_state(opp, state)
        nxt = decide_next_action(opp) if stale else na
        if nxt == na and not completed_updated:
            continue
        if nxt != na:
            key = f"{na}->{nxt}"
            by_from_to[key] = by_from_to.get(key, 0) + 1
            state["next_action"] = nxt
        if rs in terminal_rs_set and rs != RESEARCH_STATUS_COMPLETE and state.get("outstanding"):
            state["outstanding"] = []
        save_pipeline_state(opp, state)
        if rs in terminal_rs_set:
            try:
                from m3.research.funnel_cohort import release_from_funnel

                release_from_funnel(
                    opp,
                    reason=f"research_status:{rs}",
                    reopen_eligible=rs.startswith("blocked"),
                )
            except Exception:
                pass
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)
        repaired += 1
    if repaired:
        db.commit()
    return {
        "ok": True,
        "scanned": scanned,
        "repaired": repaired,
        "transitions": by_from_to,
    }


def bulk_isolate_blocked_doc_capacity(
    db: Session, *, limit: int = 800
) -> dict[str, Any]:
    """Fix C: blocked/terminal doc seats leave the active doc lane (not rejected)."""
    from sqlalchemy.orm.attributes import flag_modified

    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .filter(
            or_(
                Opportunity.raw_evidence.contains(
                    {"auto_pipeline": {"next_action": ACTION_DOC_CAPTURE}}
                ),
                Opportunity.raw_evidence.contains(
                    {"auto_pipeline": {"next_action": ACTION_PACKAGE}}
                ),
            )
        )
        .order_by(Opportunity.deadline_at.asc().nulls_last())
        .limit(max(2000, int(limit) * 3))
        .all()
    )
    scanned = 0
    isolated = 0
    by_status: dict[str, int] = {}
    for opp in rows:
        if isolated >= max(1, int(limit)):
            break
        scanned += 1
        raw = _raw(opp)
        if not _doc_status_blocks_active_capacity(raw):
            continue
        dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
        st = str(dc.get("status") or "")
        by_status[st] = by_status.get(st, 0) + 1
        status = (
            RESEARCH_STATUS_BLOCKED_NOTICE
            if st in {"classified_hex_unresolved", "classified_no_sam_notice_id"}
            else RESEARCH_STATUS_BLOCKED_DOCUMENTS
        )
        _stamp_research_status(
            opp,
            status,
            reason=f"doc_lane_isolated:{st}"[:200],
            extra={"doc_status": st or None},
        )
        # Mark doc step complete-as-blocked so decide_next can advance free work.
        state = pipeline_state(opp)
        done = list(state.get("completed") or [])
        if ACTION_DOC_CAPTURE not in done:
            done.append(ACTION_DOC_CAPTURE)
        if ACTION_PACKAGE not in done and st.startswith("researched"):
            done.append(ACTION_PACKAGE)
        state["completed"] = done
        nxt = decide_next_action(opp)
        if nxt in {ACTION_DOC_CAPTURE, ACTION_PACKAGE}:
            # Still pointing at docs — force free commercial / dual / idle-blocked.
            if _pricing_requeue_exhausted(raw) or _hist_barren_no_new_channel(raw):
                nxt = _continue_when_pricing_exhausted(opp)
            elif ACTION_VALUE not in set(done):
                nxt = ACTION_VALUE
            elif ACTION_HISTORICAL not in set(done):
                nxt = ACTION_HISTORICAL
            else:
                nxt = ACTION_DONE
        state["next_action"] = nxt
        save_pipeline_state(opp, state)
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)
        isolated += 1
    if isolated:
        db.commit()
    return {
        "ok": True,
        "scanned": scanned,
        "isolated": isolated,
        "by_status": by_status,
    }


def _dual_pass_in_progress(raw: dict[str, Any]) -> bool:
    """True while a dual-pass run is partway through its segments."""
    dp = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    return dp.get("in_progress") is True or str(dp.get("in_progress") or "").lower() == "true"


def bulk_repair_incorrect_idle(
    db: Session, *, limit: int = 2000
) -> dict[str, Any]:
    """Fix A residual: idle must not mean incomplete without an explicit status.

    - skipped_not_product_or_out_of_scope → eliminated (documented rejection)
    - researched_no_firm_product_qty / no attachments / no text → blocked_documents
    - otherwise re-decide next_action onto a real onward step (preserve evidence)
    """
    from sqlalchemy.orm.attributes import flag_modified

    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .filter(
            or_(
                Opportunity.raw_evidence.contains(
                    {"auto_pipeline": {"next_action": ACTION_DONE}}
                ),
                Opportunity.raw_evidence.is_(None),
                ~Opportunity.raw_evidence.has_key("auto_pipeline"),
            )
        )
        .order_by(Opportunity.deadline_at.asc().nulls_last())
        .limit(max(3000, int(limit) * 2))
        .all()
    )
    scanned = 0
    repaired = 0
    eliminated = 0
    blocked = 0
    advanced = 0
    skipped_active_dual = 0
    skipped_claimed = 0
    by_action: dict[str, int] = {}
    for opp in rows:
        if repaired >= max(1, int(limit)):
            break
        scanned += 1
        # Commit in chunks so one repair never holds a single transaction over
        # the whole candidate set (1,283-row commit observed 2026-12-18 05:11Z).
        if scanned % 50 == 0:
            db.commit()
        raw = _raw(opp)
        rs = str(raw.get("research_status") or "")
        if rs in {
            RESEARCH_STATUS_BLOCKED_DOCUMENTS,
            RESEARCH_STATUS_BLOCKED_NOTICE,
            RESEARCH_STATUS_ELIMINATED,
            RESEARCH_STATUS_COMPLETE,
        }:
            continue
        opp_key = str(getattr(opp, "id", "") or "")
        if opp_key and not claim_opportunity_work(
            opp_key, lane="bulk_repair_idle", ttl_sec=60.0
        ):
            skipped_claimed += 1
            continue
        try:
            if raw.get("funnel_eliminated"):
                # Guard: never eliminate while a dual-pass is still running its
                # segments (SPRDL1-27-R-A100 was eliminated mid-analysis 2026-12-18).
                if _dual_pass_in_progress(raw):
                    skipped_active_dual += 1
                    continue
                # Ensure stamp matches flag.
                if rs != RESEARCH_STATUS_ELIMINATED:
                    _stamp_research_status(
                        opp, RESEARCH_STATUS_ELIMINATED, reason="funnel_eliminated_reconcile"
                    )
                    repaired += 1
                    eliminated += 1
                    db.add(opp)
                continue
            if _is_research_complete(opp):
                _stamp_research_status(
                    opp,
                    RESEARCH_STATUS_COMPLETE,
                    reason="idle_reconcile_genuine_full_package",
                )
                repaired += 1
                by_action["research_complete"] = by_action.get("research_complete", 0) + 1
                try:
                    flag_modified(opp, "raw_evidence")
                except Exception:
                    pass
                db.add(opp)
                continue

            dc = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
            st = str(dc.get("status") or "")
            if st == "skipped_not_product_or_out_of_scope":
                if _dual_pass_in_progress(raw):
                    skipped_active_dual += 1
                    continue
                raw["funnel_eliminated"] = True
                opp.raw_evidence = raw
                _stamp_research_status(
                    opp,
                    RESEARCH_STATUS_ELIMINATED,
                    reason="skipped_not_product_or_out_of_scope",
                    extra={"doc_status": st},
                )
                try:
                    from m3.research.funnel_cohort import release_from_funnel

                    release_from_funnel(opp, reason="idle_repair_non_product")
                except Exception:
                    pass
                state = pipeline_state(opp)
                state["next_action"] = ACTION_DONE
                save_pipeline_state(opp, state)
                repaired += 1
                eliminated += 1
                try:
                    flag_modified(opp, "raw_evidence")
                except Exception:
                    pass
                db.add(opp)
                continue

            if st in {
                "researched_no_firm_product_qty",
                "researched_no_attachments",
                "researched_no_extractable_text",
            } or (_no_analyzable_local_package(raw) and st.startswith("researched")):
                _stamp_research_status(
                    opp,
                    RESEARCH_STATUS_BLOCKED_DOCUMENTS,
                    reason=f"idle_repair_no_analyzable_or_qty:{st}"[:200],
                    extra={"doc_status": st or None},
                )
                state = pipeline_state(opp)
                # Keep outstanding research blocked — not abandoned mid-ladder without label.
                nxt = decide_next_action(opp)
                if nxt == ACTION_DONE:
                    state["next_action"] = ACTION_DONE
                else:
                    state["next_action"] = nxt
                    advanced += 1
                save_pipeline_state(opp, state)
                repaired += 1
                blocked += 1
                by_action[str(state.get("next_action"))] = (
                    by_action.get(str(state.get("next_action")), 0) + 1
                )
                try:
                    flag_modified(opp, "raw_evidence")
                except Exception:
                    pass
                db.add(opp)
                continue

            # Generic: re-decide onto onward path; never leave unlabeled incomplete idle.
            # Uninitialized rows (auto_pipeline is None): apply evidence-based
            # scope/title screening before enqueuing legitimate products.
            if not isinstance(raw.get("auto_pipeline"), dict):
                title_block = _title_non_product_blocker(opp)
                scope_blocks = _scope_and_license_blockers(opp)
                if title_block or scope_blocks:
                    raw["funnel_eliminated"] = True
                    raw["worth_reviewing_commercial"] = False
                    raw["worth_reviewing_blockers"] = list(
                        dict.fromkeys(
                            list(raw.get("worth_reviewing_blockers") or [])
                            + ([title_block] if title_block else [])
                            + list(scope_blocks)
                        )
                    )
                    dc_u = dict(raw.get("doc_capture") or {}) if isinstance(raw.get("doc_capture"), dict) else {}
                    dc_u["status"] = "skipped_not_product_or_out_of_scope"
                    dc_u["at"] = _utc()
                    raw["doc_capture"] = dc_u
                    opp.raw_evidence = raw
                    _stamp_research_status(
                        opp,
                        RESEARCH_STATUS_ELIMINATED,
                        reason=title_block or ",".join(scope_blocks),
                    )
                    repaired += 1
                    eliminated += 1
                    by_action["eliminated"] = by_action.get("eliminated", 0) + 1
                    try:
                        flag_modified(opp, "raw_evidence")
                    except Exception:
                        pass
                    db.add(opp)
                    continue
                enqueue_auto_pipeline(opp, reason="uninitialized_pipeline_admit")
                state = pipeline_state(opp)
                nxt = str(state.get("next_action") or ACTION_DOC_CAPTURE)
                if nxt != ACTION_DONE:
                    advanced += 1
                repaired += 1
                by_action[nxt] = by_action.get(nxt, 0) + 1
                try:
                    flag_modified(opp, "raw_evidence")
                except Exception:
                    pass
                db.add(opp)
                continue

            nxt = decide_next_action(opp)
            if nxt == ACTION_DONE:
                if _pricing_requeue_exhausted(raw) or _hist_barren_no_new_channel(raw):
                    nxt = _continue_when_pricing_exhausted(opp)
                elif not _dual_package_fully_covered(raw) and not _no_analyzable_local_package(raw):
                    nxt = ACTION_DUAL_PASS
                    _stamp_research_status(
                        opp, RESEARCH_STATUS_PENDING, reason="idle_repair_awaiting_dual"
                    )
                else:
                    _stamp_research_status(
                        opp,
                        RESEARCH_STATUS_BLOCKED_DOCUMENTS,
                        reason="idle_repair_explicit_block_incomplete",
                    )
                    nxt = ACTION_DONE
            state = pipeline_state(opp)
            if nxt != ACTION_DONE:
                advanced += 1
            state["next_action"] = nxt
            save_pipeline_state(opp, state)
            repaired += 1
            by_action[str(nxt)] = by_action.get(str(nxt), 0) + 1
            try:
                flag_modified(opp, "raw_evidence")
            except Exception:
                pass
            db.add(opp)
        finally:
            if opp_key:
                release_opportunity_work(opp_key)

    if repaired:
        db.commit()
    return {
        "ok": True,
        "scanned": scanned,
        "repaired": repaired,
        "eliminated": eliminated,
        "blocked": blocked,
        "advanced": advanced,
        "by_action": by_action,
        "skipped_active_dual": skipped_active_dual,
        "skipped_claimed": skipped_claimed,
    }


def bulk_stamp_genuine_research_complete(
    db: Session, *, limit: int = 500
) -> dict[str, Any]:
    """Stamp research_complete only when full-package dual coverage is documented."""
    from sqlalchemy.orm.attributes import flag_modified

    stamped = 0
    scanned = 0
    for opp in (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .order_by(Opportunity.deadline_at.asc().nulls_last())
        .yield_per(200)
    ):
        if stamped >= max(1, int(limit)):
            break
        scanned += 1
        raw = _raw(opp)
        if str(raw.get("research_status") or "") == RESEARCH_STATUS_COMPLETE:
            continue
        if not _is_research_complete(opp):
            continue
        _stamp_research_status(
            opp,
            RESEARCH_STATUS_COMPLETE,
            reason="genuine_full_package_openai_coverage",
        )
        try:
            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)
        stamped += 1
    if stamped:
        db.commit()
    return {"ok": True, "scanned": scanned, "stamped": stamped}


def recover_bounced_research_complete_timestamps(
    db: Session,
    *,
    backup_path: str,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Recover original ``research_complete`` timestamps overwritten by the written_quote bounce.

    Reads a gzipped NDJSON backup (e.g. ``phase1_pre_deploy_20261218.json.gz``),
    matches rows currently showing ``research_status == 'research_complete'`` with
    ``research_status_detail.previous_status == 'written_quote_required'``, and
    restores the original earlier ``at`` / ``transitioned_at`` / ``reason`` while
    preserving all current documents, evidence, readiness, and audit trail.
    """
    import gzip
    import json
    from pathlib import Path
    from sqlalchemy.orm.attributes import flag_modified

    bp = Path(backup_path)
    if not bp.is_file():
        return {"ok": False, "error": f"backup_not_found:{backup_path}"}

    rows = (
        db.query(Opportunity)
        .filter(Opportunity.raw_evidence.contains({"research_status": RESEARCH_STATUS_COMPLETE}))
        .all()
    )
    bounced: dict[str, Opportunity] = {}
    for opp in rows:
        raw = _raw(opp)
        det = (
            raw.get("research_status_detail")
            if isinstance(raw.get("research_status_detail"), dict)
            else {}
        )
        if str(det.get("previous_status") or "") == RESEARCH_STATUS_WRITTEN_QUOTE:
            bounced[str(opp.id)] = opp

    matched = 0
    recovered = 0
    skipped = 0
    samples: list[dict[str, Any]] = []
    now_iso = _utc()

    if bounced:
        with gzip.open(bp, "rt", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                rid = str(rec.get("id") or "")
                if rid not in bounced:
                    continue
                matched += 1
                opp = bounced[rid]
                b_raw = rec.get("raw_evidence") or {}
                if isinstance(b_raw, str):
                    try:
                        b_raw = json.loads(b_raw)
                    except Exception:
                        b_raw = {}
                b_rs = str(b_raw.get("research_status") or "")
                b_det = (
                    b_raw.get("research_status_detail")
                    if isinstance(b_raw.get("research_status_detail"), dict)
                    else {}
                )
                orig_at = b_det.get("at")
                orig_dt = _parse_iso_utc(orig_at)
                cur_raw = _raw(opp)
                cur_det = (
                    dict(cur_raw.get("research_status_detail") or {})
                    if isinstance(cur_raw.get("research_status_detail"), dict)
                    else {}
                )
                cur_dt = _parse_iso_utc(cur_det.get("at"))
                if b_rs != RESEARCH_STATUS_COMPLETE or orig_dt is None or (cur_dt is not None and orig_dt >= cur_dt):
                    skipped += 1
                    continue
                prior_bounced_at = cur_det.get("at")
                if not dry_run:
                    cur_det["at"] = orig_at
                    cur_det["transitioned_at"] = b_det.get("transitioned_at") or orig_at
                    if b_det.get("reason"):
                        cur_det["reason"] = b_det.get("reason")
                    cur_det["previous_status"] = b_det.get("previous_status")
                    cur_det["last_reconciled_at"] = cur_det.get("last_reconciled_at") or prior_bounced_at
                    cur_det["timestamp_recovered_at"] = now_iso
                    cur_det["timestamp_recovered_from"] = bp.name
                    cur_det["bounced_at_before_recovery"] = prior_bounced_at
                    cur_raw["research_status_detail"] = cur_det
                    opp.raw_evidence = cur_raw
                    try:
                        flag_modified(opp, "raw_evidence")
                    except Exception:
                        pass
                    db.add(opp)
                recovered += 1
                if len(samples) < 10:
                    samples.append(
                        {
                            "id": rid,
                            "sol": opp.solicitation_number or opp.external_key,
                            "orig_at": orig_at,
                            "bounced_at": prior_bounced_at,
                            "orig_reason": b_det.get("reason"),
                        }
                    )
        if not dry_run and recovered:
            db.commit()

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "bounced_candidates": len(bounced),
        "matched_in_backup": matched,
        "recovered": recovered,
        "skipped": skipped,
        "samples": samples,
    }


SAM_FILES_DEFAULT_MAX_WORKERS = 12
SAM_FILES_HARD_MAX_WORKERS = 16


def sam_files_worker_count(requested: int | None = None) -> int:
    """Safe explicit concurrency cap for the ``sam_files`` document lane.

    Prevents ``M3_DOC_CAPTURE_WORKERS=96`` from spilling 96 concurrent sessions
    into ``sam_files``. Configurable via ``M3_SAM_FILES_MAX_WORKERS`` up to
    ``SAM_FILES_HARD_MAX_WORKERS`` (16), defaulting to 12.
    """
    env_raw = (os.getenv("M3_SAM_FILES_MAX_WORKERS") or "").strip()
    cap = SAM_FILES_DEFAULT_MAX_WORKERS
    if env_raw:
        try:
            cap = max(1, min(SAM_FILES_HARD_MAX_WORKERS, int(float(env_raw))))
        except ValueError:
            cap = SAM_FILES_DEFAULT_MAX_WORKERS
    if requested is None:
        return max(1, min(cap, doc_capture_worker_count()))
    return max(1, min(SAM_FILES_HARD_MAX_WORKERS, int(requested)))


def free_step_worker_cap() -> int:
    """Max parallel free commercial steps (each holds one DB session in a thread).

    ``M3_FREE_STEP_WORKERS``: default 8, clamped to 1..16. Sized so free steps +
    document capture + extraction + drain + UI stay under the per-process pool
    (``M3_DB_POOL_SIZE`` + ``M3_DB_MAX_OVERFLOW``).
    """
    raw = (os.getenv("M3_FREE_STEP_WORKERS") or "8").strip()
    try:
        n = int(float(raw))
    except ValueError:
        n = 8
    return max(1, min(16, n))


def doc_capture_worker_count() -> int:
    """Concurrent document workers — owner-scaled via ``M3_DOC_CAPTURE_WORKERS``.

    Default 24. Free-sprint ceiling 96 (needs ``M3_DB_POOL_SIZE`` /
    ``M3_DB_MAX_OVERFLOW`` large enough — ~80 pooled conns). Past ~96 starved
    Postgres/UI. SAM 429 + OpenAI ceilings remain the spend stops.
    """
    raw = (os.getenv("M3_DOC_CAPTURE_WORKERS") or "24").strip()
    try:
        n = int(float(raw))
    except ValueError:
        n = 24
    return max(1, min(96, n))


_DOC_CAPTURE_TERMINAL = frozenset(
    {
        "researched",
        "researched_external_portal",  # legacy dead-end; reopen via portal HTML apply
        "researched_external_portal_html",
        "researched_notice_description",
        "researched_no_extractable_text",
        "researched_no_attachments",
        "researched_no_firm_product_qty",
        "skipped_not_product_or_out_of_scope",
    }
)


# Process-wide gate so parallel doc workers cannot stampede SAM attachment APIs.
# Sized from worker count (lazy); daily PDF ledger remains the hard spend ceiling.
_DOC_API_SEMAPHORE: threading.Semaphore | None = None
_DOC_API_SEMAPHORE_LOCK = threading.Lock()
_DOC_OPP_INFLIGHT: set[str] = set()
_DOC_OPP_INFLIGHT_LOCK = threading.Lock()


def _doc_api_semaphore() -> threading.Semaphore:
    global _DOC_API_SEMAPHORE
    with _DOC_API_SEMAPHORE_LOCK:
        if _DOC_API_SEMAPHORE is None:
            # Match worker depth 1:1 up to hard cap — no hidden 12/20 throttle.
            n = max(4, min(256, doc_capture_worker_count()))
            _DOC_API_SEMAPHORE = threading.Semaphore(n)
        return _DOC_API_SEMAPHORE


def _work_claim_dir() -> Path:
    from m3.config import get_settings

    d = get_settings().data_root() / "work_claims"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _work_claim_path(opp_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(opp_id or "unknown"))[:96]
    return _work_claim_dir() / f"{safe}.lock"


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def claim_opportunity_work(
    opp_id: str, *, lane: str = "pipeline", ttl_sec: float = 300.0
) -> bool:
    """Acquire an exclusive in-process + cross-process lease on ``opp_id``.

    Prevents overlapping work on the same opportunity across both threads and
    separate OS processes (e.g. main uvicorn funnel lane vs ``openai_proc``).
    Stale leases whose TTL expired or whose owning PID exited are reclaimed safely.
    """
    key = str(opp_id or "").strip()
    if not key:
        return False
    import json as _json

    with _DOC_OPP_INFLIGHT_LOCK:
        if key in _DOC_OPP_INFLIGHT:
            return False
        lock_path = _work_claim_path(key)
        now = _time_mod.time()
        payload = _json.dumps(
            {
                "opp_id": key,
                "pid": os.getpid(),
                "lane": str(lane or "pipeline")[:48],
                "claimed_at": _utc(),
                "expires_epoch": now + max(15.0, float(ttl_sec)),
            }
        )
        for _attempt in range(2):
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, payload.encode("utf-8"))
                finally:
                    os.close(fd)
                _DOC_OPP_INFLIGHT.add(key)
                return True
            except FileExistsError:
                # Check whether the existing lease is stale or owned by a dead PID.
                stale = False
                try:
                    raw_txt = lock_path.read_text(encoding="utf-8")
                    meta = _json.loads(raw_txt) if raw_txt.strip() else {}
                    exp = float(meta.get("expires_epoch") or 0)
                    owner_pid = int(meta.get("pid") or 0)
                    st_mtime = lock_path.stat().st_mtime
                    if exp > 0 and now >= exp:
                        stale = True
                    elif owner_pid > 0 and owner_pid != os.getpid() and not _pid_is_alive(owner_pid):
                        # Owning worker process terminated/crashed — reclaim immediately.
                        stale = True
                    elif (owner_pid <= 0 or owner_pid == os.getpid()) and (
                        now - st_mtime >= max(5.0, float(ttl_sec))
                    ):
                        stale = True
                except Exception:
                    try:
                        st = lock_path.stat()
                        if now - st.st_mtime >= max(5.0, float(ttl_sec)):
                            stale = True
                    except OSError:
                        stale = True
                if stale:
                    try:
                        lock_path.unlink(missing_ok=True)
                    except OSError:
                        return False
                    continue
                return False
            except OSError:
                # Fallback to in-process lock if filesystem is temporarily read-only.
                _DOC_OPP_INFLIGHT.add(key)
                return True
        return False


def renew_opportunity_work(
    opp_id: str, *, lane: str = "pipeline", ttl_sec: float = 300.0
) -> bool:
    """Extend an active cross-process lease during long extraction or OpenAI analysis."""
    key = str(opp_id or "").strip()
    if not key:
        return False
    import json as _json

    with _DOC_OPP_INFLIGHT_LOCK:
        lock_path = _work_claim_path(key)
        now = _time_mod.time()
        try:
            payload = _json.dumps(
                {
                    "opp_id": key,
                    "pid": os.getpid(),
                    "lane": str(lane or "pipeline")[:48],
                    "renewed_at": _utc(),
                    "expires_epoch": now + max(15.0, float(ttl_sec)),
                }
            )
            tmp_path = lock_path.with_suffix(".renew")
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, lock_path)
            _DOC_OPP_INFLIGHT.add(key)
            return True
        except OSError:
            return False


def release_opportunity_work(opp_id: str) -> None:
    """Release both the in-process and cross-process lease on ``opp_id``."""
    key = str(opp_id or "").strip()
    if not key:
        return
    with _DOC_OPP_INFLIGHT_LOCK:
        _DOC_OPP_INFLIGHT.discard(key)
        try:
            lock_path = _work_claim_path(key)
            if lock_path.exists():
                try:
                    meta = json.loads(lock_path.read_text(encoding="utf-8") or "{}")
                    if int(meta.get("pid") or 0) in (0, os.getpid()):
                        lock_path.unlink(missing_ok=True)
                except Exception:
                    lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _claim_doc_opp(opp_id: str) -> bool:
    return claim_opportunity_work(opp_id, lane="doc_or_pipeline")


def _release_doc_opp(opp_id: str) -> None:
    release_opportunity_work(opp_id)


def _advance_doc_opp_isolated(
    opp_id: str,
    *,
    max_steps: int,
    stop_at_monotonic: float | None,
) -> dict[str, Any]:
    """Retrieve/extract docs only (own DB session) — does not take four_phase busy.

    Calls the same ``_step_doc_capture`` / ``_step_package`` helpers the funnel
    already uses, then updates pipeline ``completed`` / ``next_action`` the same
    way ``advance_one`` would. Without that bookkeeping, deadline-first rows were
    re-selected every drain cycle and never left the doc queue.
    """
    from m3.db import SessionLocal
    from sqlalchemy.orm.attributes import flag_modified

    if not _claim_doc_opp(opp_id):
        return {"ok": True, "advanced": False, "skipped": "opp_inflight", "opportunity_id": opp_id}
    db = SessionLocal()
    advanced = 0
    details: list[dict[str, Any]] = []
    t0 = _time_mod.monotonic()
    try:
        try:
            oid = UUID(str(opp_id))
        except Exception:
            oid = opp_id  # type: ignore[assignment]
        opp = db.get(Opportunity, oid)
        if opp is None:
            return {"ok": False, "error": "missing_opp", "opportunity_id": opp_id}
        raw0 = _raw(opp)
        case0 = raw0.get("case") if isinstance(raw0.get("case"), dict) else {}
        if case0.get("busy") in {"four_phase", "legacy"}:
            return {
                "ok": True,
                "advanced": False,
                "skipped": "busy",
                "opportunity_id": opp_id,
            }
        # Already finished document stage — advance pipeline pointer, do not re-hit APIs.
        # Exception: NECO/portal HTML that never chased "Additional Documents".
        cap0 = raw0.get("doc_capture") if isinstance(raw0.get("doc_capture"), dict) else {}
        cap_status = str(cap0.get("status") or "")
        if cap_status in _DOC_CAPTURE_TERMINAL:
            from m3.research.external_portal import portal_html_missing_additional_docs

            if portal_html_missing_additional_docs(cap0):
                links = cap0.get("external_attachment_links") or []
                _release_db_txn_before_io(db)
                portal_res = apply_external_portal_evidence(opp, links if links else None)
                raw_after = _raw(opp)
                dc_after = (
                    raw_after.get("doc_capture")
                    if isinstance(raw_after.get("doc_capture"), dict)
                    else {}
                )
                from m3.research.external_portal import PORTAL_ATTACH_PASS as _PAP

                # apply_external_portal_evidence already stamps PORTAL_ATTACH_PASS;
                # keep explicit for reopen path safety.
                dc_after["portal_addl_docs_pass"] = str(
                    dc_after.get("portal_addl_docs_pass") or _PAP
                )
                raw_after["doc_capture"] = dc_after
                opp.raw_evidence = raw_after
                state = pipeline_state(opp)
                _mark_done(state, ACTION_DOC_CAPTURE)
                if int(dc_after.get("downloaded_count") or 0) > 0:
                    _mark_done(state, ACTION_PACKAGE)
                state["next_action"] = decide_next_action(opp)
                save_pipeline_state(opp, state)
                try:
                    flag_modified(opp, "raw_evidence")
                except Exception:
                    pass
                db.add(opp)
                db.commit()
                return {
                    "ok": True,
                    "opportunity_id": opp_id,
                    "advanced_steps": 1,
                    "skipped": None,
                    "doc_status": dc_after.get("status"),
                    "downloaded_count": int(dc_after.get("downloaded_count") or 0),
                    "portal_additional_docs": True,
                    "status": portal_res.get("status"),
                    "next_action": state.get("next_action"),
                    "elapsed_sec": round(_time_mod.monotonic() - t0, 3),
                    "solicitation_number": getattr(opp, "solicitation_number", None),
                    "details": [
                        {
                            "action": ACTION_DOC_CAPTURE,
                            "status": dc_after.get("status"),
                            "downloaded_count": int(dc_after.get("downloaded_count") or 0),
                        }
                    ],
                }
            state = pipeline_state(opp)
            _mark_done(state, ACTION_DOC_CAPTURE)
            if cap_status.startswith("researched") and not str(cap_status).endswith("no_attachments"):
                # Package pull already attempted inside doc_capture for these terminals.
                _mark_done(state, ACTION_PACKAGE)
            state["next_action"] = decide_next_action(opp)
            save_pipeline_state(opp, state)
            try:
                flag_modified(opp, "raw_evidence")
            except Exception:
                pass
            db.add(opp)
            db.commit()
            return {
                "ok": True,
                "opportunity_id": opp_id,
                "advanced_steps": 1,
                "skipped": "already_terminal_doc_capture",
                "doc_status": cap_status,
                "next_action": state.get("next_action"),
                "elapsed_sec": round(_time_mod.monotonic() - t0, 3),
                "solicitation_number": getattr(opp, "solicitation_number", None),
            }
        if stop_at_monotonic is not None and _time_mod.monotonic() >= float(stop_at_monotonic):
            return {
                "ok": True,
                "advanced": False,
                "skipped": "wall_clock",
                "opportunity_id": opp_id,
            }
        try:
            from m3.research import sam_budget as _sb

            _ceil = _sb.pdf_daily_budget()
            _remain = _sb.remaining_today(_sb.KIND_PDF, ceiling=_ceil)
            # PDF ceiling blocks SAM file downloads only — never free portal/HTML.
            # Soft-cap ignore (midnight burn) still allows sam_files via can_spend;
            # when soft-ignore is off and remain=0, skip so drain does not hang.
            if (
                (not _sb.pdf_soft_cap_ignored())
                and _remain <= 0
                and not _is_portal_link_row(raw0)
            ):
                return {
                    "ok": True,
                    "advanced": False,
                    "skipped": "unkeyed_attachment_cap",
                    "pdf_remaining": _remain,
                    "pdf_ceiling": _ceil,
                    "opportunity_id": opp_id,
                    "note": "operational_cap_not_gsa_keyed_quota",
                }
        except Exception:
            pass
        # Drop the pre-check session before network steps — holding it open doubled
        # pool usage and left dozens of idle-in-transaction backends during HTTP.
        sol_cached = str(getattr(opp, "solicitation_number", None) or opp_id)[:64]
        try:
            db.close()
        except Exception:
            pass
        db = None  # type: ignore[assignment]
        with _doc_api_semaphore():
            # At most one capture + one package pull per opp in this worker.
            steps = max(1, min(2, int(max_steps)))
            from m3.research.drain_watchdog import (
                STEP_TIMEOUT_DOC_SEC,
                beat as _wd_beat,
                run_with_timeout,
            )

            last_next_action = None
            for fn in (_step_doc_capture, _step_package)[:steps]:
                if stop_at_monotonic is not None and _time_mod.monotonic() >= float(
                    stop_at_monotonic
                ):
                    break
                step_t0 = _time_mod.monotonic()
                sol_label = sol_cached
                _wd_beat("doc_step", f"{fn.__name__}:{sol_label}")
                step_fn = fn
                captured_oid = opp_id

                def _doc_step() -> dict[str, Any]:
                    from m3.db import SessionLocal as _SL
                    from sqlalchemy.orm.attributes import flag_modified as _fm

                    sdb = _SL()
                    try:
                        try:
                            oid2 = UUID(str(captured_oid))
                        except Exception:
                            oid2 = captured_oid  # type: ignore[assignment]
                        o2 = sdb.get(Opportunity, oid2)
                        if o2 is None:
                            return {"ok": False, "error": "missing_opp"}
                        # End the SELECT txn before long HTTP inside step_fn.
                        _release_db_txn_before_io(sdb)
                        res = dict(step_fn(sdb, o2) or {})
                        state = pipeline_state(o2)
                        action_name = str(res.get("action") or "")
                        if res.get("queued"):
                            if action_name == ACTION_DOC_CAPTURE:
                                state["outstanding"] = list(
                                    set(state.get("outstanding") or []) | {ACTION_DOC_CAPTURE}
                                )
                                state["next_action"] = ACTION_DOC_CAPTURE
                            save_pipeline_state(o2, state)
                        elif res.get("ok") or res.get("skipped"):
                            if action_name in {ACTION_DOC_CAPTURE, ACTION_PACKAGE}:
                                _mark_done(state, action_name)
                            elif step_fn is _step_doc_capture:
                                _mark_done(state, ACTION_DOC_CAPTURE)
                            elif step_fn is _step_package:
                                _mark_done(state, ACTION_PACKAGE)
                            state["next_action"] = decide_next_action(o2)
                            save_pipeline_state(o2, state)
                        try:
                            _fm(o2, "raw_evidence")
                        except Exception:
                            pass
                        sdb.add(o2)
                        sdb.commit()
                        res["next_action"] = state.get("next_action")
                        res["solicitation_number"] = getattr(o2, "solicitation_number", None)
                        return res
                    except Exception as exc:  # noqa: BLE001
                        try:
                            sdb.rollback()
                        except Exception:
                            pass
                        err = f"{type(exc).__name__}:{exc}"[:200]
                        skipped = None
                        low = err.lower()
                        if "operationalerror" in low or "ssl connection" in low or "pendingrollback" in low:
                            skipped = "db_conn"
                        return {
                            "ok": False,
                            "error": err,
                            "skipped": skipped,
                            "advanced_steps": 0,
                        }
                    finally:
                        try:
                            sdb.close()
                        except Exception:
                            pass

                _ok_step, out = run_with_timeout(
                    _doc_step,
                    timeout_sec=STEP_TIMEOUT_DOC_SEC,
                    label=f"{step_fn.__name__}:{sol_label}",
                )
                out = dict(out or {}) if isinstance(out, dict) else {"ok": False}
                out["elapsed_sec"] = round(_time_mod.monotonic() - step_t0, 3)
                details.append(out)
                if out.get("next_action"):
                    last_next_action = out.get("next_action")
                if not _ok_step or out.get("skipped") == "watchdog_step_timeout":
                    break
                if out.get("ok") or out.get("downloaded_count") or out.get("advanced"):
                    advanced += 1
                if out.get("queued"):
                    break
        return {
            "ok": True,
            "opportunity_id": opp_id,
            "advanced_steps": advanced,
            "details": details[:6],
            "elapsed_sec": round(_time_mod.monotonic() - t0, 3),
            "solicitation_number": sol_cached,
            "next_action": last_next_action,
        }
    except Exception as exc:  # noqa: BLE001
        if db is not None:
            try:
                db.rollback()
            except Exception:
                pass
        return {
            "ok": False,
            "opportunity_id": opp_id,
            "error": f"{type(exc).__name__}:{exc}"[:200],
            "advanced_steps": advanced,
            "elapsed_sec": round(_time_mod.monotonic() - t0, 3),
        }
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
        _release_doc_opp(opp_id)


def _is_portal_link_row(raw: dict[str, Any]) -> bool:
    """True when this opp is known link-only / external-portal (no SAM file pull)."""
    cap = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    pr = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
    if pr.get("external_portal_required") or pr.get("external_portal_only") or pr.get("link_only"):
        return True
    if cap.get("link_only") or cap.get("external_portal_only"):
        return True
    reason = str(cap.get("failure_reason") or cap.get("reason") or "")
    if reason in {
        "attachments_hosted_on_external_portal",
        "no_extractable_text",
        "type_link",
        "link_not_downloadable",
        "sam_or_portal_listed_no_downloadable_attachments",
    }:
        return True
    st = str(cap.get("status") or "")
    if "external_portal" in st:
        return True
    return False


def _known_downloadable_sam_files(
    opp: Opportunity | None, raw: dict[str, Any]
) -> bool | None:
    """PDF-lane evidence check.

    True  = known downloadable SAM file(s) still owed
    False = known link-only / no files (must not spend PDF)
    None  = not inventoried yet (list is free; do not guess with PDF)
    """
    if _is_portal_link_row(raw):
        return False
    cap = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
    pr = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
    for blob in (cap, pr):
        try:
            pending_n = int(blob.get("pending_file_count") or blob.get("pending_files_count") or 0)
        except Exception:
            pending_n = 0
        if pending_n > 0 or blob.get("has_pending_files"):
            return True
        files = blob.get("pending_files") or blob.get("files") or blob.get("downloadable_files")
        if isinstance(files, list) and files:
            return True
        if blob.get("link_only"):
            return False
    # On-disk public resource listing (free) — authoritative when present.
    try:
        from m3.research.sam_documents import cached_resource_inventory

        notice_id = _notice_id_from_opp(opp) if opp is not None else None
        if notice_id:
            inv = cached_resource_inventory(str(notice_id))
            if isinstance(inv, dict) and inv.get("ok"):
                if inv.get("link_only") or (
                    not (inv.get("files") or inv.get("pending_files"))
                    and inv.get("external_links")
                ):
                    return False
                if inv.get("has_pending_files") or inv.get("pending_files") or inv.get("files"):
                    return True
                # Listed successfully with neither files nor links.
                return False
    except Exception:
        pass
    return None


def _sam_files_lane_eligible(opp: Opportunity, raw: dict[str, Any]) -> bool:
    """Owner rule: PDF credits only for known downloadable files — never links."""
    evidence = _known_downloadable_sam_files(opp, raw)
    return evidence is True


def run_parallel_doc_capture_batch(
    *,
    limit: int = 60,
    max_workers: int | None = None,
    max_steps_per_opp: int = 3,
    stop_at_monotonic: float | None = None,
    lane: str = "sam_files",
) -> dict[str, Any]:
    """Retrieve/extract documents for many opps concurrently (same advance_one path).

    ``lane``:
      - ``sam_files``: never-tried + downloadable backlog only (burns PDF credits)
      - ``portal_links``: known link-only / external portal rows (free HTML path)
      - ``all``: legacy mixed queue (avoid — links starve downloads)

    Uses isolated DB sessions per worker. Does not raise budgets, does not call
    OpenAI, and skips opportunities already busy or in-flight. Works for both
    four-phase and legacy because both enter via ``advance_one``.
    """
    from m3.db import SessionLocal

    lane_key = str(lane or "sam_files").strip().lower()
    if lane_key not in {"sam_files", "portal_links", "all"}:
        lane_key = "sam_files"
    if lane_key == "sam_files":
        workers = sam_files_worker_count(max_workers)
    else:
        workers = (
            doc_capture_worker_count()
            if max_workers is None
            else max(1, min(256, int(max_workers)))
        )
        # Portal lane is free HTTP — keep a solid parallel pool even if PDF workers are huge.
        if lane_key == "portal_links" and max_workers is None:
            workers = max(16, min(96, workers))
    db = SessionLocal()
    pending_rows: list[Opportunity] = []
    fallback_rows: list[Opportunity] = []
    portal_addl_rows: list[Opportunity] = []
    member_ids: set[str] = set()
    cohort_full = False
    try:
        from m3.research.funnel_cohort import (
            funnel_capacity as _funnel_cap,
            funnel_member_id_set,
            is_funnel_member,
        )

        member_ids = funnel_member_id_set(db, limit=max(200, int(_funnel_cap()) * 2))
        cohort_full = len(member_ids) >= int(_funnel_cap())
    except Exception:
        member_ids = set()
        cohort_full = False
    try:
        # Prefer true retrieval backlog over terminal rows that still show
        # next_action=doc_capture (those used to monopolize deadline-ordered slots).
        _pending_q = (
            db.query(Opportunity)
            .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
            .filter(
                Opportunity.raw_evidence.contains(
                    {"doc_capture": {"status": "queued_retrieval_pending"}}
                )
            )
        )
        if lane_key == "sam_files":
            _pending_q = _pending_q.filter(
                and_(
                    ~Opportunity.raw_evidence.contains(
                        {"package_retrieval": {"external_portal_required": True}}
                    ),
                    ~Opportunity.raw_evidence.contains(
                        {"package_retrieval": {"external_portal_only": True}}
                    ),
                    ~Opportunity.raw_evidence.contains(
                        {
                            "doc_capture": {
                                "failure_reason": "attachments_hosted_on_external_portal"
                            }
                        }
                    ),
                )
            )
        pending_rows = (
            _pending_q.order_by(Opportunity.deadline_at.asc().nulls_last())
            .limit(max(1, int(limit)) * 3)
            .all()
        )
        # sam_files: soonest-deadline backlog is dominated by portal/link rows.
        # Exclude known portal markers in SQL and scan wide so never-tried
        # downloadable attachments still get PDF credits (owner A+B).
        _fb_mult = 40 if lane_key == "sam_files" else 2
        _fb_q = db.query(Opportunity).filter(
            Opportunity.status.in_(["saved", "pursuing", "researching"])
        ).filter(
            or_(
                Opportunity.raw_evidence.contains(
                    {"auto_pipeline": {"next_action": ACTION_DOC_CAPTURE}}
                ),
                Opportunity.raw_evidence.contains(
                    {"auto_pipeline": {"next_action": ACTION_PACKAGE}}
                ),
            )
        )
        if lane_key == "sam_files":
            _fb_q = _fb_q.filter(
                and_(
                    ~Opportunity.raw_evidence.contains(
                        {"package_retrieval": {"external_portal_required": True}}
                    ),
                    ~Opportunity.raw_evidence.contains(
                        {"package_retrieval": {"external_portal_only": True}}
                    ),
                    ~Opportunity.raw_evidence.contains(
                        {
                            "doc_capture": {
                                "failure_reason": "attachments_hosted_on_external_portal"
                            }
                        }
                    ),
                )
            )
        fallback_rows = (
            _fb_q.order_by(Opportunity.deadline_at.asc().nulls_last())
            .limit(min(12000, max(1, int(limit)) * _fb_mult))
            .all()
        )
        # Older portal HTML-only terminals never chased on-page attachments —
        # pull them into the free portal lane even if next_action already moved on.
        if lane_key == "portal_links":
            from m3.research.external_portal import portal_html_missing_additional_docs

            # Pull all portal terminals lacking attachments pass v2 (HTML + legacy + failed).
            portal_addl_rows = []
            for st_key in (
                "researched_external_portal_html",
                "researched_external_portal",
                "external_portal_fetch_failed",
            ):
                portal_addl_rows.extend(
                    db.query(Opportunity)
                    .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
                    .filter(
                        Opportunity.raw_evidence.contains(
                            {"doc_capture": {"status": st_key}}
                        )
                    )
                    .order_by(Opportunity.deadline_at.asc().nulls_last())
                    .limit(max(1, int(limit)) * 3)
                    .all()
                )
            seen_ids: set[str] = set()
            filtered: list[Opportunity] = []
            for o in portal_addl_rows:
                oid = str(o.id)
                if oid in seen_ids:
                    continue
                seen_ids.add(oid)
                dc_o = _raw(o).get("doc_capture")
                if portal_html_missing_additional_docs(
                    dc_o if isinstance(dc_o, dict) else {}
                ):
                    filtered.append(o)
            portal_addl_rows = filtered

        def _doc_rank(o: Opportunity) -> tuple:
            raw = _raw(o)
            # Fix C: blocked/terminal doc statuses sort last (isolated from capacity).
            blocked_rank = 1 if _doc_status_blocks_active_capacity(raw) else 0
            # Active funnel members first — do not churn a fresh 144 each cycle.
            try:
                member_rank = 0 if (
                    str(o.id) in member_ids or is_funnel_member(o)
                ) else 1
            except Exception:
                member_rank = 1
            # Hist unit $ waiting on current qty — pull these docs first.
            hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
            sdp = raw.get("sam_doc_priority") if isinstance(raw.get("sam_doc_priority"), dict) else {}
            hist_docs = 0 if (
                sdp.get("reason") == "hist_unit_price_needs_current_qty"
                or (
                    int(hist.get("usable_unit_prices") or 0) > 0
                    and o.estimated_value_min is None
                )
            ) else 1
            high = 0 if raw.get("high_value_priority") else 1
            vr = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
            try:
                if vr.get("amount") is not None and float(vr.get("amount")) >= 100_000:
                    high = 0
            except Exception:
                pass
            try:
                if high == 1 and o.estimated_value_min is not None and float(o.estimated_value_min) >= 100_000:
                    high = 0
            except Exception:
                pass
            if high == 1 and hist_docs == 0:
                try:
                    unit = float(
                        (hist.get("pricing_profile") or {}).get("representative_unit_price") or 0
                    )
                    if unit >= 10_000:
                        high = 0
                except Exception:
                    pass
            cap = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
            pr = (
                raw.get("package_retrieval")
                if isinstance(raw.get("package_retrieval"), dict)
                else {}
            )
            st = str(cap.get("status") or "")
            portal = _is_portal_link_row(raw)
            # Never-tried rows first on SAM lane; portal lane ranks portal queued first.
            from m3.research.external_portal import portal_html_missing_additional_docs as _needs_addl

            needs_addl = _needs_addl(cap)
            if lane_key == "portal_links":
                if needs_addl:
                    attempt_rank = 0  # chase Additional Documents first
                elif portal:
                    attempt_rank = 1
                else:
                    attempt_rank = 2
            elif not st:
                attempt_rank = 0
            elif portal:
                attempt_rank = 9  # SAM lane: bury known link-only
            elif st == "queued_retrieval_pending":
                attempt_rank = 1
            else:
                attempt_rank = 2
            # Unknown value must NOT sink below known low values for doc work.
            dl = getattr(o, "deadline_at", None)
            if dl is not None:
                if dl.tzinfo is None:
                    dl = dl.replace(tzinfo=timezone.utc)
                dl_rank = (dl - datetime.now(timezone.utc)).total_seconds()
            else:
                dl_rank = 1e12
            # SAM PDF lane (owner): attempt class → soonest deadline → soft boosts.
            # Funnel/high-value must not leapfrog nearer closes for paid SAM credits.
            # Portal lane keeps member/hist ahead of deadline (free HTML).
            if lane_key == "sam_files":
                return (blocked_rank, attempt_rank, dl_rank, hist_docs, high, member_rank)
            return (blocked_rank, member_rank, hist_docs, attempt_rank, high, dl_rank)

        def _take(rows: list[Opportunity], *, allow_terminal: bool, budget: int) -> list[str]:
            out: list[str] = []
            terminal_n = 0
            for opp in sorted(rows, key=_doc_rank):
                if len(out) >= budget:
                    break
                # Fix C: never spend active doc capacity on blocked/terminal isolates.
                if _doc_status_blocks_active_capacity(_raw(opp)):
                    continue
                req = (opp.requirement_class or "").lower()
                if req in {"services", "service", "construction"}:
                    continue
                from m3.research.disposition import title_screen_allows_paid

                if not title_screen_allows_paid(_raw(opp)):
                    # Cheap title/sheet screen first — no PDF/portal burn on
                    # unscreened, rejected, or hold seats.
                    continue
                # Owner 2026-12-07: SAM PDF + free portal doc lanes must burn the
                # daily allotment across the product backlog (soonest deadline),
                # not stall when the 500-seat Worth funnel is full. Cohort still
                # gates OpenAI / deep research — not attachment capture.
                if cohort_full and lane_key not in {"sam_files", "portal_links"}:
                    try:
                        if str(opp.id) not in member_ids and not is_funnel_member(opp):
                            continue
                    except Exception:
                        continue
                raw_o = _raw(opp)
                cap = raw_o.get("doc_capture") if isinstance(raw_o.get("doc_capture"), dict) else {}
                st = str((cap or {}).get("status") or "")
                portal = _is_portal_link_row(raw_o)
                if lane_key == "sam_files":
                    # Hard rule: PDF allotment only for known downloadable files.
                    # Link-only / unlisted rows go portal lane or free list — never PDF.
                    if portal or not _sam_files_lane_eligible(opp, raw_o):
                        continue
                if lane_key == "portal_links" and not portal:
                    # Portal lane only clears known link-only / external-portal rows.
                    if st not in {"queued_retrieval_pending"} and "external_portal" not in st:
                        continue
                    if not portal:
                        continue
                from m3.research.external_portal import (
                    portal_html_missing_additional_docs as _needs_addl2,
                )

                needs_addl2 = _needs_addl2(cap)
                if st in _DOC_CAPTURE_TERMINAL:
                    # Always allow NECO HTML that still owes Additional Documents.
                    if needs_addl2 and lane_key == "portal_links":
                        pass
                    elif not allow_terminal:
                        continue
                    else:
                        terminal_n += 1
                        if terminal_n > max(3, workers // 2):
                            continue
                try:
                    from m3.research import sam_budget as _sb

                    if (
                        lane_key != "portal_links"
                        and st == "queued_retrieval_pending"
                        and (not _sb.pdf_soft_cap_ignored())
                        and _sb.remaining_today(_sb.KIND_PDF, ceiling=_sb.pdf_daily_budget()) <= 0
                    ):
                        # Skip this row; do not abort the whole pending batch.
                        continue
                except Exception:
                    pass
                # Prefer rows that are not already known portal/empty terminals.
                # Never-tried (empty status) must still get SAM PDF attempts — do not
                # treat missing package bytes as "already finished empty."
                if (
                    lane_key != "portal_links"
                    and st
                    and _no_analyzable_local_package(raw_o)
                    and not allow_terminal
                ):
                    continue
                out.append(str(opp.id))
            return out

        # Strict priority: real retrieval backlog first. Terminal clearers only fill remainder.
        # (A joint sort previously let early-deadline terminals starve pending downloads.)
        # Portal lane: Additional-Documents debt first (free), then queued, then other terminals.
        # SAM files lane (owner 2026-12-07): never pad with already-terminal rows while
        # PDF credits remain — that wasted the nightly burn on "already_terminal" skips
        # while thousands of never-tried solicitations still needed attachments.
        ids: list[str] = []
        if lane_key == "portal_links" and portal_addl_rows:
            ids = _take(
                list(portal_addl_rows),
                allow_terminal=True,
                budget=max(1, int(limit)),
            )
        if len(ids) < max(1, int(limit)):
            seen = set(ids)
            ids.extend(
                _take(
                    [o for o in pending_rows if str(o.id) not in seen],
                    allow_terminal=False,
                    budget=max(1, int(limit)) - len(ids),
                )
            )
        if len(ids) < max(1, int(limit)):
            seen = set(ids)
            # sam_files: only never-finished retrieval work. portal_links may clear terminals.
            extra = _take(
                [o for o in fallback_rows if str(o.id) not in seen],
                allow_terminal=(lane_key == "portal_links"),
                budget=max(1, int(limit)) - len(ids),
            )
            ids.extend(extra)
        # Advanced-queue capacity must NOT block inventored PDF downloads.
        # Owner: burn remaining PDF credits on known file seats tonight; deep
        # OpenAI admits stay capacity-gated elsewhere. Prefer in-flight first,
        # then take ready queued_retrieval rows without waiting for free slots.
        if lane_key == "sam_files" and ids:
            try:
                from m3.research import advanced_queue as _aq

                ids = _aq.prefer_in_flight_first(db, ids)
                kept: list[str] = []
                deferred = 0
                soft_admitted = 0
                for oid in ids:
                    opp_q = db.get(Opportunity, UUID(oid))
                    if opp_q is None:
                        continue
                    raw_q = _raw(opp_q)
                    cap_q = (
                        raw_q.get("doc_capture")
                        if isinstance(raw_q.get("doc_capture"), dict)
                        else {}
                    )
                    ready_pdf = (
                        str(cap_q.get("status") or "") == "queued_retrieval_pending"
                        and _sam_files_lane_eligible(opp_q, raw_q)
                    )
                    if _aq.is_in_flight(opp_q):
                        kept.append(oid)
                        continue
                    if ready_pdf:
                        # Never drop inventored PDF work, and do not call
                        # admit_opportunity here — it scans the whole active table
                        # per seat and starved the PDF lane for hours.
                        soft_admitted += 1
                        kept.append(oid)
                        continue
                    adm = _aq.admit_opportunity(db, opp_q, reason="sam_pdf_doc_capture")
                    if adm.get("ok"):
                        kept.append(oid)
                    else:
                        deferred += 1
                try:
                    db.commit()
                except Exception:
                    db.rollback()
                if deferred or soft_admitted:
                    print(
                        f"sam_files_queue kept={len(kept)} deferred={deferred} "
                        f"ready_pdf_without_slot={soft_admitted}",
                        flush=True,
                    )
                ids = kept
            except Exception:
                pass
    finally:
        db.close()

    if not ids:
        print(
            f"parallel_doc_capture lane={lane_key} workers={workers} candidates=0 "
            f"advanced_steps=0 pending_query={len(pending_rows)} "
            f"fallback_query={len(fallback_rows)} (no selectable backlog)",
            flush=True,
        )
        return {
            "ok": True,
            "lane": lane_key,
            "workers": workers,
            "candidates": 0,
            "advanced_steps": 0,
            "files_downloaded": 0,
            "portal_or_empty_terminals": 0,
            "results": [],
        }

    def _one(oid: str) -> dict[str, Any]:
        return _advance_doc_opp_isolated(
            oid,
            max_steps=max_steps_per_opp,
            stop_at_monotonic=stop_at_monotonic,
        )

    # Failures on one opp must not cancel the whole doc batch — wrap per item.
    # Bind each worker to the current drain generation so stall recovery can
    # invalidate abandoned threads without killing sibling workers until then.
    _drain_gen = None
    try:
        from m3.research.drain_watchdog import current_generation

        _drain_gen = current_generation()
    except Exception:
        _drain_gen = None

    def _one_safe(oid: str) -> dict[str, Any]:
        try:
            from m3.research.drain_watchdog import bind_drain_generation

            bind_drain_generation(_drain_gen)
        except Exception:
            pass
        try:
            return _one(oid)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "opportunity_id": oid,
                "error": f"{type(exc).__name__}:{exc}"[:200],
                "advanced_steps": 0,
            }
        finally:
            try:
                from m3.research.drain_watchdog import bind_drain_generation as _unbind

                _unbind(None)
            except Exception:
                pass

    started = _time_mod.monotonic()
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
    from concurrent.futures import as_completed

    results: list[dict[str, Any]] = []
    # Doc lanes burn daily PDF / free portal allotments across the backlog.
    # Funnel capacity still caps research/OpenAI waves — not attachment capture.
    if lane_key in {"sam_files", "portal_links"}:
        _batch_cap = max(1, int(limit))
    else:
        try:
            from m3.research.funnel_cohort import funnel_capacity as _fcap

            _batch_cap = int(_fcap())
        except Exception:
            _batch_cap = workers * 6
    ids = ids[: max(1, min(len(ids), _batch_cap))]
    pool = ThreadPoolExecutor(max_workers=workers)
    futs = {pool.submit(_one_safe, oid): oid for oid in ids}
    try:
        remain = None
        if stop_at_monotonic is not None:
            remain = max(1.0, float(stop_at_monotonic) - _time_mod.monotonic())
        try:
            for fut in as_completed(futs, timeout=remain):
                if stop_at_monotonic is not None and _time_mod.monotonic() >= float(
                    stop_at_monotonic
                ):
                    break
                try:
                    results.append(fut.result(timeout=0.1))
                except Exception as exc:  # noqa: BLE001
                    results.append(
                        {
                            "ok": False,
                            "opportunity_id": futs[fut],
                            "error": f"{type(exc).__name__}:{exc}"[:160],
                            "advanced_steps": 0,
                        }
                    )
        except FuturesTimeout:
            pass
    finally:
        # Critical: do not block drain exit waiting on leftover PDF threads.
        pool.shutdown(wait=False, cancel_futures=True)
    advanced = sum(int(r.get("advanced_steps") or 0) for r in results)
    files_downloaded = 0
    portal_or_empty = 0
    skip_counts: dict[str, int] = {}
    for r in results:
        sk = str(r.get("skipped") or "")
        if not sk:
            err = str(r.get("error") or "")
            low = err.lower()
            if "operationalerror" in low or "ssl connection" in low or "pendingrollback" in low:
                sk = "db_conn"
            elif err:
                sk = "error"
            else:
                sk = "ok"
        # Nested step details may carry db_conn when the outer wrapper looked ok.
        if sk == "ok":
            for d in r.get("details") or []:
                if isinstance(d, dict) and d.get("skipped") in {"db_conn", "watchdog_step_timeout"}:
                    sk = "db_conn" if d.get("skipped") == "db_conn" else "step_timeout"
                    break
                if isinstance(d, dict) and d.get("error") and not d.get("ok"):
                    el = str(d.get("error") or "").lower()
                    if "operationalerror" in el or "ssl connection" in el:
                        sk = "db_conn"
                        break
        skip_counts[sk] = int(skip_counts.get(sk) or 0) + 1
        for d in r.get("details") or []:
            if not isinstance(d, dict):
                continue
            files_downloaded += int(d.get("downloaded_count") or 0)
            st = str(d.get("status") or "")
            if "external_portal" in st or "no_attachments" in st:
                portal_or_empty += 1
        if r.get("skipped") == "already_terminal_doc_capture":
            st2 = str(r.get("doc_status") or "")
            if "external_portal" in st2 or "no_attachments" in st2:
                portal_or_empty += 1
    try:
        from m3.research import sam_budget as _sb_log

        _pdf_rem = _sb_log.remaining_today(
            _sb_log.KIND_PDF, ceiling=_sb_log.pdf_daily_budget()
        )
        _pdf_ceil = _sb_log.pdf_daily_budget()
    except Exception:
        _pdf_rem, _pdf_ceil = None, None
    print(
        f"parallel_doc_capture lane={lane_key} workers={workers} candidates={len(ids)} "
        f"advanced_steps={advanced} files_downloaded={files_downloaded} "
        f"portal_or_empty={portal_or_empty} skips={skip_counts} "
        f"cohort_full={cohort_full} members={len(member_ids)} "
        f"pdf_remain={_pdf_rem}/{_pdf_ceil} "
        f"elapsed={_time_mod.monotonic() - started:.1f}s",
        flush=True,
    )
    return {
        "ok": True,
        "lane": lane_key,
        "workers": workers,
        "candidates": len(ids),
        "completed": len(results),
        "advanced_steps": advanced,
        "files_downloaded": files_downloaded,
        "portal_or_empty_terminals": portal_or_empty,
        "skips": skip_counts,
        "cohort_full": cohort_full,
        "funnel_members": len(member_ids),
        "elapsed_sec": round(_time_mod.monotonic() - started, 2),
        "results": [
            {
                "opportunity_id": r.get("opportunity_id"),
                "sol": r.get("solicitation_number"),
                "advanced_steps": r.get("advanced_steps"),
                "ok": r.get("ok"),
                "skipped": r.get("skipped"),
                "error": r.get("error"),
                "doc_status": r.get("doc_status"),
                "next_action": r.get("next_action"),
            }
            for r in results[:40]
        ],
    }


def stamp_doc_capture_from_inventory(
    opp: Opportunity, inv: dict[str, Any], *, commit: bool = False
) -> dict[str, Any]:
    """Persist free list classification onto doc_capture (no PDF, no portal HTML yet)."""
    raw = _raw(opp)
    cap = dict(raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {})
    st = str(cap.get("status") or "")
    links = [
        l
        for l in (inv.get("external_links") or [])
        if isinstance(l, dict) and str(l.get("url") or "").startswith("http")
    ]
    kind = "empty"
    listed_files = inv.get("pending_files") or inv.get("files") or []
    listed_n = len(listed_files) if isinstance(listed_files, list) else 0
    try:
        already_dl = int(cap.get("downloaded_count") or 0)
    except Exception:
        already_dl = 0
    if inv.get("has_pending_files") or listed_files:
        # Do not re-stick pending after a successful download of the listed set.
        if already_dl > 0 and listed_n > 0 and already_dl >= listed_n and st.startswith("researched"):
            cap["has_pending_files"] = False
            cap["pending_file_count"] = 0
        else:
            cap["has_pending_files"] = True
            cap["pending_file_count"] = listed_n
        cap["link_only"] = False
        cap["no_downloadable_files"] = False
        if not st:
            cap["status"] = "queued_retrieval_pending"
        kind = "files"
    elif inv.get("link_only") or links:
        cap["link_only"] = True
        cap["has_pending_files"] = False
        cap["pending_file_count"] = 0
        cap["no_downloadable_files"] = False
        cap["external_portal_only"] = True
        # Do NOT mark researched_external_portal — portal lane still owes HTML.
        if links:
            cap["external_attachment_links"] = links
            raw["external_attachment_links"] = links
        if not st:
            cap["failure_reason"] = "attachments_hosted_on_external_portal"
        kind = "links"
    else:
        cap["has_pending_files"] = False
        cap["pending_file_count"] = 0
        cap["link_only"] = False
        # Explicit empty tag so accounting never treats these as "unclassified".
        cap["no_downloadable_files"] = True
        if not st:
            cap["status"] = "researched_no_attachments"
            cap["failure_reason"] = "sam_or_portal_listed_no_downloadable_attachments"
        kind = "empty"
    cap["resource_class"] = kind  # files | links | empty — mandatory accounting stamp
    cap["classified_at"] = _utc()
    cap["classified_from_cache"] = bool(inv.get("from_cache"))
    raw["doc_capture"] = cap
    opp.raw_evidence = raw
    try:
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return {"kind": kind, "pending_file_count": cap.get("pending_file_count"), "links": len(links)}


def accounting_doc_capture_snapshot(db: Any | None = None) -> dict[str, Any]:
    """Owner accounting: every open opp must land in exactly one resource bucket."""
    from sqlalchemy import text as _sql_text

    owns = db is None
    if owns:
        from m3.db import SessionLocal

        db = SessionLocal()
    try:
        row = db.execute(
            _sql_text(
                """
                select
                  count(*) filter (where deadline_at > now()) as open_total,
                  count(*) filter (
                    where deadline_at > now()
                      and coalesce(raw_evidence->'doc_capture'->>'resource_class','') = 'files'
                  ) as resource_files,
                  count(*) filter (
                    where deadline_at > now()
                      and coalesce(raw_evidence->'doc_capture'->>'resource_class','') = 'links'
                  ) as resource_links,
                  count(*) filter (
                    where deadline_at > now()
                      and coalesce(raw_evidence->'doc_capture'->>'resource_class','') = 'empty'
                  ) as resource_empty,
                  count(*) filter (
                    where deadline_at > now()
                      and coalesce(raw_evidence->'doc_capture'->>'link_only','') in ('true','1')
                  ) as link_only,
                  count(*) filter (
                    where deadline_at > now()
                      and coalesce(raw_evidence->'doc_capture'->>'has_pending_files','') in ('true','1')
                  ) as has_files,
                  count(*) filter (
                    where deadline_at > now()
                      and coalesce(raw_evidence->'doc_capture'->>'classified_at','') <> ''
                  ) as classified,
                  count(*) filter (
                    where deadline_at > now()
                      and coalesce(status,'') in ('saved','pursuing','researching')
                      and coalesce(raw_evidence->'doc_capture'->>'classified_at','') = ''
                      and coalesce(raw_evidence->'doc_capture'->>'link_only','') not in ('true','1')
                      and coalesce(raw_evidence->'doc_capture'->>'has_pending_files','') not in ('true','1')
                  ) as never_classified,
                  count(*) filter (
                    where deadline_at > now()
                      and coalesce(raw_evidence->'doc_capture'->>'classified_at','') <> ''
                      and coalesce(raw_evidence->'doc_capture'->>'resource_class','') = ''
                      and coalesce(raw_evidence->'doc_capture'->>'link_only','') not in ('true','1')
                      and coalesce(raw_evidence->'doc_capture'->>'has_pending_files','') not in ('true','1')
                  ) as classified_limbo
                from opportunities
                """
            )
        ).mappings().one()
        out = dict(row)
        out["accounted"] = int(out.get("resource_files") or 0) + int(
            out.get("resource_links") or 0
        ) + int(out.get("resource_empty") or 0)
        # Legacy flags still count toward accounted until resource_class backfill finishes.
        out["legacy_tagged"] = int(out.get("link_only") or 0) + int(out.get("has_files") or 0)
        return out
    finally:
        if owns:
            db.close()


def retag_classified_limbo_batch(*, limit: int = 500) -> dict[str, Any]:
    """Locally stamp resource_class on classified rows stuck with both lane flags false.

    No network — uses existing doc_capture status / evidence so empty limbo is
    accounted for immediately; inventory re-classify still runs for unknowns.
    """
    from m3.db import SessionLocal
    from sqlalchemy import text as _sql_text
    from sqlalchemy.orm.attributes import flag_modified

    db = SessionLocal()
    stamped = {"empty": 0, "files": 0, "links": 0, "skipped": 0}
    ids: list[str] = []
    try:
        rows = db.execute(
            _sql_text(
                """
                select id::text
                from opportunities
                where deadline_at > now()
                  and coalesce(raw_evidence->'doc_capture'->>'classified_at','') <> ''
                  and coalesce(raw_evidence->'doc_capture'->>'resource_class','') = ''
                  and coalesce(raw_evidence->'doc_capture'->>'link_only','') not in ('true','1')
                  and coalesce(raw_evidence->'doc_capture'->>'has_pending_files','') not in ('true','1')
                order by deadline_at asc nulls last
                limit :lim
                """
            ),
            {"lim": max(1, int(limit))},
        ).fetchall()
        ids = [str(r[0]) for r in rows if r and r[0]]
        for oid in ids:
            opp = db.get(Opportunity, UUID(oid))
            if opp is None:
                stamped["skipped"] += 1
                continue
            raw = _raw(opp)
            cap = dict(raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {})
            st = str(cap.get("status") or "")
            if st == "queued_retrieval_pending" or cap.get("pending_file_count"):
                cap["has_pending_files"] = True
                cap["link_only"] = False
                cap["no_downloadable_files"] = False
                cap["resource_class"] = "files"
                stamped["files"] += 1
            elif (
                cap.get("external_portal_only")
                or cap.get("external_attachment_links")
                or st.startswith("researched_external_portal")
            ):
                cap["link_only"] = True
                cap["has_pending_files"] = False
                cap["no_downloadable_files"] = False
                cap["resource_class"] = "links"
                stamped["links"] += 1
            else:
                cap["link_only"] = False
                cap["has_pending_files"] = False
                cap["no_downloadable_files"] = True
                cap["resource_class"] = "empty"
                if not st:
                    cap["status"] = "researched_no_attachments"
                stamped["empty"] += 1
            cap["retagged_at"] = _utc()
            raw["doc_capture"] = cap
            opp.raw_evidence = raw
            try:
                flag_modified(opp, "raw_evidence")
            except Exception:
                pass
            db.add(opp)
        db.commit()
    except Exception as exc:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:
            pass
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200], **stamped}
    finally:
        db.close()
    print(
        f"retag_classified_limbo empty={stamped['empty']} files={stamped['files']} "
        f"links={stamped['links']} skipped={stamped['skipped']}",
        flush=True,
    )
    return {"ok": True, "candidates": len(ids), **stamped}


_heal_blob_cursor: dict[str, Any] = {"after_id": None}


def heal_package_blob_paths_batch(*, limit: int = 400) -> dict[str, Any]:
    """Re-point package docs at bytes that exist on this volume.

    Rows written by another host (Windows laptop paths, ``\\data\\...``) or
    stamped ``missing_blob`` while the content-hash blob is present make dual
    see an empty package and loop. Only rewrites a path when the file exists;
    never clears a path.
    """
    from pathlib import Path

    from m3.db import SessionLocal
    from m3.models import PackageDocument
    from m3.research.package import _resolve_doc_storage_path, content_store_root

    db = SessionLocal()
    out = {"scanned": 0, "healed": 0, "restored_missing": 0}
    try:
        q = db.query(PackageDocument).filter(
            or_(
                and_(
                    PackageDocument.storage_path.isnot(None),
                    ~PackageDocument.storage_path.like("/data/%"),
                ),
                and_(
                    PackageDocument.download_status == "missing_blob",
                    PackageDocument.content_hash.isnot(None),
                ),
            )
        )
        # Unfixable rows stay matched forever; page past them so the rest get a turn.
        after_id = _heal_blob_cursor.get("after_id")
        if after_id is not None:
            q = q.filter(PackageDocument.id > after_id)
        docs = q.order_by(PackageDocument.id).limit(max(1, int(limit))).all()
        _heal_blob_cursor["after_id"] = docs[-1].id if len(docs) >= max(1, int(limit)) else None
        root = content_store_root()
        for d in docs:
            out["scanned"] += 1
            resolved = _resolve_doc_storage_path(d.storage_path)
            if resolved is None and d.content_hash:
                ch = str(d.content_hash)
                sub = root / ch[:2] / ch[2:4]
                for cand in (sub / ch, *(sub.glob(f"{ch}.*") if sub.is_dir() else ())):
                    if Path(cand).is_file():
                        resolved = Path(cand)
                        break
            if resolved is None or not resolved.is_file():
                continue
            new_path = resolved.as_posix()
            if d.storage_path != new_path:
                d.storage_path = new_path
                out["healed"] += 1
            if (d.download_status or "") == "missing_blob":
                d.download_status = "downloaded"
                out["restored_missing"] += 1
            db.add(d)
        db.commit()
    except Exception as exc:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:
            pass
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200], **out}
    finally:
        db.close()
    return {"ok": True, **out}


def apply_worth_for_ready_batch(*, limit: int = 150) -> dict[str, Any]:
    """Stamp Worth on rows whose gate already passes but were never flagged.

    Dual + value can finish on a path that never re-runs the gate (idle ladder,
    four-phase return). ``apply_worth_reviewing_flag`` keeps every hard stop
    (owner hold, value_unknown, unverified historical bench).
    """
    from m3.db import SessionLocal
    from sqlalchemy import text as _sql_text
    from sqlalchemy.orm.attributes import flag_modified

    db = SessionLocal()
    out = {"candidates": 0, "promoted": 0, "ids": []}
    try:
        rows = db.execute(
            _sql_text(
                """
                select id::text
                from opportunities
                where status in ('saved','pursuing','researching')
                  and deadline_at > now()
                  and coalesce((raw_evidence->>'worth_reviewing_commercial')::boolean, false) = false
                  and coalesce(raw_evidence->'owner_worth_hold'->>'reason', '') = ''
                  and coalesce((raw_evidence->'dual_pass'->>'complete')::boolean, false) = true
                  and coalesce(raw_evidence->'value_research'->>'class', '') <> 'value_unknown'
                  and nullif(raw_evidence->'value_research'->>'amount', '') is not null
                order by deadline_at asc nulls last
                limit :lim
                """
            ),
            {"lim": max(1, int(limit))},
        ).fetchall()
        for (oid,) in rows:
            out["candidates"] += 1
            opp = db.get(Opportunity, UUID(oid))
            if opp is None or not evaluate_worth_reviewing(opp).get("worth_reviewing"):
                continue
            apply_worth_reviewing_flag(opp)
            flag_modified(opp, "raw_evidence")
            db.add(opp)
            db.commit()
            if _raw(opp).get("worth_reviewing_commercial"):
                out["promoted"] += 1
                out["ids"].append(oid)
    except Exception as exc:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:
            pass
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200], **out}
    finally:
        db.close()
    return {"ok": True, **out}


# One lookup = one product chunk (~$0.011). Still bounded by the OpenAI daily
# ceiling through reserve_budget.
WEB_PRICE_DAILY_LOOKUPS = 40
WEB_PRICE_LINES_PER_LOOKUP = 3
WEB_PRICE_RETRY_DAYS = 7
_WEB_PRICE_SCHEMA = (
    '{"items": [{"line": <int>, "unit_price": <number or null>, '
    '"source_url": "<https url of the page showing the price>", '
    '"product_match": "exact|equivalent|none", "evidence": "<short quote>"}]}'
)


def _web_price_prompt(opp: Opportunity, lines: list[dict[str, Any]]) -> str:
    """Product-only search: naming the solicitation sends search to bid mirrors."""
    rows = []
    for i, li in enumerate(lines):
        parts = [str(li.get("description") or "")[:300]]
        for key, label in (("manufacturer", "manufacturer"), ("mpn", "part/model"), ("nsn", "NSN"), ("specs", "specs")):
            if li.get(key):
                parts.append(f"{label}: {str(li.get(key))[:200]}")
        rows.append(f"{i}. " + " | ".join(parts))
    return (
        "Find the current publicly listed US price for each product below. Search by "
        "manufacturer and part/model number first, then by the exact product name and "
        "specs. Use manufacturer, distributor, retailer or GSA Advantage pages that show "
        "the price. Never use government bid, solicitation, contract-award or bid-alert "
        "websites (sam.gov, govtribe, highergov, samclerk, fedsift and similar) — their "
        "numbers are other purchases, not prices.\n\n"
        + "\n".join(rows)
        + "\n\nRules: only report a price you actually saw on a cited web page; give the "
        "unit price for one unit in USD; product_match=exact for the same model, "
        "equivalent for a directly comparable model, none if you found no price. Items "
        "that are documents, data, services or reports get unit_price null."
    )


# Solicitation / award mirrors: their numbers are other buys, not list prices.
_WEB_PRICE_NOT_LIST_SITES = re.compile(
    r"(?i)(^|\.)(sam\.gov|sam\.directory|fedsift\.app|govtribe\.com|highergov\.com|"
    r"retryvr\.com|govspend\.com|bidnetdirect\.com|usaspending\.gov|fpds\.gov|"
    r"dibbs\.bsm\.dla\.mil|govwin\.com|bidlink\.net|bidbanana\.com|samclerk\.com|"
    r"statnorth\.us|govendor\.app|specstream\.ai|mysetaside\.com|govconunited\.com|"
    r"govbidalerts\.org|proposalworkspace\.com|governmentcontracts\.us|youtube\.com|"
    r"opengovus\.com|bidprime\.com|findrfp\.com|govspend\.com|periscopeholdings\.com)$"
)

# A Worth blocker that pricing cannot fix: never spend a lookup on these rows.
_WEB_PRICE_HOPELESS_BLOCKERS = (
    "set_aside_eligibility", "idiq_not_pursued", "owner_worth_hold", "no_standalone",
    "deadline", "expired", "non_product", "service", "license", "out_of_scope",
    "construction", "janitorial", "perishable", "chemical", "known_disqualifying",
    "title_requirement_", "doc_requirement_non_product",
)


def _web_price_lines(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Distinct real product lines (no debris, shipping/CDRL, option or twin lines)."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for li in (raw.get("dual_pass") or {}).get("line_items") or []:
        if not isinstance(li, dict):
            continue
        desc = str(li.get("description") or "")
        if line_description_is_debris(desc) or _NON_PRODUCT_LINE_RE.search(desc) or _OPTION_LINE_RE.search(desc):
            continue
        key = str(li.get("mpn") or "").strip().lower() or re.sub(r"\W+", " ", desc.lower()).strip()[:60]
        if key in seen:
            continue
        seen.add(key)
        out.append(li)
    return out[:24]
_WEB_PRICE_GUESS_RE = re.compile(r"(?i)\b(typical|typically|based on|estimate[sd]?|approximately|~|range|ranging)\b|~")


def _url_key(url: str) -> str:
    return url.split("#", 1)[0].split("?", 1)[0].rstrip("/").lower()


def _accept_web_price_items(
    parsed: dict[str, Any] | None,
    lines: list[dict[str, Any]],
    cited_urls: set[str] | None,
) -> list[dict[str, Any]]:
    """Keep only prices quoted on a real seller/list page for the same product.

    ``cited_urls=None`` re-checks an already-kept response whose search sources
    were not captured; the price-in-evidence and site rules still apply.
    """
    from urllib.parse import urlparse

    cited = {_url_key(u) for u in (cited_urls or set())}
    matches: list[dict[str, Any]] = []
    for item in (parsed or {}).get("items") or []:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("line"))
            price = float(item.get("unit_price"))
        except (TypeError, ValueError):
            continue
        url = str(item.get("source_url") or "")
        evidence = str(item.get("evidence") or "")
        if not (0 <= idx < len(lines)) or not (0 < price < _ABSURD_UNIT_PRICE_USD):
            continue
        if str(item.get("product_match") or "") not in {"exact", "equivalent"}:
            continue
        host = (urlparse(url).hostname or "").lower()
        if not url.startswith("http") or not host or _WEB_PRICE_NOT_LIST_SITES.search(host):
            continue
        if cited_urls is not None and _url_key(url) not in cited:
            continue
        if _WEB_PRICE_GUESS_RE.search(evidence):
            continue
        digits = re.sub(r"[^\d]", "", evidence)
        whole = str(int(price)) if price >= 1 else ""
        if not whole or whole not in digits:
            continue
        match = str(item.get("product_match"))
        mpn = re.sub(r"[^a-z0-9]", "", str(lines[idx].get("mpn") or "").lower())
        if match == "exact" and len(mpn) >= 4 and mpn not in re.sub(r"[^a-z0-9]", "", evidence.lower()):
            # A different part number on the cited page is a comparable model, not this one.
            match = "equivalent"
        matches.append(
            {
                "description": str(lines[idx].get("description") or "")[:160],
                "mpn": lines[idx].get("mpn"),
                "published_price": round(price, 2),
                "source_url": url,
                "price_basis": f"web_list_price_{match}",
                "evidence": evidence[:240],
            }
        )
    return matches


def run_web_list_price_batch(*, limit: int = 2) -> dict[str, Any]:
    """Owner-authorized paid web search for current list prices.

    Targets open rows with read documents and real product lines whose value
    is unknown or partial, skipping rows pricing cannot rescue (set-aside,
    IDIQ, non-product, owner hold). One lookup per product chunk, resumable.
    Each response is kept on the opportunity (``raw_evidence.web_list_prices``)
    and on its ``ResearchRun`` before use.
    """
    from m3.db import SessionLocal
    from m3.models import ResearchRun
    from m3.policy.owner_settings import load_owner_settings
    from m3.research.budget import ensure_budget_policy
    from m3.research.openai_client import openai_ready, web_research
    from sqlalchemy import text as _sql_text
    from sqlalchemy.orm.attributes import flag_modified

    out: dict[str, Any] = {"candidates": 0, "looked_up": 0, "priced": 0, "promoted": 0, "ids": []}
    if not bool(load_owner_settings().get("openai_web_price_lookup_authorized")):
        return {"ok": True, "skipped": "paid_web_search_not_authorized", **out}
    ready, why = openai_ready()
    if not ready:
        return {"ok": True, "skipped": why, **out}
    db = SessionLocal()
    try:
        if not ensure_budget_policy(db).paid_research_enabled:
            return {"ok": True, "skipped": "paid_window_closed", **out}
        from m3.research.budget import estimate_reserve_for_call, spending_snapshot

        snap = spending_snapshot(db)
        reserve = float(estimate_reserve_for_call(model=str(snap.get("default_model") or "gpt-4o-mini")))
        if float(snap.get("today_remaining_usd") or 0) < reserve or float(snap.get("month_remaining_usd") or 0) < reserve:
            return {"ok": True, "skipped": "budget_exhausted", **out}
        done_today = int(
            db.execute(
                _sql_text(
                    "select count(*) from research_runs where objective = 'value_web_price' "
                    "and status = 'completed' and started_at >= date_trunc('day', now())"
                )
            ).scalar()
            or 0
        )
        budget_left = max(0, WEB_PRICE_DAILY_LOOKUPS - done_today)
        if budget_left <= 0:
            return {"ok": True, "skipped": "daily_lookup_cap", **out}
        rows = db.execute(
            _sql_text(
                """
                select id::text
                from opportunities
                where status in ('saved','pursuing','researching')
                  and deadline_at > now() + interval '12 hours'
                  and coalesce(raw_evidence->'owner_worth_hold'->>'reason', '') = ''
                  and (
                    coalesce((raw_evidence->'dual_pass'->>'review_complete')::boolean, false)
                    or coalesce((raw_evidence->'dual_pass'->>'complete')::boolean, false)
                  )
                  and jsonb_array_length(coalesce(raw_evidence->'dual_pass'->'line_items', '[]'::jsonb)) > 0
                  and (
                    raw_evidence->'value_research'->>'amount' is null
                    or coalesce((raw_evidence->'value_research'->>'estimate_partial')::boolean, false)
                  )
                  and (
                    raw_evidence->'web_list_prices'->>'at' is null
                    or coalesce((raw_evidence->'web_list_prices'->>'prompt_version')::int, 1) < 2
                    or (raw_evidence->'web_list_prices'->>'at')::timestamptz
                       < now() - make_interval(days => :retry)
                  )
                order by deadline_at asc
                limit 80
                """
            ),
            {"retry": WEB_PRICE_RETRY_DAYS},
        ).fetchall()
        cap = min(int(limit), budget_left)
        for (oid,) in rows:
            if out["looked_up"] >= cap:
                break
            opp = db.get(Opportunity, UUID(oid))
            if opp is None:
                continue
            blockers = evaluate_worth_reviewing(opp).get("blockers") or []
            if any(str(b).startswith(_WEB_PRICE_HOPELESS_BLOCKERS) for b in blockers):
                continue
            if _idiq_blocker(opp):
                continue
            raw = _raw(opp)
            lines = _web_price_lines(raw)
            if not lines:
                continue
            out["candidates"] += 1
            prior = raw.get("web_list_prices") if isinstance(raw.get("web_list_prices"), dict) else {}
            fresh = int(prior.get("prompt_version") or 1) >= 2 and not prior.get("at")
            # Accepted prices stay in force until a new lookup re-prices the line.
            state = {
                "prompt_version": 2,
                "at": None,
                "matches": list(prior.get("matches") or []),
                "lookups": list(prior.get("lookups") or []) if fresh else [],
                "done_keys": list(prior.get("done_keys") or []) if fresh else [],
                "previous_attempt": None if fresh else {k: prior.get(k) for k in ("at", "research_run_id", "matches")},
                "note": "Public list prices are a value ballpark, not a supplier quote.",
            }
            chunks = [lines[i : i + WEB_PRICE_LINES_PER_LOOKUP] for i in range(0, len(lines), WEB_PRICE_LINES_PER_LOOKUP)]
            stopped = False
            for chunk in chunks:
                ckey = "|".join(str(li.get("mpn") or li.get("description") or "")[:60] for li in chunk)
                if ckey in state["done_keys"]:
                    continue
                if out["looked_up"] >= cap:
                    stopped = True
                    break
                run = ResearchRun(
                    objective="value_web_price",
                    params={"opportunity_id": oid, "solicitation": opp.solicitation_number, "lines": len(chunk)},
                    status="running",
                )
                db.add(run)
                db.commit()
                ai = web_research(
                    db,
                    user_id=None,
                    objective="value_web_price",
                    prompt=_web_price_prompt(opp, chunk),
                    research_run_id=run.id,
                    json_schema_hint=_WEB_PRICE_SCHEMA,
                    authorization_key="openai_web_price_lookup_authorized",
                )
                if not ai.get("paid"):
                    run.status = "failed"
                    run.error = str(ai.get("error") or "not_paid")[:400]
                    run.finished_at = datetime.now(timezone.utc)
                    db.add(run)
                    db.commit()
                    out["stopped"] = ai.get("error")
                    stopped = True
                    break
                out["looked_up"] += 1
                cited = {str(c.get("url") or "") for c in ai.get("citations") or []}
                parsed = ai.get("parsed") if isinstance(ai.get("parsed"), dict) else {}
                matches = _accept_web_price_items(parsed, chunk, cited)
                # Paid = kept: the full response is stored before it is used.
                state["lookups"].append(
                    {
                        "at": _utc(),
                        "key": ckey,
                        "research_run_id": str(run.id),
                        "ok": bool(ai.get("ok")),
                        "error": ai.get("error"),
                        "response_text": ai.get("text"),
                        "citations": ai.get("citations") or [],
                        "matches": matches,
                        "estimated_cost_usd": ai.get("estimated_cost_usd"),
                    }
                )
                state["done_keys"].append(ckey)
                repriced = {m["description"] for m in matches}
                state["matches"] = [m for m in state["matches"] if m.get("description") not in repriced] + matches
                raw = _raw(opp)
                raw["web_list_prices"] = state
                opp.raw_evidence = raw
                flag_modified(opp, "raw_evidence")
                run.status = "completed" if ai.get("ok") else "failed"
                run.error = None if ai.get("ok") else str(ai.get("error") or "failed")[:400]
                run.result_count = len(matches)
                run.result_snapshot = [{"text": ai.get("text"), "citations": ai.get("citations") or [], "matches": matches}]
                run.estimated_cost_usd = float(ai.get("estimated_cost_usd") or 0)
                run.finished_at = datetime.now(timezone.utc)
                db.add_all([opp, run])
                db.commit()
            if not stopped:
                state["at"] = _utc()
            if not state["lookups"]:
                break
            raw = _raw(opp)
            raw["web_list_prices"] = state
            opp.raw_evidence = raw
            if state["matches"]:
                out["priced"] += 1
                _step_value_research(opp)
                apply_worth_reviewing_flag(opp)
            flag_modified(opp, "raw_evidence")
            db.add(opp)
            db.commit()
            if _raw(opp).get("worth_reviewing_commercial"):
                out["promoted"] += 1
                out["ids"].append(oid)
            if stopped:
                break
    except Exception as exc:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:
            pass
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200], **out}
    finally:
        db.close()
    return {"ok": True, **out}


_HIST_REVIEW_SYSTEM = (
    "You review historical government award records gathered for a current solicitation, "
    "for a company that resells products. Use only the data given; never invent numbers, "
    "products or vendors. Answer with JSON only."
)


def _hist_review_prompt(opp: Opportunity, lines: list[dict[str, Any]], awards: list[dict[str, Any]]) -> str:
    cur = [
        f"L{i}: {str(li.get('description') or '')[:140]} | qty {li.get('quantity') or '?'} {li.get('uom') or ''}"
        f" | mpn {li.get('mpn') or '-'} | nsn {li.get('nsn') or '-'}"
        for i, li in enumerate(lines[:15])
    ]
    rows = []
    for a in awards:
        rows.append(
            f"[{_hist_award_key(a)}] winner: {a.get('awardee') or a.get('recipient') or '?'} | date {a.get('award_date') or '?'}"
            f" | buyer {a.get('awarding_agency') or a.get('buyer') or '?'} | total ${a.get('total_award_value') or '?'}"
            f" | qty {a.get('quantity') or '?'} ({a.get('quantity_source') or 'no source'}) | unit ${a.get('unit_price') or '?'}"
            f" | nsn {a.get('nsn') or a.get('national_stock_number') or '-'}"
            f" | part {a.get('part_number') or a.get('manufacturer_part_number') or a.get('mpn') or '-'}"
            f" | description: {str(a.get('description') or '')[:400]}"
        )
    return (
        f"CURRENT SOLICITATION: {opp.display_title or opp.title}\nBuyer: {opp.buyer_name or '?'}\n"
        + ("Line items:\n" + "\n".join(cur) if cur else "Line items: none extracted")
        + "\n\nHISTORICAL AWARDS:\n" + "\n".join(rows)
        + "\n\nFor every award return one entry:\n"
        '{"awards": [{"key": "<id in brackets>", "same_product": "exact|equivalent|different|unclear", '
        '"matched_line": <line number or null>, "relevant": true|false, "quantity": <number or null>, '
        '"quantity_quote": "<verbatim words from that award description stating the quantity, or null>", '
        '"quantity_is_single_product": true|false, '
        '"winner_type": "manufacturer|reseller_distributor|service_contractor|unknown", '
        '"reliability": "high|medium|low", "reason": "<one short sentence>"}]}\n'
        "Rules: exact = same make/model/part or NSN; equivalent = directly comparable product of the same "
        "type, size and spec; different = another product, a service, repair, a multi-product bundle, or a "
        "different scale (a full system vs. a spare part). relevant=false for different. Give quantity only "
        "when the award description itself states the number of units bought of this one product, and quote "
        "those exact words. reliability reflects how safely this award's price represents the current buy."
    )


def run_historical_validation_batch(*, limit: int = 3) -> dict[str, Any]:
    """OpenAI review of historical awards gathered by the free sources (no web search).

    Compares each award with the current spec, rejects irrelevant awards,
    normalizes quantities only from verbatim award text, labels the winner
    type and reliability. The full response is kept on the opportunity and its
    ``ResearchRun`` before use; identical prompts are served from cache.
    """
    import hashlib

    from m3.db import SessionLocal
    from m3.models import ResearchRun
    from m3.research.budget import ensure_budget_policy, spending_snapshot
    from m3.research.dual_pass_analysis import _call_openai_json
    from m3.research.openai_client import openai_ready
    from sqlalchemy import text as _sql_text
    from sqlalchemy.orm.attributes import flag_modified

    out: dict[str, Any] = {"reviewed": 0, "rejected": 0, "qty_normalized": 0, "ids": []}
    ready, why = openai_ready()
    if not ready:
        return {"ok": True, "skipped": why, **out}
    db = SessionLocal()
    try:
        if not ensure_budget_policy(db).paid_research_enabled:
            return {"ok": True, "skipped": "paid_window_closed", **out}
        snap = spending_snapshot(db)
        # _call_openai_json reserves $0.01 per review.
        if float(snap.get("today_remaining_usd") or 0) < 0.01 or float(snap.get("month_remaining_usd") or 0) < 0.01:
            return {"ok": True, "skipped": "budget_exhausted", **out}
        rows = db.execute(
            _sql_text(
                """
                select id::text
                from opportunities
                where status in ('saved','pursuing','researching')
                  and deadline_at > now() + interval '12 hours'
                  and coalesce(raw_evidence->'owner_worth_hold'->>'reason', '') = ''
                  and jsonb_array_length(coalesce(raw_evidence->'historical_research'->'awards', '[]'::jsonb)) > 0
                order by coalesce((raw_evidence->>'worth_reviewing_commercial')::boolean, false) desc,
                         deadline_at asc
                limit 200
                """
            )
        ).fetchall()
        from m3.research import advanced_queue as _aq

        ordered_ids = _aq.prefer_in_flight_first(db, [r[0] for r in rows])
        for oid in ordered_ids:
            if out["reviewed"] >= int(limit):
                break
            opp = db.get(Opportunity, UUID(oid))
            if opp is None:
                continue
            raw = _raw(opp)
            hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
            prior = raw.get("historical_validation") if isinstance(raw.get("historical_validation"), dict) else {}
            verdicts = {_verdict_key(k): v for k, v in (prior.get("verdicts") or {}).items()}
            # Answers already paid for but dropped by the old bracketed-key bug.
            for resp in prior.get("responses") or []:
                for v in ((resp or {}).get("response") or {}).get("awards") or []:
                    if isinstance(v, dict) and _verdict_key(v.get("key")) and _verdict_key(v.get("key")) not in verdicts:
                        verdicts[_verdict_key(v.get("key"))] = v
            todo = [a for a in _hist_review_candidates(list(hist.get("awards") or [])) if _hist_award_key(a) not in verdicts]
            if not todo:
                if verdicts != (prior.get("verdicts") or {}):
                    raw["historical_validation"] = {**prior, "verdicts": verdicts, "recovered_at": _utc()}
                    opp.raw_evidence = raw
                    sync_historical_pricing_into_opportunity(opp, reopen_downstream=True)
                    apply_worth_reviewing_flag(opp)
                    flag_modified(opp, "raw_evidence")
                    db.add(opp)
                    db.commit()
                    out["recovered"] = int(out.get("recovered") or 0) + 1
                continue
            blockers = evaluate_worth_reviewing(opp).get("blockers") or []
            if any(str(b).startswith(_WEB_PRICE_HOPELESS_BLOCKERS) for b in blockers) or _idiq_blocker(opp):
                continue
            if not _aq.is_in_flight(opp):
                adm = _aq.admit_opportunity(db, opp, reason="historical_validation")
                if not adm.get("ok"):
                    out["queue_deferred"] = int(out.get("queue_deferred") or 0) + 1
                    continue
                db.commit()
            _aq.mark_stage(opp, stage="historical_validation")
            lines = [li for li in _web_price_lines(raw)] or [
                {"description": opp.display_title or opp.title, "quantity": opp.quantity, "mpn": _opportunity_mpn(opp)}
            ]
            prompt = _hist_review_prompt(opp, lines, todo)
            run = ResearchRun(
                objective="historical_validation",
                params={"opportunity_id": oid, "solicitation": opp.solicitation_number, "awards": len(todo)},
                status="running",
            )
            db.add(run)
            db.commit()
            ai = _call_openai_json(
                system=_HIST_REVIEW_SYSTEM,
                user=prompt,
                db=db,
                objective="historical_validation",
                content_hash=hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                identity_key=oid,
            )
            data = ai.get("data") if isinstance(ai.get("data"), dict) else {}
            run.result_snapshot = [{"response": data, "cost_usd": ai.get("cost_usd"), "cached": bool(ai.get("cached"))}]
            run.estimated_cost_usd = float(ai.get("cost_usd") or 0)
            run.finished_at = datetime.now(timezone.utc)
            if not ai.get("ok") or not isinstance(data.get("awards"), list):
                run.status = "failed"
                run.error = str(ai.get("error") or data.get("parse_error") or "no_awards_in_response")[:400]
                db.add(run)
                db.commit()
                if ai.get("budget_denied"):
                    out["stopped"] = run.error
                    break
                continue
            keys = {_hist_award_key(a) for a in todo}
            new = {_verdict_key(v.get("key")): v for v in data["awards"] if isinstance(v, dict) and _verdict_key(v.get("key")) in keys}
            verdicts.update(new)
            raw = _raw(opp)
            raw["historical_validation"] = {
                "at": _utc(),
                "research_run_id": str(run.id),
                "model": ai.get("model"),
                "verdicts": verdicts,
                "responses": (list(prior.get("responses") or []) + [{"at": _utc(), "research_run_id": str(run.id), "response": data}])[-6:],
                "note": "OpenAI reviewed free-source awards; it may only reject/downgrade or quote a quantity.",
            }
            opp.raw_evidence = raw
            flag_modified(opp, "raw_evidence")
            run.status = "completed"
            run.result_count = len(new)
            db.add_all([opp, run])
            db.commit()
            out["reviewed"] += 1
            out["rejected"] += sum(1 for v in new.values() if v.get("relevant") is False or str(v.get("same_product")) == "different")
            awards_now = [a for a in (_raw(opp).get("historical_research") or {}).get("awards") or [] if isinstance(a, dict)]
            before = sum(1 for a in awards_now if a.get("quantity_source") == "ai_reviewed_award_description")
            sync_historical_pricing_into_opportunity(opp, reopen_downstream=True)
            after = sum(
                1
                for a in (_raw(opp).get("historical_research") or {}).get("awards") or []
                if isinstance(a, dict) and a.get("quantity_source") == "ai_reviewed_award_description"
            )
            out["qty_normalized"] += max(0, after - before)
            apply_worth_reviewing_flag(opp)
            flag_modified(opp, "raw_evidence")
            db.add(opp)
            db.commit()
            out["ids"].append(oid)
    except Exception as exc:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:
            pass
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200], **out}
    finally:
        db.close()
    return {"ok": True, **out}


def run_free_resource_classify_batch(
    *,
    limit: int = 80,
    max_workers: int = 12,
    stop_at_monotonic: float | None = None,
) -> dict[str, Any]:
    """Free SAM list → stamp link_only vs has_pending_files (no PDF downloads).

    Splits the never-tried backlog so portal_links never waits on PDF budget and
    sam_files only sees known downloadable files.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from m3.db import SessionLocal
    from m3.research.sam_documents import classify_notice_inventory

    db = SessionLocal()
    ids: list[str] = []
    try:
        from sqlalchemy import text as _sql_text

        # Never-classified first, then classified-but-missing resource_class
        # (empty limbo: classified_at set but neither link_only nor has_files).
        rows = db.execute(
            _sql_text(
                """
                select id::text
                from opportunities
                where deadline_at > now()
                  and coalesce(status,'') in ('saved','pursuing','researching')
                  and coalesce(requirement_class,'') not in ('services','service','construction')
                  and coalesce(raw_evidence->'title_screen'->>'result','')
                      in ('retain','pending_verification')
                  and coalesce(raw_evidence->'auto_pipeline'->>'next_action','doc_capture')
                      in ('doc_capture','package_retrieval','dual_pass_review','')
                  and (
                    coalesce(raw_evidence->'doc_capture'->>'classified_at','') = ''
                    or (
                      coalesce(raw_evidence->'doc_capture'->>'resource_class','') = ''
                      and coalesce(raw_evidence->'doc_capture'->>'link_only','') not in ('true','1')
                      and coalesce(raw_evidence->'doc_capture'->>'has_pending_files','') not in ('true','1')
                    )
                  )
                order by
                  case when coalesce(raw_evidence->'doc_capture'->>'classified_at','') = '' then 0 else 1 end,
                  deadline_at asc nulls last
                limit :lim
                """
            ),
            {"lim": max(1, int(limit))},
        ).fetchall()
        ids = [str(r[0]) for r in rows if r and r[0]]
    finally:
        db.close()

    if not ids:
        return {
            "ok": True,
            "candidates": 0,
            "listed": 0,
            "files": 0,
            "links": 0,
            "empty": 0,
            "fail": 0,
            "elapsed_sec": 0.0,
        }

    workers = max(1, min(32, int(max_workers)))
    listed = files = links = empty = fail = 0
    t0 = _time_mod.monotonic()

    def _one(oid: str) -> dict[str, Any]:
        if stop_at_monotonic is not None and _time_mod.monotonic() >= float(
            stop_at_monotonic
        ):
            return {"ok": False, "skipped": "wall"}
        sdb = SessionLocal()
        try:
            opp = sdb.get(Opportunity, UUID(oid))
            if opp is None:
                return {"ok": False, "error": "missing"}
            raw = _raw(opp)
            # Sheet said zero public attachments — account empty without SAM API.
            att_raw = raw.get("package_attachment_count")
            try:
                att_n = int(att_raw) if att_raw is not None and str(att_raw).strip() != "" else None
            except Exception:
                att_n = None
            if att_n is not None and att_n <= 0:
                cap = dict(
                    raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
                )
                cap.update(
                    {
                        "classified_at": _utc(),
                        "resource_class": "empty",
                        "link_only": False,
                        "has_pending_files": False,
                        "no_downloadable_files": True,
                        "status": "classified_sheet_zero_attachments",
                        "failure_reason": "sheet_zero_attachments",
                        "package_attachment_count": att_n,
                    }
                )
                raw["doc_capture"] = cap
                opp.raw_evidence = raw
                try:
                    from sqlalchemy.orm.attributes import flag_modified

                    flag_modified(opp, "raw_evidence")
                except Exception:
                    pass
                sdb.add(opp)
                sdb.commit()
                return {"ok": True, "kind": "empty", "listed": False, "sheet_zero": True}

            notice_id = _notice_id_from_opp(opp)
            if not notice_id:
                # Sol-style CSV Notice IDs need a SAM search resolve (paid search).
                from m3.research.federal_intake import resolve_notice_id_for_sam_attachments

                resolved = resolve_notice_id_for_sam_attachments(opp, allow_network=True)
                notice_id = str(resolved.get("notice_id") or "").strip() or None
                if notice_id:
                    sdb.add(opp)
                    sdb.commit()
                elif resolved.get("pending"):
                    # Search budget / auth — do NOT permanently empty-stamp; retry later.
                    raw["hex_resolve_pending"] = {
                        "at": _utc(),
                        "error": str(resolved.get("error") or "pending")[:160],
                    }
                    opp.raw_evidence = raw
                    try:
                        from sqlalchemy.orm.attributes import flag_modified

                        flag_modified(opp, "raw_evidence")
                    except Exception:
                        pass
                    sdb.add(opp)
                    sdb.commit()
                    return {
                        "ok": False,
                        "error": "hex_resolve_pending",
                        "pending": True,
                    }
            if not notice_id:
                # True miss (not found) — account empty so we do not spin forever.
                cap = dict(
                    raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
                )
                cap.update(
                    {
                        "classified_at": _utc(),
                        "resource_class": "empty",
                        "link_only": False,
                        "has_pending_files": False,
                        "no_downloadable_files": True,
                        "status": "classified_hex_unresolved",
                        "failure_reason": "hex_notice_unresolved",
                    }
                )
                raw["doc_capture"] = cap
                opp.raw_evidence = raw
                try:
                    from sqlalchemy.orm.attributes import flag_modified

                    flag_modified(opp, "raw_evidence")
                except Exception:
                    pass
                sdb.add(opp)
                sdb.commit()
                return {"ok": True, "kind": "empty", "listed": False, "no_notice": True}
            # Release txn BEFORE SAM/network classify — holding get() open across
            # HTTP was flooding Postgres with idle-in-transaction and starving login.
            _release_db_txn_before_io(sdb)
            try:
                sdb.close()
            except Exception:
                pass
            sdb = None  # type: ignore[assignment]
            inv = classify_notice_inventory(notice_id, allow_network=True)
            if not inv.get("ok"):
                return {"ok": False, "error": inv.get("error") or "classify_failed"}
            sdb = SessionLocal()
            opp2 = sdb.get(Opportunity, UUID(oid))
            if opp2 is None:
                return {"ok": False, "error": "missing_after_classify"}
            stamped = stamp_doc_capture_from_inventory(opp2, inv)
            sdb.add(opp2)
            sdb.commit()
            return {"ok": True, "kind": stamped.get("kind"), "listed": not inv.get("from_cache")}
        except Exception as exc:  # noqa: BLE001
            if sdb is not None:
                try:
                    sdb.rollback()
                except Exception:
                    pass
            return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:160]}
        finally:
            if sdb is not None:
                try:
                    sdb.close()
                except Exception:
                    pass

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_one, oid): oid for oid in ids}
        for fut in as_completed(futs):
            try:
                res = fut.result()
            except Exception:
                fail += 1
                continue
            if not res.get("ok"):
                fail += 1
                continue
            if res.get("listed"):
                listed += 1
            kind = str(res.get("kind") or "")
            if kind == "files":
                files += 1
            elif kind == "links":
                links += 1
            else:
                empty += 1

    elapsed = round(_time_mod.monotonic() - t0, 2)
    print(
        f"free_resource_classify workers={workers} candidates={len(ids)} "
        f"listed={listed} files={files} links={links} empty={empty} fail={fail} "
        f"elapsed={elapsed}s",
        flush=True,
    )
    return {
        "ok": True,
        "candidates": len(ids),
        "listed": listed,
        "files": files,
        "links": links,
        "empty": empty,
        "fail": fail,
        "elapsed_sec": elapsed,
    }


# Rows inside the 7-day lead window are scrapped, so "urgent" = 7–14 days out.
FREE_RESEARCH_URGENT_HOURS = 14 * 24


def run_parallel_free_research_batch(
    *,
    limit: int = 40,
    max_workers: int | None = None,
    max_steps_per_opp: int = 4,
    stop_at_monotonic: float | None = None,
) -> dict[str, Any]:
    """Advance value/historical/competitive/supplier/prelim concurrently (no OpenAI).

    Document capture stays on its own worker pool. Commercial free steps are
    mostly local DB + USAspending/catalog — safe to fan out across opportunities
    with isolated sessions so a 4k value_research queue is not serial-only.
    """
    import time as _time_mod
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from concurrent.futures import TimeoutError as FuturesTimeout

    from m3.db import SessionLocal

    workers = (
        min(free_step_worker_cap(), doc_capture_worker_count())
        if max_workers is None
        else max(1, min(free_step_worker_cap(), int(max_workers)))
    )
    free_actions = {
        ACTION_VALUE,
        ACTION_HISTORICAL,
        ACTION_COMPETITIVE,
        ACTION_SUPPLIER,
        ACTION_PRELIM_FINANCIAL,
        ACTION_WORTH_GATE,
    }
    db = SessionLocal()
    ids: list[str] = []
    try:
        from m3.research.funnel_cohort import (
            cohort_gate_allows,
            funnel_capacity as _funnel_cap,
            funnel_member_id_set,
            is_funnel_member,
        )

        member_ids = funnel_member_id_set(db, limit=max(200, int(_funnel_cap()) * 2))
        cohort_full = len(member_ids) >= int(_funnel_cap())
        # Prefer rows already parked on free commercial actions (JSON next_action).
        rows: list[Opportunity] = []
        for action in (
            ACTION_VALUE,
            ACTION_HISTORICAL,
            ACTION_COMPETITIVE,
            ACTION_SUPPLIER,
            ACTION_PRELIM_FINANCIAL,
        ):
            chunk = (
                db.query(Opportunity)
                .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
                .filter(
                    Opportunity.raw_evidence.contains(
                        {"auto_pipeline": {"next_action": action}}
                    )
                )
                .order_by(Opportunity.deadline_at.asc().nulls_last())
                .limit(max(8, int(limit) // 2))
                .all()
            )
            rows.extend(chunk)
        seen: set[str] = set()
        _far = datetime(2099, 1, 1, tzinfo=timezone.utc)
        _urgent_before = datetime.now(timezone.utc) + timedelta(hours=FREE_RESEARCH_URGENT_HOURS)

        def _dl(o: Opportunity) -> datetime:
            d = o.deadline_at
            if d is None:
                return _far
            return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d

        def _completion_rank(o: Opportunity) -> tuple:
            """Fix E: completion-first, deadline-aware (nearer to decision = first)."""
            raw = _raw(o)
            done = set((pipeline_state(o).get("completed") or []))
            na = str((pipeline_state(o).get("next_action") or ""))
            # Fewer remaining free steps → higher priority (depth-first).
            remaining = sum(
                1
                for a in (
                    ACTION_VALUE,
                    ACTION_HISTORICAL,
                    ACTION_COMPETITIVE,
                    ACTION_SUPPLIER,
                    ACTION_PRELIM_FINANCIAL,
                    ACTION_WORTH_GATE,
                )
                if a not in done
            )
            dual_ready = 0 if (
                ACTION_DUAL_PASS not in done
                and not _no_analyzable_local_package(raw)
                and ACTION_DOC_CAPTURE in done
            ) else 1
            exhausted_boost = 0 if _pricing_requeue_exhausted(raw) else 1
            return (
                0 if _dl(o) <= _urgent_before else 1,
                dual_ready,
                remaining,
                exhausted_boost,
                0 if (str(o.id) in member_ids or is_funnel_member(o)) else 1,
                0 if (raw.get("worth_reviewing_commercial") or raw.get("high_value_priority")) else 1,
                _dl(o),
                0 if na in {ACTION_SUPPLIER, ACTION_WORTH_GATE, ACTION_COMPETITIVE} else 1,
            )

        for opp in sorted(rows, key=_completion_rank):
            oid = str(opp.id)
            if oid in seen:
                continue
            req = (opp.requirement_class or "").lower()
            if req in {"services", "service", "construction"}:
                continue
            # Closing soon: free steps run regardless of cohort seats so
            # nothing expires waiting for a slot.
            if _dl(opp) > _urgent_before and not cohort_gate_allows(
                opp, cohort_full=cohort_full, member_ids=member_ids
            ):
                continue
            na = str((pipeline_state(opp).get("next_action") or ""))
            if na not in free_actions:
                continue
            seen.add(oid)
            ids.append(oid)
            if len(ids) >= max(1, int(limit)):
                break
    finally:
        db.close()

    if not ids:
        print(
            f"parallel_free_research workers={workers} candidates=0 advanced_steps=0",
            flush=True,
        )
        return {"ok": True, "workers": workers, "candidates": 0, "advanced_steps": 0, "results": []}

    def _one_safe(oid: str) -> dict[str, Any]:

        try:
            from m3.research.drain_watchdog import bind_drain_generation, current_generation

            bind_drain_generation(current_generation())
        except Exception:
            pass
        if not _claim_doc_opp(oid):
            try:
                from m3.research.drain_watchdog import bind_drain_generation as _unbind

                _unbind(None)
            except Exception:
                pass
            return {"ok": True, "opportunity_id": oid, "advanced_steps": 0, "skipped": "opp_inflight"}
        sdb = SessionLocal()
        advanced = 0
        try:
            try:
                uuid_oid = UUID(str(oid))
            except Exception:
                uuid_oid = oid  # type: ignore[assignment]
            opp = sdb.get(Opportunity, uuid_oid)
            if opp is None:
                return {"ok": False, "opportunity_id": oid, "advanced_steps": 0, "error": "missing"}
            sol_label = str(getattr(opp, "solicitation_number", None) or oid)[:64]
            try:
                na_seed = decide_next_action(opp)
            except Exception:
                na_seed = ""
            # Don't hold the pre-check session across free HTTP / USAspending waits.
            try:
                sdb.close()
            except Exception:
                pass
            sdb = None  # type: ignore[assignment]
            steps = max(1, min(6, int(max_steps_per_opp)))
            for _ in range(steps):
                if stop_at_monotonic is not None and _time_mod.monotonic() >= float(stop_at_monotonic):
                    break
                from m3.research.drain_watchdog import (
                    STEP_TIMEOUT_COMMERCIAL_SEC,
                    STEP_TIMEOUT_FREE_SEC,
                    beat as _wd_beat,
                    run_with_timeout,
                )

                _wd_beat("parallel_free_step", sol_label)
                step_oid = uuid_oid
                na_now = na_seed
                free_timeout = (
                    STEP_TIMEOUT_COMMERCIAL_SEC
                    if na_now
                    in {
                        ACTION_HISTORICAL,
                        ACTION_COMPETITIVE,
                        ACTION_SUPPLIER,
                        ACTION_VALUE,
                        ACTION_PRELIM_FINANCIAL,
                    }
                    else STEP_TIMEOUT_FREE_SEC
                )

                def _free_step() -> dict[str, Any]:
                    from sqlalchemy.orm.attributes import flag_modified as _fm

                    sdb2 = SessionLocal()
                    try:
                        o2 = sdb2.get(Opportunity, step_oid)
                        if o2 is None:
                            return {"ok": False, "error": "missing", "advanced": False}
                        _release_db_txn_before_io(sdb2)
                        res = advance_one(sdb2, o2, allow_openai=False)
                        try:
                            _fm(o2, "raw_evidence")
                        except Exception:
                            pass
                        sdb2.add(o2)
                        sdb2.commit()
                        return dict(res or {})
                    except Exception as exc:  # noqa: BLE001
                        try:
                            sdb2.rollback()
                        except Exception:
                            pass
                        return {
                            "ok": False,
                            "error": f"{type(exc).__name__}:{exc}"[:200],
                            "advanced": False,
                        }
                    finally:
                        try:
                            sdb2.close()
                        except Exception:
                            pass

                _ok_step, out = run_with_timeout(
                    _free_step,
                    timeout_sec=free_timeout,
                    label=f"free:{sol_label}",
                )
                if not isinstance(out, dict):
                    out = {"ok": False, "advanced": False}
                if out.get("ok") or out.get("advanced"):
                    advanced += 1
                if not _ok_step or out.get("skipped") == "watchdog_step_timeout":
                    break
                na = str(out.get("next_action") or na_seed or "")
                na_seed = na
                if na not in free_actions or out.get("queued") or out.get("skipped") in {
                    "openai_disabled",
                    "wall_clock",
                    "watchdog_step_timeout",
                }:
                    break
                if na in {ACTION_DOC_CAPTURE, ACTION_PACKAGE, ACTION_DUAL_PASS, ACTION_DONE}:
                    break
            return {
                "ok": True,
                "opportunity_id": oid,
                "advanced_steps": advanced,
                "next_action": na_seed,
                "solicitation_number": sol_label,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "opportunity_id": oid,
                "advanced_steps": advanced,
                "error": f"{type(exc).__name__}:{exc}"[:200],
            }
        finally:
            if sdb is not None:
                try:
                    sdb.close()
                except Exception:
                    pass
            _release_doc_opp(oid)
            try:
                from m3.research.drain_watchdog import bind_drain_generation as _unbind

                _unbind(None)
            except Exception:
                pass

    started = _time_mod.monotonic()
    ids = ids[: max(1, min(len(ids), workers * 6))]
    results: list[dict[str, Any]] = []
    pool = ThreadPoolExecutor(max_workers=workers)
    futs = {pool.submit(_one_safe, oid): oid for oid in ids}
    try:
        remain = None
        if stop_at_monotonic is not None:
            remain = max(1.0, float(stop_at_monotonic) - _time_mod.monotonic())
        try:
            for fut in as_completed(futs, timeout=remain):
                if stop_at_monotonic is not None and _time_mod.monotonic() >= float(stop_at_monotonic):
                    break
                try:
                    results.append(fut.result(timeout=0.1))
                except Exception as exc:  # noqa: BLE001
                    results.append(
                        {
                            "ok": False,
                            "opportunity_id": futs[fut],
                            "advanced_steps": 0,
                            "error": f"{type(exc).__name__}:{exc}"[:160],
                        }
                    )
        except FuturesTimeout:
            pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    advanced = sum(int(r.get("advanced_steps") or 0) for r in results)
    print(
        f"parallel_free_research workers={workers} candidates={len(ids)} "
        f"advanced_steps={advanced} elapsed={_time_mod.monotonic() - started:.1f}s",
        flush=True,
    )
    return {
        "ok": True,
        "workers": workers,
        "candidates": len(ids),
        "completed": len(results),
        "advanced_steps": advanced,
        "elapsed_sec": round(_time_mod.monotonic() - started, 2),
        "results": [
            {
                "opportunity_id": r.get("opportunity_id"),
                "sol": r.get("solicitation_number"),
                "advanced_steps": r.get("advanced_steps"),
                "ok": r.get("ok"),
                "skipped": r.get("skipped"),
                "next_action": r.get("next_action"),
                "error": r.get("error"),
            }
            for r in results[:40]
        ],
    }


def _reopen_doc_pipeline_for_empty_package(
    opp: Opportunity, *, reason: str = "empty_package_before_dual_pass"
) -> dict[str, Any]:
    """Send empty/missing-blob dual_pass rows back to doc download / capture.

    Sticky ``no_extracted_text_yet`` dual_pass outstanding starved free value
    work (candidate window filled with OpenAI-only no-ops) and burned OpenAI
    focus without calling the API. Also covers ``missing_blob`` rows that only
    have an 8k ``stored_excerpt`` — dual sat on ``package_prep_truncated`` with
    $0 spend (SIMPLOT / Landscape Materials, 2026-12-06).
    """
    force_missing_blob = reason == "missing_blob_truncated_excerpt"
    if (not force_missing_blob) and _no_analyzable_local_package(_raw(opp)):
        return {"ok": False, "skipped": "no_analyzable_local_package"}
    state = pipeline_state(opp)
    state["completed"] = [
        a
        for a in (state.get("completed") or [])
        if a not in {ACTION_DOC_CAPTURE, ACTION_PACKAGE, ACTION_DUAL_PASS}
    ]
    outstanding = {a for a in (state.get("outstanding") or []) if a != ACTION_DUAL_PASS}
    outstanding.add(ACTION_DOC_CAPTURE)
    state["outstanding"] = list(outstanding)
    state["next_action"] = ACTION_DOC_CAPTURE
    save_pipeline_state(opp, state)

    raw = _raw(opp)
    dual = dict(raw.get("dual_pass") or {})
    dual.update(
        {
            "ok": False,
            "reason": "no_extracted_text_yet",
            "complete": False,
            "review_complete": False,
            "coverage_blocker": None,
            "reopened_for_docs_at": _utc(),
            "reopen_reason": reason,
            "at": _utc(),
        }
    )
    dual.pop("queued_for_budget", None)
    dual.pop("package_prep", None)
    raw["dual_pass"] = dual
    pr = dict(raw.get("package_retrieval") or {})
    if int(pr.get("downloaded_count") or 0) <= 0 or force_missing_blob:
        pr["ok"] = False
        pr["downloaded_count"] = 0 if force_missing_blob else int(pr.get("downloaded_count") or 0)
        pr["reopen_reason"] = reason
        pr["at"] = _utc()
        raw["package_retrieval"] = pr
    cap = dict(raw.get("doc_capture") or {})
    if str(cap.get("status") or "").startswith("researched") or not cap or force_missing_blob:
        cap.update(
            {
                "at": _utc(),
                "status": "queued_retrieval_pending",
                "reason": reason,
            }
        )
        raw["doc_capture"] = cap
    # Four-phase: keep OpenAI coverage pending after blob restore.
    case = dict(raw.get("case") or {})
    case.pop("closed", None)
    case["research_done"] = False
    case["openai_coverage_pending"] = True
    raw["case"] = case
    opp.raw_evidence = raw
    return {
        "ok": True,
        "action": ACTION_DUAL_PASS,
        "reopened": ACTION_DOC_CAPTURE,
        "complete": False,
        "queued": True,
        "skipped": "no_extracted_text_reopened_docs",
        "reason": reason,
    }


def _normalize_storage_path(raw_path: str | None) -> str | None:
    """Resolve durable blob paths across hosts (Windows laptop paths → /data).

    Package rows often store absolute Windows paths from a local agent run.
    Slash-normalization alone still misses the Railway volume; reuse the
    package resolver so dual-pass opens ``/data/package_blobs/<hash>...``.
    """
    if not raw_path:
        return None
    text = str(raw_path).strip()
    if not text:
        return None
    try:
        from m3.research.package import _resolve_doc_storage_path

        resolved = _resolve_doc_storage_path(text)
        if resolved is not None:
            return resolved.as_posix()
    except Exception:
        pass
    return text.replace("\\", "/")


def _package_blob_kind(filename: str | None, data: bytes) -> str:
    """Detect pdf/xlsx/docx for durable blobs (often extensionless content-hash paths).

    Prod duals were falling back to short ``stored_excerpt`` text because
    ``Path(storage_path).suffix`` is empty for ``/data/package_blobs/.../hash``
    names, so XLSX/DOCX never reached their extractors and Worth stayed blocked
    on ``package_prep_truncated``.
    """
    name = (filename or "").lower().replace("\\", "/")
    base = name.rsplit("/", 1)[-1]
    if base.endswith(".pdf") or ".pdf" in base:
        return "pdf"
    if base.endswith((".xlsx", ".xlsm", ".xls")) or any(
        token in base for token in (".xlsx", ".xlsm", ".xls")
    ):
        return "xlsx"
    if base.endswith((".docx", ".doc")) or ".docx" in base or base.endswith(".doc"):
        return "docx"
    if data[:4] == b"%PDF":
        return "pdf"
    if data[:2] == b"PK":
        head = data[:20000]
        if b"spreadsheetml" in head or b"xl/" in head or b"xl\\" in head:
            return "xlsx"
        if b"wordprocessingml" in head or b"word/" in head:
            return "docx"
        # OOXML without clear marker — prefer xlsx when filename hints spreadsheet.
        if any(tok in base for tok in ("sheet", "xls", "workbook", "questions", "pricing")):
            return "xlsx"
        return "docx"
    return "unknown"


def _load_package_pages(
    db: Session,
    opp: Opportunity,
    *,
    extract_if_missing: bool = True,
    allow_ocr: bool = True,
    force_refresh: bool = False,
) -> tuple[Any, dict[int, str], dict[str, Any]]:
    """Load every local package document for dual-pass / deterministic assist.

    Returns ``(package, pages, prep_meta)``. Pages are 1-indexed across the
    whole package and backed by the persistent content-hash + version cache in
    ``m3.research.documents.extract_document_pages_cached``.
    When ``extract_if_missing=False``, uncached blobs are NOT parsed inline so
    the 20s free lane never times out running raw PDF/OCR extraction.
    Silent truncation is forbidden: any omission is recorded in ``prep_meta``.
    """
    import hashlib
    from pathlib import Path

    from m3.models import PackageDocument, SolicitationPackage
    from m3.research.documents import (
        EXTRACTION_VERSION,
        extract_document_pages_cached,
        load_extracted_document_cache,
    )

    empty_meta: dict[str, Any] = {
        "documents_identified": 0,
        "documents_downloaded": 0,
        "documents_extracted": 0,
        "documents_failed": 0,
        "docs_omitted": 0,
        "pages_total": 0,
        "pages_extracted": 0,
        "pages_failed": 0,
        "char_count": 0,
        "truncated": False,
        "document_rows": [],
        "package_content_hash": None,
        "extraction_version": EXTRACTION_VERSION,
        "cache_hits": 0,
        "cache_misses": 0,
        "needs_extraction": False,
        "prepared_at": _utc(),
    }
    pkg = (
        db.query(SolicitationPackage)
        .filter(SolicitationPackage.opportunity_id == opp.id)
        .order_by(SolicitationPackage.updated_at.desc())
        .first()
    )
    if not pkg:
        return None, {}, empty_meta

    docs = (
        db.query(PackageDocument)
        .filter(PackageDocument.package_id == pkg.id)
        .order_by(PackageDocument.created_at.asc())
        .all()
    )
    pages: dict[int, str] = {}
    idx = 1
    hash_parts: list[str] = []
    meta = dict(empty_meta)
    meta["documents_identified"] = len(docs)
    doc_rows: list[dict[str, Any]] = []

    for doc_i, d in enumerate(docs):
        # Keep drain watchdog alive during extraction / cache load.
        if doc_i == 0 or doc_i % 2 == 0:
            try:
                from m3.research.drain_watchdog import beat as _wd_beat

                _wd_beat(
                    "package_prep",
                    f"{getattr(opp, 'solicitation_number', None) or opp.id}:{doc_i}/{len(docs)}",
                )
            except Exception:
                pass
        display_name = (d.original_filename or d.document_title or d.source_url or "")[:160]
        row: dict[str, Any] = {
            "document_id": str(d.id),
            "name": display_name,
            "download_status": d.download_status,
            "content_hash": d.content_hash,
            "is_amendment": bool(d.is_amendment),
            "version_label": d.version_label,
            "pages_total": 0,
            "pages_extracted": 0,
            "pages_failed": 0,
            "char_count": 0,
            "method": None,
            "extraction_version": EXTRACTION_VERSION,
            "extraction_quality": None,
            "cache_hit": False,
            "truncated_pages": False,
            "package_page_start": None,
            "package_page_end": None,
            "doc_page_numbers": [],
        }
        if str(d.download_status or "") == "downloaded" or d.storage_path:
            meta["documents_downloaded"] += 1

        doc_pages: dict[int, str] = {}
        storage = _normalize_storage_path(d.storage_path)
        if storage:
            try:
                p = Path(storage)
                if p.is_file():
                    if d.storage_path != storage:
                        d.storage_path = storage
                    data = p.read_bytes()
                    actual_hash = hashlib.sha256(data).hexdigest()
                    if d.content_hash != actual_hash:
                        d.content_hash = actual_hash
                    row["content_hash"] = actual_hash
                    kind = _package_blob_kind(display_name, data)
                    if kind == "unknown":
                        kind = _package_blob_kind(p.name, data)
                    row["blob_kind"] = kind

                    cached = (
                        None
                        if force_refresh
                        else load_extracted_document_cache(
                            actual_hash, version=EXTRACTION_VERSION
                        )
                    )
                    if cached is not None:
                        extracted = cached
                        meta["cache_hits"] += 1
                    elif not extract_if_missing:
                        # Free-lane fast path: never run uncached raw extraction
                        # under the 20s free timeout; yield to extraction worker.
                        meta["cache_misses"] += 1
                        meta["needs_extraction"] = True
                        row["needs_extraction"] = True
                        doc_rows.append(row)
                        continue
                    else:
                        meta["cache_misses"] += 1
                        extracted = extract_document_pages_cached(
                            data,
                            filename=display_name or p.name,
                            blob_kind=kind,
                            allow_ocr=allow_ocr,
                            force_refresh=force_refresh,
                        )

                    raw_pages = (
                        extracted.get("pages")
                        if isinstance(extracted.get("pages"), dict)
                        else {}
                    )
                    row["cache_hit"] = bool(extracted.get("cache_hit"))
                    row["method"] = extracted.get("method") or kind
                    row["extraction_quality"] = extracted.get("extraction_quality")
                    row["truncated_pages"] = bool(extracted.get("truncated_pages"))
                    row["pages_failed"] = len(extracted.get("pages_failed") or [])
                    row["ocr_meta"] = extracted.get("ocr_meta") or {}

                    if int(extracted.get("pages_extracted") or 0) > 0:
                        doc_pages = {
                            int(k): str(v or "")
                            for k, v in raw_pages.items()
                            if str(v or "").strip()
                        }
                    else:
                        doc_pages = {}
                        row["failure"] = str(extracted.get("reason") or f"{kind}_extract_empty")

                    if row["truncated_pages"] or not doc_pages:
                        meta["truncated"] = True

                    # Preserve document-level extraction evidence on PackageDocument.meta.
                    try:
                        d_meta = dict(d.meta or {}) if isinstance(d.meta, dict) else {}
                        d_meta["extracted_cache"] = {
                            "content_hash": actual_hash,
                            "extraction_version": EXTRACTION_VERSION,
                            "page_count": int(extracted.get("page_count") or len(doc_pages)),
                            "pages_extracted": int(extracted.get("pages_extracted") or len(doc_pages)),
                            "pages_failed": len(extracted.get("pages_failed") or []),
                            "char_count": int(extracted.get("char_count") or 0),
                            "method": row["method"],
                            "extraction_quality": row["extraction_quality"],
                            "truncated_pages": row["truncated_pages"],
                            "extracted_at": extracted.get("extracted_at") or _utc(),
                        }
                        d.meta = d_meta
                        if doc_pages and not row["truncated_pages"]:
                            d.extraction_status = "extracted"
                    except Exception:
                        pass
                else:
                    row["missing_blob"] = True
                    # Phantom "downloaded" rows (path recorded, bytes not on volume)
                    # must not silently freeze dual on classification excerpts.
                    meta["truncated"] = True
            except Exception as exc:  # noqa: BLE001
                row["method"] = f"load_error:{type(exc).__name__}"

        if not doc_pages:
            excerpt = (d.extracted_excerpt or "").strip()
            if excerpt:
                doc_pages = {1: excerpt}
                row["method"] = row["method"] or "stored_excerpt"
                # Excerpts are classification-capped — treat as incomplete prep.
                meta["truncated"] = True
                row["truncated_pages"] = True

        if not doc_pages:
            meta["documents_failed"] += 1
            row["failure"] = row.get("failure") or d.failure_reason or "no_extractable_text"
            doc_rows.append(row)
            continue

        meta["documents_extracted"] += 1
        row["pages_total"] = len(doc_pages)
        row["pages_extracted"] = sum(1 for v in doc_pages.values() if str(v).strip())
        row["char_count"] = sum(len(v) for v in doc_pages.values())
        hash_parts.append(str(row.get("content_hash") or row["name"]))
        sorted_local = sorted(doc_pages)
        row["package_page_start"] = idx
        row["doc_page_numbers"] = sorted_local
        for _local_i in sorted_local:
            pages[idx] = doc_pages[_local_i]
            idx += 1
        row["package_page_end"] = idx - 1
        doc_rows.append(row)

    meta["document_rows"] = doc_rows
    meta["pages_total"] = len(pages)
    meta["pages_extracted"] = sum(1 for v in pages.values() if str(v).strip())
    meta["pages_failed"] = sum(1 for v in pages.values() if not str(v).strip())
    meta["char_count"] = sum(len(v) for v in pages.values())
    if hash_parts:
        meta["package_content_hash"] = hashlib.sha256(
            "|".join(hash_parts).encode("utf-8")
        ).hexdigest()
    return pkg, pages, meta


def _package_needs_extraction(db: Session, opp: Opportunity) -> bool:
    """Fast read-only check whether any downloaded local document lacks current extraction cache."""
    if db is None:
        return False
    try:
        from m3.models import PackageDocument, SolicitationPackage
        from m3.research.documents import EXTRACTION_VERSION, load_extracted_document_cache
        from pathlib import Path

        pkg = (
            db.query(SolicitationPackage)
            .filter(SolicitationPackage.opportunity_id == opp.id)
            .order_by(SolicitationPackage.updated_at.desc())
            .first()
        )
        if not pkg:
            return False
        docs = (
            db.query(PackageDocument)
            .filter(PackageDocument.package_id == pkg.id)
            .all()
        )
        if not docs:
            return False
        for d in docs:
            storage = _normalize_storage_path(d.storage_path)
            if not storage:
                continue
            p = Path(storage)
            if not p.is_file():
                continue
            h = str(d.content_hash or "").strip()
            if not h:
                return True
            if load_extracted_document_cache(h, version=EXTRACTION_VERSION) is None:
                return True
        return False
    except Exception:
        return False


def extract_package_documents(
    db: Session,
    opp: Opportunity,
    *,
    allow_ocr: bool = True,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Dedicated document extraction stage separated from free-lane and OpenAI steps.

    - Acquires an exclusive cross-process lease so concurrent workers do not overlap.
    - Populates persistent content-hash + version cache for every local document.
    - Persists refreshed ``package_prep`` on ``raw_evidence["dual_pass"]`` and clears
      stale pre-Phase-2 ``package_extract_incomplete`` / ``package_prep_truncated``
      blockers ONLY when complete, untruncated extraction succeeds.
    """
    opp_key = str(getattr(opp, "id", "") or "")
    if opp_key and not claim_opportunity_work(opp_key, lane="doc_extract", ttl_sec=240.0):
        return {"ok": True, "skipped": "opp_inflight", "extracted": False}
    try:
        pkg, pages, prep = _load_package_pages(
            db,
            opp,
            extract_if_missing=True,
            allow_ocr=allow_ocr,
            force_refresh=force_refresh,
        )
        if not pkg:
            return {"ok": False, "error": "package_missing", "extracted": False}
        raw = _raw(opp)
        dual = dict(raw.get("dual_pass") or {}) if isinstance(raw.get("dual_pass"), dict) else {}
        prior_hash = str(dual.get("package_content_hash") or "")
        new_hash = str(prep.get("package_content_hash") or "")
        dual["package_prep"] = prep
        if new_hash and prior_hash and new_hash != prior_hash:
            dual["review_complete"] = False
            dual["coverage_invalidated_reason"] = "package_content_hash_changed"
        if new_hash:
            dual["package_content_hash"] = new_hash

        docs_id = int(prep.get("documents_identified") or 0)
        docs_dl = int(prep.get("documents_downloaded") or 0)
        docs_fail = int(prep.get("documents_failed") or 0)
        docs_omit = int(prep.get("docs_omitted") or 0)
        clean_extract = bool(
            not prep.get("truncated")
            and docs_fail == 0
            and docs_omit == 0
            and (docs_id <= 0 or docs_dl >= docs_id)
            and int(prep.get("char_count") or 0) >= 40
            and int(prep.get("pages_extracted") or 0) > 0
        )
        if clean_extract:
            if dual.get("coverage_blocker") in {"package_extract_incomplete", "package_prep_truncated"}:
                dual.pop("coverage_blocker", None)
        elif prep.get("truncated") or docs_fail > 0 or docs_omit > 0:
            dual["coverage_blocker"] = "package_extract_incomplete"
        raw["dual_pass"] = dual
        opp.raw_evidence = raw
        try:
            from sqlalchemy.orm.attributes import flag_modified as _fm

            _fm(opp, "raw_evidence")
        except Exception:
            pass
        db.add(opp)
        return {
            "ok": True,
            "extracted": True,
            "clean": clean_extract,
            "pages_total": int(prep.get("pages_total") or 0),
            "pages_extracted": int(prep.get("pages_extracted") or 0),
            "char_count": int(prep.get("char_count") or 0),
            "cache_hits": int(prep.get("cache_hits") or 0),
            "cache_misses": int(prep.get("cache_misses") or 0),
            "truncated": bool(prep.get("truncated")),
            "documents_failed": docs_fail,
            "extraction_version": prep.get("extraction_version"),
        }
    finally:
        if opp_key:
            release_opportunity_work(opp_key)


def run_package_extraction_batch(
    *,
    limit: int = 8,
    max_workers: int = 3,
    stop_at_monotonic: float | None = None,
) -> dict[str, Any]:
    """Run separated document extraction for pending dual-pass packages with stale/missing cache.

    Runs under ``STEP_TIMEOUT_EXTRACT_SEC`` (180s) — never under the 20s free-lane
    timeout and never competing with OpenAI request timeouts.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from m3.db import SessionLocal
    from m3.research.documents import EXTRACTION_VERSION
    from m3.research.drain_watchdog import STEP_TIMEOUT_EXTRACT_SEC, run_with_timeout

    t0 = _time_mod.monotonic()
    db = SessionLocal()
    candidates: list[str] = []
    try:
        rows = (
            db.query(Opportunity)
            .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
            .filter(
                or_(
                    Opportunity.raw_evidence.contains(
                        {PIPELINE_KEY: {"next_action": ACTION_DUAL_PASS}}
                    ),
                    Opportunity.raw_evidence.contains(
                        {PIPELINE_KEY: {"next_action": ACTION_WORTH_GATE}}
                    ),
                )
            )
            .order_by(Opportunity.deadline_at.asc().nulls_last(), Opportunity.updated_at.desc())
            .limit(400)
            .all()
        )
        now = datetime.now(timezone.utc)
        eligible: list[tuple[int, float, str]] = []
        for opp in rows:
            if not _is_actionable_unexpired(opp, now=now):
                continue
            raw = _raw(opp)
            pr = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
            if int(pr.get("downloaded_count") or 0) <= 0:
                continue
            dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
            if _dual_review_complete(dual):
                continue
            prep = dual.get("package_prep") if isinstance(dual.get("package_prep"), dict) else {}
            stale_ver = str(prep.get("extraction_version") or "") != EXTRACTION_VERSION
            needs = stale_ver or (not prep) or _package_needs_extraction(db, opp)
            if not needs:
                continue
            pages_hint = _persisted_prep_pages_total(raw)
            # Prioritize unmeasured / small packages first so quick wins land fast,
            # while still advancing larger packages steadily.
            size_rank = 0 if pages_hint <= OPENAI_FIRST_PASS_PAGE_SOFT_CAP else (1 if pages_hint <= OPENAI_MEDIUM_PACKAGE_PAGE_CAP else 2)
            dl = getattr(opp, "deadline_at", None)
            if dl is not None:
                if dl.tzinfo is None:
                    dl = dl.replace(tzinfo=timezone.utc)
                dl_rank = (dl - now).total_seconds()
            else:
                dl_rank = 1e12
            eligible.append((size_rank, dl_rank, str(opp.id)))
        eligible.sort(key=lambda x: (x[0], x[1]))
        candidates = [oid for _, _, oid in eligible[: max(1, int(limit))]]
    finally:
        db.close()

    if not candidates:
        return {"ok": True, "candidates": 0, "extracted": 0, "clean": 0, "skipped": 0, "errors": 0}

    def _one(oid: str) -> dict[str, Any]:
        if stop_at_monotonic is not None and _time_mod.monotonic() >= float(stop_at_monotonic):
            return {"ok": True, "skipped": "wall_stop"}

        def _work() -> dict[str, Any]:
            sdb = SessionLocal()
            try:
                try:
                    uid = UUID(oid)
                except Exception:
                    uid = oid  # type: ignore[assignment]
                o2 = sdb.get(Opportunity, uid)
                if o2 is None:
                    return {"ok": False, "error": "missing_opp"}
                out = extract_package_documents(sdb, o2, allow_ocr=True, force_refresh=False)
                sdb.commit()
                return out
            except Exception as exc:  # noqa: BLE001
                try:
                    sdb.rollback()
                except Exception:
                    pass
                return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:180]}
            finally:
                sdb.close()

        ok_step, res = run_with_timeout(
            _work,
            timeout_sec=STEP_TIMEOUT_EXTRACT_SEC,
            label=f"doc_extract:{oid[:12]}",
        )
        return res if isinstance(res, dict) else {"ok": ok_step}

    extracted = 0
    clean = 0
    skipped = 0
    errors = 0
    workers = max(1, min(int(max_workers or 3), len(candidates), 4))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_one, oid) for oid in candidates]
        for fut in as_completed(futs):
            res = fut.result() or {}
            if res.get("extracted"):
                extracted += 1
                if res.get("clean"):
                    clean += 1
            elif res.get("skipped"):
                skipped += 1
            elif not res.get("ok"):
                errors += 1

    return {
        "ok": True,
        "candidates": len(candidates),
        "extracted": extracted,
        "clean": clean,
        "skipped": skipped,
        "errors": errors,
        "elapsed_sec": round(_time_mod.monotonic() - t0, 2),
    }


def _profile_fields_ok(dual: dict[str, Any]) -> tuple[bool, bool, bool]:
    from m3.research.research_complete import normalize_award_type, shipping_terms_ok

    lines = dual.get("line_items") if isinstance(dual.get("line_items"), list) else []
    usable = [
        it
        for it in lines
        if isinstance(it, dict)
        and str(it.get("description") or "").strip()
        and str(it.get("quantity") or "").strip()
    ]
    award = dual.get("award_basis") if isinstance(dual.get("award_basis"), dict) else {}
    ship = (
        dual.get("shipping_delivery") if isinstance(dual.get("shipping_delivery"), dict) else {}
    )
    award_ok = normalize_award_type(award.get("type")) != "unknown"
    ship_ok, _fob, _freight = shipping_terms_ok(ship)
    return bool(usable), award_ok, ship_ok


def _dual_pass_free_movable(raw: dict[str, Any]) -> bool:
    """True when free drain can still advance this dual_pass row toward Worth.

    Empty packages reopen into doc_capture (PDF budget). Incomplete buying
    profiles with downloaded docs can be filled by deterministic extractors
    without OpenAI — skipping those on free rounds stranded ~6k rows and
    capped Worth yield far below the 30–40/day target.

    Rows that already exhausted free+bounded profile retries are NOT free-
    movable — treating them as such burned every worth-path focus slot on
    no-ops while OpenAI spend and PDF downloads froze overnight.
    """
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    pr = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
    downloaded = int(pr.get("downloaded_count") or 0)
    empty_pkg = dual.get("reason") == "no_extracted_text_yet" or downloaded <= 0
    if empty_pkg:
        return True
    if int(dual.get("profile_retry_count") or 0) >= 2:
        return False
    lines_ok, award_ok, ship_ok = _profile_fields_ok(dual)
    if lines_ok and award_ok and ship_ok and _dual_review_complete(dual):
        return False
    return downloaded > 0


def _apply_free_deterministic_profile(
    opp: Opportunity, pages: dict[int, str], existing: dict[str, Any]
) -> dict[str, Any]:
    """Fill blank shipping/award/lines from local text — no OpenAI spend."""
    from m3.research.dual_pass_analysis import apply_deterministic_buying_profile

    if not pages:
        return existing
    full_text = "\n".join(str(pages.get(p) or "") for p in sorted(pages))
    if not full_text.strip():
        return existing
    lines = existing.get("line_items") if isinstance(existing.get("line_items"), list) else []
    award = existing.get("award_basis") if isinstance(existing.get("award_basis"), dict) else {}
    ship = (
        existing.get("shipping_delivery")
        if isinstance(existing.get("shipping_delivery"), dict)
        else {}
    )
    det = apply_deterministic_buying_profile(
        text=full_text,
        line_items=list(lines),
        award_basis=dict(award),
        shipping_delivery=dict(ship),
    )
    out = dict(existing)
    out["line_items"] = det.get("line_items") or lines
    out["award_basis"] = det.get("award_basis") or award
    out["shipping_delivery"] = det.get("shipping_delivery") or ship
    out["deterministic_buying_profile"] = det.get("deterministic") or {}
    out["deterministic_applied_at"] = _utc()
    lines_ok, award_ok, ship_ok = _profile_fields_ok(out)
    if lines_ok:
        out["line_items_complete"] = True
    if lines_ok and award_ok and ship_ok:
        # Free recovery succeeded — do not burn a paid retry stamp.
        out["line_item_profile_attempted_at"] = out.get("line_item_profile_attempted_at") or _utc()
        out["profile_recovered_deterministic"] = True
        out["verified_local_schedule"] = True
    return out


def requeue_blank_buying_profiles(
    db: Session, *, batch_size: int = 200, max_rows: int | None = None
) -> dict[str, Any]:
    """DB-only overnight kick: reset blank dual_pass profiles and enqueue everyone.

    Safe to run from a laptop against prod DB (no /data volume required). The
    live funnel drain then re-enters dual_pass on the service with local PDFs.
    Uses offset/limit batches (not yield_per) so commits do not kill the cursor.
    """
    requeued = 0
    already = 0
    no_dual = 0
    samples: list[dict[str, Any]] = []
    bs = max(25, int(batch_size))
    ids_q = (
        db.query(Opportunity.id)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .order_by(Opportunity.id.asc())
    )
    if max_rows:
        ids_q = ids_q.limit(int(max_rows))
    ids = [r[0] for r in ids_q.all()]
    total = len(ids)

    for i in range(0, total, bs):
        chunk = ids[i : i + bs]
        rows = db.query(Opportunity).filter(Opportunity.id.in_(chunk)).all()
        for opp in rows:
            existing = _raw(opp).get("dual_pass")
            existing = existing if isinstance(existing, dict) else {}
            if not existing:
                no_dual += 1
                enqueue_auto_pipeline(opp, reason="overnight_funnel_requeue")
                db.add(opp)
                continue
            lines_ok, award_ok, ship_ok = _profile_fields_ok(existing)
            if lines_ok and award_ok and ship_ok:
                already += 1
                apply_worth_reviewing_flag(opp)
                db.add(opp)
                continue
            updated = dict(existing)
            updated.pop("line_item_profile_attempted_at", None)
            updated["profile_retry_count"] = 0
            updated["profile_retry_reason"] = "owner_audit_extractor_reteach_requeue"
            updated["profile_requeue_at"] = _utc()
            raw = _raw(opp)
            raw["dual_pass"] = updated
            opp.raw_evidence = raw
            state = pipeline_state(opp)
            state["completed"] = [
                a for a in (state.get("completed") or []) if a != ACTION_DUAL_PASS
            ]
            state["outstanding"] = list(
                set(state.get("outstanding") or []) | {ACTION_DUAL_PASS}
            )
            state["next_action"] = ACTION_DUAL_PASS
            save_pipeline_state(opp, state)
            enqueue_auto_pipeline(opp, reason="overnight_profile_reteach")
            db.add(opp)
            requeued += 1
            if len(samples) < 20:
                samples.append(
                    {
                        "title": (opp.title or "")[:70],
                        "source": opp.source_key,
                        "sol": opp.solicitation_number,
                    }
                )
        db.commit()
        print(
            f"requeue_progress done={min(i + bs, total)}/{total} "
            f"blank={requeued} ok={already} no_dual={no_dual}",
            flush=True,
        )
    return {
        "ok": True,
        "total": total,
        "already_ok": already,
        "blank_profile_requeued": requeued,
        "no_dual_enqueued": no_dual,
        "samples": samples,
    }


def backfill_deterministic_buying_profiles(
    db: Session, *, limit: int = 500
) -> dict[str, Any]:
    """Owner overnight: fill blank buying profiles from local text; requeue the rest.

    Always resets burned profile_retry stamps on incomplete rows so the live
    funnel drain re-enters dual_pass (where free deterministic recovery +
    bounded OpenAI retry run against the /data volume).
    """
    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .order_by(Opportunity.updated_at.desc())
        .limit(max(1, int(limit)))
        .all()
    )
    scanned = 0
    improved = 0
    already_ok = 0
    no_text = 0
    requeued = 0
    samples: list[dict[str, Any]] = []
    for opp in rows:
        scanned += 1
        existing = _raw(opp).get("dual_pass")
        existing = existing if isinstance(existing, dict) else {}
        if not existing:
            continue
        lines_ok, award_ok, ship_ok = _profile_fields_ok(existing)
        if lines_ok and award_ok and ship_ok:
            already_ok += 1
            # Still settle Worth Reviewing under the corrected gates.
            apply_worth_reviewing_flag(opp)
            db.add(opp)
            continue

        updated = dict(existing)
        _pkg, pages, _prep = _load_package_pages(db, opp)
        if pages:
            updated = _apply_free_deterministic_profile(opp, pages, existing)
        else:
            no_text += 1

        # Reset retry stamps so production dual_pass re-runs with new extractors.
        updated.pop("line_item_profile_attempted_at", None)
        updated["profile_retry_count"] = 0
        updated["profile_retry_reason"] = "owner_audit_extractor_reteach_requeue"
        updated["profile_requeue_at"] = _utc()

        n_ok, a_ok, s_ok = _profile_fields_ok(updated)
        raw = _raw(opp)
        raw["dual_pass"] = updated
        opp.raw_evidence = raw

        state = pipeline_state(opp)
        completed = [a for a in (state.get("completed") or []) if a != ACTION_DUAL_PASS]
        state["completed"] = completed
        outstanding = list(set(state.get("outstanding") or []) | {ACTION_DUAL_PASS})
        state["outstanding"] = outstanding
        state["next_action"] = ACTION_DUAL_PASS
        save_pipeline_state(opp, state)

        if n_ok and a_ok and s_ok:
            _step_value_research(opp)
            apply_worth_reviewing_flag(opp)
            improved += 1
        enqueue_auto_pipeline(opp, reason="deterministic_profile_backfill")
        db.add(opp)
        requeued += 1
        if len(samples) < 25:
            samples.append(
                {
                    "id": str(opp.id),
                    "title": (opp.title or "")[:80],
                    "lines": n_ok,
                    "award": a_ok,
                    "shipping": s_ok,
                    "had_text": bool(pages),
                    "det": updated.get("deterministic_buying_profile"),
                }
            )
    db.commit()
    return {
        "ok": True,
        "scanned": scanned,
        "improved": improved,
        "already_ok": already_ok,
        "no_text": no_text,
        "requeued": requeued,
        "samples": samples,
    }


def _step_dual_pass(db: Session, opp: Opportunity, *, allow_openai: bool) -> dict[str, Any]:
    _bridge_package_quantity(db, opp)
    existing = _raw(opp).get("dual_pass")
    existing = existing if isinstance(existing, dict) else {}
    # Clear illegal deterministic-only "review complete" stamps (owner 2026-12-05).
    if existing.get("document_understanding_method") == "deterministic" or existing.get(
        "openai_skipped_reason"
    ):
        existing = dict(existing)
        existing["review_complete"] = False
        existing.pop("openai_skipped_reason", None)
        if existing.get("document_understanding_method") == "deterministic":
            existing["document_understanding_method"] = "deterministic_assist_only"
        raw_clr = _raw(opp)
        raw_clr["dual_pass"] = existing
        opp.raw_evidence = raw_clr

    review_done = _dual_review_complete(existing)
    lines_ok, award_ok, ship_ok = _profile_fields_ok(existing)
    profile_done = lines_ok and award_ok and ship_ok
    if review_done and profile_done:
        # OpenAI coverage + buying profile already durable — never re-buy.
        return {"ok": True, "action": ACTION_DUAL_PASS, "complete": True, "reused": True}

    # Parked incomplete after reserved retry: never re-enter package load / OpenAI.
    retry_park = int(existing.get("profile_retry_count") or 0)
    if (
        existing.get("parked_incomplete")
        and existing.get("openai_reserved_retry_at")
        and retry_park >= 2
    ):
        return {
            "ok": True,
            "action": ACTION_DUAL_PASS,
            "complete": False,
            "parked": True,
            "park_incomplete_profile": True,
            "skipped": "parked_incomplete_profile",
        }

    # Free lane must NEVER run raw uncached PDF/OCR extraction under the 20s
    # STEP_TIMEOUT_FREE_SEC budget. When local docs are not yet in the
    # persistent content-hashed extraction cache, yield cleanly to the
    # dedicated extraction worker (STEP_TIMEOUT_EXTRACT_SEC).
    if not allow_openai and db is not None and _package_needs_extraction(db, opp):
        return {
            "ok": True,
            "action": ACTION_DUAL_PASS,
            "queued": True,
            "skipped": "awaiting_document_extraction",
        }

    pkg, pages, prep = _load_package_pages(db, opp)
    if not pkg:
        return {"ok": False, "action": ACTION_DUAL_PASS, "error": "package_missing"}

    # Persist prep evidence on every dual_pass attempt (downloaded ≠ analyzed).
    existing = dict(existing)
    existing["package_prep"] = prep
    prior_hash = str(existing.get("package_content_hash") or "")
    new_hash = str(prep.get("package_content_hash") or "")
    if new_hash and prior_hash and new_hash != prior_hash:
        # Package bytes changed — prior OpenAI coverage is not reusable as-is.
        existing["review_complete"] = False
        existing["coverage_invalidated_reason"] = "package_content_hash_changed"
        review_done = False
    if new_hash:
        existing["package_content_hash"] = new_hash
    raw_prep = _raw(opp)
    raw_prep["dual_pass"] = existing
    opp.raw_evidence = raw_prep

    try:
        measured_pages = int(prep.get("pages_total") or 0)
    except (TypeError, ValueError):
        measured_pages = 0

    # Stale download stamps with no durable blob → truncated excerpt only.
    # Re-queue docs instead of looping dual with package_prep_truncated.
    # First heal Windows/host-local storage_path → /data/package_blobs when the
    # bytes already exist (common after laptop downloads + Railway promote).
    missing_blob = any(
        isinstance(row, dict) and row.get("missing_blob")
        for row in (prep.get("document_rows") or [])
    )
    if missing_blob:
        healed = 0
        try:
            from m3.models import PackageDocument
            from m3.research.package import _resolve_doc_storage_path

            for d in (
                db.query(PackageDocument)
                .filter(PackageDocument.package_id == pkg.id)
                .all()
            ):
                resolved = _resolve_doc_storage_path(d.storage_path)
                if resolved is None and d.content_hash:
                    resolved = _resolve_doc_storage_path(
                        f"package_blobs/{(d.content_hash or '')[:2]}/{(d.content_hash or '')[2:4]}/{d.content_hash}.pdf"
                    ) or _resolve_doc_storage_path(str(d.content_hash))
                if resolved is not None and resolved.is_file():
                    new_path = resolved.as_posix()
                    if d.storage_path != new_path:
                        d.storage_path = new_path
                        db.add(d)
                        healed += 1
            if healed:
                db.flush()
                pkg, pages, prep = _load_package_pages(db, opp)
                missing_blob = any(
                    isinstance(row, dict) and row.get("missing_blob")
                    for row in (prep.get("document_rows") or [])
                )
                existing["package_prep"] = prep
                raw_heal = _raw(opp)
                raw_heal["dual_pass"] = existing
                opp.raw_evidence = raw_heal
        except Exception:
            pass
    if missing_blob and (prep.get("truncated") or int(prep.get("pages_total") or 0) <= 1):
        return _reopen_doc_pipeline_for_empty_package(
            opp, reason="missing_blob_truncated_excerpt"
        )

    # Free assist first: FOB/award/qty teachings fill blanks without spend.
    # This never marks OpenAI document understanding complete.
    if pages and (not profile_done):
        existing = _apply_free_deterministic_profile(opp, pages, existing)
        existing["package_prep"] = prep
        raw_det = _raw(opp)
        raw_det["dual_pass"] = existing
        opp.raw_evidence = raw_det
        lines_ok, award_ok, ship_ok = _profile_fields_ok(existing)
        profile_done = lines_ok and award_ok and ship_ok

    # Extraction failed after a prior attempt: clear the one-shot stamp so we retry
    # (bounded). Blanks are dual-pass failure, not Sam outreach.
    retry_count = int(existing.get("profile_retry_count") or 0)
    if review_done and not profile_done and retry_count < 2:
        existing = dict(existing)
        existing.pop("line_item_profile_attempted_at", None)
        existing["profile_retry_count"] = retry_count + 1
        existing["profile_retry_reason"] = "extraction_failed_answers_likely_in_docs"
        raw_fix = _raw(opp)
        raw_fix["dual_pass"] = existing
        opp.raw_evidence = raw_fix
        existing = raw_fix["dual_pass"]
    if not allow_openai:
        return {
            "ok": True,
            "action": ACTION_DUAL_PASS,
            "skipped": "openai_disabled",
            "queued": True,
            "deterministic_applied": bool(existing.get("deterministic_applied_at")),
        }
    from m3.research.dual_pass_analysis import (
        extract_line_item_profile,
        run_dual_pass_on_text_pages,
    )

    # One profile extraction per package version: unknowns stay unknown
    # (clarifications for humans) instead of burning spend re-asking.
    attempted_at = str(existing.get("line_item_profile_attempted_at") or "")
    pkg_stamp = pkg.updated_at.isoformat() if getattr(pkg, "updated_at", None) else ""
    if review_done and attempted_at and attempted_at >= pkg_stamp and not profile_done:
        # Stamp present but profile still blank after free recovery.
        if retry_count >= 2 and not allow_openai:
            return {
                "ok": True,
                "action": ACTION_DUAL_PASS,
                "complete": False,
                "reused": True,
                "profile_attempted": True,
                "needs_manual_doc_check": True,
                "queued": True,
            }
        if retry_count >= 2 and allow_openai and existing.get("openai_reserved_retry_at"):
            # Already used the reserved paid retry — park so focus moves on.
            return {
                "ok": True,
                "action": ACTION_DUAL_PASS,
                "complete": False,
                "reused": True,
                "profile_attempted": True,
                "needs_manual_doc_check": True,
                "park_incomplete_profile": True,
            }
        if retry_count >= 2 and allow_openai:
            # Reserved OpenAI window: clear stamp once so remaining daily
            # budget can still attempt buying-profile extraction.
            existing = dict(existing)
            existing.pop("line_item_profile_attempted_at", None)
            existing["profile_retry_count"] = retry_count + 1
            existing["openai_reserved_retry_at"] = _utc()
            existing["profile_retry_reason"] = "openai_reserved_window_retry"
            raw_retry = _raw(opp)
            raw_retry["dual_pass"] = existing
            opp.raw_evidence = raw_retry
            attempted_at = ""

    if not pages:
        if review_done and profile_done:
            return {"ok": True, "action": ACTION_DUAL_PASS, "complete": True, "reused": True}
        # Review without extractable text / incomplete profile: reopen docs
        # instead of marking dual_pass complete and idling the row.
        return _reopen_doc_pipeline_for_empty_package(opp)

    # Hard gate: truncated / empty extract must not consume OpenAI dual slots.
    # Preserve mandatory full-document coverage — partial empty packages stay blocked.
    try:
        prep_chars = int(prep.get("char_count") or 0)
    except (TypeError, ValueError):
        prep_chars = 0
    try:
        prep_extracted = int(prep.get("pages_extracted") or 0)
    except (TypeError, ValueError):
        prep_extracted = 0
    try:
        docs_failed = int(prep.get("documents_failed") or 0)
    except (TypeError, ValueError):
        docs_failed = 0
    try:
        docs_omitted = int(prep.get("docs_omitted") or 0)
    except (TypeError, ValueError):
        docs_omitted = 0
    try:
        docs_identified = int(prep.get("documents_identified") or 0)
        docs_downloaded = int(prep.get("documents_downloaded") or 0)
    except (TypeError, ValueError):
        docs_identified, docs_downloaded = 0, 0
    # Full-package coverage is mandatory: any truncate/failed/missing doc blocks paid dual.
    if (
        prep.get("truncated")
        or docs_failed > 0
        or docs_omitted > 0
        or (docs_identified > 0 and docs_downloaded < docs_identified)
        or prep_chars < 40
        or prep_extracted <= 0
    ):
        existing["package_prep"] = prep
        existing["coverage_blocker"] = "package_extract_incomplete"
        existing["review_complete"] = False
        raw_block = _raw(opp)
        raw_block["dual_pass"] = existing
        opp.raw_evidence = raw_block
        return {
            "ok": True,
            "action": ACTION_DUAL_PASS,
            "complete": False,
            "queued": True,
            "skipped": "package_extract_incomplete",
            "prep_truncated": bool(prep.get("truncated")),
            "documents_failed": docs_failed,
            "docs_omitted": docs_omitted,
            "documents_identified": docs_identified,
            "documents_downloaded": docs_downloaded,
            "char_count": prep_chars,
            "pages_extracted": prep_extracted,
        }

    try:
        if review_done:
            # Review already kept. Only pay for profile extraction when dual-pass
            # left blanks — never re-buy a complete buying profile.
            if profile_done:
                existing["package_prep"] = prep
                existing["package_content_hash"] = prep.get("package_content_hash")
                raw_ok = _raw(opp)
                raw_ok["dual_pass"] = existing
                opp.raw_evidence = raw_ok
                return {
                    "ok": True,
                    "action": ACTION_DUAL_PASS,
                    "complete": True,
                    "reused": True,
                    "profile_already_complete": True,
                }
            prof = extract_line_item_profile(
                identity_key=str(opp.external_key or opp.id),
                solicitation_number=opp.solicitation_number,
                document_name=str(opp.title or "solicitation")[:120],
                pages_text=pages,
                db=db,
                user_id=None,
                max_segments=None,
            )
            raw = _raw(opp)
            rec = dict(raw.get("dual_pass") or {})
            rec["line_items"] = prof.get("line_items") or []
            rec["line_items_complete"] = bool(prof.get("line_items_complete"))
            rec["award_basis"] = prof.get("award_basis") or {}
            rec["shipping_delivery"] = prof.get("shipping_delivery") or {}
            rec["package_prep"] = prep
            rec["package_content_hash"] = prep.get("package_content_hash")
            rec["actual_cost_usd"] = float(prof.get("actual_cost_usd") or rec.get("actual_cost_usd") or 0)
            if prof.get("clarifications"):
                rec["clarifications"] = (rec.get("clarifications") or []) + prof["clarifications"]
            if prof.get("paused"):
                rec["queued_for_budget"] = True
            else:
                rec["line_item_profile_attempted_at"] = _utc()
            rec["at"] = _utc()
            raw["dual_pass"] = rec
            opp.raw_evidence = raw
            _promote_identity_from_dual_pass(opp)
            _refresh_supplier_then_value(db, opp)
            _refresh_display_title(opp)
            return {
                "ok": True,
                "action": ACTION_DUAL_PASS,
                "complete": not prof.get("paused"),
                "profile_extracted": True,
                "paused": prof.get("paused"),
            }
        # Controlled resumable segmented analysis for packages >40 pages:
        # process bounded segment batches per turn so large packages (40–1000+
        # pages) advance cleanly across step/budget boundaries without starving
        # smaller packages or ever declaring completion prematurely.
        is_large_pkg = measured_pages > OPENAI_FIRST_PASS_PAGE_SOFT_CAP
        batch_cap = OPENAI_LARGE_PACKAGE_SEGMENTS_PER_RUN if is_large_pkg else None
        opp_lease_id = str(getattr(opp, "id", "") or "")
        result = run_dual_pass_on_text_pages(
            identity_key=str(opp.external_key or opp.id),
            solicitation_number=opp.solicitation_number,
            document_name=str(opp.title or "solicitation")[:120],
            pages_text=pages,
            db=db,
            user_id=None,
            max_segments=None,
            max_segments_per_run=batch_cap,
            max_wall_sec=OPENAI_STEP_WALL_BUDGET_SEC,
            package_prep=prep,
            lease_renew_cb=(
                (lambda: renew_opportunity_work(opp_lease_id, lane="openai_dual", ttl_sec=300.0))
                if opp_lease_id
                else None
            ),
        )
        raw = _raw(opp)
        coverage = result.get("coverage") if isinstance(result.get("coverage"), dict) else {}
        prior = dict(raw.get("dual_pass") or {})
        in_progress = bool(result.get("in_progress"))
        reconciliation_ok = (
            bool(result["reconciliation_complete"])
            if "reconciliation_complete" in result
            else (bool(coverage.get("complete_document_review")) and not in_progress)
        )
        dual_record = {
            "ok": bool(result.get("ok", True)),
            # Bid-readiness completeness (all segments + reconciliation + requirements verified).
            "complete": bool(coverage.get("complete_document_review")),
            "in_progress": in_progress,
            "segments_processed": result.get("segments_processed"),
            "segments_total": result.get("segments_total"),
            "segments_remaining": result.get("segments_remaining"),
            "reconciliation_complete": reconciliation_ok,
            "pass2_mode": result.get("pass2_mode"),
            "pass2_segments_run": result.get("pass2_segments_run"),
            "pass2_segments_waived": result.get("pass2_segments_waived"),
            "genuine_full_dual_pass": bool(result.get("genuine_full_dual_pass")),
            "ambiguous_api_quarantine": bool(result.get("ambiguous_api_quarantine")),
            "cost_estimate": result.get("cost_estimate"),
            "discrepancies": result.get("discrepancies") or [],
            "product_identifiers": result.get("product_identifiers") or prior.get("product_identifiers") or [],
            "quantities": result.get("quantities") or prior.get("quantities") or [],
            "summary": {
                k: result.get(k)
                for k in (
                    "coverage",
                    "findings_count",
                    "budget",
                    "paused",
                    "complete",
                    "in_progress",
                    "segments_processed",
                    "segments_total",
                    "segments_remaining",
                )
                if k in result
            },
            "coverage": coverage,
            "package_prep": prep,
            "package_content_hash": prep.get("package_content_hash"),
            "line_items": result.get("line_items") or prior.get("line_items") or [],
            "line_items_complete": bool(result.get("line_items_complete")),
            "award_basis": result.get("award_basis") or prior.get("award_basis") or {},
            "shipping_delivery": result.get("shipping_delivery")
            or prior.get("shipping_delivery")
            or {},
            "clarifications": result.get("clarifications") or [],
            "critical_requirements": result.get("critical_requirements") or prior.get("critical_requirements") or {},
            "deterministic_buying_profile": result.get("deterministic_buying_profile"),
            "document_understanding_method": "openai_dual_pass",
            "actual_cost_usd": round(
                float(prior.get("actual_cost_usd") or 0) + float(result.get("actual_cost_usd") or 0),
                6,
            )
            if in_progress or prior.get("in_progress")
            else float(result.get("actual_cost_usd") or 0),
            # Reused segments bill 0 this run; keep the tokens of the read that paid.
            "input_tokens": result.get("input_tokens") or prior.get("input_tokens"),
            "output_tokens": result.get("output_tokens") or prior.get("output_tokens"),
            "segments_reused": result.get("segments_reused"),
            "model": result.get("model"),
            "analysis_version": result.get("analysis_version"),
            "cache_hits": result.get("cache_hits"),
            "paid_calls": result.get("paid_calls"),
            "analyzed_at": _utc(),
            "at": _utc(),
        }
        if not result.get("paused") and not in_progress:
            dual_record["line_item_profile_attempted_at"] = _utc()
        # Normalize award/shipping so research-complete does not false-fail on
        # LPTA aliases / FOB-destination-without-freight. Never keep
        # line_items_complete=True with zero usable lines.
        from m3.research.research_complete import normalize_award_type, shipping_terms_ok

        ab_heal = (
            dual_record.get("award_basis")
            if isinstance(dual_record.get("award_basis"), dict)
            else {}
        )
        if ab_heal:
            ab_norm = normalize_award_type(ab_heal.get("type"))
            if ab_norm != "unknown":
                healed_ab = dict(ab_heal)
                healed_ab["type"] = ab_norm
                dual_record["award_basis"] = healed_ab
        sh_heal = (
            dual_record.get("shipping_delivery")
            if isinstance(dual_record.get("shipping_delivery"), dict)
            else {}
        )
        ship_ok_heal, fob_h, freight_h = shipping_terms_ok(sh_heal)
        if ship_ok_heal:
            healed_sh = dict(sh_heal or {})
            healed_sh["fob"] = fob_h
            healed_sh["freight_paid_by"] = freight_h
            dual_record["shipping_delivery"] = healed_sh
        dual_record["line_items"] = [
            it
            for it in (dual_record.get("line_items") or [])
            if isinstance(it, dict) and not line_description_is_debris(it.get("description"))
        ]
        usable_lines = [
            it
            for it in dual_record["line_items"]
            if str(it.get("description") or "").strip()
            and str(it.get("quantity") or "").strip()
        ]
        if not usable_lines:
            dual_record["line_items_complete"] = False
        # Owner prerequisite: ALL segments analyzed AND reconciled (never partial).
        dual_record["review_complete"] = (
            False
            if (in_progress or not dual_record.get("reconciliation_complete"))
            else _dual_review_complete(dual_record)
        )
        if (
            in_progress
            or result.get("paused")
            or result.get("budget_exhausted")
            or prep.get("truncated")
            or result.get("error")
        ):
            dual_record["complete"] = False
            dual_record["review_complete"] = False
            dual_record["queued_for_budget"] = bool(
                result.get("paused") or result.get("budget_exhausted")
            )
            if prep.get("truncated"):
                dual_record["coverage_blocker"] = "package_prep_truncated"
        raw["dual_pass"] = dual_record
        opp.raw_evidence = raw
        _promote_identity_from_dual_pass(opp)
        _refresh_supplier_then_value(db, opp)
        _refresh_display_title(opp)
        return {
            "ok": True,
            "action": ACTION_DUAL_PASS,
            "result_ok": result.get("ok"),
            "paused": result.get("paused"),
            "in_progress": in_progress,
            "queued": bool(in_progress or result.get("paused")),
            "complete": bool(dual_record["review_complete"]),
            "actual_cost_usd": dual_record.get("actual_cost_usd"),
            "pages_total": (coverage or {}).get("pages_total"),
            "pages_analyzed": (coverage or {}).get("pages_analyzed"),
            "segments_processed": result.get("segments_processed"),
            "segments_total": result.get("segments_total"),
            "segments_remaining": result.get("segments_remaining"),
        }
    except Exception as exc:  # noqa: BLE001
        raw = _raw(opp)
        raw["dual_pass"] = {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:240], "at": _utc(), "complete": False}
        opp.raw_evidence = raw
        return {"ok": False, "action": ACTION_DUAL_PASS, "error": str(exc)[:200]}


def _step_quote_worthy(db: Session, opp: Opportunity) -> dict[str, Any]:
    """Quote-worthy only via authoritative evidence gate (fail closed)."""
    from m3.research.quote_worthy_gate import apply_quote_worthy_gate

    result = apply_quote_worthy_gate(db, opp)
    return {
        "ok": True,
        "action": ACTION_QUOTE_WORTHY,
        "stage": result.get("stage"),
        "quote_worthy": result.get("quote_worthy"),
        "gate_blockers": (result.get("gate") or {}).get("blockers"),
    }


def _step_sourcing(db: Session, opp: Opportunity) -> dict[str, Any]:
    raw = _raw(opp)
    title = f"Source quote: {(opp.display_title or opp.title or '')[:80]}"
    existing = (
        db.query(Task)
        .filter(
            Task.status == "open",
            Task.category == "sourcing",
            Task.entity_type == "opportunity",
            Task.entity_id == str(opp.id),
        )
        .first()
    )
    if existing:
        raw["sourcing_queue"] = {
            "task_id": str(existing.id),
            "at": _utc(),
            "duplicate_prevented": True,
        }
        opp.raw_evidence = raw
        return {"ok": True, "action": ACTION_SOURCING, "task_id": str(existing.id), "reused": True}

    owner = (
        db.query(User)
        .filter(User.is_active.is_(True))
        .order_by(User.is_primary_owner.desc(), User.created_at.asc())
        .first()
    )
    if owner is None:
        return {"ok": False, "action": ACTION_SOURCING, "error": "no_active_user"}

    fin = dict(raw.get("prelim_financial") or {})
    body_lines = [
        f"Buyer: {opp.buyer_name or 'Unknown'}",
        f"Solicitation: {opp.solicitation_number or 'Unknown'}",
        f"Product: {raw.get('what_they_want') or opp.display_title or opp.title}",
        f"Quantity: {opp.quantity or 'Unknown'}",
        f"Deadline: {opp.deadline_at.isoformat() if opp.deadline_at else 'Unknown'}",
        f"Official: {opp.official_url or ''}",
        f"Internal: /opportunities/{opp.id}",
        f"Max landed cost (planning): {fin.get('max_total_landed_cost')}",
        f"Value class: {(raw.get('value_research') or {}).get('class')}",
        "Do not auto-contact suppliers — use ops supplier workflow.",
    ]
    task = Task(
        title=title,
        body="\n".join(body_lines),
        status="open",
        priority="high",
        category="sourcing",
        assigned_to=owner.id,
        created_by=owner.id,
        entity_type="opportunity",
        entity_id=str(opp.id),
    )
    db.add(task)
    db.flush()
    raw["sourcing_queue"] = {"task_id": str(task.id), "at": _utc(), "duplicate_prevented": False}
    opp.raw_evidence = raw
    return {"ok": True, "action": ACTION_SOURCING, "task_id": str(task.id)}


def advance_one(
    db: Session,
    opp: Opportunity,
    *,
    allow_openai: bool = True,
) -> dict[str, Any]:
    """Execute at most one next research action for an opportunity."""
    from datetime import datetime, timezone

    from m3.config import get_settings

    raw = _raw(opp)
    raw_case = raw.get("case") if isinstance(raw.get("case"), dict) else {}
    busy = raw_case.get("busy")
    busy_at = str(raw_case.get("busy_at") or "")
    # Undated busy (crash/redeploy) and aged locks must not block forever.
    stale = False
    if busy:
        if not busy_at:
            stale = True
        else:
            try:
                started = datetime.fromisoformat(busy_at.replace("Z", "+00:00"))
                stale = (datetime.now(timezone.utc) - started).total_seconds() > 30 * 60
            except ValueError:
                stale = True
    if busy == "four_phase" and not stale:
        return {
            "ok": True,
            "opportunity_id": str(getattr(opp, "id", "")),
            "action": ACTION_DONE,
            "advanced": False,
            "skipped": "four_phase_in_progress",
        }
    if busy == "legacy" and not stale:
        return {
            "ok": True,
            "opportunity_id": str(getattr(opp, "id", "")),
            "action": ACTION_DONE,
            "advanced": False,
            "skipped": "legacy_in_progress",
        }
    if busy and stale:
        raw_case = dict(raw_case)
        raw_case["busy"] = None
        raw_case.pop("busy_at", None)
        raw["case"] = raw_case
        opp.raw_evidence = raw

    # Wave S1: terminal eliminated rows must stop immediately — never burn free
    # supplier/historical steps on disqualified opportunities (e.g. A100/A099).
    if (
        str(raw.get("research_status") or "") == RESEARCH_STATUS_ELIMINATED
        or bool(raw.get("funnel_eliminated"))
    ):
        state = pipeline_state(opp)
        if state.get("next_action") != ACTION_DONE:
            state["next_action"] = ACTION_DONE
            save_pipeline_state(opp, state)
            db.add(opp)
        return {
            "ok": True,
            "opportunity_id": str(getattr(opp, "id", "")),
            "action": ACTION_DONE,
            "advanced": False,
            "skipped": "eliminated_terminal",
        }

    from m3.research.disposition import title_screen_allows_paid

    if not title_screen_allows_paid(raw):
        return {
            "ok": True,
            "opportunity_id": str(getattr(opp, "id", "")),
            "action": ACTION_DONE,
            "advanced": False,
            "skipped": "awaiting_title_wheelhouse_screen",
        }

    # Free worth_reviewing_gate steps must NOT enter four-phase document
    # extraction under STEP_TIMEOUT_FREE_SEC (20s) — that caused recurring
    # 20s timeouts on packages like 15BBNF27R0000001.
    _pre_ladder = decide_next_action(opp)
    if get_settings().four_phase_research_enabled and not (
        not allow_openai and _pre_ladder == ACTION_WORTH_GATE
    ):
        from m3.research.case_flow import advance_four_phase

        four = advance_four_phase(db, opp, allow_openai=allow_openai)
        # Four-phase often parks as closed/not_worth+idle while the funnel
        # ladder still has dual/value/supplier work (stale dual_pass_review
        # seats starved OpenAI spend). Fall through to legacy when the ladder
        # still has a real next step.
        ladder_next = decide_next_action(opp)
        dual_skip = False
        dual_payload = four.get("dual_pass") if isinstance(four.get("dual_pass"), dict) else {}
        if dual_payload.get("skipped") or dual_payload.get("reopened"):
            dual_skip = True
        four_idle = (
            not four.get("advanced")
            or str(four.get("action") or four.get("phase") or "") in {"idle", ACTION_DONE}
            or str(four.get("phase_now") or "") == "idle"
            or dual_skip
        )
        # Never let four-phase monopolize rows that still need dual/worth_gate —
        # openai_coverage_pending was returning advanced=True forever and
        # blocking the legacy dual path that actually sets Worth.
        force_legacy = ladder_next in {
            ACTION_DUAL_PASS,
            ACTION_WORTH_GATE,
            ACTION_VALUE,
            ACTION_DOC_CAPTURE,
            ACTION_PACKAGE,
        } and (
            dual_skip
            or ladder_next in {ACTION_DUAL_PASS, ACTION_WORTH_GATE}
            or str((four.get("dual_pass") or {}).get("reason") or "").startswith("no_extracted")
        )
        if force_legacy:
            four_idle = True
        if (not four_idle and not force_legacy) or ladder_next in {
            ACTION_DONE,
            ACTION_BLOCKED_HUMAN,
        }:
            return four
        # Clear stale four-phase closed so legacy commercial/dual can run.
        raw_fb = _raw(opp)
        case_fb = raw_fb.get("case") if isinstance(raw_fb.get("case"), dict) else {}
        if case_fb.get("closed") or force_legacy:
            case_fb = dict(case_fb)
            case_fb.pop("closed", None)
            case_fb["decide_done"] = False
            if ladder_next == ACTION_DUAL_PASS or force_legacy:
                case_fb["research_done"] = False
                case_fb["openai_coverage_pending"] = True
            case_fb["busy"] = None
            case_fb.pop("busy_at", None)
            case_fb["legacy_fallback_at"] = _utc()
            case_fb["legacy_fallback_reason"] = f"ladder_next:{ladder_next}"
            raw_fb["case"] = case_fb
            opp.raw_evidence = raw_fb
        # Continue into legacy ladder below.
    else:
        four = None

    # Legacy ladder owns the row until the step returns (or TTL expires).
    raw = _raw(opp)
    # Free reuse of already-paid NextBid bodies (no metered calls).
    try:
        from m3.research.nextbid_offline_promote import hydrate_opportunity_from_paid_store

        if not isinstance(raw.get("paid_nextbid_reuse"), dict):
            hydrate_opportunity_from_paid_store(opp)
            raw = _raw(opp)
    except Exception:
        pass
    raw_case = raw.get("case") if isinstance(raw.get("case"), dict) else {}
    raw_case = dict(raw_case)
    raw_case["busy"] = "legacy"
    raw_case["busy_at"] = datetime.now(timezone.utc).isoformat()
    raw["case"] = raw_case
    opp.raw_evidence = raw

    def _release_legacy_busy() -> None:
        cur = _raw(opp)
        c = cur.get("case") if isinstance(cur.get("case"), dict) else {}
        c = dict(c)
        if c.get("busy") == "legacy":
            c["busy"] = None
            c.pop("busy_at", None)
            cur["case"] = c
            opp.raw_evidence = cur

    state = pipeline_state(opp)
    action = decide_next_action(opp)
    state["next_action"] = action
    if action in {ACTION_DONE, ACTION_BLOCKED_HUMAN}:
        save_pipeline_state(opp, state)
        _release_legacy_busy()
        return {"ok": True, "opportunity_id": str(opp.id), "action": action, "advanced": False}

    result: dict[str, Any]
    try:
        if action == ACTION_VALUE:
            result = _step_value_research(opp)
        elif action == ACTION_HISTORICAL:
            result = _step_historical(opp)
        elif action == ACTION_COMPETITIVE:
            result = _step_competitive(opp)
        elif action == ACTION_SUPPLIER:
            result = _step_supplier(db, opp)
        elif action == ACTION_PRELIM_FINANCIAL:
            result = _step_prelim_financial(opp)
        elif action == ACTION_WORTH_GATE:
            # Pre-check only: never set the Worth Reviewing flag here. Record
            # commercial promise (for the final gate) and base doc-research
            # eligibility (authorizes package download + OpenAI dual-pass).
            decision = evaluate_commercial_promise(opp)
            base = doc_research_base_criteria(opp)
            raw = _raw(opp)
            raw["commercial_promise"] = {
                "promising": bool(decision.get("promising")),
                "reasons": decision.get("reasons") or [],
                "blockers": decision.get("blockers") or [],
                "at": _utc(),
            }
            raw["doc_research"] = {
                "eligible": bool(base.get("eligible")),
                "blockers": base.get("blockers") or [],
                "at": _utc(),
            }
            if not decision.get("promising"):
                raw["worth_reviewing_commercial"] = False
                raw["owner_pursuit_review"] = False
                raw.pop("worth_reviewing_at", None)
            opp.raw_evidence = raw
            result = {"ok": True, "action": ACTION_WORTH_GATE, "decision": decision}
            # Value gap at the commercial gate → hist/catalog requeue, not soft idle.
            if not decision.get("promising") and _has_value_gap(
                list(decision.get("blockers") or []), raw
            ):
                rq = requeue_for_verified_pricing(
                    opp, reason="commercial_promise_value_gap_auto"
                )
                result["value_pricing_requeue"] = rq
                if rq.get("requeued"):
                    # Keep worth_gate incomplete so hist/supplier/value re-run.
                    state["completed"] = [
                        c for c in (state.get("completed") or []) if c != ACTION_WORTH_GATE
                    ]
                    state["next_action"] = ACTION_HISTORICAL
                    save_pipeline_state(opp, state)
                    db.add(opp)
                    _release_legacy_busy()
                    return {
                        "ok": True,
                        "opportunity_id": str(opp.id),
                        "action": ACTION_HISTORICAL,
                        "advanced": True,
                        "result": result,
                    }
        elif action == ACTION_DOC_CAPTURE:
            result = _step_doc_capture(db, opp)
            if result.get("queued"):
                # Retrieval pending (e.g. SAM PDF budget): stay outstanding.
                state["outstanding"] = list(
                    set(state.get("outstanding") or []) | {ACTION_DOC_CAPTURE}
                )
                save_pipeline_state(opp, state)
                db.add(opp)
                _release_legacy_busy()
                return {
                    "ok": True,
                    "opportunity_id": str(opp.id),
                    "action": action,
                    "advanced": True,
                    "queued": True,
                    "result": result,
                }
        elif action == ACTION_PACKAGE:
            result = _step_package(db, opp)
        elif action == ACTION_DUAL_PASS:
            result = _step_dual_pass(db, opp, allow_openai=allow_openai)
            if result.get("reopened"):
                # Empty package sent back to doc_capture — do not re-stick
                # dual_pass outstanding (that starved free drain).
                db.add(opp)
                _release_legacy_busy()
                return {
                    "ok": True,
                    "opportunity_id": str(opp.id),
                    "action": action,
                    "advanced": True,
                    "queued": True,
                    "reopened": result.get("reopened"),
                    "result": result,
                }
            if result.get("park_incomplete_profile"):
                # Isolate this opp after free+reserved retries — do NOT mark
                # dual_pass complete. Keep it recoverable as a technical block
                # while the drain continues other opportunities.
                state["outstanding"] = list(
                    set(state.get("outstanding") or []) | {ACTION_DUAL_PASS}
                )
                state["completed"] = [
                    a for a in (state.get("completed") or []) if a != ACTION_DUAL_PASS
                ]
                state["next_action"] = ACTION_DUAL_PASS
                state["blocked_reason"] = "technical:profile_extraction_exhausted_retries"
                state["technical_blocker"] = {
                    "kind": "technical",
                    "stage": ACTION_DUAL_PASS,
                    "reason": "profile_extraction_exhausted_retries",
                    "retryable": True,
                    "at": _utc(),
                }
                save_pipeline_state(opp, state)
                dual_park = _raw(opp).get("dual_pass")
                if isinstance(dual_park, dict):
                    dual_park = dict(dual_park)
                    dual_park["parked_incomplete"] = True
                    dual_park["technical_blocker"] = state["technical_blocker"]
                    dual_park["complete"] = False
                    raw_park = _raw(opp)
                    raw_park["dual_pass"] = dual_park
                    opp.raw_evidence = raw_park
                db.add(opp)
                _release_legacy_busy()
                return {
                    "ok": True,
                    "opportunity_id": str(opp.id),
                    "action": action,
                    "advanced": True,
                    "parked": True,
                    "technical_blocker": True,
                    "result": result,
                }
            if result.get("queued") and not result.get("complete", True):
                # Leave incomplete; retry later when text/budget available.
                state["outstanding"] = list(set(state.get("outstanding") or []) | {ACTION_DUAL_PASS})
                save_pipeline_state(opp, state)
                db.add(opp)
                _release_legacy_busy()
                return {
                    "ok": True,
                    "opportunity_id": str(opp.id),
                    "action": action,
                    "advanced": True,
                    "queued": True,
                    "result": result,
                }
        elif action == ACTION_QUOTE_WORTHY:
            result = _step_quote_worthy(db, opp)
        elif action == ACTION_SOURCING:
            result = _step_sourcing(db, opp)
        else:
            result = {"ok": False, "action": action, "error": "unknown_action"}
    except Exception as exc:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:
            pass
        state["last_error"] = f"{action}:{type(exc).__name__}:{exc}"[:240]
        save_pipeline_state(opp, state)
        db.add(opp)
        _release_legacy_busy()
        return {
            "ok": False,
            "opportunity_id": str(opp.id),
            "action": action,
            "error": str(exc)[:200],
        }

    dual_after = _raw(opp).get("dual_pass") if action == ACTION_DUAL_PASS else None
    dual_after = dual_after if isinstance(dual_after, dict) else {}
    dual_profile_ok = False
    if action == ACTION_DUAL_PASS and dual_after:
        lo, ao, so = _profile_fields_ok(dual_after)
        dual_profile_ok = bool(lo and ao and so)
    if action == ACTION_DUAL_PASS and (
        not _dual_review_complete(dual_after) or not dual_profile_ok
    ):
        state["outstanding"] = list(set(state.get("outstanding") or []) | {ACTION_DUAL_PASS})
        # Do not permanently complete an incomplete dual-pass / blank profile.
    elif result.get("ok", True) or result.get("skipped"):
        # Honest completion: do not retire a step that asks to stay outstanding
        # (tech failure / not attempted). mark_complete defaults True for legacy.
        if result.get("mark_complete", True):
            _mark_done(state, action)
        elif action:
            # Keep outstanding; clear from completed if a prior false-complete ran.
            completed = [c for c in (state.get("completed") or []) if c != action]
            state["completed"] = completed
            state["outstanding"] = list(set(state.get("outstanding") or []) | {action})
        # Wave S1: clear stale last_error once the failing step (or any completed
        # step) subsequently succeeds cleanly so completed rows do not keep stale
        # error banners forever.
        if result.get("ok", True) and not result.get("error"):
            stale_err = str(state.get("last_error") or "")
            if stale_err:
                err_prefix = stale_err.split(":", 1)[0].strip()
                done_steps = set(state.get("completed") or [])
                if err_prefix == str(action or "") or err_prefix in done_steps:
                    state.pop("last_error", None)
        if action == ACTION_DUAL_PASS and result.get("mark_complete", True):
            # Final gate: docs downloaded + OpenAI-read + historical searched
            # + commercial promise → only now may Worth Reviewing be set.
            # Sync dual line qty/MPN into capture, refresh value, then Worth.
            _sync_dual_line_items_into_capture(opp)
            _step_value_research(opp)
            worth_decision = apply_worth_reviewing_flag(opp)
            # Owner failure mode: dual finishes with line items, then idles on
            # value_unproven. Requeue hist/catalog pricing instead of DONE.
            raw_after = _raw(opp)
            blockers = list(
                (worth_decision or {}).get("blockers")
                or raw_after.get("worth_reviewing_blockers")
                or []
            )
            if (
                not raw_after.get("worth_reviewing_commercial")
                and _has_value_gap(blockers, raw_after)
            ):
                rq = requeue_for_verified_pricing(
                    opp, reason="post_dual_value_gap_auto"
                )
                if rq.get("requeued"):
                    state = pipeline_state(opp)
                    state["next_action"] = ACTION_HISTORICAL
                    # Keep dual complete — pricing gap is downstream of docs.
                    save_pipeline_state(opp, state)
                    db.add(opp)
                    _release_legacy_busy()
                    try:
                        from sqlalchemy.orm.attributes import flag_modified

                        flag_modified(opp, "raw_evidence")
                    except Exception:
                        pass
                    return {
                        "ok": True,
                        "opportunity_id": str(opp.id),
                        "action": action,
                        "advanced": True,
                        "next_action": ACTION_HISTORICAL,
                        "value_pricing_requeue": rq,
                        "result": result,
                    }

    save_pipeline_state(opp, state)
    state["next_action"] = decide_next_action(opp)
    save_pipeline_state(opp, state)
    db.add(opp)
    _release_legacy_busy()
    try:
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return {
        "ok": True,
        "opportunity_id": str(opp.id),
        "action": action,
        "advanced": True,
        "next_action": state.get("next_action"),
        "result": result,
    }


def reevaluate_after_supplier_cost(
    db: Session,
    opp: Opportunity,
    *,
    landed_cost: float | None,
    classification: str,
    quote_expired: bool = False,
) -> dict[str, Any]:
    """When Sam records a firm/confirmed supplier cost, re-run readiness automatically."""
    from m3.ops.readiness import evaluate_readiness, persist_readiness
    from m3.research.documents import quantity_is_unspecified

    raw = _raw(opp)
    value = dict(raw.get("value_research") or {})
    amount = value.get("amount") or opp.committed_award_value or opp.estimated_value_max
    firm = classification in {"supplier_quoted", "confirmed_cost"} and landed_cost is not None
    open_live = bool(opp.deadline_at)
    if opp.deadline_at is not None:
        dl = opp.deadline_at
        if dl.tzinfo is None:
            dl = dl.replace(tzinfo=timezone.utc)
        open_live = dl >= datetime.now(timezone.utc)
    pkg = dict(raw.get("package_retrieval") or {})
    dual = dict(raw.get("dual_pass") or {})
    ready = evaluate_readiness(
        product_verified=True,
        solicitation_complete=bool(pkg.get("ok")) or bool(opp.official_url),
        eligibility_verified=None,
        open_live=open_live,
        committed_award_value=opp.committed_award_value,
        has_firm_supplier_quote=firm,
        quote_expired=quote_expired,
        availability_confirmed=firm and classification == "confirmed_cost",
        delivery_feasible=firm and classification == "confirmed_cost",
        firm_quantities_verified=not quantity_is_unspecified(opp.quantity),
        known_disqualifying_obligation=bool(raw.get("known_disqualifying_obligation")),
        proposed_bid_value=float(amount) if amount is not None else None,
        landed_cost=float(landed_cost) if landed_cost is not None else None,
        financing_fees=None,
        owner_cash_required=0,
        compliance_complete=bool(dual.get("complete")),
        bid_docs_complete=False,
        owner_approved_current_version=False,
        submitted=False,
    )
    persist_readiness(db, opp, ready)
    raw = _raw(opp)
    raw["commercial_verification"] = {
        "at": _utc(),
        "classification": classification,
        "landed_cost": landed_cost,
        "stage": ready.get("stage"),
        "bid_ready": ready.get("bid_ready"),
        "quote_worthy": ready.get("quote_worthy"),
    }
    opp.raw_evidence = raw
    # After commercial verification, try financing/sourcing next actions if eligible.
    if ready.get("stage") in {
        "commercially_verified",
        "financeable_candidate",
        "quote_worthy",
        "bid_ready",
    }:
        state = pipeline_state(opp)
        if ACTION_SOURCING not in set(state.get("completed") or []):
            state["next_action"] = ACTION_SOURCING
            save_pipeline_state(opp, state)
    db.add(opp)
    return {"ok": True, "stage": ready.get("stage"), "readiness": ready}


def run_auto_pipeline_pass(
    db: Session,
    *,
    limit: int = 25,
    max_steps_per_opp: int = 3,
    allow_openai: bool = True,
    only_worth_deep: bool = False,
    include_all_active: bool = False,
    focus_limit: int | None = None,
    worth_path_only: bool = False,
    stop_at_monotonic: float | None = None,
) -> dict[str, Any]:
    """Advance queued Active opportunities. Free steps first; OpenAI gated per step.

    worth_path_only: only doc_capture / package / free-movable dual_pass — the
    volume path to Worth Reviewing. stop_at_monotonic: wall-clock cap so one
    pass cannot monopolize the worker for tens of minutes.
    """
    import time as _time

    # Free rounds need a wider deadline window: earliest-deadline rows are often
    # stuck on dual_pass without docs, which used to make free focused=0 while
    # thousands of value_research rows sat just outside a 5000 cut.
    # Worth-path-only scans the doc/dual queues — not 12k value_research rows.
    if worth_path_only:
        candidate_limit = 2500
        rows = (
            db.query(Opportunity)
            .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
            .filter(
                or_(
                    Opportunity.raw_evidence.contains(
                        {"auto_pipeline": {"next_action": ACTION_DUAL_PASS}}
                    ),
                    Opportunity.raw_evidence.contains(
                        {"auto_pipeline": {"next_action": ACTION_DOC_CAPTURE}}
                    ),
                    Opportunity.raw_evidence.contains(
                        {"auto_pipeline": {"next_action": ACTION_PACKAGE}}
                    ),
                )
            )
            .order_by(Opportunity.deadline_at.asc().nulls_last(), Opportunity.updated_at.desc())
            .limit(candidate_limit)
            .all()
        )
    elif allow_openai:
        # OpenAI lane must pull dual-pass / worth-gate rows directly. A plain
        # deadline window of 5k is dominated by doc/package/value churn; after
        # skipping those the pass timed out at focused=0 with $0 spend.
        candidate_limit = 1500
        rows = (
            db.query(Opportunity)
            .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
            .filter(
                or_(
                    Opportunity.raw_evidence.contains(
                        {"auto_pipeline": {"next_action": ACTION_DUAL_PASS}}
                    ),
                    Opportunity.raw_evidence.contains(
                        {"auto_pipeline": {"next_action": ACTION_WORTH_GATE}}
                    ),
                    Opportunity.raw_evidence.contains(
                        {"auto_pipeline": {"next_action": ACTION_QUOTE_WORTHY}}
                    ),
                    Opportunity.raw_evidence.contains({"queued_for_openai_resume": True}),
                    Opportunity.raw_evidence.contains({"high_value_priority": True}),
                    Opportunity.raw_evidence.contains({"finish_line_priority": True}),
                )
            )
            .order_by(Opportunity.deadline_at.asc().nulls_last(), Opportunity.updated_at.desc())
            .limit(candidate_limit)
            .all()
        )
    else:
        candidate_limit = 12000
        rows = (
            db.query(Opportunity)
            .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
            # Deadline-ordered window: the most urgent contracts are always in
            # the candidate set, never starved behind recently-touched rows.
            .order_by(Opportunity.deadline_at.asc().nulls_last(), Opportunity.updated_at.desc())
            .limit(candidate_limit)
            .all()
        )

    try:
        from m3.research.funnel_cohort import (
            cohort_gate_allows,
            funnel_capacity as _funnel_cap,
            funnel_member_id_set,
            is_funnel_member,
        )

        _member_ids = funnel_member_id_set(db, limit=max(200, int(_funnel_cap()) * 2))
        _cohort_full = len(_member_ids) >= int(_funnel_cap())
    except Exception:
        _member_ids = set()
        _cohort_full = False

        def is_funnel_member(o):  # type: ignore[misc]
            return False

        def cohort_gate_allows(o, *, cohort_full, member_ids=None):  # type: ignore[misc]
            return True

    def _priority(o: Opportunity) -> tuple:
        raw = _raw(o)
        pipe = dict(raw.get(PIPELINE_KEY) or {})
        outstanding = set(pipe.get("outstanding") or [])
        # Single-cohort gravity: members first; within them, furthest-along first.
        try:
            from m3.research.funnel_cohort import progress_depth as _pdepth

            member_rank = 0 if (str(o.id) in _member_ids or is_funnel_member(o)) else 1
            catchup_depth = int(_pdepth(o)) if member_rank == 0 else 50
        except Exception:
            member_rank = 1
            catchup_depth = 50
        # Owner-queued one-time historical refreshes go first.
        refresh = 0 if _historical_refresh_pending(o) else 1
        # Prefer dual-pass resumes that can still move. Budget-paused dual-pass
        # must NOT outrank free value/historical work — that starved ~14k rows
        # overnight while focus slots spun on OpenAI-gated no-ops.
        dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
        dual_waiting_budget = bool(dual.get("queued_for_budget"))
        pipe_next = str(pipe.get("next_action") or "")
        # Free rounds must not spin on budget-paused dual-pass. OpenAI lanes
        # (allow_openai=True) exist to resume those rows once daily $ remains.
        dual_outstanding = (
            (ACTION_DUAL_PASS in outstanding or pipe_next == ACTION_DUAL_PASS)
            and (allow_openai or not dual_waiting_budget)
        )
        doc_outstanding = bool(
            {ACTION_DOC_CAPTURE, ACTION_PACKAGE} & outstanding
            or pipe_next in {ACTION_DOC_CAPTURE, ACTION_PACKAGE}
        )
        # Free rounds: prefer empty-package→doc reopen and local deterministic
        # profile recovery (path to Worth). Only deprioritize dual_pass that
        # truly needs OpenAI and cannot move free.
        free_dual_movable = (not allow_openai) and dual_outstanding and _dual_pass_free_movable(raw)
        openai_only_dual = (not allow_openai) and dual_outstanding and not _dual_pass_free_movable(raw)
        if openai_only_dual:
            resume = 1
        else:
            # Doc/package backlog has its own parallel lanes. When allow_openai,
            # do not let those rows monopolize the OpenAI focus batch (that was
            # burning the wall on _step_package timeouts with $0 spend).
            resume = 0 if (
                free_dual_movable
                or ((not allow_openai) and doc_outstanding)
                or ((o.status or "") == "researching" and (allow_openai or not dual_waiting_budget))
                or raw.get("queued_for_openai_resume")
                or (allow_openai and dual_outstanding)
                or (allow_openai and dual_waiting_budget and pipe_next == ACTION_DUAL_PASS)
            ) else 1
        worth = 0 if (
            raw.get("worth_reviewing_commercial") or raw.get("owner_pursuit_review")
        ) else 1
        promise = raw.get("commercial_promise") or {}
        promising = 0 if (worth == 0 or promise.get("promising")) else 1
        # Product supply first — services/construction must not dominate the
        # focus batch (overnight/daytime audits showed custodial/reno noise).
        req = (o.requirement_class or "").lower()
        product_rank = 1 if req in {"services", "service", "construction"} else 0
        # Mis-tagged product_supply (road/LEO/meat) still beat real duals via
        # $100k+ boost. Cheap title regex only here — full classify is too
        # expensive across the OpenAI candidate window.
        shape_penalty = 0
        if allow_openai and service_shape_hit(
            f"{o.title or ''} {o.display_title or ''}"
        ):
            product_rank = 1
            shape_penalty = 1
        # Path-to-Worth before value_research churn: empty dual→docs and local
        # profile recovery are what produce bid-ready packages under the OpenAI
        # cap. Without this, free passes spend thousands of steps on value while
        # ~6k dual_pass_review rows sit without PDFs.
        worth_path = 0 if (free_dual_movable or doc_outstanding) else 1
        # Owner rule: hist unit $ already in hand + missing current qty → pull
        # active solicitation docs next (SAM allowance for active retrieval).
        # Do not burn hist SAM credits; these rows only need current qty to value.
        hist_docs = 1
        sdp = raw.get("sam_doc_priority") if isinstance(raw.get("sam_doc_priority"), dict) else {}
        hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
        if sdp.get("reason") == "hist_unit_price_needs_current_qty":
            hist_docs = 0
        elif (
            int(hist.get("usable_unit_prices") or 0) > 0
            and o.estimated_value_min is None
            and doc_outstanding
        ):
            hist_docs = 0
        # OpenAI rounds: prefer dual_pass with local docs + firm qty that still
        # need real OpenAI coverage — not fake-complete / empty-package junk.
        # Finish small packages first (GPU/scan tools) before 100+ page monsters
        # that burn the 90s OAI slice with $0 spend.
        oai_pref = 0
        pages_rank = 50
        real_done = _dual_review_complete(dual) if dual else False
        if allow_openai:
            pr0 = (
                raw.get("package_retrieval")
                if isinstance(raw.get("package_retrieval"), dict)
                else {}
            )
            dl_n = int(pr0.get("downloaded_count") or 0)
            firm = _current_solicitation_quantity(o) is not None
            if dual_outstanding and not real_done and dl_n > 0 and firm:
                oai_pref = 0
            elif dual_outstanding and not real_done and dl_n > 0:
                oai_pref = 1
            elif dual_outstanding and not real_done:
                oai_pref = 2
            else:
                oai_pref = 3
            if dual_outstanding and not real_done:
                cov_p = dual.get("coverage") if isinstance(dual.get("coverage"), dict) else {}
                prep_p = (
                    dual.get("package_prep") if isinstance(dual.get("package_prep"), dict) else {}
                )
                pages_rank = int(
                    cov_p.get("pages_total")
                    or prep_p.get("pages_total")
                    or dual.get("pages_total")
                    or 40
                )
                pages_rank = max(1, min(pages_rank, 500))
        # Owner rule: prioritize promising $100k+ packages within each tier.
        # Unknown value is NOT a penalty — nearly all inventory is unknown until
        # docs land. Only a positive $100k+ signal boosts; unknowns stay equal.
        # OpenAI lane: do not let mega mis-tags / huge PDFs monopolize the slice.
        high_value = 1
        if raw.get("high_value_priority"):
            high_value = 0
        else:
            vr = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
            try:
                if vr.get("amount") is not None and float(vr.get("amount")) >= 100_000:
                    high_value = 0
            except Exception:
                pass
            if high_value == 1:
                try:
                    if o.estimated_value_min is not None and float(o.estimated_value_min) >= 100_000:
                        high_value = 0
                except Exception:
                    pass
            # Proxy: known hist unit × likely multi-unit buy → treat as high-value
            # doc priority when representative unit alone is already ≥ $10k.
            if high_value == 1 and hist_docs == 0:
                try:
                    unit = float(
                        (hist.get("pricing_profile") or {}).get("representative_unit_price")
                        or 0
                    )
                    if unit >= 10_000:
                        high_value = 0
                except Exception:
                    pass
        # Do NOT strip $100k+/finish-line priority just because a package is
        # >40 pages — that parked Miller/GPU duals behind junk doc churn.
        finish_boost = bool(
            raw.get("finish_line_priority") or raw.get("high_value_priority")
        )
        if allow_openai and (shape_penalty or pages_rank > 40) and not finish_boost:
            high_value = 1
        if finish_boost:
            high_value = 0
            if dual_outstanding and not real_done:
                oai_pref = 0
        # Owner rule (2026-12-03): deadlines drive the queue — soonest
        # deadline first within each tier, so contracts are fully worked
        # before they expire instead of expiring mid-funnel.
        dl = getattr(o, "deadline_at", None)
        if dl is not None:
            if dl.tzinfo is None:
                dl = dl.replace(tzinfo=timezone.utc)
            deadline_rank = (dl - datetime.now(timezone.utc)).total_seconds()
        else:
            deadline_rank = 1e12
        # cohort member → furthest-along → finish_line → worth_path → deadline
        finish_rank = 0 if finish_boost else 1
        return (
            refresh,
            member_rank,
            catchup_depth,
            finish_rank if allow_openai else 0,
            oai_pref if allow_openai else 0,
            product_rank,
            pages_rank if allow_openai else 0,
            shape_penalty if allow_openai else 0,
            worth_path,
            hist_docs,
            high_value,
            resume,
            promising,
            deadline_rank,
            -(o.updated_at.timestamp() if o.updated_at else 0),
        )

    if allow_openai:
        rows = select_fair_openai_dual_queue(rows, priority_fn=_priority)
    else:
        rows = sorted(rows, key=_priority)
    advanced = 0
    details: list[dict[str, Any]] = []
    focused = 0
    timed_out = False
    for scan_i, opp in enumerate(rows):
        if scan_i > 0 and scan_i % 50 == 0:
            try:
                from m3.research.drain_watchdog import beat as _scan_beat

                _scan_beat(
                    "pipeline_scan",
                    f"scanned={scan_i}/{len(rows)} focused={focused} oai={allow_openai}",
                )
            except Exception:
                pass
        if stop_at_monotonic is not None and _time.monotonic() >= float(stop_at_monotonic):
            timed_out = True
            break
        # Completion-first (owner, 2026-12-03): a pass works a focused
        # batch of contracts to a gated/terminal state before touching
        # new ones — 20 finished packages beat 5,000 partial ones.
        if focus_limit is not None and focused >= max(1, int(focus_limit)):
            break
        if not cohort_gate_allows(opp, cohort_full=_cohort_full, member_ids=_member_ids):
            continue
        raw = _raw(opp)
        from m3.research.disposition import title_screen_allows_paid

        if not title_screen_allows_paid(raw):
            continue
        state = raw.get(PIPELINE_KEY)
        eligible = bool(
            state
            or raw.get("openai_kept")
            or raw.get("openai_product_fit")
            or include_all_active
        )
        if not eligible:
            continue
        if not state:
            enqueue_auto_pipeline(
                opp,
                reason="backfill_all_active" if include_all_active else "backfill_openai_product_fit",
            )
        if only_worth_deep and not (
            raw.get("worth_reviewing_commercial") or raw.get("owner_pursuit_review")
        ):
            # Still allow early free research for non-worth rows
            next_a = decide_next_action(opp)
            if next_a in {ACTION_PACKAGE, ACTION_DUAL_PASS, ACTION_QUOTE_WORTHY, ACTION_SOURCING}:
                continue
        # Polite stall-skip: when the unkeyed attachment operational cap is
        # spent, a contract waiting on doc_capture cannot move — don't burn
        # pass slots re-confirming that; contracts behind it with free steps
        # keep advancing (operational cap ≠ proven GSA API exhaustion).
        # Docs already on disk but qty/UI stale: reparse without SAM credits.
        # clin_kt_units_v2 re-runs once for KT/LO CLIN units missed by earlier parse.
        dc0 = raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {}
        if (
            str(dc0.get("status") or "") == "researched"
            and int(dc0.get("text_chars") or 0) > 500
            and dc0.get("quantity") in (None, "")
            and str(dc0.get("reparse_reason") or "") != "clin_kt_units_v2"
        ):
            try:
                reparse_doc_capture_from_package(db, opp)
                db.add(opp)
                raw = _raw(opp)
            except Exception:
                pass
        first_action = decide_next_action(opp)
        # OpenAI lane shares the drain wall with SAM/portal doc workers. Skip
        # doc/package/value churn here so focus spends on dual-pass → Worth —
        # EXCEPT empty packages / finish-line rows: skipping those left Welders/
        # WAPA dual seats with 0 durable pages until owner shortlist force.
        if allow_openai and first_action not in {
            ACTION_DUAL_PASS,
            ACTION_WORTH_GATE,
            ACTION_QUOTE_WORTHY,
        }:
            if first_action in {ACTION_DOC_CAPTURE, ACTION_PACKAGE}:
                pr_oa = (
                    raw.get("package_retrieval")
                    if isinstance(raw.get("package_retrieval"), dict)
                    else {}
                )
                dl_oa = int(pr_oa.get("downloaded_count") or 0)
                finish_oa = bool(
                    raw.get("finish_line_priority")
                    or raw.get("high_value_priority")
                    or raw.get("owner_shortlist")
                )
                empty_oa = dl_oa <= 0 and not pr_oa.get("no_attachments")
                if not (finish_oa or empty_oa):
                    continue
            else:
                continue
        # Do not spend OpenAI focus slots on parked / reused / incomplete-extract duals.
        # Large packages (>40p) are NO LONGER indefinitely deferred — they advance
        # via controlled resumable segment batches interleaved fairly with small packages.
        if allow_openai and first_action == ACTION_DUAL_PASS:
            if not _dual_openai_focus_eligible(raw):
                continue
        # Free/commercial lanes: retire exhausted hist in-place (do not skip and
        # leave next_action=historical_pricing forever — acceptance 2026-12-15).
        if (not allow_openai) and first_action == ACTION_HISTORICAL and _pricing_requeue_exhausted(
            raw
        ):
            try:
                retired = retire_exhausted_hist_pricing_loop(opp)
                if retired.get("retired"):
                    flag_modified = None
                    try:
                        from sqlalchemy.orm.attributes import flag_modified as _fm

                        flag_modified = _fm
                    except Exception:
                        pass
                    if flag_modified is not None:
                        flag_modified(opp, "raw_evidence")
                    db.add(opp)
            except Exception:
                pass
            continue
        state_pre = pipeline_state(opp)
        if first_action == ACTION_SUPPLIER and ACTION_SUPPLIER in set(
            state_pre.get("completed") or []
        ):
            # Stale next_action=supplier while completed — repair pointer, don't spin.
            try:
                nxt_fix = decide_next_action(opp)
                if nxt_fix != ACTION_SUPPLIER:
                    state_pre["next_action"] = nxt_fix
                    save_pipeline_state(opp, state_pre)
                    db.add(opp)
            except Exception:
                pass
            continue
        try:
            from m3.research.drain_watchdog import beat as _pass_beat

            _pass_beat(
                "focus_opp",
                f"{first_action}:{str(getattr(opp, 'solicitation_number', None) or opp.id)[:48]}",
            )
        except Exception:
            pass
        if worth_path_only:
            from m3.config import get_settings as _gs

            case_wp = raw.get("case") if isinstance(raw.get("case"), dict) else {}
            # Four-phase rows still need Understand/docs even when the legacy
            # ladder already decided "idle" / value_research for the same opp.
            four_phase_open = bool(
                _gs().four_phase_research_enabled
                and not case_wp.get("closed")
                and not (
                    case_wp.get("find_done")
                    and case_wp.get("understand_done")
                    and case_wp.get("research_done")
                    and case_wp.get("decide_done")
                )
            )
            # Free rounds cannot finish OpenAI-gated Research — including those
            # rows burned the worth-path window (same opp × max_steps, 0 pages).
            if four_phase_open and not allow_openai and (
                case_wp.get("openai_coverage_pending")
                or (case_wp.get("find_done") and case_wp.get("understand_done"))
            ):
                four_phase_open = False
            if first_action == ACTION_DUAL_PASS and not _dual_pass_free_movable(raw):
                if not four_phase_open:
                    continue
            if first_action not in {ACTION_DOC_CAPTURE, ACTION_PACKAGE, ACTION_DUAL_PASS}:
                if not four_phase_open:
                    continue
        # Incomplete idle is not a finish — reopen funnel members onto the ladder.
        # Soft-idle outsiders still get skipped so they don't burn the focus batch.
        if first_action in {ACTION_DONE, ACTION_BLOCKED_HUMAN}:
            try:
                from m3.research.funnel_cohort import (
                    is_funnel_finished,
                    is_funnel_member,
                    reopen_incomplete_member,
                )

                if (
                    is_funnel_member(opp)
                    and not is_funnel_finished(opp)
                    and reopen_incomplete_member(opp)
                ):
                    db.add(opp)
                    raw = _raw(opp)
                    first_action = decide_next_action(opp)
                    if first_action in {ACTION_DONE, ACTION_BLOCKED_HUMAN}:
                        continue
                else:
                    state_fix = pipeline_state(opp)
                    if ACTION_DUAL_PASS in set(state_fix.get("outstanding") or []):
                        state_fix["outstanding"] = [
                            a
                            for a in (state_fix.get("outstanding") or [])
                            if a != ACTION_DUAL_PASS
                        ]
                        state_fix["next_action"] = ACTION_DONE
                        save_pipeline_state(opp, state_fix)
                        db.add(opp)
                    continue
            except Exception:
                continue
        # Empty-package dual_pass: reopen into doc_capture (free or OpenAI round)
        # while SAM PDF budget remains. Otherwise skip so the focus batch is not
        # burned on no-ops (free focused=0 / OpenAI advanced without spend).
        if first_action == ACTION_DUAL_PASS:
            dual0 = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
            # Technically parked incomplete profile: keep recoverable, but do not
            # monopolize the focus batch — move on to other opportunities.
            if dual0.get("parked_incomplete") and dual0.get("technical_blocker"):
                continue
            pr0 = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
            # Portal / confirmed-empty terminals cannot grow local pages — reopening
            # them into doc_capture↔dual_pass spins the focus batch with 0 downloads.
            if _no_analyzable_local_package(raw):
                state_park = pipeline_state(opp)
                _mark_done(state_park, ACTION_DUAL_PASS)
                state_park["next_action"] = ACTION_DONE
                state_park["outstanding"] = [
                    a for a in (state_park.get("outstanding") or []) if a != ACTION_DUAL_PASS
                ]
                save_pipeline_state(opp, state_park)
                raw_park = _raw(opp)
                dual_park = dict(raw_park.get("dual_pass") or {})
                dual_park.update(
                    {
                        "at": _utc(),
                        "ok": False,
                        "complete": False,
                        "review_complete": False,
                        "skipped_reason": "no_analyzable_local_package",
                        "doc_status": (raw_park.get("doc_capture") or {}).get("status"),
                    }
                )
                raw_park["dual_pass"] = dual_park
                opp.raw_evidence = raw_park
                db.add(opp)
                continue
            empty_pkg = (
                dual0.get("reason") == "no_extracted_text_yet"
                or int(pr0.get("downloaded_count") or 0) <= 0
            )
            if empty_pkg:
                try:
                    from m3.research import sam_budget as _sb

                    pdf_left = _sb.remaining_today(
                        _sb.KIND_PDF, ceiling=_sb.pdf_daily_budget()
                    )
                except Exception:
                    pdf_left = 0
                if pdf_left > 0:
                    _reopen_doc_pipeline_for_empty_package(opp)
                    db.add(opp)
                    raw = _raw(opp)
                    first_action = decide_next_action(opp)
                    if first_action == ACTION_DUAL_PASS:
                        continue
                else:
                    continue
            elif not allow_openai:
                # Free rounds still run deterministic buying-profile recovery
                # when docs are already on disk — that is the main free path
                # into Worth Reviewing under the $1/day OpenAI cap.
                if not _dual_pass_free_movable(raw):
                    continue
        if first_action == ACTION_DOC_CAPTURE:
            try:
                from m3.research import sam_budget as _sb

                if (not _sb.pdf_soft_cap_ignored()) and _sb.remaining_today(
                    _sb.KIND_PDF, ceiling=_sb.pdf_daily_budget()
                ) <= 0:
                    continue
            except Exception:
                pass
        steps = 0
        focused += 1
        while steps < max_steps_per_opp:
            if stop_at_monotonic is not None and _time.monotonic() >= float(stop_at_monotonic):
                timed_out = True
                break
            before = decide_next_action(opp)
            if before in {ACTION_DONE, ACTION_BLOCKED_HUMAN}:
                break
            if before == ACTION_DUAL_PASS and not allow_openai:
                if not _dual_pass_free_movable(_raw(opp)):
                    break
            # Watchdog: each step runs in an isolated session with a soft timeout
            # so one hung opp cannot freeze the drain thread indefinitely.
            from m3.research.drain_watchdog import (
                STEP_TIMEOUT_COMMERCIAL_SEC,
                STEP_TIMEOUT_DOC_SEC,
                STEP_TIMEOUT_FREE_SEC,
                STEP_TIMEOUT_OPENAI_SEC,
                beat as _wd_beat,
                run_with_timeout,
            )

            if before in {ACTION_DOC_CAPTURE, ACTION_PACKAGE}:
                step_timeout = STEP_TIMEOUT_DOC_SEC
            elif before == ACTION_DUAL_PASS and allow_openai:
                step_timeout = STEP_TIMEOUT_OPENAI_SEC
            elif before in {
                ACTION_HISTORICAL,
                ACTION_COMPETITIVE,
                ACTION_SUPPLIER,
                ACTION_VALUE,
                ACTION_PRELIM_FINANCIAL,
            }:
                step_timeout = STEP_TIMEOUT_COMMERCIAL_SEC
            else:
                step_timeout = STEP_TIMEOUT_FREE_SEC
            sol_label = str(getattr(opp, "solicitation_number", None) or opp.id)[:64]
            _wd_beat("advance_one", f"{before}:{sol_label}")
            opp_id = opp.id
            # Persist pre-step reopens so the isolated step sees them, and never
            # sit idle-in-transaction while it runs (Postgres kills at 90s).
            _release_db_txn_before_io(db)

            def _isolated_step() -> dict[str, Any]:
                from m3.db import SessionLocal
                from sqlalchemy.orm.attributes import flag_modified as _fm

                from m3.research.drain_watchdog import metered_work_allowed as _gen_ok

                # A timed-out step keeps running in its thread; never start a
                # second worker on the same row until it finishes.
                claim_key = str(opp_id)
                if not _claim_doc_opp(claim_key):
                    return {"ok": False, "skipped": "opp_inflight", "advanced": False}
                sdb = SessionLocal()
                try:
                    if not _gen_ok():
                        return {
                            "ok": False,
                            "skipped": "watchdog_generation_superseded",
                            "advanced": False,
                        }
                    o2 = sdb.get(Opportunity, opp_id)
                    if o2 is None:
                        return {"ok": False, "error": "missing_opp", "advanced": False}
                    _release_db_txn_before_io(sdb)
                    res = advance_one(sdb, o2, allow_openai=allow_openai)
                    # Superseded workers must not commit stale research overwrites.
                    if not _gen_ok():
                        try:
                            sdb.rollback()
                        except Exception:
                            pass
                        return {
                            "ok": False,
                            "skipped": "watchdog_generation_superseded",
                            "advanced": False,
                        }
                    try:
                        _fm(o2, "raw_evidence")
                    except Exception:
                        pass
                    sdb.add(o2)
                    sdb.commit()
                    return dict(res or {})
                except Exception as exc:  # noqa: BLE001
                    try:
                        sdb.rollback()
                    except Exception:
                        pass
                    return {
                        "ok": False,
                        "error": f"{type(exc).__name__}:{exc}"[:200],
                        "advanced": False,
                    }
                finally:
                    try:
                        sdb.close()
                    except Exception:
                        pass
                    _release_doc_opp(claim_key)

            _ok_step, out = run_with_timeout(
                _isolated_step,
                timeout_sec=step_timeout,
                label=f"{before}:{sol_label}",
            )
            if not isinstance(out, dict):
                out = {"ok": False, "error": "watchdog_bad_result", "advanced": False}
            steps += 1
            advanced += 1 if out.get("advanced") or out.get("ok") else 0
            details.append(out)
            try:
                db.expire(opp)
                db.refresh(opp)
            except Exception:
                pass
            if not _ok_step or out.get("skipped") == "watchdog_step_timeout":
                break
            if not out.get("advanced") or out.get("queued") or out.get("parked"):
                break
            if out.get("action") == before and out.get("error"):
                break
        if timed_out or len(details) >= limit * max_steps_per_opp:
            break
    try:
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    print(
        f"auto_pipeline_pass advanced_steps={advanced} details={len(details)} "
        f"focused={focused} allow_openai={allow_openai} worth_path_only={worth_path_only} "
        f"timed_out={timed_out}",
        flush=True,
    )
    return {
        "ok": True,
        "advanced_steps": advanced,
        "detail_count": len(details),
        "focused": focused,
        "sample": details[:40],
        "allow_openai": allow_openai,
        "include_all_active": include_all_active,
        "worth_path_only": worth_path_only,
        "timed_out": timed_out,
    }


def backfill_existing_through_funnel(
    db: Session,
    *,
    rounds: int = 6,
    limit: int = 150,
    max_steps_per_opp: int = 4,
    allow_openai: bool = True,
) -> dict[str, Any]:
    """Owner backfill: enqueue every Active/researching opportunity and advance the funnel."""
    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(["saved", "pursuing", "researching"]))
        .order_by(Opportunity.updated_at.desc())
        .limit(5000)
        .all()
    )
    enqueued = 0
    for opp in rows:
        # Skip pure service/construction if already classified out of product lane.
        req = (opp.requirement_class or "").lower()
        if req in {"services", "service", "construction"}:
            continue
        # Migration to the strict Worth Reviewing gate: rows flagged under the
        # old order keep their promise decision, but the flag itself is
        # re-earned only after docs download + OpenAI doc-read + historical.
        state = pipeline_state(opp)
        raw0 = _raw(opp)
        if ACTION_WORTH_GATE in set(state.get("completed") or []):
            if not isinstance(raw0.get("commercial_promise"), dict):
                decision = evaluate_commercial_promise(opp)
                raw0["commercial_promise"] = {
                    "promising": bool(decision.get("promising")),
                    "reasons": decision.get("reasons") or [],
                    "blockers": decision.get("blockers") or [],
                    "at": _utc(),
                    "migrated_from_legacy_gate": True,
                }
            if not isinstance(raw0.get("doc_research"), dict):
                base = doc_research_base_criteria(opp)
                raw0["doc_research"] = {
                    "eligible": bool(base.get("eligible")),
                    "blockers": base.get("blockers") or [],
                    "at": _utc(),
                    "migrated_from_legacy_gate": True,
                }
            opp.raw_evidence = raw0
        # SAM packages marked complete before the SAM document bridge existed
        # may hold zero downloads — reopen them so documents actually download.
        if (opp.source_key or "") == "sam_gov":
            state2 = pipeline_state(opp)
            done2 = set(state2.get("completed") or [])
            pkg0 = _raw(opp).get("package_retrieval") or {}
            if ACTION_PACKAGE in done2 and not int(pkg0.get("downloaded_count") or 0):
                state2["completed"] = [
                    a for a in state2["completed"] if a not in {ACTION_PACKAGE, ACTION_DUAL_PASS}
                ]
                save_pipeline_state(opp, state2)
        _bridge_package_quantity(db, opp)
        if raw0.get("owner_pursuit_review") or raw0.get("worth_reviewing_commercial"):
            apply_worth_reviewing_flag(opp)
        elif _dual_review_complete(_raw(opp).get("dual_pass") or {}):
            # Research already complete under the new rules: settle the flag.
            _step_value_research(opp)
            apply_worth_reviewing_flag(opp)
        enqueue_auto_pipeline(opp, reason="owner_funnel_backfill")
        enqueued += 1
        db.add(opp)
    db.commit()

    round_results: list[dict[str, Any]] = []
    for i in range(max(1, int(rounds))):
        # Early rounds: free/deterministic heavy. Later rounds may use OpenAI for dual-pass.
        use_ai = bool(allow_openai) and i >= 2
        round_results.append(
            run_auto_pipeline_pass(
                db,
                limit=limit,
                max_steps_per_opp=max_steps_per_opp,
                allow_openai=use_ai,
                include_all_active=True,
            )
        )

    from m3.ops.services import manual_action_queue, owner_pursuit_candidates

    return {
        "ok": True,
        "enqueued": enqueued,
        "rounds": len(round_results),
        "advanced_steps_total": sum(int(r.get("advanced_steps") or 0) for r in round_results),
        "round_results": [
            {
                "advanced_steps": r.get("advanced_steps"),
                "detail_count": r.get("detail_count"),
                "allow_openai": r.get("allow_openai"),
            }
            for r in round_results
        ],
        "worth_reviewing": len(owner_pursuit_candidates(db, limit=100)),
        "manual_next_steps": manual_action_queue(db, limit=40),
    }
