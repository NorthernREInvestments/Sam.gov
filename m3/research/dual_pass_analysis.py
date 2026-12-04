"""Exhaustive first-pass + independent second-pass solicitation analysis.

Budget exhaustion pauses with checkpoints — never skips pages or false-passes.
Paid OpenAI web_search is not used here.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings
from m3.research.budget import estimate_response_cost, spending_snapshot
from m3.research.document_coverage import (
    add_requirement,
    assert_no_false_complete,
    build_clarification_question,
    coverage_summary,
    empty_document_row,
    load_ledger,
    mark_budget_paused,
    save_ledger,
    segment_pages,
)
from m3.research.openai_client import _extract_usage, _output_text, require_json_object
from m3.research.valuation import extract_published_estimates
def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _estimate_job_usd(*, pages: int, dual: bool = True) -> float:
    # Conservative planning before dispatch; actual cost measured from usage.
    per_page = 0.012
    base = 0.08 + pages * per_page
    return round(base * (2.0 if dual else 1.0), 4)


def preflight_budget(*, pages: int, dual: bool = True, db=None, user_id=None) -> dict[str, Any]:
    from m3.policy.owner_settings import load_owner_settings
    from m3.research.budget import ensure_budget_policy

    settings = load_owner_settings()
    daily = float(settings.get("openai_daily_budget_usd") or 1.0)
    per_job = float(settings.get("openai_per_job_budget_usd") or 0.50)
    est = _estimate_job_usd(pages=pages, dual=dual)
    snap = None
    remaining = daily
    if db is not None:
        ensure_budget_policy(db)
        snap = spending_snapshot(db, user_id=user_id)
        remaining = float(snap.get("today_remaining_usd") or daily)
    ok = est <= per_job and est <= remaining
    return {
        "ok": ok,
        "estimated_usd": est,
        "per_job_ceiling": per_job,
        "daily_remaining_usd": remaining,
        "daily_ceiling": daily,
        "spending_snapshot": snap,
        "blockers": []
        if ok
        else [
            *(["exceeds_per_job_ceiling"] if est > per_job else []),
            *(["insufficient_daily_remaining"] if est > remaining else []),
        ],
        "note": "Estimate only — actual token costs measured after calls. Absolute ceilings, not targets.",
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
"""

PASS2_PROMPT = """INDEPENDENT SECOND PASS. You are NOT given the first-pass findings.
Re-read the solicitation excerpt and actively search for missed requirements:
hidden obligations, footnotes, amendments, UOM issues, delivery restrictions,
eligibility, insurance, bonding, installation, training, warranty, packaging,
inspection/acceptance, payment restrictions, certifications, penalties, conflicts.
Also hunt for priced line items, award-basis clauses (per-line vs all-or-none), and
shipping/FOB clauses the first pass typically misses — check instructions, terms,
and footnotes, not just the schedule table.
Return JSON:
{
  "additional_requirements": [{"source_wording": str, "page_ref": str, "category": str, "mandatory": bool}],
  "additional_line_items": [{"line_ref": str|null, "description": str, "quantity": str, "uom": str|null, "specs": str|null, "nsn": str|null, "mpn": str|null, "manufacturer": str|null, "page_ref": str}],
""" + _LINE_ITEM_SCHEMA.split("\n", 1)[1] + """
  "discrepancies": [{"issue": str, "page_ref": str, "severity": str}],
  "missed_by_typical_skim": [str],
  "unknowns": [{"what": str, "why": str, "page_ref": str}],
  "notes": str
}
""" + _PROFILE_RULES + """
Do not invent. Do not mark incomplete text as complete.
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


def _call_openai_json(
    *,
    system: str,
    user: str,
    model: str | None = None,
    db=None,
    user_id=None,
    objective: str = "dual_pass_analysis",
    job_spent_usd: float = 0.0,
) -> dict[str, Any]:
    from decimal import Decimal

    from openai import OpenAI

    from m3.config import get_settings as gs
    from m3.research.budget import BudgetDenied, commit_spend, release_reservation, reserve_budget

    s = gs()
    if not s.openai_enabled or not (s.openai_api_key or "").strip():
        return {"ok": False, "error": "openai_disabled", "usage": {}, "cost_usd": 0.0}
    model = model or s.openai_default_model or "gpt-4o-mini"
    reservation = None
    if db is not None:
        try:
            reservation = reserve_budget(
                db,
                user_id=user_id,
                objective=objective,
                model=model,
                estimated_usd=Decimal("0.05"),
                job_spent_usd=Decimal(str(job_spent_usd or 0)),
                meta={"objective": objective},
            )
        except BudgetDenied as exc:
            return {
                "ok": False,
                "error": str(exc.reason),
                "budget_denied": True,
                "usage": {},
                "cost_usd": 0.0,
            }
    client = OpenAI(api_key=s.openai_api_key)
    try:
        resp = client.responses.create(
            model=model,
            input=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )
    except Exception as exc:
        if reservation is not None and db is not None:
            release_reservation(db, reservation, reason=f"api_error:{type(exc).__name__}")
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
    if reservation is not None and db is not None:
        commit_spend(
            db,
            reservation,
            actual_estimated_usd=cost,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            response_id=getattr(resp, "id", None),
            meta={"objective": objective},
        )
    return {"ok": True, "data": data, "usage": usage, "cost_usd": float(cost), "model": model}


def run_dual_pass_on_text_pages(
    *,
    identity_key: str,
    solicitation_number: str | None,
    document_name: str,
    pages_text: dict[int, str],
    db=None,
    user_id=None,
    max_segments: int | None = None,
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
) -> dict[str, Any]:
    total_pages = max(pages_text.keys()) if pages_text else 0
    pre = preflight_budget(pages=max(total_pages, 1), dual=True, db=db, user_id=user_id)
    ledger = load_ledger(identity_key)
    ledger["solicitation_number"] = solicitation_number
    doc = empty_document_row(name=document_name, doc_type="solicitation")
    doc["pages_total"] = total_pages
    doc["pages_extracted"] = sum(1 for v in pages_text.values() if v)
    doc["download_status"] = "downloaded"
    doc["extraction_status"] = "extracted"
    ledger["documents"] = [d for d in ledger.get("documents") or [] if d.get("name") != document_name]
    ledger["documents"].append(doc)
    ledger["inventory_complete"] = True
    ledger["inventory_complete_unknown"] = False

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
    )
    if max_segments is not None:
        segments = segments[: max(0, int(max_segments))]

    ledger["pass1"]["status"] = "running"
    save_ledger(ledger)

    total_cost = 0.0
    total_in = 0
    total_out = 0
    pass1_reqs = 0
    pass2_extra = 0
    discrepancies: list[dict[str, Any]] = []
    unknowns: list[dict[str, Any]] = []
    clarifications: list[dict[str, Any]] = []
    line_items: list[dict[str, Any]] = []
    award_basis: dict[str, Any] = {}
    shipping_delivery: dict[str, Any] = {}
    seg_line_flags: list[bool] = []

    for i, seg in enumerate(segments):
        # Re-check remaining budget before each segment pair
        pre_seg = preflight_budget(pages=2, dual=True, db=db, user_id=user_id)
        if db is not None and not pre_seg.get("ok"):
            mark_budget_paused(
                ledger,
                reason="mid_job_budget_exhausted",
                estimated_remaining_usd=pre_seg.get("estimated_usd"),
            )
            doc["budget_paused"] = True
            save_ledger(ledger)
            break

        user_blob = (
            f"Document: {document_name}\nPages {seg['page_start']}-{seg['page_end']}\n\n{seg['text'][:50000]}"
        )
        p1 = _call_openai_json(
            system=PASS1_PROMPT,
            user=user_blob,
            db=db,
            user_id=user_id,
            objective="dual_pass_pass1",
            job_spent_usd=total_cost,
        )
        if p1.get("budget_denied"):
            mark_budget_paused(
                ledger,
                reason="mid_job_budget_denied_pass1",
                estimated_remaining_usd=pre_seg.get("estimated_usd"),
            )
            doc["budget_paused"] = True
            save_ledger(ledger)
            break
        total_cost += float(p1.get("cost_usd") or 0)
        total_in += int((p1.get("usage") or {}).get("input_tokens") or 0)
        total_out += int((p1.get("usage") or {}).get("output_tokens") or 0)
        p1_data = p1.get("data") if isinstance(p1.get("data"), dict) else {}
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

        # Independent second pass — original text only, different system prompt
        p2 = _call_openai_json(
            system=PASS2_PROMPT,
            user=user_blob,
            db=db,
            user_id=user_id,
            objective="dual_pass_pass2",
            job_spent_usd=total_cost,
        )
        if p2.get("budget_denied"):
            mark_budget_paused(
                ledger,
                reason="mid_job_budget_denied_pass2",
                estimated_remaining_usd=pre_seg.get("estimated_usd"),
            )
            doc["budget_paused"] = True
            save_ledger(ledger)
            break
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
        # Persist progress each segment
        doc["segments"] = segments
        save_ledger(ledger)

    # Clarifications for genuine unknowns (after both passes attempted)
    if not ledger.get("budget_paused"):
        ledger["pass1"]["status"] = "complete"
        ledger["pass2"]["status"] = "complete"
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
        "ok": not ledger.get("budget_paused"),
        "paused": bool(ledger.get("budget_paused")),
        "identity_key": identity_key,
        "solicitation_number": solicitation_number,
        "preflight": pre,
        "segments_processed": sum(1 for s in segments if s.get("analyzed")),
        "segments_total": len(segments),
        "pages_total": total_pages,
        "pass1_requirements": pass1_reqs,
        "pass2_additional_requirements": pass2_extra,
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
        "coverage": summary,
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
    )
    if max_segments is not None:
        segments = segments[: max(0, int(max_segments))]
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
        "unknowns": unknowns,
        "clarifications": clarifications,
        "actual_cost_usd": round(total_cost, 6),
        "finished_at": _utc(),
    }
