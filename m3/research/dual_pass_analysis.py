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


def estimate_package_analysis_cost(
    *,
    pages_text: dict[int, str] | None = None,
    pages: int | None = None,
    pass1_model: str | None = None,
    pass2_model: str | None = None,
    dual: bool = True,
    segment_max_chars: int = _SEGMENT_MAX_CHARS,
    already_completed_segments: int = 0,
    batch_segments: int | None = None,
) -> dict[str, Any]:
    """Estimate OpenAI token usage and USD cost BEFORE initiating paid analysis.

    Uses actual extracted character counts when ``pages_text`` is provided, or
    calibrated 3,500 chars/page planning density otherwise, priced against
    ``budget.MODEL_RATES``.
    """
    from m3.research.budget import CHARS_PER_TOKEN_CONSERVATIVE, MODEL_RATES

    s = get_settings()
    p1_model = (
        (pass1_model or "").strip()
        or (s.openai_dual_pass_economy_model or "").strip()
        or (s.openai_default_model or "").strip()
        or "gpt-4o-mini"
    )
    p2_model = (
        (pass2_model or "").strip()
        or (s.openai_default_model or "").strip()
        or "gpt-4o-mini"
    )

    if isinstance(pages_text, dict) and pages_text:
        total_pages = max(pages_text.keys())
        total_chars = sum(len(str(v or "")) for v in pages_text.values())
        segs = segment_pages(
            solicitation_id="estimate",
            document_id="estimate",
            document_version=None,
            total_pages=total_pages,
            pages_text=pages_text,
            max_chars=segment_max_chars,
        )
        seg_chars = [int(seg.get("char_count") or 0) for seg in segs]
        segments_total = max(1, len(segs))
    else:
        total_pages = max(1, int(pages or 1))
        total_chars = total_pages * 3500
        segments_total = _estimate_segments(total_pages, max_chars=segment_max_chars)
        per_seg = max(1, total_chars // segments_total)
        seg_chars = [per_seg] * segments_total

    done = max(0, min(int(already_completed_segments or 0), segments_total))
    remaining_chars = seg_chars[done:] if done < len(seg_chars) else []
    segments_remaining = len(remaining_chars)

    def _rates(model_name: str) -> tuple[float, float]:
        r = MODEL_RATES.get(model_name) or MODEL_RATES.get("gpt-4o-mini")
        return float(r[0]), float(r[1])

    p1_in_rate, p1_out_rate = _rates(p1_model)
    p2_in_rate, p2_out_rate = _rates(p2_model)
    p1_prompt_chars = len(PASS1_PROMPT)
    p2_prompt_chars = len(PASS2_PROMPT)
    est_p1_out_tokens = 650
    est_p2_out_tokens = 500

    def _calc(chars_list: list[int]) -> tuple[int, int, float, int]:
        in_tok = 0
        out_tok = 0
        usd = 0.0
        calls = 0
        for ch in chars_list:
            t1_in = int((ch + p1_prompt_chars) / max(1, CHARS_PER_TOKEN_CONSERVATIVE))
            in_tok += t1_in
            out_tok += est_p1_out_tokens
            usd += (t1_in * p1_in_rate + est_p1_out_tokens * p1_out_rate) / 1_000_000.0
            calls += 1
            if dual:
                t2_in = int((ch + p2_prompt_chars) / max(1, CHARS_PER_TOKEN_CONSERVATIVE))
                in_tok += t2_in
                out_tok += est_p2_out_tokens
                usd += (t2_in * p2_in_rate + est_p2_out_tokens * p2_out_rate) / 1_000_000.0
                calls += 1
        return in_tok, out_tok, round(usd, 6), calls

    all_in, all_out, total_usd, total_calls = _calc(seg_chars)
    rem_in, rem_out, rem_usd, rem_calls = _calc(remaining_chars)
    batch_n = (
        min(segments_remaining, max(1, int(batch_segments)))
        if batch_segments is not None and segments_remaining > 0
        else segments_remaining
    )
    _, _, batch_usd, batch_calls = _calc(remaining_chars[:batch_n])
    return {
        "pages_total": total_pages,
        "char_count": total_chars,
        "segments_total": segments_total,
        "segments_completed": done,
        "segments_remaining": segments_remaining,
        "dual": bool(dual),
        "pass1_model": p1_model,
        "pass2_model": p2_model,
        "estimated_calls_total": total_calls,
        "estimated_calls_remaining": rem_calls,
        "estimated_calls_next_batch": batch_calls,
        "estimated_input_tokens_total": all_in,
        "estimated_output_tokens_total": all_out,
        "estimated_input_tokens_remaining": rem_in,
        "estimated_output_tokens_remaining": rem_out,
        "estimated_total_usd": total_usd,
        "estimated_remaining_usd": rem_usd,
        "estimated_next_batch_usd": batch_usd,
        "estimated_per_segment_usd": round(total_usd / max(1, segments_total), 6),
        "estimated_at": _utc(),
    }


def _shipping_conflict(a: dict[str, Any] | None, b: Any) -> str | None:
    if not isinstance(b, dict):
        return None
    fa = str((a or {}).get("fob") or "unknown").strip().lower()
    fb = str(b.get("fob") or "unknown").strip().lower()
    if fa not in {"", "unknown"} and fb not in {"", "unknown"} and fa != fb:
        return f"conflicting shipping fob: {fa} vs {fb}"
    pa = str((a or {}).get("freight_paid_by") or "unknown").strip().lower()
    pb = str(b.get("freight_paid_by") or "unknown").strip().lower()
    if pa not in {"", "unknown"} and pb not in {"", "unknown"} and pa != pb:
        return f"conflicting freight_paid_by: {pa} vs {pb}"
    return None


def _norm_qty_token(val: Any) -> str:
    return " ".join(str(val or "").strip().lower().split())


def reconcile_segment_findings(
    segment_records: list[dict[str, Any]],
    *,
    existing_discrepancies: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Reconcile findings across ALL segments, attachments, and amendments.

    Preserves every requirement/line item and explicitly detects cross-segment
    and base-vs-amendment conflicts (award basis, FOB/freight, line quantities)
    so no contradiction across pages or amendments is silently overwritten.
    """
    line_items: list[dict[str, Any]] = []
    line_index: dict[str, dict[str, Any]] = {}
    product_identifiers: list[dict[str, Any]] = []
    seen_pids: set[str] = set()
    quantities: list[dict[str, Any]] = []
    seen_qtys: set[str] = set()
    award_basis: dict[str, Any] = {}
    shipping_delivery: dict[str, Any] = {}
    unknowns: list[dict[str, Any]] = []
    discrepancies: list[dict[str, Any]] = []
    seen_disc: set[str] = set()
    seg_line_flags: list[bool] = []

    def _add_disc(issue: str, page_ref: str = "", severity: str = "high", **extra: Any) -> None:
        key = f"{issue.strip().lower()}|{page_ref.strip().lower()}"
        if key in seen_disc:
            return
        seen_disc.add(key)
        row = {"issue": issue, "page_ref": page_ref, "severity": severity}
        for k, v in extra.items():
            if v is not None:
                row[k] = v
        discrepancies.append(row)

    for d in existing_discrepancies or []:
        if isinstance(d, dict) and str(d.get("issue") or "").strip():
            _add_disc(
                str(d.get("issue") or ""),
                str(d.get("page_ref") or ""),
                str(d.get("severity") or "medium"),
                amendment_conflict=d.get("amendment_conflict"),
                documents=d.get("documents"),
            )

    for seg in segment_records:
        findings = seg.get("findings") if isinstance(seg.get("findings"), dict) else {}
        page_span = f"p{seg.get('page_start')}-{seg.get('page_end')}"
        doc_refs = seg.get("document_refs") if isinstance(seg.get("document_refs"), list) else []
        doc_names = [str(r.get("document_name") or "") for r in doc_refs if isinstance(r, dict) and r.get("document_name")]
        has_amendment = any(bool(r.get("is_amendment")) for r in doc_refs if isinstance(r, dict))

        seg_award = findings.get("award_basis") if isinstance(findings.get("award_basis"), dict) else {}
        ab_conf = structured_conflict(award_basis, seg_award)
        if ab_conf:
            _add_disc(
                ab_conf,
                page_ref=str(seg_award.get("page_ref") or page_span),
                severity="high",
                amendment_conflict=True if has_amendment else None,
                documents=doc_names or None,
            )
        award_basis = merge_structured(award_basis, seg_award)

        seg_ship = findings.get("shipping_delivery") if isinstance(findings.get("shipping_delivery"), dict) else {}
        sh_conf = _shipping_conflict(shipping_delivery, seg_ship)
        if sh_conf:
            _add_disc(
                sh_conf,
                page_ref=str(seg_ship.get("page_ref") or page_span),
                severity="high",
                amendment_conflict=True if has_amendment else None,
                documents=doc_names or None,
            )
        shipping_delivery = merge_structured(shipping_delivery, seg_ship, type_key="fob")

        for item in findings.get("line_items") or []:
            if not isinstance(item, dict) or not str(item.get("description") or "").strip():
                continue
            k = _line_item_key(item)
            qty_new = _norm_qty_token(item.get("quantity"))
            prev = line_index.get(k)
            if prev is not None:
                qty_prev = _norm_qty_token(prev.get("quantity"))
                if qty_prev and qty_new and qty_prev != qty_new:
                    _add_disc(
                        f"conflicting line_item quantity for '{str(item.get('description') or '')[:80]}': "
                        f"{prev.get('quantity')} ({prev.get('page_ref') or 'earlier'}) vs "
                        f"{item.get('quantity')} ({item.get('page_ref') or page_span})",
                        page_ref=str(item.get("page_ref") or page_span),
                        severity="high",
                        amendment_conflict=True if has_amendment else None,
                        documents=doc_names or None,
                    )
            else:
                line_index[k] = dict(item)
        line_items = merge_line_items(line_items, findings.get("line_items"))

        for pid_row in findings.get("product_identifiers") or []:
            if isinstance(pid_row, dict):
                pk = "|".join(
                    str(pid_row.get(k) or "").strip().lower()
                    for k in ("nsn", "mpn", "part_number", "manufacturer", "description")
                )
                if pk.strip("|") and pk not in seen_pids:
                    seen_pids.add(pk)
                    product_identifiers.append(dict(pid_row))

        for q_row in findings.get("quantities") or []:
            if isinstance(q_row, dict):
                qk = "|".join(
                    str(q_row.get(k) or "").strip().lower()
                    for k in ("item", "qty", "uom", "page_ref")
                )
                if qk.strip("|") and qk not in seen_qtys:
                    seen_qtys.add(qk)
                    quantities.append(dict(q_row))

        for d in findings.get("discrepancies") or []:
            if isinstance(d, dict) and str(d.get("issue") or "").strip():
                _add_disc(
                    str(d.get("issue") or ""),
                    str(d.get("page_ref") or page_span),
                    str(d.get("severity") or "medium"),
                    amendment_conflict=True if has_amendment else None,
                    documents=doc_names or None,
                )

        for u in findings.get("unknowns") or []:
            if isinstance(u, dict):
                unknowns.append(u)

        seg_line_flags.append(bool(findings.get("line_items_complete_here")))

    return {
        "reconciled": True,
        "line_items": line_items,
        "product_identifiers": product_identifiers,
        "quantities": quantities,
        "award_basis": award_basis,
        "shipping_delivery": shipping_delivery,
        "discrepancies": discrepancies,
        "unknowns": unknowns,
        "seg_line_flags": seg_line_flags,
        "conflicts_count": len(discrepancies),
    }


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
        # max_retries=0 prevents the OpenAI SDK from silently sending duplicate
        # paid requests after an ambiguous HTTP/read timeout where OpenAI may
        # already have billed the first request.
        client = OpenAI(api_key=s.openai_api_key, timeout=180.0, max_retries=0)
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
            exc_name = type(exc).__name__
            ambiguous = any(
                tok in exc_name.lower() or tok in str(exc).lower()
                for tok in ("timeout", "connection", "brokenpipe", "eof", "readerror", "remoteprotocol")
            )
            if reservation is not None:
                if ambiguous:
                    # Ambiguous network/timeout outcome: keep conservative reservation
                    # committed so spending limits cannot be exceeded by blind retries.
                    commit_spend(
                        db,
                        reservation,
                        actual_estimated_usd=reserve_usd,
                        input_tokens=0,
                        output_tokens=0,
                        response_id=None,
                        meta={**meta, "ambiguous_timeout": True, "error": f"{exc_name}:{exc}"[:160]},
                    )
                else:
                    release_reservation(db, reservation, reason=f"api_error:{exc_name}")
            try:
                from m3.research.openai_error_guard import record_openai_api_failure

                record_openai_api_failure(
                    {
                        "objective": str(objective or "")[:80],
                        "error": f"{exc_name}:{exc}"[:200],
                        "ambiguous_outcome": ambiguous,
                    }
                )
            except Exception:
                pass
            return {
                "ok": False,
                "error": f"{exc_name}:{exc}",
                "ambiguous_outcome": ambiguous,
                "usage": {},
                "cost_usd": float(reserve_usd) if ambiguous else 0.0,
            }
        usage = _extract_usage(resp)
        text = _output_text(resp) or ""
        parsed_ok = False
        parse_reason = None
        try:
            parsed_ok, data, parse_reason = require_json_object(text)
            if not parsed_ok or not isinstance(data, dict):
                data = {"ok": False, "parse_error": parse_reason, "raw_excerpt": text[:2000]}
        except Exception as exc:
            parse_reason = str(exc)
            data = {"ok": False, "parse_error": parse_reason, "raw_excerpt": text[:2000]}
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
        if not parsed_ok or data.get("parse_error"):
            return {
                "ok": False,
                "error": f"ambiguous_unparsed_json:{parse_reason or 'invalid_json'}"[:180],
                "ambiguous_outcome": True,
                "data": data,
                "usage": usage,
                "cost_usd": float(cost),
                "model": model,
            }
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


def _build_page_manifest(package_prep: dict[str, Any] | None) -> dict[int, dict[str, Any]]:
    """Build 1-indexed package-page → per-document provenance map from package_prep."""
    manifest: dict[int, dict[str, Any]] = {}
    if not isinstance(package_prep, dict):
        return manifest
    for row in package_prep.get("document_rows") or []:
        if not isinstance(row, dict):
            continue
        p_start = int(row.get("package_page_start") or 0)
        p_end = int(row.get("package_page_end") or 0)
        if p_start <= 0 or p_end < p_start:
            continue
        doc_page_nums = row.get("doc_page_numbers") if isinstance(row.get("doc_page_numbers"), list) else None
        for offset, pkg_page in enumerate(range(p_start, p_end + 1)):
            doc_p = int(doc_page_nums[offset]) if (doc_page_nums and offset < len(doc_page_nums)) else (offset + 1)
            manifest[pkg_page] = {
                "document_id": row.get("document_id"),
                "document_name": row.get("name") or row.get("filename"),
                "content_hash": row.get("content_hash"),
                "is_amendment": bool(row.get("is_amendment")),
                "version_label": row.get("version_label"),
                "doc_page": doc_p,
            }
    return manifest


def _compute_package_documents_coverage(
    package_prep: dict[str, Any] | None,
    segments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compute explicit per-document coverage from package_prep + analyzed segments."""
    if not isinstance(package_prep, dict):
        return []
    rows = package_prep.get("document_rows") or []
    if not rows:
        return []
    analyzed_pages: set[int] = set()
    checked_pages: set[int] = set()
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        p0 = int(seg.get("page_start") or 0)
        p1 = int(seg.get("page_end") or 0)
        if p0 <= 0 or p1 < p0:
            continue
        if seg.get("analyzed"):
            analyzed_pages.update(range(p0, p1 + 1))
        if seg.get("independent_checked"):
            checked_pages.update(range(p0, p1 + 1))

    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        p_start = int(row.get("package_page_start") or 0)
        p_end = int(row.get("package_page_end") or 0)
        p_total = int(row.get("pages_total") or 0)
        if p_start > 0 and p_end >= p_start:
            page_span = set(range(p_start, p_end + 1))
            ai_done = len(page_span & analyzed_pages)
            p2_done = len(page_span & checked_pages)
        else:
            ai_done = 0
            p2_done = 0
        out.append(
            {
                "document_id": row.get("document_id"),
                "name": row.get("name") or row.get("filename"),
                "content_hash": row.get("content_hash"),
                "is_amendment": bool(row.get("is_amendment")),
                "download_status": row.get("download_status") or "downloaded",
                "extraction_quality": row.get("extraction_quality"),
                "pages_total": p_total,
                "pages_extracted": int(row.get("pages_extracted") or 0),
                "pages_ai_analyzed": ai_done,
                "pages_independently_checked": p2_done,
                "package_page_start": p_start or None,
                "package_page_end": p_end or None,
                "truncated_pages": bool(row.get("truncated_pages")),
                "failed": bool(row.get("failure") or row.get("missing_blob")),
            }
        )
    return out


def _strip_segment_text_for_ledger(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Persist lightweight segment metadata + findings in ledger.json (omit huge raw text)."""
    out: list[dict[str, Any]] = []
    for s in segments:
        if not isinstance(s, dict):
            continue
        entry = {k: v for k, v in s.items() if k != "text"}
        out.append(entry)
    return out


MAX_SEGMENT_FAILED_ATTEMPTS = 2


def run_dual_pass_on_text_pages(
    *,
    identity_key: str,
    solicitation_number: str | None,
    document_name: str,
    pages_text: dict[int, str],
    db=None,
    user_id=None,
    max_segments: int | None = None,
    max_segments_per_run: int | None = None,
    max_wall_sec: float | None = None,
    package_prep: dict[str, Any] | None = None,
    lease_renew_cb: Any = None,
) -> dict[str, Any]:
    """Analyze every page segment twice (independent prompts) with resumable checkpoints.

    ``max_segments`` is ignored (silent omission forbidden).
    ``max_segments_per_run`` / ``max_wall_sec`` allow bounded incremental batches on
    large packages (40–1,000+ pages): completed segments persist to the coverage
    ledger and remaining segments resume on subsequent passes without ever
    declaring complete coverage prematurely.
    """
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
            max_segments_per_run=max_segments_per_run,
            max_wall_sec=max_wall_sec,
            package_prep=package_prep,
            lease_renew_cb=lease_renew_cb,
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
    max_segments_per_run: int | None = None,
    max_wall_sec: float | None = None,
    package_prep: dict[str, Any] | None = None,
    lease_renew_cb: Any = None,
) -> dict[str, Any]:
    import time as _time

    t_start = _time.monotonic()
    total_pages = max(pages_text.keys()) if pages_text else 0
    force_pass2, force_pass2_reason = pass2_forced_for_package(
        pages_total=total_pages, package_prep=package_prep
    )
    estimate_dual = force_pass2 or pass2_mode() == "always"
    page_manifest = _build_page_manifest(package_prep)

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
    hash_matches = (not package_hash) or (
        prior is not None and str(prior.get("content_hash") or "") == package_hash
    )
    reuse_prior = bool(
        prior
        and hash_matches
        and (
            int(prior.get("pages_ai_analyzed") or 0) > 0
            or any(
                isinstance(s, dict) and s.get("analyzed") and s.get("independent_checked")
                for s in (prior.get("segments") or [])
            )
        )
        and not prep_truncated
        and (prep_chars >= 40 or package_prep is None)
    )
    if reuse_prior and prior is not None:
        doc = dict(prior)
    else:
        doc = empty_document_row(name=document_name, doc_type="solicitation")
        # If package hash changed, clear stale requirements from old version.
        if prior is not None and package_hash and str(prior.get("content_hash") or "") != package_hash:
            ledger["requirements"] = []
            ledger["clarifications"] = []
            ledger["discrepancies"] = []
            ledger["reconciliation_complete"] = False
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
                "extraction_version",
            )
        }
        if package_prep.get("truncated") or int(package_prep.get("documents_failed") or 0) > 0:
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

    segments = segment_pages(
        solicitation_id=solicitation_number or identity_key,
        document_id=doc["document_id"],
        document_version=None,
        total_pages=total_pages,
        pages_text=pages_text,
        max_chars=_SEGMENT_MAX_CHARS,
        page_manifest=page_manifest or None,
    )
    # Owner rule: never silently omit segments. max_segments is ignored when set;
    # budget pause + controlled resumable batching are the only lawful stops.
    if max_segments is not None and int(max_segments) < len(segments):
        ledger["max_segments_ignored"] = {
            "requested": int(max_segments),
            "actual_segments": len(segments),
            "reason": "silent_segment_cap_forbidden",
        }

    # Index prior completed segments by (page_start, page_end, part_index) and
    # verify segment_hash when present so document content edits invalidate only
    # changed segments.
    prior_segs: dict[tuple[int, int, int], dict[str, Any]] = {}
    prior_all_segs: dict[tuple[int, int, int], dict[str, Any]] = {}
    prior_seg_source = (prior.get("segments") if (prior and hash_matches) else None) or doc.get("segments") or []
    for s in prior_seg_source:
        if isinstance(s, dict):
            k3 = (
                int(s.get("page_start") or 0),
                int(s.get("page_end") or 0),
                int(s.get("part_index") or 1),
            )
            prior_all_segs[k3] = s
            if s.get("analyzed") and s.get("independent_checked"):
                prior_segs[k3] = s

    # Pre-compute segment hashes so pre-run cost estimation knows exact remaining work.
    already_done_count = 0
    for seg in segments:
        user_blob_pre = (
            f"Document: {document_name}\nPages {seg['page_start']}-{seg['page_end']}\n\n{seg['text']}"
        )
        sh = _segment_text_hash(user_blob_pre)
        seg["segment_hash"] = sh
        k3 = (int(seg["page_start"]), int(seg["page_end"]), int(seg.get("part_index") or 1))
        ps = prior_segs.get(k3) if reuse_prior else None
        if ps is not None and (not ps.get("segment_hash") or ps.get("segment_hash") == sh):
            already_done_count += 1

    # Estimate cost BEFORE initiating any paid OpenAI call.
    cost_estimate = estimate_package_analysis_cost(
        pages_text=pages_text,
        dual=estimate_dual,
        already_completed_segments=already_done_count,
        batch_segments=max_segments_per_run,
    )
    ledger["cost_estimate"] = cost_estimate

    pre = preflight_budget(
        pages=max(total_pages, 1), dual=estimate_dual, db=db, user_id=user_id
    )
    if not pre.get("ok") and already_done_count < len(segments):
        mark_budget_paused(
            ledger,
            reason="preflight_insufficient_budget",
            estimated_remaining_usd=cost_estimate.get("estimated_remaining_usd") or pre.get("estimated_usd"),
        )
        doc["segments"] = _strip_segment_text_for_ledger(segments)
        ledger["package_documents_coverage"] = _compute_package_documents_coverage(
            package_prep, segments
        )
        save_ledger(ledger)
        return {
            "ok": False,
            "paused": True,
            "budget_exhausted": True,
            "in_progress": bool(already_done_count > 0),
            "segments_processed": already_done_count,
            "segments_remaining": max(0, len(segments) - already_done_count),
            "segments_total": len(segments),
            "reconciliation_complete": False,
            "preflight": pre,
            "cost_estimate": cost_estimate,
            "coverage": assert_no_false_complete(ledger),
        }

    ledger["pass1"]["status"] = "running"
    ledger["analysis_version"] = ANALYSIS_VERSION
    ledger["reconciliation_complete"] = False
    ledger["resumable_in_progress"] = False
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
    new_segments_this_run = 0
    batch_yielded = False
    last_api_error: str | None = None

    ledger["pass2_policy"] = {
        "mode": pass2_mode(),
        "force": force_pass2,
        "force_reason": force_pass2_reason,
    }

    for i, seg in enumerate(segments):
        key3 = (int(seg["page_start"]), int(seg["page_end"]), int(seg.get("part_index") or 1))
        prior_seg = prior_segs.get(key3) if reuse_prior else None
        if prior_seg is not None and (
            not prior_seg.get("segment_hash")
            or prior_seg.get("segment_hash") == seg.get("segment_hash")
        ):
            # Reuse valid prior OpenAI analysis AND restore its persisted findings
            # so multi-run / multi-day resumes never lose earlier segment evidence.
            seg["analyzed"] = True
            seg["independent_checked"] = True
            seg["reused_prior_analysis"] = True
            if isinstance(prior_seg.get("findings"), dict):
                seg["findings"] = dict(prior_seg["findings"])
                pf = seg["findings"]
                line_items = merge_line_items(line_items, pf.get("line_items"))
                award_basis = merge_structured(award_basis, pf.get("award_basis"))
                shipping_delivery = merge_structured(
                    shipping_delivery, pf.get("shipping_delivery"), type_key="fob"
                )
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

        # Controlled resumable batch stop: yield cleanly after max_segments_per_run
        # or max_wall_sec so large packages progress steadily without starving small
        # packages or hitting step timeouts. Never drops remaining segments.
        if (
            max_segments_per_run is not None
            and new_segments_this_run >= max(1, int(max_segments_per_run))
        ) or (
            max_wall_sec is not None
            and new_segments_this_run > 0
            and (_time.monotonic() - t_start) >= float(max_wall_sec)
        ):
            batch_yielded = True
            break

        if callable(lease_renew_cb):
            try:
                lease_renew_cb()
            except Exception:
                pass

        # Guard against uncontrolled duplicate spend after ambiguous timeouts
        # or repeated failures on the same segment.
        prior_any = prior_all_segs.get(key3)
        prev_failed = int((prior_any or {}).get("failed_attempts") or 0)
        if prior_any and (prior_any.get("quarantined") or prior_any.get("ambiguous_outcome") or prev_failed >= MAX_SEGMENT_FAILED_ATTEMPTS):
            seg["failed_attempts"] = prev_failed
            seg["ambiguous_outcome"] = bool(prior_any.get("ambiguous_outcome"))
            seg["quarantined"] = True
            seg["last_error"] = prior_any.get("last_error")
            last_api_error = str(prior_any.get("last_error") or "ambiguous_api_quarantine")[:200]
            ledger["ambiguous_api_quarantine"] = True
            ledger["last_error"] = last_api_error
            doc["segments"] = _strip_segment_text_for_ledger(segments)
            save_ledger(ledger)
            break

        try:
            from m3.research.drain_watchdog import beat as _wd_beat

            _wd_beat(
                "dual_pass_segment",
                f"{(solicitation_number or identity_key)[:36]} seg {i + 1}/{len(segments)} p{seg['page_start']}-{seg['page_end']}",
            )
        except Exception:
            pass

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
            doc["segments"] = _strip_segment_text_for_ledger(segments)
            ledger["package_documents_coverage"] = _compute_package_documents_coverage(
                package_prep, segments
            )
            save_ledger(ledger)
            break

        user_blob = (
            f"Document: {document_name}\nPages {seg['page_start']}-{seg['page_end']}\n\n{seg['text']}"
        )
        seg_hash = str(seg.get("segment_hash") or _segment_text_hash(user_blob))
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
            doc["segments"] = _strip_segment_text_for_ledger(segments)
            ledger["package_documents_coverage"] = _compute_package_documents_coverage(
                package_prep, segments
            )
            save_ledger(ledger)
            break
        if not p1.get("ok"):
            # API/network/watchdog error: NEVER mark this segment analyzed.
            last_api_error = str(p1.get("error") or "pass1_failed")[:200]
            seg["failed_attempts"] = prev_failed + 1
            seg["last_error"] = last_api_error
            if p1.get("ambiguous_outcome") or seg["failed_attempts"] >= MAX_SEGMENT_FAILED_ATTEMPTS:
                seg["ambiguous_outcome"] = bool(p1.get("ambiguous_outcome"))
                seg["quarantined"] = True
                ledger["ambiguous_api_quarantine"] = True
            doc["segments"] = _strip_segment_text_for_ledger(segments)
            ledger["last_error"] = last_api_error
            ledger["package_documents_coverage"] = _compute_package_documents_coverage(
                package_prep, segments
            )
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
        seg_line_items: list[dict[str, Any]] = []
        seg_award_basis: dict[str, Any] = {}
        seg_shipping: dict[str, Any] = {}
        seg_discrepancies: list[dict[str, Any]] = []
        seg_unknowns: list[dict[str, Any]] = []

        if p1_data:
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
                    verification_status="identified_in_source",
                )
                pass1_reqs += 1
            for u in p1_data.get("unknowns") or []:
                if isinstance(u, dict):
                    u_rec = {"pass": 1, **u}
                    unknowns.append(u_rec)
                    p1_unknowns_here.append(u)
                    seg_unknowns.append(u_rec)
            conflict = structured_conflict(award_basis, p1_data.get("award_basis"))
            if conflict:
                d_rec = {"issue": conflict, "page_ref": f"p{seg['page_start']}-{seg['page_end']}", "severity": "high"}
                discrepancies.append(d_rec)
                seg_discrepancies.append(d_rec)
            seg_line_items = merge_line_items(seg_line_items, p1_data.get("line_items"))
            seg_award_basis = merge_structured(seg_award_basis, p1_data.get("award_basis"))
            seg_shipping = merge_structured(seg_shipping, p1_data.get("shipping_delivery"), type_key="fob")
            line_items = merge_line_items(line_items, p1_data.get("line_items"))
            award_basis = merge_structured(award_basis, p1_data.get("award_basis"))
            shipping_delivery = merge_structured(
                shipping_delivery, p1_data.get("shipping_delivery"), type_key="fob"
            )
        seg_line_complete_flag = bool(p1.get("ok") and p1_data.get("line_items_complete_here"))
        seg_line_flags.append(seg_line_complete_flag)

        run_pass2, pass2_reason = pass2_needed_after_pass1(
            forced=force_pass2,
            p1_data=p1_data or {},
            line_items=line_items,
            award_basis=award_basis,
            shipping_delivery=shipping_delivery,
            p1_unknowns=p1_unknowns_here,
        )
        if not run_pass2:
            pass2_waived_count += 1
            pass2_waive_reasons.append(pass2_reason)
            seg["pass2_waived"] = True
            seg["pass2_waive_reason"] = pass2_reason
            seg["findings"] = {
                "line_items": seg_line_items,
                "product_identifiers": list(p1_data.get("product_identifiers") or []),
                "quantities": list(p1_data.get("quantities") or []),
                "award_basis": seg_award_basis,
                "shipping_delivery": seg_shipping,
                "discrepancies": seg_discrepancies,
                "unknowns": seg_unknowns,
                "line_items_complete_here": seg_line_complete_flag,
            }
            doc["pages_ai_analyzed"] = max(
                int(doc.get("pages_ai_analyzed") or 0), int(seg["page_end"])
            )
            doc["pages_independently_checked"] = max(
                int(doc.get("pages_independently_checked") or 0), int(seg["page_end"])
            )
            doc["pages_submitted_to_ai"] = doc["pages_ai_analyzed"]
            seg["analyzed"] = True
            seg["independent_checked"] = True
            new_segments_this_run += 1
            doc["segments"] = _strip_segment_text_for_ledger(segments)
            ledger["package_documents_coverage"] = _compute_package_documents_coverage(
                package_prep, segments
            )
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
            doc["segments"] = _strip_segment_text_for_ledger(segments)
            ledger["package_documents_coverage"] = _compute_package_documents_coverage(
                package_prep, segments
            )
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
            doc["segments"] = _strip_segment_text_for_ledger(segments)
            ledger["package_documents_coverage"] = _compute_package_documents_coverage(
                package_prep, segments
            )
            save_ledger(ledger)
            break
        if not p2.get("ok"):
            last_api_error = str(p2.get("error") or "pass2_failed")[:200]
            seg["failed_attempts"] = prev_failed + 1
            seg["last_error"] = last_api_error
            if p2.get("ambiguous_outcome") or seg["failed_attempts"] >= MAX_SEGMENT_FAILED_ATTEMPTS:
                seg["ambiguous_outcome"] = bool(p2.get("ambiguous_outcome"))
                seg["quarantined"] = True
                ledger["ambiguous_api_quarantine"] = True
            doc["segments"] = _strip_segment_text_for_ledger(segments)
            ledger["last_error"] = last_api_error
            ledger["package_documents_coverage"] = _compute_package_documents_coverage(
                package_prep, segments
            )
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
        if p2_data:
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
                    seg_discrepancies.append(d)
            for u in p2_data.get("unknowns") or []:
                if isinstance(u, dict):
                    u_rec = {"pass": 2, **u}
                    unknowns.append(u_rec)
                    seg_unknowns.append(u_rec)
            conflict = structured_conflict(award_basis, p2_data.get("award_basis"))
            if conflict:
                d_rec = {"issue": conflict, "page_ref": f"p{seg['page_start']}-{seg['page_end']}", "severity": "high"}
                discrepancies.append(d_rec)
                seg_discrepancies.append(d_rec)
            p2_items = (p2_data.get("additional_line_items") or []) + (p2_data.get("line_items") or [])
            seg_line_items = merge_line_items(seg_line_items, p2_items)
            seg_award_basis = merge_structured(seg_award_basis, p2_data.get("award_basis"))
            seg_shipping = merge_structured(seg_shipping, p2_data.get("shipping_delivery"), type_key="fob")
            line_items = merge_line_items(line_items, p2_items)
            award_basis = merge_structured(award_basis, p2_data.get("award_basis"))
            shipping_delivery = merge_structured(
                shipping_delivery, p2_data.get("shipping_delivery"), type_key="fob"
            )

        seg["findings"] = {
            "line_items": seg_line_items,
            "product_identifiers": list(p1_data.get("product_identifiers") or []),
            "quantities": list(p1_data.get("quantities") or []),
            "award_basis": seg_award_basis,
            "shipping_delivery": seg_shipping,
            "discrepancies": seg_discrepancies,
            "unknowns": seg_unknowns,
            "line_items_complete_here": seg_line_complete_flag,
        }
        doc["pages_ai_analyzed"] = max(int(doc.get("pages_ai_analyzed") or 0), int(seg["page_end"]))
        doc["pages_independently_checked"] = max(
            int(doc.get("pages_independently_checked") or 0), int(seg["page_end"])
        )
        doc["pages_submitted_to_ai"] = doc["pages_ai_analyzed"]
        seg["analyzed"] = True
        seg["independent_checked"] = True
        seg["pass2_reason"] = pass2_reason
        new_segments_this_run += 1
        # Persist progress each segment (without raw text bloat)
        doc["segments"] = _strip_segment_text_for_ledger(segments)
        ledger["package_documents_coverage"] = _compute_package_documents_coverage(
            package_prep, segments
        )
        save_ledger(ledger)

    # Recompute exact pages analyzed from completed segments (never overstate).
    done_segs = [s for s in segments if s.get("analyzed") and s.get("independent_checked")]
    if done_segs:
        covered_pages_set: set[int] = set()
        for s in done_segs:
            covered_pages_set.update(range(int(s["page_start"]), int(s["page_end"]) + 1))
        doc["pages_ai_analyzed"] = len(covered_pages_set)
        doc["pages_independently_checked"] = len(covered_pages_set)
        doc["pages_submitted_to_ai"] = len(covered_pages_set)
    doc["segments"] = _strip_segment_text_for_ledger(segments)
    ledger["package_documents_coverage"] = _compute_package_documents_coverage(
        package_prep, segments
    )

    all_segments_done = bool(segments) and len(done_segs) == len(segments)
    segments_remaining = max(0, len(segments) - len(done_segs))

    # Reconcile findings across ALL completed segments (including prior runs).
    # Only mark complete after ALL segments have succeeded AND reconciliation ran.
    reconciled = reconcile_segment_findings(
        done_segs, existing_discrepancies=discrepancies
    )
    line_items = reconciled["line_items"]
    product_identifiers = reconciled.get("product_identifiers") or []
    quantities = reconciled.get("quantities") or []
    award_basis = reconciled["award_basis"]
    shipping_delivery = reconciled["shipping_delivery"]
    discrepancies = reconciled["discrepancies"]
    unknowns = reconciled["unknowns"]
    seg_line_flags = reconciled["seg_line_flags"]
    ledger["discrepancies"] = discrepancies
    ledger["product_identifiers"] = product_identifiers
    ledger["quantities"] = quantities
    genuine_full_dual = bool(
        all_segments_done
        and len(segments) > 0
        and pass2_waived_count == 0
        and pass2_run_count >= len(segments)
        and not ledger.get("budget_paused")
        and not ledger.get("prep_truncated")
        and not ledger.get("ambiguous_api_quarantine")
    )
    ledger["genuine_full_dual_pass"] = genuine_full_dual

    if all_segments_done and not ledger.get("prep_truncated"):
        ledger.pop("budget_paused", None)
        ledger.pop("pause_reason", None)
        ledger.pop("last_error", None)
        doc.pop("budget_paused", None)
        doc.pop("pause_reason", None)

    if not ledger.get("budget_paused") and all_segments_done and not ledger.get("prep_truncated"):
        ledger["resumable_in_progress"] = False
        ledger["reconciliation_complete"] = True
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
        for d_conf in discrepancies:
            if isinstance(d_conf, dict) and str(d_conf.get("severity") or "").lower() == "high":
                q = build_clarification_question(
                    what_is_unknown=f"Resolve cross-segment conflict: {d_conf.get('issue')}",
                    why_it_matters="Conflicting solicitation requirements/terms across segments or amendments affect pricing and compliance.",
                    provision=None,
                    document=document_name,
                    page_ref=str(d_conf.get("page_ref") or ""),
                    pass1_finding="Detected during cross-segment reconciliation",
                    pass2_finding=None,
                    conflicting_language=str(d_conf.get("issue") or ""),
                )
                clarifications.append(q)
        ledger["clarifications"] = clarifications
    elif batch_yielded and not ledger.get("budget_paused") and not last_api_error:
        ledger["resumable_in_progress"] = True
        ledger["reconciliation_complete"] = False
        ledger["pass1"]["status"] = "in_progress"
        ledger["pass2"]["status"] = "in_progress"
        doc["pass1_complete"] = False
        doc["pass2_complete"] = False
        doc["review_status"] = "in_progress"
    elif not ledger.get("budget_paused"):
        ledger["resumable_in_progress"] = bool(last_api_error and done_segs)
        ledger["reconciliation_complete"] = False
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
            (
                not ledger.get("budget_paused")
                and all_segments_done
                and not ledger.get("prep_truncated")
            )
            or (batch_yielded and not ledger.get("budget_paused") and not last_api_error)
        ),
        "complete": bool(summary.get("complete_document_review")),
        "in_progress": bool(
            (not all_segments_done)
            and (batch_yielded or bool(done_segs) or bool(ledger.get("budget_paused")))
        ),
        "paused": bool(ledger.get("budget_paused")),
        "budget_exhausted": bool(ledger.get("budget_paused")),
        "error": last_api_error,
        "identity_key": identity_key,
        "solicitation_number": solicitation_number,
        "preflight": pre,
        "cost_estimate": cost_estimate,
        "segments_processed": len(done_segs),
        "segments_new_this_run": new_segments_this_run,
        "segments_remaining": segments_remaining,
        "segments_total": len(segments),
        "pages_total": total_pages,
        "pass1_requirements": pass1_reqs,
        "pass2_additional_requirements": pass2_extra,
        "pass2_mode": pass2_mode(),
        "pass2_segments_run": pass2_run_count,
        "pass2_segments_waived": pass2_waived_count,
        "pass2_force_reason": force_pass2_reason if force_pass2 else None,
        "genuine_full_dual_pass": genuine_full_dual,
        "ambiguous_api_quarantine": bool(ledger.get("ambiguous_api_quarantine")),
        "product_identifiers": product_identifiers,
        "quantities": quantities,
        "discrepancies": discrepancies,
        "reconciliation_complete": bool(ledger.get("reconciliation_complete")),
        "unknowns": unknowns,
        "clarifications": clarifications,
        "line_items": line_items,
        "published_estimates": extract_published_estimates(
            full_text,
            source="solicitation_documents",
        ),
        "line_items_complete": bool(
            not ledger.get("budget_paused")
            and all_segments_done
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
            f"Document: {document_name}\nPages {seg['page_start']}-{seg['page_end']}\n\n{seg['text']}"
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
        "finished_at": _utc(),
    }
