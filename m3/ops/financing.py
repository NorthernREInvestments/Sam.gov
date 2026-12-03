"""Deterministic financing eligibility + profit scenarios (no AI, no invented approvals)."""

from __future__ import annotations

from typing import Any


YN = frozenset({"yes", "no", "unknown"})

CLASS_POTENTIALLY = "potentially_compatible"
CLASS_MORE_INFO = "more_information_needed"
CLASS_CONDITIONAL = "conditionally_qualified"
CLASS_CONFIRMED = "financing_confirmed_for_transaction"
CLASS_BLOCKED = "blocked"
CLASS_FUTURE = "future_financing_option"

OWNER_HARD_BLOCKS = (
    "owner_cash_required",
    "personal_guarantee_required",
    "personal_credit_required",
    "personal_indemnity_required",
    "owner_cash_collateral_required",
)


def _yn(val: Any) -> str:
    v = (str(val) if val is not None else "unknown").strip().lower()
    return v if v in YN else "unknown"


def _num(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _pct(part: float | None, whole: float | None) -> float | None:
    if part is None or whole is None or whole == 0:
        return None
    return (part / whole) * 100.0


def calculate_scenario(
    *,
    contract_revenue: float | None,
    product_cost: float | None = None,
    freight: float | None = None,
    other_costs: float | None = None,
    financing_cost: float | None = None,
    financing_amount: float | None = None,
    factoring_reserve: float | None = None,
    assumption_label: str = "estimated",
) -> dict[str, Any]:
    """Profit/financing math. Advances/reserves are not revenue."""
    rev = _num(contract_revenue) or 0.0
    prod = _num(product_cost) or 0.0
    fr = _num(freight) or 0.0
    other = _num(other_costs) or 0.0
    fin_explicit = _num(financing_cost)
    fin_amt = _num(financing_amount)
    reserve = _num(factoring_reserve) or 0.0
    fulfillment = prod + fr + other
    gross = rev - fulfillment
    gross_margin = _pct(gross, rev)
    # Cash proceeds estimate: revenue - reserve holdback - financing fees - costs
    # Factoring advance is borrowed cash, not profit.
    advance = None
    if fin_amt is not None:
        advance = max(fin_amt - reserve, 0.0)
    funding_gap = None
    if fulfillment > 0 and advance is not None:
        funding_gap = max(fulfillment - advance, 0.0)
    elif fulfillment > 0 and fin_amt is None:
        funding_gap = fulfillment  # unknown financing coverage
    # Canonical economics — Python pricing engine is authoritative for margin gates
    from m3.ops.pricing import evaluate_bid_economics
    from m3.policy.qualification import GROSS_MARGIN_MIN_BEFORE_FINANCING

    canonical = evaluate_bid_economics(
        proposed_bid_value=contract_revenue,
        product_cost=product_cost,
        freight=freight,
        other_fulfillment=other_costs,
        financing_fees=financing_cost,
        owner_cash_required=0,
    )
    # Prefer documented fee; otherwise preliminary TradeCap % from owner settings.
    fin = fin_explicit
    if fin is None and canonical.get("financing_fees") is not None:
        fin = float(canonical["financing_fees"])
    fin_display = fin if fin is not None else 0.0
    net = gross - fin_display
    net_margin = _pct(net, rev)
    return {
        "assumption_label": assumption_label,
        "contract_revenue": rev,
        "product_cost": prod,
        "freight": fr,
        "other_costs": other,
        "fulfillment_cost": fulfillment,
        "gross_profit": gross,
        "gross_margin_pct": gross_margin,
        "gross_margin_minimum_required": float(GROSS_MARGIN_MIN_BEFORE_FINANCING),
        "financing_amount": fin_amt,
        "financing_cost": fin_display,
        "financing_cost_documented": fin_explicit is not None,
        "financing_assumption": canonical.get("financing_assumption"),
        "factoring_reserve": reserve,
        "estimated_advance_not_revenue": advance,
        "estimated_profit_after_financing": net,
        "profit_margin_after_financing_pct": net_margin,
        "funding_gap": funding_gap,
        "canonical_economics": canonical,
        "notes": [
            "Financing advances are not additional revenue.",
            "Results are before overhead/taxes unless those costs were included.",
            f"Figures marked as: {assumption_label}",
            "canonical_economics from m3.ops.pricing is authoritative for qualification gates.",
            "Preliminary financing % is not guaranteed lender pricing.",
        ],
    }


def max_affordable_financing_cost(
    *,
    contract_revenue: float,
    fulfillment_cost: float,
    minimum_remaining_profit: float = 0.0,
) -> float:
    """Largest financing fee that still leaves the desired remaining profit."""
    return float(contract_revenue) - float(fulfillment_cost) - float(minimum_remaining_profit)


def evaluate_program_for_m3(
    program: dict[str, Any],
    *,
    contract_amount: float | None = None,
    financing_amount: float | None = None,
    gross_margin_pct: float | None = None,
    supplier_accepts_lender_pay: str = "unknown",
    needs_pre_delivery_funding: bool = False,
    m3_months_in_business: int | None = None,
    m3_annual_revenue: float | None = None,
) -> dict[str, Any]:
    """Classify a financing program vs M3 hard gates + known program terms."""
    reasons: list[str] = []
    future_reasons: list[str] = []
    missing: list[str] = []
    classification = CLASS_POTENTIALLY

    # --- Owner non-negotiables ---
    for field, label in (
        ("personal_guarantee_required", "Personal guarantee required"),
        ("personal_credit_check_required", "Personal credit inquiry required"),
        ("personal_indemnity_required", "Personal indemnity required"),
        ("upfront_owner_cash_required", "Owner cash required upfront"),
        ("owner_cash_collateral_required", "Owner cash collateral required"),
    ):
        if _yn(program.get(field)) == "yes":
            reasons.append(f"BLOCKED: {label} (M3 hard gate).")
            classification = CLASS_BLOCKED

    if _yn(program.get("startup_companies_accepted")) == "no":
        future_reasons.append("Provider does not accept startups — store as future option.")
        if classification != CLASS_BLOCKED:
            classification = CLASS_FUTURE

    min_tib = _num(program.get("minimum_months_in_business"))
    if min_tib is not None and m3_months_in_business is not None and m3_months_in_business < min_tib:
        future_reasons.append(
            f"Requires {int(min_tib)}+ months in business; M3 has {m3_months_in_business}."
        )
        if classification not in {CLASS_BLOCKED}:
            classification = CLASS_FUTURE
    elif min_tib is not None and m3_months_in_business is None:
        missing.append("M3 time-in-business vs program minimum")

    min_rev = _num(program.get("minimum_annual_revenue"))
    if min_rev is not None and m3_annual_revenue is not None and m3_annual_revenue < min_rev:
        future_reasons.append(f"Requires ${min_rev:,.0f}+ annual revenue.")
        if classification != CLASS_BLOCKED:
            classification = CLASS_FUTURE
    elif min_rev is not None and m3_annual_revenue is None:
        missing.append("M3 trailing-12-month revenue vs program minimum (currently UNKNOWN)")

    # Amount / margin gates. FUNDING amount (fulfillment cost to be financed)
    # is compared to financing minimums/maximums; CONTRACT value is compared
    # to contract minimums/maximums. They are different figures (owner rule):
    # a $100k contract needing only $80k of funding fails a $100k funding min.
    amt = _num(contract_amount)
    fin_amt = _num(financing_amount)
    min_fin = _num(program.get("minimum_financing_amount"))
    max_fin = _num(program.get("maximum_financing_amount"))
    if fin_amt is not None and min_fin is not None and fin_amt < min_fin:
        reasons.append(
            f"Required funding ${fin_amt:,.0f} below program minimum funding ${min_fin:,.0f}."
        )
        classification = CLASS_BLOCKED if classification != CLASS_FUTURE else classification
        if classification == CLASS_POTENTIALLY:
            classification = CLASS_BLOCKED
    elif min_fin is not None and fin_amt is None and amt is not None:
        missing.append(
            "Required funding amount (fulfillment cost) vs program minimum funding — "
            "contract value alone cannot satisfy a funding minimum"
        )
    if fin_amt is not None and max_fin is not None and fin_amt > max_fin:
        reasons.append(f"Required funding ${fin_amt:,.0f} above program maximum funding ${max_fin:,.0f}.")
        if classification == CLASS_POTENTIALLY:
            classification = CLASS_BLOCKED
    min_con = _num(program.get("minimum_contract_value"))
    max_con = _num(program.get("maximum_contract_value"))
    if amt is not None and min_con is not None and amt < min_con:
        reasons.append(f"Contract ${amt:,.0f} below program minimum contract value ${min_con:,.0f}.")
        if classification == CLASS_POTENTIALLY:
            classification = CLASS_BLOCKED
    if amt is not None and max_con is not None and amt > max_con:
        reasons.append(f"Contract ${amt:,.0f} above program maximum contract value ${max_con:,.0f}.")
        if classification == CLASS_POTENTIALLY:
            classification = CLASS_BLOCKED

    min_margin = _num(program.get("minimum_gross_margin_pct"))
    if min_margin is not None and gross_margin_pct is not None and gross_margin_pct < min_margin:
        reasons.append(
            f"Gross margin {gross_margin_pct:.1f}% below program minimum {min_margin:.1f}%."
        )
        if classification not in {CLASS_BLOCKED, CLASS_FUTURE}:
            classification = CLASS_MORE_INFO
    elif min_margin is not None and gross_margin_pct is None:
        missing.append("Gross margin vs program minimum")

    ftype = (program.get("financing_type") or "").strip().lower()
    if needs_pre_delivery_funding and "factor" in ftype:
        reasons.append(
            "Invoice factoring alone cannot fund pre-delivery supplier costs; "
            "eligible invoice does not exist yet."
        )
        if classification not in {CLASS_BLOCKED, CLASS_FUTURE}:
            classification = CLASS_MORE_INFO

    if _yn(program.get("direct_supplier_payment_supported")) == "no" and needs_pre_delivery_funding:
        reasons.append("Program does not support direct supplier payment for pre-delivery funding.")
        if classification not in {CLASS_BLOCKED, CLASS_FUTURE}:
            classification = CLASS_MORE_INFO

    if needs_pre_delivery_funding and _yn(supplier_accepts_lender_pay) == "no":
        reasons.append("Supplier will not accept direct payment from a PO lender.")
        classification = CLASS_BLOCKED
    elif needs_pre_delivery_funding and _yn(supplier_accepts_lender_pay) == "unknown":
        missing.append("Whether supplier accepts direct lender payment")

    # Unknown critical fields
    for field, label in (
        ("personal_guarantee_required", "Personal guarantee requirement"),
        ("personal_credit_check_required", "Personal credit check requirement"),
        ("startup_companies_accepted", "Startup eligibility"),
    ):
        if _yn(program.get(field)) == "unknown":
            missing.append(label)

    m3_approved = _yn(program.get("m3_application_approved"))
    if m3_approved == "yes" and classification == CLASS_POTENTIALLY and not missing:
        classification = CLASS_CONFIRMED
        reasons.append("M3-specific approval recorded for this program (not just published max).")
    elif m3_approved != "yes":
        reasons.append(
            "Published program terms are not M3 approval. Do not treat program maximum as available credit."
        )
        if classification == CLASS_POTENTIALLY and missing:
            classification = CLASS_MORE_INFO
        elif classification == CLASS_POTENTIALLY:
            classification = CLASS_CONDITIONAL

    if future_reasons and classification not in {CLASS_BLOCKED}:
        classification = CLASS_FUTURE
        reasons.extend(future_reasons)
    elif missing and classification == CLASS_POTENTIALLY:
        classification = CLASS_MORE_INFO

    if missing:
        reasons.append("More information needed: " + "; ".join(missing))

    owner_state = {
        CLASS_POTENTIALLY: "potential_financing_match",
        CLASS_CONDITIONAL: "confirmed_requirements_appear_satisfied",
        CLASS_CONFIRMED: "transaction_specific_financing_approval",
        CLASS_MORE_INFO: "additional_information_required",
        CLASS_BLOCKED: "incompatible",
        CLASS_FUTURE: "future_financing_option",
    }.get(classification, "additional_information_required")
    if classification == CLASS_CONDITIONAL and _yn(program.get("m3_application_approved")) != "yes":
        # Conditional on published terms only — not an M3 approval.
        owner_state = "potential_financing_match"
    return {
        "classification": classification,
        "owner_state": owner_state,
        "reasons": reasons,
        "missing": missing,
        "is_current_use_eligible": classification
        in {CLASS_POTENTIALLY, CLASS_CONDITIONAL, CLASS_CONFIRMED, CLASS_MORE_INFO}
        and classification != CLASS_BLOCKED
        and classification != CLASS_FUTURE,
        "hard_blocked": classification == CLASS_BLOCKED,
        "future_option": classification == CLASS_FUTURE,
        "m3_approved": m3_approved == "yes",
    }


def evaluate_supplier_credit_path(supplier: dict[str, Any]) -> dict[str, Any]:
    """Supplier Net-terms path under M3 hard gates."""
    reasons: list[str] = []
    classification = CLASS_POTENTIALLY
    if _yn(supplier.get("personal_guarantee_required")) == "yes":
        reasons.append("BLOCKED for supplier credit: personal guarantee required.")
        classification = CLASS_BLOCKED
    if _yn(supplier.get("personal_credit_required")) == "yes":
        reasons.append("BLOCKED for supplier credit: personal credit check required.")
        classification = CLASS_BLOCKED
    lender_ok = _yn(supplier.get("accepts_lender_direct_pay"))
    if classification == CLASS_BLOCKED and lender_ok == "yes":
        reasons.append(
            "Supplier credit is blocked, but supplier accepts direct lender payment — "
            "evaluate a PO-financing arrangement instead."
        )
    elif classification == CLASS_BLOCKED and lender_ok == "unknown":
        reasons.append("Ask whether supplier will accept direct payment from a PO lender (no PG).")
    for term in ("net30_available", "net45_available", "net60_available"):
        if _yn(supplier.get(term)) == "unknown":
            reasons.append(f"{term} still UNKNOWN.")
    return {
        "classification": classification,
        "reasons": reasons,
        "lender_pay_alternative": lender_ok,
    }


def timing_gap_flags(
    *,
    supplier_terms_days: int | None,
    days_until_invoiceable: int | None,
) -> list[str]:
    flags: list[str] = []
    if supplier_terms_days is None or days_until_invoiceable is None:
        flags.append("Supplier due-date vs invoice eligibility timing is unverified.")
        return flags
    if days_until_invoiceable > supplier_terms_days:
        flags.append(
            f"Supplier payment may be due at Net-{supplier_terms_days} before goods are "
            f"invoiceable (~{days_until_invoiceable} days). Bridge financing may be required."
        )
    return flags


def cash_flow_stages(
    *,
    supplier_terms_days: int | None = None,
    days_to_ship: int | None = None,
    days_to_acceptance: int | None = None,
    days_to_invoice_eligible: int | None = None,
    days_to_government_pay: int | None = None,
    uses_po_financing: bool = False,
    uses_factoring: bool = False,
    uses_supplier_credit: bool = False,
) -> list[dict[str, Any]]:
    """Ordered cash-flow checkpoints. Unknown timings stay unknown (not assumed OK)."""
    stages = [
        {"key": "order", "label": "Products ordered", "day": 0, "funding": "none", "status": "planned"},
        {
            "key": "supplier_pay",
            "label": "Supplier payment due",
            "day": supplier_terms_days,
            "funding": "supplier_credit" if uses_supplier_credit else ("po_lender" if uses_po_financing else "unknown"),
            "status": "unknown" if supplier_terms_days is None else "planned",
        },
        {
            "key": "ship",
            "label": "Goods ship / deliver",
            "day": days_to_ship,
            "funding": "freight_may_apply",
            "status": "unknown" if days_to_ship is None else "planned",
        },
        {
            "key": "accept",
            "label": "Government acceptance",
            "day": days_to_acceptance,
            "funding": "none",
            "status": "unknown" if days_to_acceptance is None else "planned",
        },
        {
            "key": "invoice",
            "label": "Invoice eligible (factoring gate)",
            "day": days_to_invoice_eligible,
            "funding": "factoring_advance" if uses_factoring else "none",
            "status": "unknown" if days_to_invoice_eligible is None else "planned",
        },
        {
            "key": "gov_pay",
            "label": "Government payment expected",
            "day": days_to_government_pay,
            "funding": "settlement",
            "status": "unknown" if days_to_government_pay is None else "planned",
        },
    ]
    # Flag shortfall risk: supplier due before invoice/factoring available
    flags = timing_gap_flags(
        supplier_terms_days=supplier_terms_days,
        days_until_invoiceable=days_to_invoice_eligible,
    )
    if uses_factoring and not uses_po_financing and not uses_supplier_credit:
        flags.append(
            "Invoice factoring alone does not fund the initial supplier purchase before an eligible invoice exists."
        )
    if not uses_po_financing and not uses_supplier_credit:
        flags.append("No verified pre-delivery funding path yet — do not treat this as executable.")
    for s in stages:
        s["shortfall_flags"] = flags if s["key"] == "supplier_pay" else []
    return stages


def build_option_card(
    *,
    title: str,
    structure: str,
    scenario: dict[str, Any],
    evaluation: dict[str, Any],
    missing: list[str] | None = None,
) -> dict[str, Any]:
    """One financing option for owner review — clearly potential, not committed."""
    return {
        "title": title,
        "structure": structure,
        "status": evaluation.get("classification"),
        "hard_blocked": evaluation.get("hard_blocked", False),
        "future_option": evaluation.get("future_option", False),
        "m3_approved": evaluation.get("m3_approved", False),
        "estimated_profit": scenario.get("estimated_profit_after_financing"),
        "financing_cost": scenario.get("financing_cost"),
        "gross_profit": scenario.get("gross_profit"),
        "assumption_label": scenario.get("assumption_label", "estimated"),
        "reasons": evaluation.get("reasons") or [],
        "missing": missing or evaluation.get("missing") or [],
        "recommendation": recommendation_blurb(evaluation, name=title),
        "not_a_commitment": True,
        "disclaimer": (
            "Illustrative / potential only. Not a supplier quote, lender approval, or bid authorization "
            "unless separately verified and owner-approved."
        ),
        "preliminary": (scenario.get("assumption_label") or "").upper().startswith("PRELIMINARY")
        or "draft" in (scenario.get("assumption_label") or "").lower()
        or "illustrative" in (scenario.get("assumption_label") or "").lower(),
    }


def recommendation_blurb(evaluation: dict[str, Any], *, name: str) -> str:
    cls = evaluation.get("classification")
    reasons = evaluation.get("reasons") or []
    head = {
        CLASS_BLOCKED: f"{name}: blocked for current M3 use.",
        CLASS_FUTURE: f"{name}: future financing option (not current-use).",
        CLASS_MORE_INFO: f"{name}: more information needed.",
        CLASS_CONDITIONAL: f"{name}: conditionally qualified — not M3-approved credit.",
        CLASS_CONFIRMED: f"{name}: financing confirmed for transaction (documented M3 approval).",
        CLASS_POTENTIALLY: f"{name}: potentially compatible based on captured facts.",
    }.get(cls, f"{name}: review required.")
    detail = " ".join(reasons[:3])
    return f"{head} {detail}".strip()
