"""Quote Ready Contracts — Samantha in-app supplier quote capture.

Owner (2026-12-12): no Suppliers Word doc. When research is complete (Quote Ready),
Sam opens a product-titled list, fills a template (including shipping), submits.
Software then evaluates margins / $3k pretax; pass → Ready for Financing.

``go_supplier_ready`` is kept as a legacy alias of ``quote_ready``.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from m3.models import Opportunity, SupplierQuote, SupplierQuoteLine
from m3.policy.qualification import BID_READY_PRETAX_PROFIT_FLOOR_USD
from m3.research.eligibility_rank import bid_ready_pretax_profit_ok, estimate_contract_value
from m3.research.workflow import (
    STAGE_AWAITING_QUOTES,
    STAGE_READY_FOR_FINANCING,
    STAGE_READY_FOR_QUOTE,
    set_workflow_stage,
)

QUOTE_READY_KEY = "quote_ready"
SUPPLIER_QUOTES_KEY = "supplier_quotes"


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _raw(opp: Opportunity) -> dict[str, Any]:
    return dict(opp.raw_evidence) if isinstance(opp.raw_evidence, dict) else {}


def _d(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(Decimal(str(value).replace(",", "").replace("$", "").strip()))
    except (InvalidOperation, ValueError):
        return None


def product_title(opp: Opportunity) -> str:
    title = str(getattr(opp, "display_title", None) or getattr(opp, "title", None) or "Opportunity")
    title = re.sub(r"^\d{2}--\s*", "", title)
    title = re.sub(r"\s+", " ", title).strip()
    return title[:120] or "Opportunity"


def is_quote_ready(opp: Opportunity) -> bool:
    raw = _raw(opp)
    # Explicit owner force — bypass qualification/completeness demotion.
    if raw.get("owner_forced_quote_ready") is True:
        return True
    try:
        from m3.research.quote_ready_qualification import evaluate_quote_ready_qualification

        if not evaluate_quote_ready_qualification(opp).get("ok"):
            return False
    except Exception:
        pass
    raw = _raw(opp)
    wf = raw.get("workflow") if isinstance(raw.get("workflow"), dict) else {}
    # Include underwriting stage so Sam can keep adding competing quotes.
    if str(wf.get("stage") or "") in {
        STAGE_READY_FOR_QUOTE,
        STAGE_AWAITING_QUOTES,
        STAGE_READY_FOR_FINANCING,
    }:
        return True

    # Sticky flags / stale audits are not enough — durable docs still required.
    try:
        from m3.research.document_integrity import opportunity_has_durable_document_bytes

        if not opportunity_has_durable_document_bytes(opp).get("ok"):
            return False
    except Exception:
        pass

    cl = raw.get("research_checklist") if isinstance(raw.get("research_checklist"), dict) else {}
    audit = cl.get("last_audit") if isinstance(cl.get("last_audit"), dict) else {}
    if audit.get("go_ready") or audit.get("quote_ready") or audit.get("research_complete_for_go"):
        if audit.get("incomplete_document_coverage"):
            return False
        return True
    if raw.get(QUOTE_READY_KEY) or raw.get("go_supplier_ready"):
        # Re-check completion audit when sticky; clear false positives silently.
        try:
            from m3.research.research_checklist import completion_audit

            live = completion_audit(opp, persist=False)
            return bool(live.get("ok") or live.get("go_ready") or live.get("quote_ready"))
        except Exception:
            return True
    return False


def mark_quote_ready(opp: Opportunity, *, reason: str = "completion_audit", force: bool = False) -> None:
    from m3.research.quote_ready_qualification import evaluate_quote_ready_qualification

    qual = evaluate_quote_ready_qualification(opp)
    if not force and not qual.get("ok"):
        return
    raw = _raw(opp)
    raw[QUOTE_READY_KEY] = True
    raw["go_supplier_ready"] = True  # legacy alias
    raw["quote_ready_at"] = _utc()
    raw["quote_ready_reason"] = str(reason)[:120]
    if force:
        raw["owner_forced_quote_ready"] = True
        raw["owner_forced_quote_ready_at"] = _utc()
        raw["owner_forced_quote_ready_reason"] = str(reason)[:200]
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    set_workflow_stage(
        opp,
        STAGE_READY_FOR_QUOTE,
        reason=reason,
        actor="quote_ready",
        force=True,
    )


def list_quote_ready_contracts(db: Session, *, limit: int = 100) -> list[dict[str, Any]]:
    """Product-titled queue for Samantha. Quote Ready + awaiting quotes without firm receipt."""
    from sqlalchemy import or_, text

    # Prefer SQL stage/sticky filter — a plain 500-row deadline scan misses seats
    # when thousands of saved rows sort ahead of ready_for_quote.
    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(("saved", "pursuing", "researching")))
        .filter(
            or_(
                text("raw_evidence->'workflow'->>'stage' IN ('ready_for_quote','awaiting_quotes','ready_for_financing')"),
                text("(raw_evidence->>'quote_ready') = 'true'"),
                text("(raw_evidence->>'go_supplier_ready') = 'true'"),
                text("raw_evidence->'research_checklist'->'last_audit'->>'go_ready' = 'true'"),
            )
        )
        .order_by(Opportunity.deadline_at.asc().nulls_last(), Opportunity.updated_at.desc())
        .limit(max(limit * 3, 100))
        .all()
    )
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    demoted = False
    for opp in rows:
        if not is_quote_ready(opp):
            try:
                from m3.research.quote_ready_qualification import (
                    apply_qualification_stage,
                    evaluate_quote_ready_qualification,
                )

                q = evaluate_quote_ready_qualification(opp)
                if not q.get("ok"):
                    apply_qualification_stage(opp, q)
                    db.add(opp)
                    demoted = True
            except Exception:
                pass
            continue
        oid = str(opp.id)
        if oid in seen:
            continue
        seen.add(oid)
        raw = _raw(opp)
        quotes = raw.get(SUPPLIER_QUOTES_KEY) if isinstance(raw.get(SUPPLIER_QUOTES_KEY), dict) else {}
        # Keep showing underwriting items so Sam can add competing quotes.
        submissions = list(quotes.get("submissions") or []) if isinstance(quotes, dict) else []
        out.append(
            {
                "id": oid,
                "opportunity_id": oid,
                "product": product_title(opp),
                "solicitation_number": opp.solicitation_number,
                "deadline_at": opp.deadline_at.isoformat() if getattr(opp, "deadline_at", None) else None,
                "stage": ((raw.get("workflow") or {}) if isinstance(raw.get("workflow"), dict) else {}).get("stage"),
                "quotes_received": bool(quotes.get("received")),
                "quote_count": len(submissions) or (1 if quotes.get("latest") else 0),
                "href": f"/ops/quote-ready/{opp.id}",
            }
        )
        if len(out) >= limit:
            break
    if demoted:
        try:
            db.commit()
        except Exception:
            db.rollback()
    out.sort(key=lambda r: (r.get("deadline_at") or "9999", r.get("product") or ""))
    return out


def build_quote_package(opp: Opportunity) -> dict[str, Any]:
    """Read-only briefing + empty form defaults matching Example Supplier Quote.docx."""
    raw = _raw(opp)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    ship = dual.get("shipping_delivery") if isinstance(dual.get("shipping_delivery"), dict) else {}
    award = dual.get("award_basis") if isinstance(dual.get("award_basis"), dict) else {}
    line_items = [
        i for i in (dual.get("line_items") or raw.get("line_items") or []) if isinstance(i, dict)
    ][:40]

    sr = raw.get("supplier_research") if isinstance(raw.get("supplier_research"), dict) else {}
    suppliers = sr.get("candidates") or sr.get("suppliers") or sr.get("matches") or []
    if isinstance(suppliers, dict):
        suppliers = suppliers.get("candidates") or suppliers.get("matches") or []
    suppliers = [s for s in suppliers if isinstance(s, dict)][:20]

    # Prior award winners from comparable procurements are never outreach targets.
    winners_excluded: list[dict[str, Any]] = []
    try:
        from m3.research.historical_comparison_policy import (
            collect_prior_award_winners,
            filter_suppliers_excluding_prior_winners,
        )

        hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
        competitive = (
            raw.get("competitive_intel") if isinstance(raw.get("competitive_intel"), dict) else {}
        )
        hist_pricing = (
            raw.get("historical_pricing") if isinstance(raw.get("historical_pricing"), dict) else {}
        )
        winners = collect_prior_award_winners(hist, competitive, hist_pricing)
        filtered = filter_suppliers_excluding_prior_winners(suppliers, winners)
        suppliers = [s for s in filtered.get("suppliers") or [] if isinstance(s, dict)][:12]
        winners_excluded = list(filtered.get("excluded") or [])
    except Exception:
        winners_excluded = []

    value = estimate_contract_value(raw)
    ship_to = (
        ship.get("places")
        or ship.get("ship_to")
        or raw.get("place_of_performance")
        or raw.get("pop")
        or "See solicitation"
    )
    delivery_days = None
    try:
        from m3.research.underwriting import contract_delivery_requirements

        creq = contract_delivery_requirements(opp)
        delivery_days = creq.get("delivery_days_required")
        delivery = (
            creq.get("delivery_summary")
            or ship.get("summary")
            or ship.get("fob")
            or raw.get("shipping_terms")
            or "Confirm FOB / delivery window with supplier"
        )
    except Exception:
        creq = {}
        delivery = (
            ship.get("summary")
            or ship.get("fob")
            or raw.get("shipping_terms")
            or "Confirm FOB / delivery window with supplier"
        )
    exact_req = []
    for it in line_items:
        desc = str(it.get("description") or it.get("item") or it.get("name") or "item")[:220]
        qty = it.get("quantity") or it.get("qty") or "?"
        uom = it.get("uom") or it.get("unit") or ""
        exact_req.append(f"{qty} {uom} — {desc}".strip())
    if not exact_req:
        exact_req.append(str(opp.title or product_title(opp)))

    ask_for = (
        "Request written dealer quote including freight and factory warranty. "
        "Include product datasheet and any required compliance docs if available with the quote."
    )
    for_every = (
        "Unit and extended price, separate freight, estimated lead time (required), "
        "stock, earliest ship/delivery dates, quote validity, payment terms, credit limit, "
        "deposit/fees, and direct shipment. Ask whether lender can pay supplier directly. "
        "Get quotes from multiple suppliers — cheapest is useless if they cannot deliver on time. "
        "No personal guarantee or personal credit pull; do not place an order."
    )

    quotes_meta = raw.get(SUPPLIER_QUOTES_KEY) if isinstance(raw.get(SUPPLIER_QUOTES_KEY), dict) else {}
    existing = list(quotes_meta.get("submissions") or [])
    if not existing and isinstance(quotes_meta.get("latest"), dict):
        existing = [quotes_meta["latest"]]

    return {
        "opportunity_id": str(opp.id),
        "product": product_title(opp),
        "solicitation_number": opp.solicitation_number,
        "deadline_at": opp.deadline_at.isoformat() if getattr(opp, "deadline_at", None) else None,
        "title": opp.title,
        "rfq_line": (
            f"RFQ / deadline  {opp.solicitation_number or '—'} • "
            f"{opp.deadline_at.strftime('%b %d, %Y') if getattr(opp, 'deadline_at', None) else 'TBD'} "
            f"(government deadline; request quote ASAP)"
        ),
        "suppliers_to_call": [
            {
                "name": str(s.get("name") or s.get("supplier") or "Supplier"),
                "contact": str(s.get("email") or s.get("phone") or s.get("contact") or ""),
                "note": str(s.get("note") or s.get("why") or s.get("url") or "")[:160],
            }
            for s in suppliers
        ],
        "prior_winners_excluded_from_outreach": winners_excluded,
        "exact_historical_match_not_required": True,
        "exact_requirement": exact_req,
        "ship_to": ship_to if isinstance(ship_to, str) else str(ship_to),
        "delivery": delivery if isinstance(delivery, str) else str(delivery),
        "contract_delivery_days": delivery_days,
        "contract_delivery": creq if isinstance(creq, dict) else {},
        "fob": ship.get("fob") or raw.get("fob") or "",
        "award_basis": award.get("type") or award.get("summary") or "",
        "ask_for": ask_for,
        "for_every_quote": for_every,
        "line_items": line_items,
        "estimated_value": value.get("amount"),
        "bid_ready_floor_usd": float(BID_READY_PRETAX_PROFIT_FLOOR_USD),
        "quote_ready": is_quote_ready(opp),
        "quotes_on_file": existing[-20:],
        "quote_count": len(existing),
        "underwriting_href": f"/ops/underwriting/{opp.id}",
    }


def submit_supplier_quote(
    db: Session,
    opp: Opportunity,
    form: dict[str, Any],
    *,
    actor_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Persist Samantha's filled quote (incl. shipping) and evaluate financing gate."""
    if not is_quote_ready(opp):
        return {"ok": False, "error": "not_quote_ready"}

    unit_price = _d(form.get("unit_price"))
    extended_total = _d(form.get("extended_product_total"))
    freight = _d(form.get("freight_cost"))
    unloading = _d(form.get("unloading_cost"))
    other = _d(form.get("other_fees"))
    deposit = _d(form.get("deposit"))

    # Prefer extended; else unit * qty from first line if present
    if extended_total is None and unit_price is not None:
        pkg = build_quote_package(opp)
        qty = None
        if pkg.get("line_items"):
            qty = _d(pkg["line_items"][0].get("quantity") or pkg["line_items"][0].get("qty"))
        if qty:
            extended_total = float(Decimal(str(unit_price)) * Decimal(str(qty)))
        else:
            extended_total = unit_price

    freight_total = (freight or 0.0) + (unloading or 0.0)
    landed = None
    if extended_total is not None:
        landed = float(extended_total) + float(freight_total) + float(other or 0.0)

    # Proposed bid: use estimated value if present, else landed / 0.8 planning — never invent
    # for gate; require estimated or owner bid field
    proposed = _d(form.get("proposed_bid_value"))
    raw = _raw(opp)
    if proposed is None:
        proposed = estimate_contract_value(raw).get("amount")

    quote_blob = {
        "at": _utc(),
        "supplier_name": str(form.get("supplier_name") or "").strip()[:200],
        "contact_name": str(form.get("contact_name") or "").strip()[:200],
        "phone": str(form.get("phone") or "").strip()[:80],
        "email": str(form.get("email") or "").strip()[:200],
        "quote_date": str(form.get("quote_date") or "").strip()[:32],
        "unit_price": unit_price,
        "extended_product_total": extended_total,
        "freight_cost": freight,
        "unloading_cost": unloading,
        "freight_total": freight_total,
        "other_fees": other,
        "deposit": deposit,
        "total_delivered": landed,
        "stock_status": str(form.get("stock_status") or "").strip()[:200],
        "lead_time": str(form.get("lead_time") or "").strip()[:200],
        "lead_time_days": _parse_int_days(form.get("lead_time")),
        "delivery_date": str(form.get("delivery_date") or "").strip()[:64],
        "payment_terms": str(form.get("payment_terms") or "").strip()[:300],
        "credit_limit": str(form.get("credit_limit") or "").strip()[:120],
        "lender_can_pay_supplier": str(form.get("lender_can_pay_supplier") or "").strip()[:40],
        "shipping_method": str(form.get("shipping_method") or "").strip()[:200],
        "freight_terms": str(form.get("freight_terms") or "").strip()[:200],
        "fob": str(form.get("fob") or "").strip()[:120],
        "warranty": str(form.get("warranty") or "").strip()[:500],
        "authorization_origin_compliance": str(
            form.get("authorization_origin_compliance") or ""
        ).strip()[:500],
        "exceptions_notes": str(form.get("exceptions_notes") or "").strip()[:2000],
        "shipping_accounted": True,
        "entered_by": str(actor_id) if actor_id else None,
    }

    lead_ok = bool(quote_blob.get("lead_time") or quote_blob.get("lead_time_days") is not None)

    # Durable SupplierQuote row
    sq = SupplierQuote(
        opportunity_id=opp.id,
        status="firm" if extended_total is not None and freight is not None and lead_ok else "draft",
        currency="USD",
        quote_date=_parse_date(form.get("quote_date")),
        lead_time_days=quote_blob.get("lead_time_days"),
        freight_terms=quote_blob["freight_terms"] or quote_blob["shipping_method"] or None,
        payment_terms=quote_blob["payment_terms"] or None,
        total_product_cost=extended_total,
        freight_cost=freight_total if freight is not None or unloading is not None else None,
        other_costs=other,
        notes=quote_blob["exceptions_notes"] or None,
        entered_by=actor_id,
        raw_evidence=quote_blob,
    )
    db.add(sq)
    db.flush()

    # One summary line (+ optional freight line)
    if extended_total is not None:
        db.add(
            SupplierQuoteLine(
                quote_id=sq.id,
                line_number=1,
                description=product_title(opp)[:500],
                quantity=1,
                unit_of_measure="LOT",
                unit_price=extended_total,
                extended_price=extended_total,
                meta={"source": "sam_quote_form"},
            )
        )
    if freight_total:
        db.add(
            SupplierQuoteLine(
                quote_id=sq.id,
                line_number=2,
                description="Freight / unloading / shipping",
                quantity=1,
                unit_of_measure="LOT",
                unit_price=freight_total,
                extended_price=freight_total,
                meta={"source": "sam_quote_form", "shipping": True},
            )
        )

    from m3.ops.pricing import evaluate_bid_economics

    econ = evaluate_bid_economics(
        proposed_bid_value=proposed,
        product_cost=extended_total,
        freight=freight_total,
        other_fulfillment=other,
        financing_fees=None,
        use_preliminary_financing_pct=True,
    )
    pretax = econ.get("projected_pre_tax_profit")
    # Owner 2026-12-12: no profit/margin limits at this stage — show everything;
    # numbers are informational for owner chase decisions only.
    pretax_info = bid_ready_pretax_profit_ok(pretax)
    shipping_ok = freight is not None or bool(
        quote_blob.get("freight_terms") or quote_blob.get("shipping_method")
    )
    # Firm = product total + shipping accounted + estimated lead time (delivery feasibility).
    firm = extended_total is not None and shipping_ok and lead_ok

    sq_meta = dict(raw.get(SUPPLIER_QUOTES_KEY) or {}) if isinstance(raw.get(SUPPLIER_QUOTES_KEY), dict) else {}
    history = list(sq_meta.get("submissions") or [])
    history.append({"quote_id": str(sq.id), **quote_blob})
    # received / firm_received: only firm quotes promote to underwriting on sync.
    prior_firm = bool(sq_meta.get("firm_received"))
    sq_meta.update(
        {
            "received": bool(firm or prior_firm),
            "firm_received": bool(firm or prior_firm),
            "requested": True,
            "draft_on_file": not firm,
            "latest_quote_id": str(sq.id),
            "latest": quote_blob,
            "submissions": history[-30:],
            "economics": {
                "proposed_bid_value": proposed,
                "projected_pre_tax_profit": pretax,
                "pretax_info": pretax_info,
                "shipping_accounted": shipping_ok,
                "lead_time_recorded": lead_ok,
                "profit_margin_gates_enforced": False,
            },
            # Legacy key kept false as a gate; owner decides what to chase.
            "passed_margin_gate": False,
            "owner_reviews_all_quotes": True,
            "multi_quote": True,
        }
    )
    raw[SUPPLIER_QUOTES_KEY] = sq_meta
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass

    if not firm:
        missing = []
        if extended_total is None:
            missing.append("product_total")
        if not shipping_ok:
            missing.append("shipping")
        if not lead_ok:
            missing.append("lead_time")
        set_workflow_stage(
            opp,
            STAGE_AWAITING_QUOTES,
            reason="quote_incomplete:" + ",".join(missing) or "incomplete",
            actor="sam_quote_form",
            force=True,
        )
        stage = STAGE_AWAITING_QUOTES
    else:
        # Firm quote → Ready for Underwriting (owner compares price + lead time across quotes).
        set_workflow_stage(
            opp,
            STAGE_READY_FOR_FINANCING,
            reason="quote_received_ready_for_underwriting",
            actor="sam_quote_form",
            force=True,
        )
        stage = STAGE_READY_FOR_FINANCING
        if (opp.readiness_stage or "") in {"", "discovered", "product_verified", "quote_worthy"}:
            opp.readiness_stage = "commercially_verified"

    db.add(opp)
    return {
        "ok": True,
        "quote_id": str(sq.id),
        "stage": stage,
        "firm": firm,
        "shipping_accounted": shipping_ok,
        "lead_time_recorded": lead_ok,
        "quote_count": len(history),
        "passed_margin_gate": False,
        "owner_reviews_all_quotes": True,
        "economics": econ,
        "pretax_info": pretax_info,
        "bid_ready_floor_usd": float(BID_READY_PRETAX_PROFIT_FLOOR_USD),
        "note": (
            "Saved. Add quotes from multiple suppliers — best price is useless if they cannot deliver on time."
        ),
    }


def _parse_date(value: Any) -> date | None:
    s = str(value or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except Exception:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except Exception:
        return None


def _parse_int_days(value: Any) -> int | None:
    s = str(value or "")
    m = re.search(r"(\d+)", s)
    if not m:
        return None
    try:
        return int(m.group(1))
    except Exception:
        return None
