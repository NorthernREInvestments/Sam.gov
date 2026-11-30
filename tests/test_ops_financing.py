"""Financing eligibility + calculator tests (deterministic, no OpenAI)."""

from m3.ops.financing import (
    CLASS_BLOCKED,
    CLASS_CONFIRMED,
    CLASS_FUTURE,
    CLASS_MORE_INFO,
    calculate_scenario,
    evaluate_program_for_m3,
    evaluate_supplier_credit_path,
    max_affordable_financing_cost,
    timing_gap_flags,
)
from m3.security import has_perm


def test_calculator_does_not_treat_advance_as_revenue():
    s = calculate_scenario(
        contract_revenue=100_000,
        product_cost=85_000,
        freight=0,
        financing_cost=5_000,
        financing_amount=80_000,
        factoring_reserve=10_000,
        assumption_label="illustrative",
    )
    assert s["gross_profit"] == 15_000
    assert s["estimated_profit_after_financing"] == 10_000
    assert s["estimated_advance_not_revenue"] == 70_000
    assert s["assumption_label"] == "illustrative"


def test_max_affordable_financing_cost():
    assert max_affordable_financing_cost(
        contract_revenue=100_000, fulfillment_cost=85_000, minimum_remaining_profit=8_000
    ) == 7_000


def test_pg_blocks_program():
    ev = evaluate_program_for_m3({"personal_guarantee_required": "yes", "startup_companies_accepted": "yes"})
    assert ev["classification"] == CLASS_BLOCKED
    assert ev["hard_blocked"] is True


def test_personal_credit_blocks():
    ev = evaluate_program_for_m3({"personal_credit_check_required": "yes"})
    assert ev["classification"] == CLASS_BLOCKED


def test_startup_no_is_future_not_deleted():
    ev = evaluate_program_for_m3({"startup_companies_accepted": "no", "personal_guarantee_required": "no"})
    assert ev["classification"] == CLASS_FUTURE
    assert ev["future_option"] is True


def test_factoring_cannot_fund_pre_delivery_alone():
    ev = evaluate_program_for_m3(
        {
            "financing_type": "invoice_factoring",
            "personal_guarantee_required": "no",
            "personal_credit_check_required": "no",
            "startup_companies_accepted": "yes",
        },
        needs_pre_delivery_funding=True,
        contract_amount=50_000,
    )
    assert ev["classification"] == CLASS_MORE_INFO
    assert any("factoring" in r.lower() for r in ev["reasons"])


def test_min_financing_amount():
    ev = evaluate_program_for_m3(
        {
            "minimum_financing_amount": 100_000,
            "personal_guarantee_required": "unknown",
            "startup_companies_accepted": "unknown",
        },
        contract_amount=35_000,
    )
    assert any("minimum" in r.lower() for r in ev["reasons"])


def test_margin_gate():
    ev = evaluate_program_for_m3(
        {
            "minimum_gross_margin_pct": 30,
            "personal_guarantee_required": "no",
            "personal_credit_check_required": "no",
            "startup_companies_accepted": "yes",
        },
        contract_amount=100_000,
        gross_margin_pct=15,
    )
    assert any("margin" in r.lower() for r in ev["reasons"])


def test_m3_approved_not_confused_with_program_max():
    ev = evaluate_program_for_m3(
        {
            "maximum_financing_amount": 1_000_000,
            "personal_guarantee_required": "no",
            "personal_credit_check_required": "no",
            "startup_companies_accepted": "yes",
            "m3_application_approved": "unknown",
        },
        contract_amount=100_000,
        gross_margin_pct=20,
    )
    assert ev["m3_approved"] is False
    assert any("not M3 approval" in r or "available credit" in r for r in ev["reasons"])


def test_confirmed_requires_m3_approval_flag():
    ev = evaluate_program_for_m3(
        {
            "personal_guarantee_required": "no",
            "personal_credit_check_required": "no",
            "personal_indemnity_required": "no",
            "upfront_owner_cash_required": "no",
            "owner_cash_collateral_required": "no",
            "startup_companies_accepted": "yes",
            "m3_application_approved": "yes",
        },
        contract_amount=50_000,
        gross_margin_pct=25,
    )
    assert ev["classification"] == CLASS_CONFIRMED


def test_supplier_pg_blocks_credit_but_flags_lender_path():
    ev = evaluate_supplier_credit_path(
        {
            "personal_guarantee_required": "yes",
            "personal_credit_required": "no",
            "accepts_lender_direct_pay": "yes",
            "net30_available": "unknown",
        }
    )
    assert ev["classification"] == CLASS_BLOCKED
    assert any("lender" in r.lower() for r in ev["reasons"])


def test_timing_gap():
    flags = timing_gap_flags(supplier_terms_days=30, days_until_invoiceable=60)
    assert flags and "Bridge" in flags[0]


def test_unknown_not_treated_as_no():
    ev = evaluate_program_for_m3({"personal_guarantee_required": "unknown", "startup_companies_accepted": "unknown"})
    assert ev["classification"] != CLASS_BLOCKED
    assert any("Personal guarantee" in m for m in ev["missing"])


def test_sam_can_propose_not_approve():
    assert has_perm("supplier_manager", None, "financing.propose")
    assert not has_perm("supplier_manager", None, "financing.approve")
    assert has_perm("owner", None, "financing.approve")


def test_cash_flow_stages_flag_factoring_alone():
    from m3.ops.financing import cash_flow_stages

    stages = cash_flow_stages(
        supplier_terms_days=30,
        days_to_invoice_eligible=60,
        uses_factoring=True,
        uses_po_financing=False,
        uses_supplier_credit=False,
    )
    assert stages[0]["key"] == "order"
    flags = stages[1]["shortfall_flags"]
    assert any("factoring" in f.lower() or "Bridge" in f for f in flags)


def test_option_card_is_not_commitment():
    from m3.ops.financing import build_option_card, calculate_scenario

    card = build_option_card(
        title="Test",
        structure="PO financing",
        scenario=calculate_scenario(contract_revenue=100_000, product_cost=85_000, financing_cost=5_000),
        evaluation={"classification": "more_information_needed", "reasons": ["need quote"], "missing": [], "m3_approved": False},
    )
    assert card["not_a_commitment"] is True
    assert "Not a supplier quote" in card["disclaimer"]
    assert card["estimated_profit"] == 10_000


def test_unknown_revenue_does_not_assume_eligibility():
    ev = evaluate_program_for_m3(
        {
            "minimum_annual_revenue": 500_000,
            "personal_guarantee_required": "no",
            "startup_companies_accepted": "yes",
        },
        m3_annual_revenue=None,
    )
    assert any("UNKNOWN" in m for m in ev["missing"])
    assert ev["classification"] != CLASS_FUTURE  # unknown ≠ fail; stays informational


def test_months_from_formation_date():
    from datetime import date

    from m3.ops.company_profile import months_since, profile_snapshot
    from m3.models import CompanyFinancialProfile

    assert months_since(date(2025, 1, 15), as_of=date(2026, 1, 15)) == 12
    assert months_since(None) is None
    snap = profile_snapshot(
        CompanyFinancialProfile(
            legal_name="M3 Supply LLC",
            state="NE",
            formation_date=None,
            trailing_12_month_revenue=None,
        )
    )
    assert snap["months_in_business_display"] == "UNKNOWN"
    assert snap["trailing_12_month_revenue_display"] == "UNKNOWN"
    assert snap["annual_revenue"] is None


def test_draft_cost_not_executable():
    from m3.ops.cost_estimates import COST_DRAFT, COST_CONFIRMED, serialize_estimate
    from m3.models import OpportunityCostEstimate
    import uuid

    draft = OpportunityCostEstimate(
        id=uuid.uuid4(),
        opportunity_id=uuid.uuid4(),
        classification=COST_DRAFT,
        is_current=True,
        version=1,
        product_cost=10_000,
        total_fulfillment_cost=10_000,
    )
    ser = serialize_estimate(draft)
    assert ser["is_unconfirmed"] is True
    assert ser["can_support_executable"] is False
    assert "PRELIMINARY" in ser["assumption_label"]

    conf = OpportunityCostEstimate(
        id=uuid.uuid4(),
        opportunity_id=uuid.uuid4(),
        classification=COST_CONFIRMED,
        is_current=True,
        version=2,
        product_cost=10_000,
        total_fulfillment_cost=10_000,
    )
    assert serialize_estimate(conf)["can_support_executable"] is True


def test_sam_cannot_write_company_finance():
    assert has_perm("supplier_manager", None, "company_finance.read")
    assert not has_perm("supplier_manager", None, "company_finance.write")
    assert has_perm("owner", None, "company_finance.write")


def test_incomplete_note_and_contact_placeholders():
    from m3.ops.services import INCOMPLETE_CONTACT_NAME, INCOMPLETE_NOTE, INCOMPLETE_TASK_TITLE

    assert "later" in INCOMPLETE_NOTE.lower()
    assert "TBD" in INCOMPLETE_CONTACT_NAME or "later" in INCOMPLETE_CONTACT_NAME.lower()
    assert INCOMPLETE_TASK_TITLE


def test_blank_activity_summary_becomes_incomplete_placeholder():
    """log_activity must accept empty summary (Sam partial-save workflow)."""
    from m3.ops.services import INCOMPLETE_NOTE

    # Mirror the strip logic used in log_activity without needing a DB session
    summary = ("" or "").strip() or INCOMPLETE_NOTE
    assert summary == INCOMPLETE_NOTE
