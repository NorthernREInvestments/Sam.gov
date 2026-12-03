"""Owner-scenario tests for Sam Operations (Dec 3 clarifications).

Deterministic, no external calls. Covers: funding-vs-contract minimum math
(Scenario F), PG incompatibility (Scenario J), future financing option
(Scenario C), owner compatibility-state mapping, and unverified leads never
counting as approved financing.
"""

from m3.ops.financing import evaluate_program_for_m3


CLEAN_PROGRAM = {
    "financing_type": "purchase_order_financing",
    "personal_guarantee_required": "no",
    "personal_credit_check_required": "no",
    "personal_indemnity_required": "no",
    "upfront_owner_cash_required": "no",
    "owner_cash_collateral_required": "no",
    "startup_companies_accepted": "yes",
    "direct_supplier_payment_supported": "yes",
}


def test_scenario_f_funding_minimum_uses_funding_not_contract_value():
    """$100k+ contract needing only $80k funding fails a $100k funding min."""
    program = {**CLEAN_PROGRAM, "minimum_financing_amount": 100_000}
    ev = evaluate_program_for_m3(
        program,
        contract_amount=120_000,
        financing_amount=80_000,
        gross_margin_pct=25,
        needs_pre_delivery_funding=True,
    )
    assert ev["owner_state"] == "incompatible"
    assert any("minimum funding" in r for r in ev["reasons"])


def test_scenario_f_without_funding_amount_requires_more_information():
    """Contract value alone can never satisfy a funding minimum."""
    program = {**CLEAN_PROGRAM, "minimum_financing_amount": 100_000}
    ev = evaluate_program_for_m3(
        program,
        contract_amount=120_000,
        gross_margin_pct=25,
        needs_pre_delivery_funding=True,
    )
    assert ev["owner_state"] != "incompatible"
    assert any("funding amount" in m.lower() for m in ev["missing"])


def test_contract_minimum_is_separate_gate():
    program = {**CLEAN_PROGRAM, "minimum_contract_value": 250_000}
    ev = evaluate_program_for_m3(
        program,
        contract_amount=120_000,
        financing_amount=90_000,
        gross_margin_pct=25,
        needs_pre_delivery_funding=True,
    )
    assert ev["owner_state"] == "incompatible"
    assert any("minimum contract value" in r for r in ev["reasons"])


def test_scenario_c_future_option_not_approved():
    program = {
        **CLEAN_PROGRAM,
        "startup_companies_accepted": "no",
        "minimum_months_in_business": 24,
        "minimum_annual_revenue": 500_000,
    }
    ev = evaluate_program_for_m3(program, m3_months_in_business=6, m3_annual_revenue=50_000)
    assert ev["future_option"] is True
    assert ev["owner_state"] == "future_financing_option"
    assert ev["m3_approved"] is False


def test_scenario_j_pg_requirement_incompatible():
    program = {**CLEAN_PROGRAM, "personal_guarantee_required": "yes"}
    ev = evaluate_program_for_m3(
        program, contract_amount=100_000, financing_amount=80_000, needs_pre_delivery_funding=True
    )
    assert ev["owner_state"] == "incompatible"
    assert ev["hard_blocked"] is True


def test_approved_program_reports_transaction_state_only_when_confirmed():
    program = {**CLEAN_PROGRAM, "m3_application_approved": "yes"}
    ev = evaluate_program_for_m3(
        program,
        contract_amount=100_000,
        financing_amount=80_000,
        gross_margin_pct=25,
        supplier_accepts_lender_pay="yes",
        needs_pre_delivery_funding=True,
    )
    assert ev["owner_state"] == "transaction_specific_financing_approval"


def test_unapproved_clean_program_is_only_potential_match():
    ev = evaluate_program_for_m3(
        CLEAN_PROGRAM,
        contract_amount=100_000,
        financing_amount=80_000,
        gross_margin_pct=25,
        needs_pre_delivery_funding=True,
    )
    assert ev["owner_state"] in {"potential_financing_match", "additional_information_required"}
    assert ev["owner_state"] != "transaction_specific_financing_approval"
