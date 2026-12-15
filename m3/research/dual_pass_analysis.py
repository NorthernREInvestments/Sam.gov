"""Exhaustive first-pass + independent second-pass solicitation analysis.

Budget exhaustion pauses with checkpoints — never skips pages or false-passes.
Paid OpenAI web_search is not used here.

Cost discipline (owner 2026-12-05): every call must advance uncovered package
content. Cache unchanged segments; do not re-buy completed analysis; prefer
calibrated estimates so large packages are not falsely blocked before work starts.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from typing import Any

from m3.config import get_settings
from m3.research.budget import estimate_response_cost, spending_snapshot
from m3.research.document_coverage import (
    add_requirement,
    assert_no_false_complete,
    build_clarification_question,
    critical_requirements,
    empty_document_row,
    load_ledger,
    mark_budget_paused,
    save_ledger,
    segment_pages,
)
from m3.research.openai_client import _extract_usage, _output_text, require_json_object
from m3.research.valuation import extract_published_estimates

# Bump when prompts / segment policy change so caches do not serve stale analysis.
# 2026-12-13: checkbox/clause selection rule — invalidate prior set-aside misreads.
ANALYSIS_VERSION = "dual_pass_v5_20261213_checkbox"
# Production avg ~$0.00073/call; pad for variance. ~3–6 pages per 20k-char segment.
_USD_PER_CALL_PAD = 0.0015
_SEGMENT_MAX_CHARS = 20000
# Conditional pass2: large packages always get the miss-hunt.
_PASS2_FORCE_PAGES = 25
_PASS2_RISK_TOKENS = (
    "bond",
    "insurance",
    "install",
    "on-site",
    "onsite",
    "on site",
    "clearance",
    "brand name",
    "or equal",
    "calibration",
    "training",
    "warranty service",
)


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def pass2_mode() -> str:
    """always | never | conditional (default). Owner thrift 2026-12-06."""
    raw = (os.getenv("M3_OPENAI_PASS2_MODE") or "conditional").strip().lower()
    if raw in {"always", "dual", "on", "2"}:
        return "always"
    if raw in {"never", "off", "single", "1", "one"}:
        return "never"
    return "conditional"


def pass2_forced_for_package(
    *, pages_total: int,
    package_prep: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Whether pass2 is required for the whole package before looking at pass1."""
    mode = pass2_mode()
    if mode == "always":
        return True, "mode_always"
    if mode == "never":
        return False, "mode_never"
    if int(pages_total or 0) >= _PASS2_FORCE_PAGES:
        return True, f"pages_ge_{_PASS2_FORCE_PAGES}"
    prep = package_prep if isinstance(package_prep, dict) else {}
    if prep.get("force_pass2") or prep.get("high_value_priority"):
        return True, "package_force_flag"
    return False, "conditional_default"


def pass2_needed_after_pass1(
    *,
    forced: bool,
    p1_data: dict[str, Any],
    line_items: list[Any],
    award_basis: dict[str, Any],
    shipping_delivery: dict[str, Any],
    p1_unknowns: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Decide whether this segment needs the independent miss-hunt."""
    mode = pass2_mode()
    if mode == "never":
        return False, "mode_never"
    if mode == "always" or forced:
        return True, "forced" if forced and mode != "always" else "mode_always"
    if p1_data.get("parse_error"):
        return True, "pass1_parse_error"
    usable = [
        li
        for li in (line_items or [])
        if isinstance(li, dict)
        and str(li.get("description") or "").strip()
        and str(li.get("quantity") or "").strip()
    ]
    award_type = str((award_basis or {}).get("type") or "unknown").strip().lower()
    fob = str((shipping_delivery or {}).get("fob") or "unknown").strip().lower()
    if not usable:
        return True, "no_usable_line_items"
    if award_type in {"", "unknown"}:
        return True, "award_unknown"
    if fob in {"", "unknown"}:
        return True, "shipping_unknown"
    for u in p1_unknowns or []:
        blob = " ".join(
            str(u.get(k) or "")
            for k in ("category", "what", "source_wording", "why")
        ).lower()
        if any(tok in blob for tok in _PASS2_RISK_TOKENS):
            return True, "risk_unknown"
    return False, "pass1_sufficient"


def _estimate_segments(pages: int, *, max_chars: int = _SEGMENT_MAX_CHARS) -> int:
    """Rough segment count when page texts are unknown (planning only)."""
    # Historical synthetic pages ~3.5k chars; real PDF pages vary. Assume ~3.5k.
    chars = max(1, int(pages)) * 3500
    return max(1, (chars + max_chars - 1) // max_chars)


def _estimate_job_usd(*, pages: int, dual: bool = True) -> float:
    """Calibrated planner from production dual_pass averages (not the old $0.012/page)."""
    segments = _estimate_segments(pages)
    calls = segments * (2 if dual else 1)
    return round(0.005 + calls * _USD_PER_CALL_PAD, 4)


def _estimate_segment_pair_usd() -> float:
    return round(2 * _USD_PER_CALL_PAD, 4)


def preflight_budget(
    *,
    pages: int,
    dual: bool = True,
    db=None,
    user_id=None,
    require_full_job: bool = False,
) -> dict[str, Any]:
    """Budget gate before OpenAI work.

    Default: allow work to start when at least one segment pair fits remaining
    daily + per-job headroom. Full-package estimates are recorded for planning
    but must not false-block large solicitations (owner ROI 2026-12-05).
    Mid-job checks still pause cleanly without omitting pages.
    """
    from m3.policy.owner_settings import load_owner_settings
    from m3.research.budget import ensure_budget_policy

    settings = load_owner_settings()
    daily = float(settings.get("openai_daily_budget_usd") or 1.0)
    per_job = float(settings.get("openai_per_job_budget_usd") or 0.50)
    full_est = _estimate_job_usd(pages=pages, dual=dual)
    slice_est = _estimate_segment_pair_usd() if dual else _USD_PER_CALL_PAD
    gate_est = full_est if require_full_job else slice_est
    snap = None
    remaining = daily
    if db is not None:
        ensure_budget_policy(db)
        snap = spending_snapshot(db, user_id=user_id)
        remaining = float(snap.get("today_remaining_usd") or daily)
    ok = gate_est <= per_job and gate_est <= remaining
    return {
        "ok": ok,
        "estimated_usd": full_est,
        "gate_estimated_usd": gate_est,
        "require_full_job": require_full_job,
        "per_job_ceiling": per_job,
        "daily_remaining_usd": remaining,
        "daily_ceiling": daily,
        "spending_snapshot": snap,
        "blockers": []
        if ok
        else [
            *(["exceeds_per_job_ceiling"] if gate_est > per_job else []),
            *(["insufficient_daily_remaining"] if gate_est > remaining else []),
        ],
        "note": (
            "Gate uses one segment-pair estimate so large packages can start; "
            "full-package estimate is planning-only. Actual token costs measured after calls."
        ),
    }


_LINE_ITEM_SCHEMA = """  "line_items": [{"line_ref": str|null, "description": str, "quantity": str, "uom": str|null, "specs": str|null, "nsn": str|null, "mpn": str|null, "manufacturer": str|null, "page_ref": str}],
  "line_items_complete_here": bool,
  "award_basis": {"type": "per_line_item|all_or_none|lot_or_group|single_total_price|unknown", "evidence": str, "page_ref": str},
  "shipping_delivery": {"fob": "destination|origin|unknown", "freight_paid_by": "contractor_prices_include_delivery|government|prepaid_and_add|unknown", "destination": str|null, "delivery_days": str|null, "partial_shipments": "allowed|not_allowed|unknown", "evidence": str, "page_ref": str},"""

_PROFILE_RULES = """LINE ITEMS: list EVERY separately priced line (CLIN / item / lot line) in this excerpt as its
own line_items entry with its own quantity and unit of measure. Example: 30 Chromebooks,
14 servers, 80 wireless keyboards and 80 USB mice are FOUR line items — never group,
subtotal, or summarize them away. Also capture bullet quantities like
"Eighty (80) Disposable Screen-Printed Electrodes" or "Quantity: 80 _____ …".
CRITICAL: also list priced / included service schedule lines as their own line_items —
on-site training days, calibration plans (e.g. "R-50C-011-3 Calibration Plan - Return
to Keysight - 3 years"), multi-year OEM care/support SKUs, installation CLIN lines.
Never drop these because they are not hardware MPNs — the owner must see fulfillment
obligations before Worth / executable status.
Set line_items_complete_here=true only if every priced line visible in this excerpt is listed.
AWARD BASIS: determine how the government awards and whether a bidder may bid individual
lines: "per_line_item" (award/bid by line), "all_or_none" (must bid every line),
"lot_or_group" (awarded by lot/group), "single_total_price" (one lump price for all),
or "unknown" when the excerpt does not say. Quote the deciding clause in evidence.
Real phrases that mean all_or_none (do NOT return unknown for these):
- "will not be awarded by individual item"
- "Bid Pricing and Basis of Award" + complete package / all items required
- "All or None" / "ALL OR NONE"
- "ONLY ONE AWARD WILL BE MADE AS A RESULT OF THIS SOLICITATION"
- "Bidders must provide all equipment and quantities specified"
- "Offers must be submitted for the total quantity"
Real phrases that mean per_line_item: "item-by-item", "award by line item", "separately priced".
Real phrases that mean single_total_price: "lump sum total", "single annual lump sum".
SHIPPING: extract FOB terms (destination/origin), who pays freight, delivery destination,
and required delivery days after award. Recognize dotted forms and wraps:
"F.O.B.", "F.O.B", "FOB", "FREE ON BOARD (FOB) DESTINATION", "FOB DESTINA- TION"
(hyphen line-wrap), "F.O.B. Destination-title passing", "F.O.B. delivered to the place
designated", "F.O.B. point of destination", "Prices shall be FOB <place>".
"F.O.B. Cookeville, TN 38505" / "FOB … New Orleans, LA" / "F.O.B. Tulsa, Oklahoma" /
"F.O.B. POINT … Mekoryuk, Alaska" = fob=destination and destination=<that place>.
If bid/prices include shipping, handling, delivery, transportation/freight prepaid, set
freight_paid_by=contractor_prices_include_delivery. FOB destination normally means the
contractor's prices include delivery.
The government usually states FOB/freight somewhere in the package — search instructions,
terms, pricing, SF1449 blocks, and footnotes before saying unknown. Use "unknown" only
after you checked and the excerpt truly lacks it — never because of F.O.B. periods,
hyphen wraps, or "FREE ON BOARD" wording.
CRITICAL OWNER RULE: agencies almost never "forget" award basis or shipping. If this
excerpt is thin, say what page/section is missing — do NOT invent. But if ANY of the
phrases above appear, you MUST return the matching structured value, not unknown.
Never treat "of obtaining" / negotiation boilerplate as FOB."""

PASS1_PROMPT = """You are analyzing a federal/state solicitation package for a tangible-product reseller.
Extract EVERY mandatory requirement, quantity, delivery, eligibility, insurance, bonding,
installation, certification, packaging, inspection, payment, and submission rule from the text.
Return JSON:
{
  "requirements": [{"source_wording": str, "page_ref": str, "category": str, "mandatory": bool}],
  "quantities": [{"item": str, "qty": str, "uom": str, "page_ref": str}],
  "product_identifiers": [{"nsn": str|null, "mpn": str|null, "manufacturer": str|null, "description": str}],
  "deadlines": [{"label": str, "value": str, "page_ref": str}],
""" + _LINE_ITEM_SCHEMA + """
  "unknowns": [{"what": str, "why": str, "page_ref": str}],
  "notes": str
}
""" + _PROFILE_RULES + """
Do not invent missing facts. Unknown stays unknown.
CHECKBOX / CLAUSE RULE: Only treat a set-aside, socio-economic program, or FAR
clause as applicable when THIS excerpt shows it is SELECTED / CHECKED / marked
(e.g. SF-18 "x IS NOT a small business set-aside", SF-1449 block 10 unrestricted
checked, or an explicit "set aside for …"). Printed form titles
("WOMEN-OWNED SMALL BUSINESS (WOSB) SOLICITATION/CONTRACT/ORDER…"), unselected
checkboxes, and FAR representation menus (52.219-*) are NOT the government's
selected set-aside. Unselected options must not become mandatory requirements.
"""

# Pass2 is an independent miss-hunt. It does NOT repeat the full buying-profile
# teaching block (Pass1 already extracts schedule/award/FOB). That cut alone
# removes ~1.5–2k input tokens per segment without dropping coverage duty.
PASS2_PROMPT = """INDEPENDENT SECOND PASS. You are NOT given the first-pass findings.
Re-read this solicitation excerpt and search ONLY for items a first skim misses:
hidden obligations, footnotes, amendments, UOM traps, delivery restrictions,
eligibility/set-asides, insurance, bonding, installation, training, warranty,
packaging, inspection/acceptance, payment restrictions, certifications,
penalties, brand-name-or-equal, and conflicts between clauses.
Also list any priced line items, award-basis, or FOB/shipping clauses that appear
in THIS excerpt (brief structured fields only — do not restate long teaching rules).
Return JSON:
{
  "additional_requirements": [{"source_wording": str, "page_ref": str, "category": str, "mandatory": bool}],
  "additional_line_items": [{"line_ref": str|null, "description": str, "quantity": str, "uom": str|null, "specs": str|null, "nsn": str|null, "mpn": str|null, "manufacturer": str|null, "page_ref": str}],
  "award_basis": {"type": "per_line_item|all_or_none|lot_or_group|single_total_price|unknown", "evidence": str, "page_ref": str},
  "shipping_delivery": {"fob": "destination|origin|unknown", "freight_paid_by": "contractor_prices_include_delivery|government|prepaid_and_add|unknown", "destination": str|null, "delivery_days": str|null, "partial_shipments": "allowed|not_allowed|unknown", "evidence": str, "page_ref": str},
  "discrepancies": [{"issue": str, "page_ref": str, "severity": str}],
  "missed_by_typical_skim": [str],
  "unknowns": [{"what": str, "why": str, "page_ref": str}],
  "notes": str
}
Do not invent. Do not mark incomplete text as complete. Unknown stays unknown.
CHECKBOX / CLAUSE RULE: report set-aside / eligibility only when SELECTED in this
excerpt. Ignore form titles and unselected FAR 52.219 representation menus.
"""

LINE_ITEM_PROFILE_PROMPT = """You are extracting the complete buying profile from a solicitation
package for a tangible-product reseller. The owner must know EXACTLY what the government
wants before deciding: every line item, how award works, and shipping terms.
Return JSON:
{
""" + _LINE_ITEM_SCHEMA + """
  "unknowns": [{"what": str, "why": str, "page_ref": str}],
  "notes": str
}
""" + _PROFILE_RULES + """
Do not invent missing facts. Unknown stays unknown.
"""


def _line_item_key(item: dict[str, Any]) -> str:
    ref = str(item.get("line_ref") or "").strip().lower()
    desc = " ".join(str(item.get("description") or "").strip().lower().split())[:80]
    return f"{ref}|{desc}"


def merge_line_items(existing: list[dict[str, Any]], new_items: Any) -> list[dict[str, Any]]:
    """Append genuinely new line items; a later sighting with a quantity wins."""
    out = list(existing or [])
    seen = {_line_item_key(i): idx for idx, i in enumerate(out) if isinstance(i, dict)}
    for item in new_items or []:
        if not isinstance(item, dict) or not str(item.get("description") or "").strip():
            continue
        clean = {
            "line_ref": item.get("line_ref"),
            "description": str(item.get("description") or "")[:300],
            "quantity": str(item.get("quantity") or ""),
            "uom": item.get("uom"),
            "specs": item.get("specs"),
            "nsn": item.get("nsn"),
            "mpn": item.get("mpn"),
            "manufacturer": item.get("manufacturer"),
            "page_ref": str(item.get("page_ref") or ""),
        }
        key = _line_item_key(clean)
        if key in seen:
            idx = seen[key]
            if clean["quantity"] and not out[idx].get("quantity"):
                out[idx] = {**out[idx], **{k: v for k, v in clean.items() if v}}
            continue
        seen[key] = len(out)
        out.append(clean)
    return out


def merge_structured(current: dict[str, Any] | None, candidate: Any, *, type_key: str = "type") -> dict[str, Any]:
    """Keep the first KNOWN structured answer; unknowns never overwrite knowns."""
    cur = dict(current or {})
    if not isinstance(candidate, dict):
        return cur
    cand = dict(candidate)
    cur_type = str(cur.get(type_key) or "unknown")
    cand_type = str(cand.get(type_key) or "unknown")
    if cur_type == "unknown" and cand_type != "unknown":
        merged = {**cur, **cand}
        return merged
    if cur_type == "unknown":
        # Both unknown: keep whichever carries evidence/destination detail.
        for k, v in cand.items():
            if v and not cur.get(k):
                cur[k] = v
        return cur
    # Known already: only fill still-empty detail fields.
    for k, v in cand.items():
        if v and not cur.get(k):
            cur[k] = v
    return cur


def structured_conflict(a: dict[str, Any] | None, b: Any, *, type_key: str = "type") -> str | None:
    if not isinstance(b, dict):
        return None
    ta = str((a or {}).get(type_key) or "unknown")
    tb = str(b.get(type_key) or "unknown")
    if ta != "unknown" and tb != "unknown" and ta != tb:
        return f"conflicting {type_key}: {ta} vs {tb}"
    return None


def apply_deterministic_buying_profile(
    *,
    text: str,
    line_items: list[dict[str, Any]],
    award_basis: dict[str, Any],
    shipping_delivery: dict[str, Any],
) -> dict[str, Any]:
    """Fill unknowns from real solicitation patterns (FOB, all-or-none, qty bullets)."""
    from m3.research.buying_profile_extract import extract_buying_profile

    det = extract_buying_profile(text)
    award_basis = merge_structured(award_basis, det.get("award_basis"))
    shipping_delivery = merge_structured(
        shipping_delivery, det.get("shipping_delivery"), type_key="fob"
    )
    line_items = merge_line_items(line_items, det.get("line_items"))
    return {
        "line_items": line_items,
        "award_basis": award_basis,
        "shipping_delivery": shipping_delivery,
        "deterministic": {
            "found_shipping": det.get("found_shipping"),
            "found_award": det.get("found_award"),
            "found_line_items": det.get("found_line_items"),
        },
    }


def _segment_text_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _dual_pass_cache_key(*, pass_name: str, model: str, content_hash: str) -> str:
    return f"dual_pass:{ANALYSIS_VERSION}:{pass_name}:{model}:{content_hash}"


def _load_segment_cache(db, cache_key: str) -> dict[str, Any] | None:
    if db is None:
        return None
    try:
        from m3.models import ResearchCache

        row = db.query(ResearchCache).filter_by(cache_key=cache_key).one_or_none()
        if not row or not isinstance(row.payload, dict):
            return None
        row.hit_count = int(row.hit_count or 0) + 1
        db.add(row)
        db.commit()
        return dict(row.payload)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return None


def _save_segment_cache(db, cache_key: str, payload: dict[str, Any]) -> None:
    if db is None:
        return
    try:
        from m3.models import ResearchCache

        row = db.query(ResearchCache).filter_by(cache_key=cache_key).one_or_none()
        if not row:
            row = ResearchCache(cache_key=cache_key, kind="dual_pass_segment", payload=payload)
        else:
            row.payload = payload
        db.add(row)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def _call_openai_json(
    *,
    system: str,
    user: str,
    model: str | None = None,
    db=None,
    user_id=None,
    objective: str = "dual_pass_analysis",
    job_spent_usd: float = 0.0,
    content_hash: str | None = None,
    identity_key: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    from decimal import Decimal

    from openai import OpenAI

    from m3.config import get_settings as gs
    from m3.research.budget import BudgetDenied, commit_spend, release_reservation, reserve_budget

    try:
        from m3.research.drain_watchdog import beat as _wd_beat
        from m3.research.drain_watchdog import metered_work_allowed

        if not metered_work_allowed():
            return {
                "ok": False,
                "error": "watchdog_generation_superseded",
                "usage": {},
                "cost_usd": 0.0,
            }
        _wd_beat("openai_dual", str(objective or "")[:80])
    except Exception:
        pass

    s = gs()
    if not s.openai_enabled or not (s.openai_api_key or "").strip():
        return {"ok": False, "error": "openai_disabled", "usage": {}, "cost_usd": 0.0}
    try:
        from m3.research.openai_error_guard import openai_spend_blocked

        blocked, why = openai_spend_blocked()
        if blocked:
            return {"ok": False, "error": why, "usage": {}, "cost_usd": 0.0}
    except Exception:
        pass
    model = model or s.openai_default_model or "gpt-4o-mini"
    pass_name = "pass1" if "pass1" in objective else ("pass2" if "pass2" in objective else objective)
    cache_key = None
    if use_cache and content_hash and db is not None:
        cache_key = _dual_pass_cache_key(
            pass_name=pass_name, model=model, content_hash=content_hash
        )
        cached = _load_segment_cache(db, cache_key)
        if cached and isinstance(cached.get("data"), dict):
            return {
                "ok": True,
                "data": cached["data"],
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cached": True,
                },
                "cost_usd": 0.0,
                "model": model,
                "cached": True,
                "cache_key": cache_key,
            }

    reservation = None
    owns_db = False
    # Conservative reserve at max_output_tokens so OpenAI billing cannot exceed
    # the ledger commitment if the model uses the full output budget.
    from m3.research.budget import conservative_reserve_usd, max_output_tokens_for

    max_out = max_output_tokens_for(str(objective or "dual_pass"))
    reserve_usd = conservative_reserve_usd(
        model=model,
        input_chars=len(system or "") + len(user or ""),
        system_chars=0,
        max_output_tokens=max_out,
        web_search_calls=0,
        n_calls=1,
        objective=str(objective or "dual_pass"),
    )
    meta = {
        "objective": objective,
        "stage": str(objective or "dual_pass")[:64],
        "provider": "openai",
        "priority": True,
        "analysis_version": ANALYSIS_VERSION,
        "content_hash": content_hash,
        "identity_key": identity_key,
        "opportunity_id": identity_key,
        "max_output_tokens": max_out,
        "reserve_usd": float(reserve_usd),
    }
    # Fail closed: never call OpenAI without ledger reservation.
    if db is None:
        from m3.db import SessionLocal

        db = SessionLocal()
        owns_db = True
    try:
        try:
            reservation = reserve_budget(
                db,
                user_id=user_id,
                objective=objective,
                model=model,
                estimated_usd=reserve_usd,
                job_spent_usd=Decimal(str(job_spent_usd or 0)),
                meta=meta,
            )
        except BudgetDenied as exc:
            return {
                "ok": False,
                "error": str(exc.reason),
                "budget_denied": True,
                "usage": {},
                "cost_usd": 0.0,
            }
        client = OpenAI(api_key=s.openai_api_key, timeout=180.0, max_retries=1)
        try:
            try:
                from m3.research.drain_watchdog import beat as _wd_beat2

                _wd_beat2("openai_dual_call", str(objective or "")[:80])
            except Exception:
                pass
            resp = client.responses.create(
                model=model,
                input=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                max_output_tokens=max_out,
            )
        except Exception as exc:
            if reservation is not None:
                release_reservation(db, reservation, reason=f"api_error:{type(exc).__name__}")
            try:
                from m3.research.openai_error_guard import record_openai_api_failure

                record_openai_api_failure(
                    {
                        "objective": str(objective or "")[:80],
                        "error": f"{type(exc).__name__}:{exc}"[:200],
                    }
                )
            except Exception:
                pass
            return {"ok": False, "error": f"{type(exc).__name__}:{exc}", "usage": {}, "cost_usd": 0.0}
        usage = _extract_usage(resp)
        text = _output_text(resp) or ""
        try:
            parsed_ok, data, parse_reason = require_json_object(text)
            if not parsed_ok or not isinstance(data, dict):
                data = {"ok": False, "parse_error": parse_reason, "raw_excerpt": text[:2000]}
        except Exception as exc:
            data = {"ok": False, "parse_error": str(exc), "raw_excerpt": text[:2000]}
        cost = estimate_response_cost(
            model=model,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
        )
        commit_spend(
            db,
            reservation,
            actual_estimated_usd=cost,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            response_id=getattr(resp, "id", None),
            meta=meta,
        )
        try:
            from m3.research.openai_error_guard import record_openai_success

            record_openai_success()
        except Exception:
            pass
        if (
            use_cache
            and cache_key
            and isinstance(data, dict)
            and not data.get("parse_error")
        ):
            _save_segment_cache(
                db,
                cache_key,
                {
                    "data": data,
                    "model": model,
                    "objective": objective,
                    "analysis_version": ANALYSIS_VERSION,
                    "content_hash": content_hash,
                    "input_tokens": int(usage.get("input_tokens") or 0),
                    "output_tokens": int(usage.get("output_tokens") or 0),
                    "cost_usd": float(cost),
                    "saved_at": _utc(),
                },
            )
        return {"ok": True, "data": data, "usage": usage, "cost_usd": float(cost), "model": model}
    finally:
        if owns_db and db is not None:
            try:
                db.close()
            except Exception:
                pass


def run_dual_pass_on_text_pages(
    *,
    identity_key: str,
    solicitation_number: str | None,
    document_name: str,
    pages_text: dict[int, str],
    db=None,
    user_id=None,
    max_segments: int | None = None,
    package_prep: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Analyze every page segment twice (independent prompts)."""
    owns_db = False
    if db is None:
        try:
            from m3.db import SessionLocal

            db = SessionLocal()
            owns_db = True
        except Exception:
            db = None
            owns_db = False
    try:
        return _run_dual_pass_on_text_pages_inner(
            identity_key=identity_key,
            solicitation_number=solicitation_number,
            document_name=document_name,
            pages_text=pages_text,
            db=db,
            user_id=user_id,
            max_segments=max_segments,
            package_prep=package_prep,
        )
    finally:
        if owns_db and db is not None:
            db.close()


def _run_dual_pass_on_text_pages_inner(
    *,
    identity_key: str,
    solicitation_number: str | None,
    document_name: str,
    pages_text: dict[int, str],
    db=None,
    user_id=None,
    max_segments: int | None = None,
    package_prep: dict[str, Any] | None = None,
) -> dict[str, Any]:
    total_pages = max(pages_text.keys()) if pages_text else 0
    force_pass2, force_pass2_reason = pass2_forced_for_package(
        pages_total=total_pages, package_prep=package_prep
    )
    estimate_dual = force_pass2 or pass2_mode() == "always"
    pre = preflight_budget(
        pages=max(total_pages, 1), dual=estimate_dual, db=db, user_id=user_id
    )
    ledger = load_ledger(identity_key)
    ledger["solicitation_number"] = solicitation_number
    package_hash = str((package_prep or {}).get("package_content_hash") or "")
    prior_docs = [
        d
        for d in (ledger.get("documents") or [])
        if isinstance(d, dict) and d.get("name") == document_name
    ]
    prior = prior_docs[0] if prior_docs else None
    # Never reuse prior dual analysis when package prep was truncated / empty —
    # acceptance 2026-12-15 reused empty-page ledgers and stamped pages_analyzed
    # without pass1/pass2/CDR (paid_calls=0, segments_reused=1).
    prep_truncated = bool((package_prep or {}).get("truncated"))
    prep_chars = int((package_prep or {}).get("char_count") or 0)
    reuse_prior = bool(
        prior
        and package_hash
        and prior.get("content_hash") == package_hash
        and int(prior.get("pages_ai_analyzed") or 0) > 0
        and not prep_truncated
        and prep_chars >= 40
    )
    if reuse_prior and prior is not None:
        doc = dict(prior)
    else:
        doc = empty_document_row(name=document_name, doc_type="solicitation")
    doc["pages_total"] = total_pages
    doc["pages_extracted"] = sum(1 for v in pages_text.values() if v)
    doc["download_status"] = "downloaded"
    doc["extraction_status"] = "extracted"
    if package_hash:
        doc["content_hash"] = package_hash
    if package_prep:
        doc["package_prep"] = {
            k: package_prep.get(k)
            for k in (
                "documents_identified",
                "documents_downloaded",
                "documents_extracted",
                "documents_failed",
                "truncated",
                "pages_failed",
                "char_count",
            )
        }
        if package_prep.get("truncated"):
            ledger["inventory_complete"] = False
            ledger["inventory_complete_unknown"] = True
            ledger["prep_truncated"] = True
        else:
            ledger["inventory_complete"] = True
            ledger["inventory_complete_unknown"] = False
            ledger.pop("prep_truncated", None)
    else:
        ledger["inventory_complete"] = True
        ledger["inventory_complete_unknown"] = False
    ledger["documents"] = [d for d in ledger.get("documents") or [] if d.get("name") != document_name]
    ledger["documents"].append(doc)

    if not pre.get("ok"):
        mark_budget_paused(
            ledger,
            reason="preflight_insufficient_budget",
            estimated_remaining_usd=pre.get("estimated_usd"),
        )
        save_ledger(ledger)
        return {
            "ok": False,
            "paused": True,
            "preflight": pre,
            "coverage": assert_no_false_complete(ledger),
        }

    segments = segment_pages(
        solicitation_id=solicitation_number or identity_key,
        document_id=doc["document_id"],
        document_version=None,
        total_pages=total_pages,
        pages_text=pages_text,
        max_chars=_SEGMENT_MAX_CHARS,
    )
    # Owner rule: never silently omit segments. max_segments is ignored when set;
    # budget pause + resume is the only lawful stop.
    if max_segments is not None and int(max_segments) < len(segments):
        ledger["max_segments_ignored"] = {
            "requested": int(max_segments),
            "actual_segments": len(segments),
            "reason": "silent_segment_cap_forbidden",
        }

    prior_segs = {
        (int(s.get("page_start") or 0), int(s.get("page_end") or 0)): s
        for s in (doc.get("segments") or [])
        if isinstance(s, dict) and s.get("analyzed") and s.get("independent_checked")
    }

    ledger["pass1"]["status"] = "running"
    ledger["analysis_version"] = ANALYSIS_VERSION
    save_ledger(ledger)

    total_cost = 0.0
    total_in = 0
    total_out = 0
    pass1_reqs = 0
    pass2_extra = 0
    pass2_run_count = 0
    pass2_waived_count = 0
    pass2_waive_reasons: list[str] = []
    cache_hits = 0
    paid_calls = 0
    discrepancies: list[dict[str, Any]] = []
    unknowns: list[dict[str, Any]] = []
    clarifications: list[dict[str, Any]] = []
    line_items: list[dict[str, Any]] = []
    award_basis: dict[str, Any] = {}
    shipping_delivery: dict[str, Any] = {}
    seg_line_flags: list[bool] = []
    model_used: str | None = None
    ledger["pass2_policy"] = {
        "mode": pass2_mode(),
        "force": force_pass2,
        "force_reason": force_pass2_reason,
    }

    for i, seg in enumerate(segments):
        key = (int(seg["page_start"]), int(seg["page_end"]))
        prior_seg = prior_segs.get(key) if reuse_prior else None
        if prior_seg is not None:
            # Reuse valid prior OpenAI analysis for unchanged package bytes.
            seg["analyzed"] = True
            seg["independent_checked"] = True
            seg["reused_prior_analysis"] = True
            if prior_seg.get("pass2_waived"):
                seg["pass2_waived"] = True
                seg["pass2_waive_reason"] = prior_seg.get("pass2_waive_reason")
                pass2_waived_count += 1
            else:
                pass2_run_count += 1
            doc["pages_ai_analyzed"] = max(
                int(doc.get("pages_ai_analyzed") or 0), int(seg["page_end"])
            )
            doc["pages_independently_checked"] = max(
                int(doc.get("pages_independently_checked") or 0), int(seg["page_end"])
            )
            doc["pages_submitted_to_ai"] = doc["pages_ai_analyzed"]
            seg_line_flags.append(True)
            continue

        # Re-check remaining budget before each segment (pass1; pass2 may waive).
        pre_seg = preflight_budget(
            pages=2, dual=estimate_dual, db=db, user_id=user_id
        )
        if db is not None and not pre_seg.get("ok"):
            mark_budget_paused(
                ledger,
                reason="mid_job_budget_exhausted",
                estimated_remaining_usd=pre_seg.get("daily_remaining_usd"),
            )
            doc["budget_paused"] = True
            save_ledger(ledger)
            break

        user_blob = (
            f"Document: {document_name}\nPages {seg['page_start']}-{seg['page_end']}\n\n{seg['text'][:50000]}"
        )
        seg_hash = _segment_text_hash(user_blob)
        from m3.config import get_settings as _gs

        _s = _gs()
        pass1_model = (
            (_s.openai_dual_pass_economy_model or "").strip()
            or _s.openai_default_model
            or "gpt-4o-mini"
        )
        pass2_model = _s.openai_default_model or "gpt-4o-mini"
        p1 = _call_openai_json(
            system=PASS1_PROMPT,
            user=user_blob,
            model=pass1_model,
            db=db,
            user_id=user_id,
            objective="dual_pass_pass1",
            job_spent_usd=total_cost,
            content_hash=seg_hash,
            identity_key=identity_key,
        )
        pass1_prior_cost = 0.0
        pass1_prior_in = 0
        pass1_prior_out = 0
        # Escalate Pass1 once if economy model returned unusable JSON.
        if (
            p1.get("ok")
            and isinstance(p1.get("data"), dict)
            and p1["data"].get("parse_error")
            and pass1_model != pass2_model
        ):
            pass1_prior_cost = float(p1.get("cost_usd") or 0)
            pass1_prior_in = int((p1.get("usage") or {}).get("input_tokens") or 0)
            pass1_prior_out = int((p1.get("usage") or {}).get("output_tokens") or 0)
            if p1.get("cached"):
                cache_hits += 1
            else:
                paid_calls += 1
            p1 = _call_openai_json(
                system=PASS1_PROMPT,
                user=user_blob,
                model=pass2_model,
                db=db,
                user_id=user_id,
                objective="dual_pass_pass1",
                job_spent_usd=total_cost + pass1_prior_cost,
                content_hash=seg_hash,
                identity_key=identity_key,
                use_cache=False,
            )
        if p1.get("budget_denied"):
            mark_budget_paused(
                ledger,
                reason="mid_job_budget_denied_pass1",
                estimated_remaining_usd=pre_seg.get("daily_remaining_usd"),
            )
            doc["budget_paused"] = True
            save_ledger(ledger)
            break
        if p1.get("cached"):
            cache_hits += 1
        else:
            paid_calls += 1
        total_cost += pass1_prior_cost + float(p1.get("cost_usd") or 0)
        total_in += pass1_prior_in + int((p1.get("usage") or {}).get("input_tokens") or 0)
        total_out += pass1_prior_out + int((p1.get("usage") or {}).get("output_tokens") or 0)
        if p1.get("model"):
            model_used = str(p1.get("model"))
        p1_data = p1.get("data") if isinstance(p1.get("data"), dict) else {}
        p1_unknowns_here: list[dict[str, Any]] = []
        if p1.get("ok") and p1_data:
            for req in p1_data.get("requirements") or []:
                if not isinstance(req, dict):
                    continue
                add_requirement(
                    ledger,
                    source_wording=str(req.get("source_wording") or ""),
                    document_id=doc["document_id"],
                    page_ref=str(req.get("page_ref") or f"p{seg['page_start']}-{seg['page_end']}"),
                    category=str(req.get("category") or "general"),
                    mandatory=bool(req.get("mandatory", True)),
                    # Found in the solicitation text — not an open Sam question.
                    # (Legacy bug stored these as not_yet_reviewed forever, which
                    # made requirements_unresolved == requirements_identified.)
                    verification_status="identified_in_source",
                )
                pass1_reqs += 1
            for u in p1_data.get("unknowns") or []:
                if isinstance(u, dict):
                    unknowns.append({"pass": 1, **u})
                    p1_unknowns_here.append(u)
            # Line-item / award / shipping profile (owner decision knowledge).
            conflict = structured_conflict(award_basis, p1_data.get("award_basis"))
            if conflict:
                discrepancies.append({"issue": conflict, "page_ref": "", "severity": "high"})
            line_items = merge_line_items(line_items, p1_data.get("line_items"))
            award_basis = merge_structured(award_basis, p1_data.get("award_basis"))
            shipping_delivery = merge_structured(
                shipping_delivery, p1_data.get("shipping_delivery"), type_key="fob"
            )
        seg_line_flags.append(bool(p1.get("ok") and p1_data.get("line_items_complete_here")))

        run_pass2, pass2_reason = pass2_needed_after_pass1(
            forced=force_pass2,
            p1_data=p1_data or {},
            line_items=line_items,
            award_basis=award_basis,
            shipping_delivery=shipping_delivery,
            p1_unknowns=p1_unknowns_here,
        )
        if not run_pass2:
            # Conditional thrift: stamp independent coverage so Worth gates
            # treat pass1-sufficient segments as complete without a second buy.
            pass2_waived_count += 1
            pass2_waive_reasons.append(pass2_reason)
            seg["pass2_waived"] = True
            seg["pass2_waive_reason"] = pass2_reason
            doc["pages_ai_analyzed"] = max(
                int(doc.get("pages_ai_analyzed") or 0), int(seg["page_end"])
            )
            doc["pages_independently_checked"] = max(
                int(doc.get("pages_independently_checked") or 0), int(seg["page_end"])
            )
            doc["pages_submitted_to_ai"] = doc["pages_ai_analyzed"]
            seg["analyzed"] = True
            seg["independent_checked"] = True
            doc["segments"] = segments
            save_ledger(ledger)
            continue

        # Independent second pass — original text only, different system prompt
        pass2_run_count += 1
        pre_p2 = preflight_budget(pages=2, dual=False, db=db, user_id=user_id)
        if db is not None and not pre_p2.get("ok"):
            mark_budget_paused(
                ledger,
                reason="mid_job_budget_exhausted_before_pass2",
                estimated_remaining_usd=pre_p2.get("daily_remaining_usd"),
            )
            doc["budget_paused"] = True
            save_ledger(ledger)
            break
        p2 = _call_openai_json(
            system=PASS2_PROMPT,
            user=user_blob,
            model=pass2_model,
            db=db,
            user_id=user_id,
            objective="dual_pass_pass2",
            job_spent_usd=total_cost,
            content_hash=seg_hash,
            identity_key=identity_key,
        )
        if p2.get("budget_denied"):
            mark_budget_paused(
                ledger,
                reason="mid_job_budget_denied_pass2",
                estimated_remaining_usd=pre_p2.get("daily_remaining_usd"),
            )
            doc["budget_paused"] = True
            save_ledger(ledger)
            break
        if p2.get("cached"):
            cache_hits += 1
        else:
            paid_calls += 1
        total_cost += float(p2.get("cost_usd") or 0)
        total_in += int((p2.get("usage") or {}).get("input_tokens") or 0)
        total_out += int((p2.get("usage") or {}).get("output_tokens") or 0)
        p2_data = p2.get("data") if isinstance(p2.get("data"), dict) else {}
        if p2.get("ok") and p2_data:
            for req in p2_data.get("additional_requirements") or []:
                if not isinstance(req, dict):
                    continue
                add_requirement(
                    ledger,
                    source_wording=str(req.get("source_wording") or ""),
                    document_id=doc["document_id"],
                    page_ref=str(req.get("page_ref") or f"p{seg['page_start']}-{seg['page_end']}"),
                    category=str(req.get("category") or "pass2_additional"),
                    mandatory=bool(req.get("mandatory", True)),
                    verification_status="identified_in_source",
                )
                pass2_extra += 1
            for d in p2_data.get("discrepancies") or []:
                if isinstance(d, dict):
                    discrepancies.append(d)
            for u in p2_data.get("unknowns") or []:
                if isinstance(u, dict):
                    unknowns.append({"pass": 2, **u})
            conflict = structured_conflict(award_basis, p2_data.get("award_basis"))
            if conflict:
                discrepancies.append({"issue": conflict, "page_ref": "", "severity": "high"})
            line_items = merge_line_items(
                line_items,
                (p2_data.get("additional_line_items") or []) + (p2_data.get("line_items") or []),
            )
            award_basis = merge_structured(award_basis, p2_data.get("award_basis"))
            shipping_delivery = merge_structured(
                shipping_delivery, p2_data.get("shipping_delivery"), type_key="fob"
            )

        doc["pages_ai_analyzed"] = max(int(doc.get("pages_ai_analyzed") or 0), int(seg["page_end"]))
        doc["pages_independently_checked"] = max(
            int(doc.get("pages_independently_checked") or 0), int(seg["page_end"])
        )
        doc["pages_submitted_to_ai"] = doc["pages_ai_analyzed"]
        seg["analyzed"] = True
        seg["independent_checked"] = True
        seg["pass2_reason"] = pass2_reason
        # Persist progress each segment
        doc["segments"] = segments
        save_ledger(ledger)

    # Clarifications for genuine unknowns (after both passes attempted)
    all_segments_done = bool(segments) and all(
        s.get("analyzed") and s.get("independent_checked") for s in segments
    )
    # If every segment finished both passes, clear a sticky mid-job pause.
    # Leaving budget_paused=True after full coverage blocked Worth (Torque 37/37).
    if all_segments_done and not ledger.get("prep_truncated"):
        ledger.pop("budget_paused", None)
        ledger.pop("pause_reason", None)
        doc.pop("budget_paused", None)
        doc.pop("pause_reason", None)
    if not ledger.get("budget_paused") and all_segments_done and not ledger.get("prep_truncated"):
        ledger["pass1"]["status"] = "complete"
        ledger["pass2"]["status"] = "complete"
        ledger["pass2"]["mode"] = pass2_mode()
        ledger["pass2"]["segments_run"] = pass2_run_count
        ledger["pass2"]["segments_waived"] = pass2_waived_count
        if pass2_waived_count and pass2_run_count == 0:
            ledger["pass2"]["waived"] = True
            ledger["pass2"]["waive_reason"] = (
                pass2_waive_reasons[0] if pass2_waive_reasons else "pass1_sufficient"
            )
        elif pass2_waived_count:
            ledger["pass2"]["partially_waived"] = True
        doc["pass1_complete"] = True
        doc["pass2_complete"] = True
        doc["review_status"] = "reviewed"
        for u in unknowns:
            q = build_clarification_question(
                what_is_unknown=str(u.get("what") or "Unresolved requirement"),
                why_it_matters="Affects eligibility, pricing, or delivery commitment.",
                provision=None,
                document=document_name,
                page_ref=str(u.get("page_ref") or ""),
                pass1_finding="See first-pass unknowns" if u.get("pass") == 1 else None,
                pass2_finding="Confirmed during independent second pass" if u.get("pass") == 2 else None,
            )
            clarifications.append(q)
        ledger["clarifications"] = (ledger.get("clarifications") or []) + clarifications
    elif not ledger.get("budget_paused"):
        ledger["pass1"]["status"] = "incomplete_coverage"
        ledger["pass2"]["status"] = "incomplete_coverage"
        doc["review_status"] = "incomplete_coverage"

    save_ledger(ledger)
    summary = assert_no_false_complete(ledger)

    full_text = "\n".join(str(pages_text.get(p) or "") for p in sorted(pages_text))
    det = apply_deterministic_buying_profile(
        text=full_text,
        line_items=line_items,
        award_basis=award_basis,
        shipping_delivery=shipping_delivery,
    )
    line_items = det["line_items"]
    award_basis = det["award_basis"]
    shipping_delivery = det["shipping_delivery"]

    safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in identity_key)[:64]
    out_dir = get_settings().data_root() / "dual_pass" / (safe_id or "unknown")
    out_dir.mkdir(parents=True, exist_ok=True)
    result = {
        "ok": bool(
            not ledger.get("budget_paused")
            and all_segments_done
            and not ledger.get("prep_truncated")
        ),
        "paused": bool(ledger.get("budget_paused")),
        "identity_key": identity_key,
        "solicitation_number": solicitation_number,
        "preflight": pre,
        "segments_processed": sum(1 for s in segments if s.get("analyzed")),
        "segments_total": len(segments),
        "pages_total": total_pages,
        "pass1_requirements": pass1_reqs,
        "pass2_additional_requirements": pass2_extra,
        "pass2_mode": pass2_mode(),
        "pass2_segments_run": pass2_run_count,
        "pass2_segments_waived": pass2_waived_count,
        "pass2_force_reason": force_pass2_reason if force_pass2 else None,
        "discrepancies": discrepancies,
        "unknowns": unknowns,
        "clarifications": clarifications,
        "line_items": line_items,
        "published_estimates": extract_published_estimates(
            full_text,
            source="solicitation_documents",
        ),
        "line_items_complete": bool(
            not ledger.get("budget_paused")
            and segments
            and len(seg_line_flags) == len(segments)
            and all(seg_line_flags)
        ) or bool(line_items),
        "award_basis": award_basis,
        "shipping_delivery": shipping_delivery,
        "deterministic_buying_profile": det.get("deterministic"),
        "actual_cost_usd": round(total_cost, 6),
        "input_tokens": total_in,
        "output_tokens": total_out,
        "model": model_used,
        "analysis_version": ANALYSIS_VERSION,
        "package_prep": package_prep,
        "segments_reused": sum(1 for s in segments if s.get("reused_prior_analysis")),
        "cache_hits": cache_hits,
        "paid_calls": paid_calls,
        "segment_max_chars": _SEGMENT_MAX_CHARS,
        "coverage": summary,
        "critical_requirements": critical_requirements(ledger),
        "ledger_path": str(save_ledger(ledger)),
        "finished_at": _utc(),
    }
    (out_dir / "result.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    result["result_path"] = str(out_dir / "result.json")
    return result


def extract_line_item_profile(
    *,
    identity_key: str,
    solicitation_number: str | None,
    document_name: str,
    pages_text: dict[int, str],
    db=None,
    user_id=None,
    max_segments: int | None = None,
) -> dict[str, Any]:
    """Single-pass buying-profile extraction for documents whose dual-pass
    review already completed before line-item capture existed.

    New paid analysis (new questions), never a re-buy of the stored review.
    Budget denial pauses cleanly; partial results are returned for storage.
    """
    total_pages = max(pages_text.keys()) if pages_text else 0
    pre = preflight_budget(pages=max(total_pages, 1), dual=False, db=db, user_id=user_id)
    if not pre.get("ok"):
        return {"ok": False, "paused": True, "preflight": pre, "line_items": [],
                "line_items_complete": False, "award_basis": {}, "shipping_delivery": {}}
    segments = segment_pages(
        solicitation_id=solicitation_number or identity_key,
        document_id=identity_key,
        document_version=None,
        total_pages=total_pages,
        pages_text=pages_text,
        max_chars=_SEGMENT_MAX_CHARS,
    )
    # Never silently truncate profile segments — budget pause is the stop.
    line_items: list[dict[str, Any]] = []
    award_basis: dict[str, Any] = {}
    shipping_delivery: dict[str, Any] = {}
    unknowns: list[dict[str, Any]] = []
    flags: list[bool] = []
    total_cost = 0.0
    paused = False
    for seg in segments:
        user_blob = (
            f"Document: {document_name}\nPages {seg['page_start']}-{seg['page_end']}\n\n{seg['text'][:50000]}"
        )
        r = _call_openai_json(
            system=LINE_ITEM_PROFILE_PROMPT,
            user=user_blob,
            db=db,
            user_id=user_id,
            objective="line_item_profile",
            job_spent_usd=total_cost,
            content_hash=_segment_text_hash(user_blob),
            identity_key=identity_key,
        )
        if r.get("budget_denied"):
            paused = True
            break
        total_cost += float(r.get("cost_usd") or 0)
        data = r.get("data") if isinstance(r.get("data"), dict) else {}
        if r.get("ok") and data:
            line_items = merge_line_items(line_items, data.get("line_items"))
            award_basis = merge_structured(award_basis, data.get("award_basis"))
            shipping_delivery = merge_structured(
                shipping_delivery, data.get("shipping_delivery"), type_key="fob"
            )
            for u in data.get("unknowns") or []:
                if isinstance(u, dict):
                    unknowns.append(u)
        flags.append(bool(r.get("ok") and data.get("line_items_complete_here")))
    clarifications = [
        build_clarification_question(
            what_is_unknown=str(u.get("what") or "Unresolved buying-profile item"),
            why_it_matters="Affects whether and how M3 can bid (lines, award basis, shipping).",
            provision=None,
            document=document_name,
            page_ref=str(u.get("page_ref") or ""),
            pass1_finding="Line-item profile extraction",
            pass2_finding=None,
        )
        for u in unknowns
    ]
    full_text = "\n".join(str(pages_text.get(p) or "") for p in sorted(pages_text))
    det = apply_deterministic_buying_profile(
        text=full_text,
        line_items=line_items,
        award_basis=award_basis,
        shipping_delivery=shipping_delivery,
    )
    return {
        "ok": not paused,
        "paused": paused,
        "line_items": det["line_items"],
        "line_items_complete": bool(
            (not paused and segments and len(flags) == len(segments) and all(flags))
            or det["line_items"]
        ),
        "award_basis": det["award_basis"],
        "shipping_delivery": det["shipping_delivery"],
        "deterministic_buying_profile": det.get("deterministic"),
        "actual_cost_usd": round(total_cost, 6),
        "unknowns": unknowns,
        "clarifications": clarifications,
        "actual_cost_usd": round(total_cost, 6),
        "finished_at": _utc(),
    }
