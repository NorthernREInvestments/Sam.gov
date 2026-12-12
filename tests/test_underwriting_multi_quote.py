"""Ready for Underwriting — multi-quote money + delivery comparison."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from m3.research.underwriting import (
    build_underwriting_package,
    contract_delivery_requirements,
    owner_underwriting_decision,
)
from m3.research.workflow import STAGE_READY_FOR_FINANCING


def _opp_with_quotes():
    return SimpleNamespace(
        id=uuid4(),
        title="Samsung Video Wall Monitors",
        display_title="Samsung Video Wall Monitors",
        solicitation_number="1333MJ27Q0012",
        deadline_at=None,
        status="saved",
        readiness_stage="commercially_verified",
        raw_evidence={
            "workflow": {"stage": STAGE_READY_FOR_FINANCING},
            "value_research": {"amount": 50000},
            "dual_pass": {
                "shipping_delivery": {
                    "delivery_days": "30",
                    "summary": "Deliver within 30 days after award",
                    "fob": "destination",
                    "places": "325 Broadway, Boulder CO",
                }
            },
            "supplier_quotes": {
                "received": True,
                "latest_quote_id": "q2",
                "latest": {
                    "quote_id": "q2",
                    "supplier_name": "Cheap Slow Co",
                    "extended_product_total": 35000,
                    "freight_total": 500,
                    "total_delivered": 35500,
                    "lead_time": "60 days",
                    "lead_time_days": 60,
                    "at": "2026-12-12T01:00:00+00:00",
                },
                "submissions": [
                    {
                        "quote_id": "q1",
                        "supplier_name": "On Time Co",
                        "extended_product_total": 40000,
                        "freight_total": 1200,
                        "total_delivered": 41200,
                        "lead_time": "14 days",
                        "lead_time_days": 14,
                        "at": "2026-12-12T00:00:00+00:00",
                    },
                    {
                        "quote_id": "q2",
                        "supplier_name": "Cheap Slow Co",
                        "extended_product_total": 35000,
                        "freight_total": 500,
                        "total_delivered": 35500,
                        "lead_time": "60 days",
                        "lead_time_days": 60,
                        "at": "2026-12-12T01:00:00+00:00",
                    },
                ],
            },
            "historical_research": {
                "awards": [
                    {
                        "award_date": "2024-03-01",
                        "unit_price": 1200.0,
                        "awardee": "Prior Monitor Co",
                        "source": "usaspending",
                    }
                ]
            },
        },
    )


def test_contract_delivery_days_extracted():
    opp = _opp_with_quotes()
    req = contract_delivery_requirements(opp)
    assert req["delivery_days_required"] == 30
    assert "30" in (req["delivery_summary"] or "")


def test_underwriting_flags_slow_cheap_quote():
    pkg = build_underwriting_package(_opp_with_quotes())
    assert pkg["quote_count"] == 2
    assert pkg["money"]["can_make_money"] is True
    assert pkg["delivery"]["can_deliver_on_time"] is True
    by_name = {q["supplier_name"]: q for q in pkg["quotes"]}
    assert by_name["On Time Co"]["meets_contract_delivery"] is True
    assert by_name["Cheap Slow Co"]["meets_contract_delivery"] is False
    assert pkg["delivery"]["best_on_time_price"]["supplier_name"] == "On Time Co"
    assert pkg["profit_margin_gates_enforced"] is False


def test_owner_need_more_quotes_stays_in_underwriting():
    opp = _opp_with_quotes()
    result = owner_underwriting_decision(opp, decision="need_more_quotes", note="get 3rd")
    assert result["ok"] is True
    assert result["stage"] == STAGE_READY_FOR_FINANCING


def test_owner_approve_goes_to_awaiting_lender_not_bid(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    from m3.research.workflow import STAGE_AWAITING_LENDER

    opp = _opp_with_quotes()
    result = owner_underwriting_decision(
        opp,
        decision="approve_for_finance",
        selected_quote_id="q1",
        overall_bid=50000,
    )
    assert result["ok"] is True
    assert result["stage"] == STAGE_AWAITING_LENDER
    assert opp.readiness_stage != "bid_ready"
