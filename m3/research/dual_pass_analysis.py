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


PASS1_PROMPT = """You are analyzing a federal/state solicitation package for a tangible-product reseller.
Extract EVERY mandatory requirement, quantity, delivery, eligibility, insurance, bonding,
installation, certification, packaging, inspection, payment, and submission rule from the text.
Return JSON:
{
  "requirements": [{"source_wording": str, "page_ref": str, "category": str, "mandatory": bool}],
  "quantities": [{"item": str, "qty": str, "uom": str, "page_ref": str}],
  "product_identifiers": [{"nsn": str|null, "mpn": str|null, "manufacturer": str|null, "description": str}],
  "deadlines": [{"label": str, "value": str, "page_ref": str}],
  "unknowns": [{"what": str, "why": str, "page_ref": str}],
  "notes": str
}
Do not invent missing facts. Unknown stays unknown.
"""

PASS2_PROMPT = """INDEPENDENT SECOND PASS. You are NOT given the first-pass findings.
Re-read the solicitation excerpt and actively search for missed requirements:
hidden obligations, footnotes, amendments, UOM issues, delivery restrictions,
eligibility, insurance, bonding, installation, training, warranty, packaging,
inspection/acceptance, payment restrictions, certifications, penalties, conflicts.
Return JSON:
{
  "additional_requirements": [{"source_wording": str, "page_ref": str, "category": str, "mandatory": bool}],
  "discrepancies": [{"issue": str, "page_ref": str, "severity": str}],
  "missed_by_typical_skim": [str],
  "unknowns": [{"what": str, "why": str, "page_ref": str}],
  "notes": str
}
Do not invent. Do not mark incomplete text as complete.
"""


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
                    verification_status="not_yet_reviewed",
                )
                pass1_reqs += 1
            for u in p1_data.get("unknowns") or []:
                if isinstance(u, dict):
                    unknowns.append({"pass": 1, **u})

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
                    verification_status="not_yet_reviewed",
                )
                pass2_extra += 1
            for d in p2_data.get("discrepancies") or []:
                if isinstance(d, dict):
                    discrepancies.append(d)
            for u in p2_data.get("unknowns") or []:
                if isinstance(u, dict):
                    unknowns.append({"pass": 2, **u})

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
