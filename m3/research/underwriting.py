"""Ready for Underwriting — owner numbers + delivery feasibility.

After Samantha enters one or more supplier quotes (with lead time + shipping),
the owner sees a breakdown: can we make money, and can any quote meet the
contract delivery window? Cheapest price loses if it cannot deliver on time.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

# Any used by overall_bid on owner decision

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from m3.models import Opportunity
from m3.ops.pricing import evaluate_bid_economics
from m3.policy.qualification import BID_READY_PRETAX_PROFIT_FLOOR_USD
from m3.research.eligibility_rank import bid_ready_pretax_profit_ok, estimate_contract_value
from m3.research.quote_ready import product_title
from m3.research.workflow import (
    STAGE_AWAITING_LENDER,
    STAGE_READY_FOR_FINANCING,
    STAGE_REJECTED,
    set_workflow_stage,
)

# Stage key stays ready_for_financing; UI label is Ready for Underwriting.
UNDERWRITING_STAGE = STAGE_READY_FOR_FINANCING
FINANCE_KEY = "finance_review"
UNDERWRITING_KEY = "underwriting"
SUPPLIER_QUOTES_KEY = "supplier_quotes"


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _raw(opp: Opportunity) -> dict[str, Any]:
    return dict(opp.raw_evidence) if isinstance(opp.raw_evidence, dict) else {}


def _parse_days(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return int(value)
        except Exception:
            return None
    s = str(value)
    m = re.search(r"(\d+)", s)
    if not m:
        return None
    try:
        return int(m.group(1))
    except Exception:
        return None


def contract_delivery_requirements(opp: Opportunity) -> dict[str, Any]:
    """What the solicitation requires for delivery / lead time."""
    raw = _raw(opp)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    ship = dual.get("shipping_delivery") if isinstance(dual.get("shipping_delivery"), dict) else {}
    if not ship:
        ship = raw.get("shipping_delivery") if isinstance(raw.get("shipping_delivery"), dict) else {}

    delivery_days = _parse_days(ship.get("delivery_days") or ship.get("required_delivery_days"))
    summary = (
        ship.get("summary")
        or ship.get("delivery_window")
        or ship.get("evidence")
        or ""
    )
    if not summary and delivery_days is not None:
        summary = f"Delivery within {delivery_days} days (from package evidence)"

    deadline = None
    if getattr(opp, "deadline_at", None):
        try:
            deadline = opp.deadline_at.isoformat()
        except Exception:
            deadline = str(opp.deadline_at)

    return {
        "delivery_days_required": delivery_days,
        "delivery_summary": str(summary)[:500] if summary else None,
        "fob": ship.get("fob"),
        "freight_paid_by": ship.get("freight_paid_by"),
        "ship_to": ship.get("places") or ship.get("ship_to") or ship.get("destination"),
        "partial_shipments": ship.get("partial_shipments"),
        "bid_deadline": deadline,
        "unknown_delivery_window": delivery_days is None and not summary,
    }


def _quote_rows(opp: Opportunity) -> list[dict[str, Any]]:
    """All firm-ish quotes from submissions + latest, normalized."""
    raw = _raw(opp)
    quotes = raw.get(SUPPLIER_QUOTES_KEY) if isinstance(raw.get(SUPPLIER_QUOTES_KEY), dict) else {}
    submissions = list(quotes.get("submissions") or [])
    latest = quotes.get("latest") if isinstance(quotes.get("latest"), dict) else {}
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(blob: dict[str, Any], *, quote_id: str | None = None) -> None:
        if not isinstance(blob, dict):
            return
        name = str(blob.get("supplier_name") or "").strip()
        at = str(blob.get("at") or "")
        key = str(quote_id or blob.get("quote_id") or f"{name}|{at}|{blob.get('total_delivered')}")
        if key in seen:
            return
        seen.add(key)
        rows.append({**blob, "quote_id": quote_id or blob.get("quote_id")})

    for s in submissions:
        if isinstance(s, dict):
            qid = str(s.get("quote_id") or "") or None
            _add(s, quote_id=qid)

    if latest:
        _add(latest, quote_id=str(quotes.get("latest_quote_id") or "") or None)

    return rows


def enrich_quotes_for_underwriting(opp: Opportunity) -> list[dict[str, Any]]:
    """Per-quote money + delivery vs contract."""
    req = contract_delivery_requirements(opp)
    required_days = req.get("delivery_days_required")
    proposed = estimate_contract_value(_raw(opp)).get("amount")
    raw = _raw(opp)
    quotes_meta = raw.get(SUPPLIER_QUOTES_KEY) if isinstance(raw.get(SUPPLIER_QUOTES_KEY), dict) else {}
    if proposed is None:
        econ0 = quotes_meta.get("economics") if isinstance(quotes_meta.get("economics"), dict) else {}
        proposed = econ0.get("proposed_bid_value")

    out: list[dict[str, Any]] = []
    for q in _quote_rows(opp):
        product = q.get("extended_product_total")
        freight = q.get("freight_total")
        if freight is None and (q.get("freight_cost") is not None or q.get("unloading_cost") is not None):
            freight = float(q.get("freight_cost") or 0) + float(q.get("unloading_cost") or 0)
        # Do not invent $0 freight when only terms exist — leave None and keep terms.
        other = q.get("other_fees")
        lead_days = q.get("lead_time_days")
        if lead_days is None:
            lead_days = _parse_days(q.get("lead_time"))
        delivered = q.get("total_delivered")
        if delivered is None and product is not None and freight is not None:
            delivered = float(product) + float(freight) + float(other or 0)
        econ = evaluate_bid_economics(
            proposed_bid_value=proposed,
            product_cost=product,
            freight=freight,
            other_fulfillment=other,
            use_preliminary_financing_pct=True,
        )
        pretax = econ.get("projected_pre_tax_profit")
        meets: bool | None
        if required_days is None:
            meets = None  # unknown contract window
        elif lead_days is None:
            meets = None  # missing supplier lead time
        else:
            meets = int(lead_days) <= int(required_days)

        out.append(
            {
                "quote_id": q.get("quote_id"),
                "supplier_name": q.get("supplier_name") or "—",
                "at": q.get("at"),
                "extended_product_total": product,
                "freight_total": freight,
                "freight_terms": q.get("freight_terms"),
                "shipping_method": q.get("shipping_method"),
                "fob": q.get("fob"),
                "total_delivered": delivered,
                "lead_time": q.get("lead_time"),
                "lead_time_days": lead_days,
                "delivery_date": q.get("delivery_date"),
                "payment_terms": q.get("payment_terms"),
                "stock_status": q.get("stock_status"),
                "lender_can_pay_supplier": q.get("lender_can_pay_supplier"),
                "meets_contract_delivery": meets,
                "economics": {
                    "proposed_bid_value": proposed,
                    "projected_pre_tax_profit": pretax,
                    "gross_margin_pct": (
                        float(econ["gross_margin"]["margin"]) * 100.0
                        if isinstance(econ.get("gross_margin"), dict)
                        and econ["gross_margin"].get("margin") is not None
                        else None
                    ),
                    "landed_cost": (
                        (econ.get("landed_fulfillment") or {}).get("total")
                        if isinstance(econ.get("landed_fulfillment"), dict)
                        else None
                    ),
                    "pretax_info": bid_ready_pretax_profit_ok(pretax),
                },
            }
        )

    # Sort: delivery-capable first, then lowest delivered cost
    def _sort_key(row: dict[str, Any]) -> tuple:
        meets = row.get("meets_contract_delivery")
        meet_rank = 0 if meets is True else (1 if meets is None else 2)
        cost = row.get("total_delivered")
        cost_rank = float(cost) if isinstance(cost, (int, float)) else 1e18
        return (meet_rank, cost_rank)

    out.sort(key=_sort_key)
    return out


def money_verdict(quotes: list[dict[str, Any]]) -> dict[str, Any]:
    """Can we make money? Informational — no auto-hide."""
    profitable = [
        q
        for q in quotes
        if isinstance((q.get("economics") or {}).get("projected_pre_tax_profit"), (int, float))
        and float(q["economics"]["projected_pre_tax_profit"]) > 0
    ]
    above_floor = [
        q
        for q in profitable
        if float(q["economics"]["projected_pre_tax_profit"])
        >= float(BID_READY_PRETAX_PROFIT_FLOOR_USD)
    ]
    best = None
    if profitable:
        best = max(
            profitable,
            key=lambda q: float(q["economics"]["projected_pre_tax_profit"]),
        )
    return {
        "can_make_money": bool(profitable),
        "any_above_bid_ready_floor": bool(above_floor),
        "bid_ready_floor_usd": float(BID_READY_PRETAX_PROFIT_FLOOR_USD),
        "best_profit_quote": {
            "supplier_name": (best or {}).get("supplier_name"),
            "projected_pre_tax_profit": ((best or {}).get("economics") or {}).get(
                "projected_pre_tax_profit"
            ),
        }
        if best
        else None,
        "note": "Profit figures are informational. Owner decides what to chase.",
    }


def delivery_verdict(
    quotes: list[dict[str, Any]], req: dict[str, Any]
) -> dict[str, Any]:
    """Can we deliver to contract requirements?"""
    capable = [q for q in quotes if q.get("meets_contract_delivery") is True]
    unknown = [q for q in quotes if q.get("meets_contract_delivery") is None]
    fail = [q for q in quotes if q.get("meets_contract_delivery") is False]
    best_capable = None
    if capable:
        costs = [
            q
            for q in capable
            if isinstance(q.get("total_delivered"), (int, float))
        ]
        best_capable = min(costs, key=lambda q: float(q["total_delivered"])) if costs else capable[0]

    return {
        "can_deliver_on_time": bool(capable),
        "contract_delivery_days": req.get("delivery_days_required"),
        "contract_delivery_summary": req.get("delivery_summary"),
        "quotes_meeting_delivery": len(capable),
        "quotes_missing_lead_time_or_window": len(unknown),
        "quotes_too_slow": len(fail),
        "best_on_time_price": {
            "supplier_name": (best_capable or {}).get("supplier_name"),
            "total_delivered": (best_capable or {}).get("total_delivered"),
            "lead_time_days": (best_capable or {}).get("lead_time_days"),
            "projected_pre_tax_profit": ((best_capable or {}).get("economics") or {}).get(
                "projected_pre_tax_profit"
            ),
        }
        if best_capable
        else None,
        "warning": (
            None
            if capable
            else (
                "No quote yet meets the contract delivery window — cheapest price is not usable alone."
                if fail or unknown
                else "Need supplier lead times and/or a clear contract delivery window."
            )
        ),
    }


def build_underwriting_package(opp: Opportunity) -> dict[str, Any]:
    req = contract_delivery_requirements(opp)
    quotes = enrich_quotes_for_underwriting(opp)
    money = money_verdict(quotes)
    delivery = delivery_verdict(quotes, req)
    raw = _raw(opp)
    fr = raw.get(FINANCE_KEY) if isinstance(raw.get(FINANCE_KEY), dict) else {}
    uw = raw.get(UNDERWRITING_KEY) if isinstance(raw.get(UNDERWRITING_KEY), dict) else {}

    viable = [
        q
        for q in quotes
        if q.get("meets_contract_delivery") is not False
        and isinstance((q.get("economics") or {}).get("projected_pre_tax_profit"), (int, float))
        and float(q["economics"]["projected_pre_tax_profit"]) > 0
    ]
    # Prefer on-time + profitable; else any profitable with unknown delivery
    preferred = None
    on_time_profitable = [q for q in viable if q.get("meets_contract_delivery") is True]
    pool = on_time_profitable or viable
    if pool:
        preferred = max(
            pool,
            key=lambda q: float(q["economics"]["projected_pre_tax_profit"]),
        )

    latest = quotes[0] if quotes else {}
    try:
        from m3.research.finance_package import assess_package_completeness, extract_dated_comparables

        comps = extract_dated_comparables(opp)
        completeness = assess_package_completeness(opp)
    except Exception:
        comps = []
        completeness = {
            "complete": False,
            "missing": ["completeness_check_failed"],
            "warnings": [],
            "find_plan": {
                "philosophy": "Find accurate facts; never invent.",
                "tasks": [],
                "task_count": 0,
            },
        }

    return {
        "opportunity_id": str(opp.id),
        "product": product_title(opp),
        "solicitation_number": opp.solicitation_number,
        "title": opp.title,
        "deadline_at": opp.deadline_at.isoformat() if getattr(opp, "deadline_at", None) else None,
        "contract": req,
        "quotes": quotes,
        "quote_count": len(quotes),
        "quote": latest,  # back-compat alias (first = best sort: on-time then cheap)
        "economics": (latest.get("economics") if latest else {}) or {},
        "shipping": {
            "freight_total": (latest or {}).get("freight_total"),
            "delivery_date": (latest or {}).get("delivery_date"),
            "lead_time": (latest or {}).get("lead_time"),
        },
        "money": money,
        "delivery": delivery,
        "preferred_quote": preferred,
        "comparables": comps,
        "comparable_count": len(comps),
        "package_completeness": completeness,
        "find_plan": (completeness or {}).get("find_plan") or {},
        "finance_review": fr,
        "underwriting": uw,
        "profit_margin_gates_enforced": False,
        "add_quote_href": f"/ops/quote-ready/{opp.id}",
        "note": (
            "Compare every quote on price AND lead time. "
            "Best price does no good if the supplier cannot deliver on time. "
            "Lender package builds when facts are found and accurate — gaps are find-tasks, never inventions."
        ),
    }


def list_underwriting_queue(db: Session, *, limit: int = 100) -> list[dict[str, Any]]:
    rows = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(("saved", "pursuing", "researching")))
        .order_by(Opportunity.deadline_at.asc().nulls_last(), Opportunity.updated_at.desc())
        .limit(400)
        .all()
    )
    out: list[dict[str, Any]] = []
    for opp in rows:
        raw = _raw(opp)
        wf = raw.get("workflow") if isinstance(raw.get("workflow"), dict) else {}
        if str(wf.get("stage") or "") != UNDERWRITING_STAGE:
            continue
        pkg_quotes = enrich_quotes_for_underwriting(opp)
        money = money_verdict(pkg_quotes)
        delivery = delivery_verdict(pkg_quotes, contract_delivery_requirements(opp))
        fr = raw.get(FINANCE_KEY) if isinstance(raw.get(FINANCE_KEY), dict) else {}
        out.append(
            {
                "id": str(opp.id),
                "product": product_title(opp),
                "solicitation_number": opp.solicitation_number,
                "deadline_at": opp.deadline_at.isoformat() if getattr(opp, "deadline_at", None) else None,
                "quote_count": len(pkg_quotes),
                "can_make_money": money.get("can_make_money"),
                "can_deliver_on_time": delivery.get("can_deliver_on_time"),
                "best_delivered": (delivery.get("best_on_time_price") or {}).get("total_delivered")
                or ((pkg_quotes[0].get("total_delivered") if pkg_quotes else None)),
                "projected_pre_tax_profit": (money.get("best_profit_quote") or {}).get(
                    "projected_pre_tax_profit"
                ),
                "owner_decision": fr.get("decision"),
                "href": f"/ops/underwriting/{opp.id}",
            }
        )
        if len(out) >= limit:
            break
    return out


def owner_underwriting_decision(
    opp: Opportunity,
    *,
    decision: str,
    note: str = "",
    selected_quote_id: str = "",
    overall_bid: Any = None,
    actor: str = "owner",
) -> dict[str, Any]:
    """chase | need_more_quotes | skip | approve_for_finance

    ``approve_for_finance`` builds the short lender brief only when complete
    (prices, dated comps, overall bid). Ready to Bid only after lender yay.
    """
    decision = str(decision or "").strip().lower()
    # Legacy aliases → approve_for_finance
    if decision in {"finance_ready", "bid_ready_path", "approve"}:
        decision = "approve_for_finance"
    allowed = {"chase", "need_more_quotes", "skip", "approve_for_finance"}
    if decision not in allowed:
        return {"ok": False, "error": "invalid_decision", "allowed": sorted(allowed)}

    if decision == "approve_for_finance":
        from m3.research.finance_package import owner_approve_for_finance

        result = owner_approve_for_finance(
            opp,
            selected_quote_id=selected_quote_id,
            note=note,
            overall_bid=overall_bid,
            actor=actor,
        )
        return {
            "ok": bool(result.get("ok")),
            "decision": decision,
            "stage": result.get("stage"),
            "package": result.get("package"),
            "download_path": result.get("download_path"),
            "error": result.get("error"),
            "missing": result.get("missing"),
            "warnings": result.get("warnings"),
            "note": result.get("note"),
        }

    raw = _raw(opp)
    fr = dict(raw.get(FINANCE_KEY) or {}) if isinstance(raw.get(FINANCE_KEY), dict) else {}
    fr.update(
        {
            "decision": decision,
            "note": str(note or "")[:1000],
            "selected_quote_id": str(selected_quote_id or "")[:80] or None,
            "at": _utc(),
            "actor": str(actor)[:64],
        }
    )
    history = list(fr.get("history") or [])
    history.append(
        {
            "decision": decision,
            "at": fr["at"],
            "actor": fr["actor"],
            "selected_quote_id": fr.get("selected_quote_id"),
        }
    )
    fr["history"] = history[-30:]
    raw[FINANCE_KEY] = fr
    raw[UNDERWRITING_KEY] = {
        "last_decision": decision,
        "at": fr["at"],
        "selected_quote_id": fr.get("selected_quote_id"),
        "package_snapshot": {
            "quote_count": len(enrich_quotes_for_underwriting(opp)),
        },
    }

    if decision in {"chase", "need_more_quotes"}:
        fin = dict(raw.get("financing") or {}) if isinstance(raw.get("financing"), dict) else {}
        fin["owner_chase"] = True
        fin["reviewed_at"] = _utc()
        raw["financing"] = fin

    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass

    if decision == "skip":
        set_workflow_stage(
            opp,
            STAGE_REJECTED,
            reason=f"owner_skip_underwriting:{note or 'no_chase'}"[:300],
            actor=actor,
            force=True,
        )
        stage = STAGE_REJECTED
    else:
        set_workflow_stage(
            opp,
            UNDERWRITING_STAGE,
            reason=f"owner_{decision}",
            actor=actor,
            force=True,
        )
        stage = UNDERWRITING_STAGE

    return {"ok": True, "decision": decision, "stage": stage, "finance_review": fr}


# Back-compat aliases used by earlier P6 finance_review imports
list_finance_review_queue = list_underwriting_queue
build_finance_review_package = build_underwriting_package
owner_finance_decision = owner_underwriting_decision


def build_underwriting_summary(opp: Opportunity) -> dict[str, Any]:
    pkg = build_underwriting_package(opp)
    lines = [
        f"Product: {pkg.get('product')}",
        f"Solicitation: {pkg.get('solicitation_number')}",
        f"Quotes on file: {pkg.get('quote_count')}",
        f"Contract delivery days: {(pkg.get('contract') or {}).get('delivery_days_required')}",
        f"Can make money: {(pkg.get('money') or {}).get('can_make_money')}",
        f"Can deliver on time: {(pkg.get('delivery') or {}).get('can_deliver_on_time')}",
    ]
    for q in pkg.get("quotes") or []:
        lines.append(
            f"  — {q.get('supplier_name')}: delivered={q.get('total_delivered')} "
            f"lead={q.get('lead_time_days')}d meets={q.get('meets_contract_delivery')} "
            f"pretax={((q.get('economics') or {}).get('projected_pre_tax_profit'))}"
        )
    lines.append(
        f"Owner decision: {((pkg.get('finance_review') or {}).get('decision') or 'pending')}"
    )
    return {
        "ok": True,
        "title": f"{pkg.get('product')} — Underwriting summary",
        "lines": lines,
        "package": pkg,
        "at": _utc(),
    }


def get_opportunity(db: Session, opportunity_id: str | UUID) -> Opportunity | None:
    try:
        return db.get(Opportunity, UUID(str(opportunity_id)))
    except Exception:
        return None
