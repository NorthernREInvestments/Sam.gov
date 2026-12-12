"""Owner underwriting → finance package → lender yay/nay → Ready to Bid."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from m3.research.finance_package import (
    owner_approve_for_finance,
    record_lender_decision,
)
from m3.research.underwriting import owner_underwriting_decision
from m3.research.workflow import (
    STAGE_AWAITING_LENDER,
    STAGE_READY_FOR_FINANCING,
    STAGE_READY_TO_BID,
    set_workflow_stage,
)


def _opp(tmp_path_env=None):
    return SimpleNamespace(
        id=uuid4(),
        title="Traffic Cones",
        display_title="Traffic Cones",
        solicitation_number="FA282327Q0008",
        deadline_at=None,
        status="saved",
        readiness_stage="commercially_verified",
        raw_evidence={
            "workflow": {"stage": STAGE_READY_FOR_FINANCING},
            "value_research": {"amount": 50000},
            "dual_pass": {
                "shipping_delivery": {
                    "delivery_days": "21",
                    "summary": "21 days ARO",
                    "fob": "destination",
                }
            },
            "supplier_quotes": {
                "received": True,
                "latest_quote_id": "q1",
                "latest": {
                    "quote_id": "q1",
                    "supplier_name": "Cone Co",
                    "extended_product_total": 30000,
                    "freight_total": 2000,
                    "total_delivered": 32000,
                    "lead_time": "10 days",
                    "lead_time_days": 10,
                    "payment_terms": "Net 30",
                    "lender_can_pay_supplier": "yes",
                    "at": "2026-12-12T00:00:00+00:00",
                },
                "submissions": [
                    {
                        "quote_id": "q1",
                        "supplier_name": "Cone Co",
                        "extended_product_total": 30000,
                        "freight_total": 2000,
                        "total_delivered": 32000,
                        "lead_time": "10 days",
                        "lead_time_days": 10,
                        "at": "2026-12-12T00:00:00+00:00",
                    }
                ],
            },
            "historical_research": {
                "awards": [
                    {
                        "award_date": "2024-05-01",
                        "unit_price": 41.0,
                        "awardee": "Prior Co",
                        "source": "usaspending",
                    }
                ]
            },
        },
    )


def test_approve_builds_package_and_awaits_lender(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    opp = _opp()
    result = owner_underwriting_decision(
        opp,
        decision="approve_for_finance",
        selected_quote_id="q1",
        overall_bid=48000,
        note="Looks good — send to lender",
    )
    assert result["ok"] is True
    assert result["stage"] == STAGE_AWAITING_LENDER
    pkg = opp.raw_evidence.get("finance_package") or {}
    assert pkg.get("path")
    assert pkg.get("auto_send") is False
    assert pkg.get("delivery") == "owner_download_only"
    assert pkg.get("status") == "ready_for_download"
    assert (opp.raw_evidence.get("financing") or {}).get("awaiting_lender") is True
    assert (opp.raw_evidence.get("lender_decision") or {}).get("status") == "pending"


def test_lender_yay_moves_to_ready_to_bid(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    opp = _opp()
    owner_approve_for_finance(opp, selected_quote_id="q1", overall_bid=48000, note="go")
    yay = record_lender_decision(opp, decision="approved", note="We'll fund", finance_company="Demo Lender")
    assert yay["ok"] is True
    assert yay["stage"] == STAGE_READY_TO_BID
    assert opp.readiness_stage == "bid_ready"
    assert (opp.raw_evidence.get("financing") or {}).get("lender_approved") is True


def test_lender_nay_returns_to_underwriting(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    opp = _opp()
    owner_approve_for_finance(opp, selected_quote_id="q1", overall_bid=48000)
    nay = record_lender_decision(opp, decision="declined", note="Too thin")
    assert nay["ok"] is True
    assert nay["stage"] == STAGE_READY_FOR_FINANCING
    assert (opp.raw_evidence.get("financing") or {}).get("lender_approved") is False


def test_cannot_manual_ready_to_bid_without_lender():
    opp = _opp()
    blocked = set_workflow_stage(
        opp,
        STAGE_READY_TO_BID,
        reason="try_skip_lender",
        actor="owner",
        force=False,
    )
    assert blocked.get("ok") is False
    assert blocked.get("error") == "lender_approval_required"
