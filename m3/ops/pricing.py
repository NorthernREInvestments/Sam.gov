"""Canonical deterministic pricing engine — Python owns all money math.

OpenAI may recommend strategy; it must never be the calculator of record.
Gross margin = (Revenue − landed fulfillment cost) / Revenue.
A 20% gross margin requires selling price = landed_cost / 0.80 (= 125% of cost).
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from m3.policy.qualification import (
    AFTER_FINANCING_PROFIT_FLOOR_USD,
    GROSS_MARGIN_MIN_BEFORE_FINANCING,
    gross_margin_pct,
    meets_gross_margin_before_financing,
    min_bid_for_gross_margin,
)


def _d(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def landed_fulfillment_cost(
    *,
    product_cost: Any = None,
    freight: Any = None,
    packaging: Any = None,
    handling: Any = None,
    warranty: Any = None,
    taxes_duties: Any = None,
    supplier_deposits: Any = None,
    other_fulfillment: Any = None,
) -> dict[str, Any]:
    parts = {
        "product_cost": _d(product_cost),
        "freight": _d(freight),
        "packaging": _d(packaging),
        "handling": _d(handling),
        "warranty": _d(warranty),
        "taxes_duties": _d(taxes_duties),
        "supplier_deposits": _d(supplier_deposits),
        "other_fulfillment": _d(other_fulfillment),
    }
    known = [v for v in parts.values() if v is not None]
    if not known:
        return {"total": None, "unknown": True, "components": parts, "reason": "no_cost_inputs"}
    total = sum(known, Decimal("0"))
    return {
        "total": float(_money(total)),
        "unknown": any(v is None for v in parts.values()),
        "components": {k: (float(v) if v is not None else None) for k, v in parts.items()},
        "reason": None,
    }


def financing_cost_total(
    *,
    fee_flat: Any = None,
    fee_pct_of_funded: Any = None,
    funded_amount: Any = None,
    fee_pct_of_invoice: Any = None,
    invoice_amount: Any = None,
    time_based_fee: Any = None,
    origination: Any = None,
    other_fees: Any = None,
    minimum_fee: Any = None,
) -> dict[str, Any]:
    """Sum financing fees from lender structure — not a flat assumed %."""
    pieces: list[Decimal] = []
    detail: dict[str, Any] = {}

    flat = _d(fee_flat)
    if flat is not None:
        pieces.append(flat)
        detail["fee_flat"] = float(flat)

    pct_funded = _d(fee_pct_of_funded)
    funded = _d(funded_amount)
    if pct_funded is not None and funded is not None:
        amt = funded * pct_funded
        pieces.append(amt)
        detail["fee_pct_of_funded_amount"] = float(_money(amt))
    elif pct_funded is not None or funded is not None:
        detail["fee_pct_of_funded"] = "incomplete_inputs"

    pct_inv = _d(fee_pct_of_invoice)
    invoice = _d(invoice_amount)
    if pct_inv is not None and invoice is not None:
        amt = invoice * pct_inv
        pieces.append(amt)
        detail["fee_pct_of_invoice_amount"] = float(_money(amt))
    elif pct_inv is not None or invoice is not None:
        detail["fee_pct_of_invoice"] = "incomplete_inputs"

    for key, raw in (
        ("time_based_fee", time_based_fee),
        ("origination", origination),
        ("other_fees", other_fees),
    ):
        val = _d(raw)
        if val is not None:
            pieces.append(val)
            detail[key] = float(val)

    if not pieces:
        return {"total": None, "unknown": True, "detail": detail, "reason": "no_fee_inputs"}

    total = sum(pieces, Decimal("0"))
    min_fee = _d(minimum_fee)
    if min_fee is not None and total < min_fee:
        total = min_fee
        detail["minimum_fee_applied"] = float(min_fee)

    return {
        "total": float(_money(total)),
        "unknown": "incomplete_inputs" in detail.values(),
        "detail": detail,
        "reason": None,
    }


def evaluate_bid_economics(
    *,
    proposed_bid_value: Any,
    product_cost: Any = None,
    freight: Any = None,
    packaging: Any = None,
    handling: Any = None,
    warranty: Any = None,
    taxes_duties: Any = None,
    supplier_deposits: Any = None,
    other_fulfillment: Any = None,
    financing_fees: Any = None,
    other_contractual_expenses: Any = None,
    owner_cash_required: Any = None,
    margin_minimum: Any = None,
    use_preliminary_financing_pct: bool = True,
) -> dict[str, Any]:
    """Full commercial snapshot for owner review. Never invents missing cost inputs.

    When ``financing_fees`` is omitted and ``use_preliminary_financing_pct`` is True,
    apply canonical estimated_financing_pct_of_revenue (default 6%) as a planning
    assumption — not guaranteed lender pricing.
    """
    from m3.policy.owner_settings import estimated_financing_expense

    revenue = _d(proposed_bid_value)
    landed = landed_fulfillment_cost(
        product_cost=product_cost,
        freight=freight,
        packaging=packaging,
        handling=handling,
        warranty=warranty,
        taxes_duties=taxes_duties,
        supplier_deposits=supplier_deposits,
        other_fulfillment=other_fulfillment,
    )
    landed_total = _d(landed.get("total"))
    margin = meets_gross_margin_before_financing(
        bid_revenue=revenue,
        landed_fulfillment_cost=landed_total,
        minimum=_d(margin_minimum) if margin_minimum is not None else None,
    )

    financing_assumption = None
    fin = _d(financing_fees)
    if fin is None and use_preliminary_financing_pct and revenue is not None:
        financing_assumption = estimated_financing_expense(float(revenue))
        if financing_assumption.get("ok"):
            fin = _d(financing_assumption.get("expense"))
    other = _d(other_contractual_expenses) or Decimal("0")
    cash = _d(owner_cash_required)

    projected_profit = None
    after_financing_ok = None
    net_operating_margin = None
    if revenue is not None and landed_total is not None and fin is not None:
        projected_profit = revenue - landed_total - fin - other
        after_financing_ok = projected_profit > AFTER_FINANCING_PROFIT_FLOOR_USD
        if revenue > 0:
            net_operating_margin = float(
                ((projected_profit) / revenue).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            )

    min_price = None
    if landed_total is not None:
        min_price = float(
            min_bid_for_gross_margin(
                landed_total,
                margin=_d(margin_minimum) if margin_minimum is not None else GROSS_MARGIN_MIN_BEFORE_FINANCING,
            )
        )

    blockers: list[str] = []
    if cash is not None and cash > 0:
        blockers.append("owner_cash_required_nonzero")
    if margin.get("meets_minimum") is False:
        blockers.append("gross_margin_below_minimum_before_financing")
    if after_financing_ok is False:
        blockers.append("after_financing_profit_not_above_floor")

    gross_profit = None
    if revenue is not None and landed_total is not None:
        gross_profit = float(_money(revenue - landed_total))

    return {
        "proposed_bid_value": float(revenue) if revenue is not None else None,
        "bid_revenue": float(revenue) if revenue is not None else None,
        "landed_fulfillment": landed,
        "gross_profit": gross_profit,
        "gross_margin": margin,
        "financing_fees": float(fin) if fin is not None else None,
        "financing_assumption": financing_assumption,
        "guaranteed_lender_pricing": False
        if financing_assumption
        else (True if financing_fees is not None else None),
        "other_contractual_expenses": float(other),
        "projected_pre_tax_profit": float(_money(projected_profit)) if projected_profit is not None else None,
        "projected_net_operating_margin": net_operating_margin,
        "after_financing_profit_ok": after_financing_ok,
        "after_financing_profit_floor_usd": float(AFTER_FINANCING_PROFIT_FLOOR_USD),
        "owner_cash_required": float(cash) if cash is not None else None,
        "peak_financing_exposure": float(fin) if fin is not None else None,
        "minimum_permissible_bid_price": min_price,
        "blockers": blockers,
        "commercially_viable": len(blockers) == 0
        and revenue is not None
        and landed_total is not None
        and margin.get("meets_minimum") is True
        and after_financing_ok is True,
        "financing_modeled": fin is not None,
        "calculation_authority": "m3.ops.pricing",
        "ai_must_not_override": True,
    }


def price_floor_summary(landed_cost: Any, *, margin: Any = None) -> dict[str, Any]:
    cost = _d(landed_cost)
    if cost is None:
        return {"ok": False, "minimum_bid": None, "reason": "landed_cost_unknown"}
    m = _d(margin) if margin is not None else GROSS_MARGIN_MIN_BEFORE_FINANCING
    bid = min_bid_for_gross_margin(cost, margin=m)
    check = gross_margin_pct(bid_revenue=bid, landed_fulfillment_cost=cost)
    return {
        "ok": True,
        "landed_cost": float(cost),
        "target_margin": float(m),
        "minimum_bid": float(bid),
        "implied_margin": check.get("margin"),
        "note": "20% gross margin requires bid = landed_cost / 0.80",
    }
