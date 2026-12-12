"""Regression: flow audit holes (draft≠underwriting, lender-only bid, firm flags)."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from m3.research.workflow import (
    STAGE_AWAITING_LENDER,
    STAGE_AWAITING_QUOTES,
    STAGE_READY_FOR_FINANCING,
    STAGE_READY_TO_BID,
    derive_workflow_stage,
    set_workflow_stage,
)


def test_draft_quote_does_not_derive_underwriting():
    opp = SimpleNamespace(
        status="saved",
        readiness_stage="quote_worthy",
        notes="",
        raw_evidence={
            "supplier_quotes": {
                "received": False,
                "firm_received": False,
                "requested": True,
                "latest": {
                    "supplier_name": "Draft Co",
                    "extended_product_total": 1000,
                    # missing lead time + shipping → not firm
                },
            },
            "workflow": {"stage": STAGE_AWAITING_QUOTES},
        },
    )
    stage, reason = derive_workflow_stage(opp)
    assert stage == STAGE_AWAITING_QUOTES
    assert "incomplete" in reason or "requested" in reason


def test_firm_quote_derives_underwriting():
    opp = SimpleNamespace(
        status="saved",
        readiness_stage="commercially_verified",
        notes="",
        raw_evidence={
            "supplier_quotes": {
                "received": True,
                "firm_received": True,
                "latest": {
                    "supplier_name": "Firm Co",
                    "extended_product_total": 10000,
                    "freight_total": 500,
                    "lead_time": "10 days",
                    "lead_time_days": 10,
                },
            }
        },
    )
    stage, _ = derive_workflow_stage(opp)
    assert stage == STAGE_READY_FOR_FINANCING


def test_readiness_alone_does_not_skip_lender():
    opp = SimpleNamespace(
        status="saved",
        readiness_stage="bid_ready",  # legacy/false positive
        notes="",
        raw_evidence={
            "financing": {"awaiting_lender": True},
            "lender_decision": {"status": "pending"},
            "workflow": {"stage": STAGE_AWAITING_LENDER},
            "supplier_quotes": {"firm_received": True, "latest": {"extended_product_total": 1, "freight_total": 1, "lead_time": "5"}},
        },
    )
    stage, reason = derive_workflow_stage(opp)
    assert stage == STAGE_AWAITING_LENDER
    assert "lender" in reason


def test_lender_yay_derives_ready_to_bid():
    opp = SimpleNamespace(
        status="saved",
        readiness_stage="bid_ready",
        notes="",
        raw_evidence={
            "financing": {"lender_approved": True},
            "lender_decision": {"decision": "approved", "status": "decided"},
        },
    )
    stage, _ = derive_workflow_stage(opp)
    assert stage == STAGE_READY_TO_BID


def test_manual_ready_to_bid_blocked_without_lender_even_if_readiness():
    opp = SimpleNamespace(
        status="saved",
        readiness_stage="bid_ready",
        notes="",
        raw_evidence={"workflow": {"stage": STAGE_READY_FOR_FINANCING}},
    )
    blocked = set_workflow_stage(
        opp, STAGE_READY_TO_BID, reason="skip", actor="owner", force=False
    )
    assert blocked.get("ok") is False
    assert blocked.get("error") == "lender_approval_required"
