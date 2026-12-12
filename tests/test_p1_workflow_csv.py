"""P1: Contract_Notice_Details IDs, disposition screen, workflow stages."""

from __future__ import annotations

from types import SimpleNamespace

from m3.research.disposition import RESULT_PENDING, RESULT_REJECT, RESULT_RETAIN, cheap_screen_item
from m3.research.sam_sheet import HEADER_ALIASES, _normalize_sheet_ids, _norm_header
from m3.research.workflow import (
    STAGE_IN_PIPELINE,
    STAGE_ON_HOLD,
    STAGE_READY_FOR_QUOTE,
    STAGE_REJECTED,
    STAGE_WORTH_INVESTIGATING,
    derive_workflow_stage,
    set_workflow_stage,
)


def test_contract_notice_details_headers_alias():
    assert HEADER_ALIASES[_norm_header("Opportunity Title")] == "title"
    assert HEADER_ALIASES[_norm_header("Current Response Date")] == "deadline"
    assert HEADER_ALIASES[_norm_header("Sub Tier Name")] == "buyer_name"
    assert HEADER_ALIASES[_norm_header("Current Set Aside")] == "set_aside"
    assert HEADER_ALIASES[_norm_header("POC Name")] == "contact_name"
    assert HEADER_ALIASES[_norm_header("Package Attachment Count (Public)")] == "attachment_count"


def test_sol_style_notice_id_not_treated_as_hex():
    key, sol, hex_id = _normalize_sheet_ids("SPE4AK27Q0002", "")
    assert hex_id is None
    assert sol == "SPE4AK27Q0002"
    assert key == "SPE4AK27Q0002"
    key2, sol2, hex2 = _normalize_sheet_ids("a" * 32, "SOL-1")
    assert hex2 == "a" * 32
    assert sol2 == "SOL-1"


def test_cheap_screen_rejects_clear_construction_pending_ambiguous():
    bad = cheap_screen_item(
        {
            "title": "Building Roof Replacement Construction",
            "procurement_type": "Solicitation",
            "deadline_at": "2099-01-01T00:00:00+00:00",
            "set_aside": "Total Small Business Set-Aside (FAR 19.5)",
        }
    )
    assert bad["result"] == RESULT_REJECT
    amb = cheap_screen_item(
        {
            "title": "Maintenance Support Equipment",
            "procurement_type": "Solicitation",
            "deadline_at": "2099-01-01T00:00:00+00:00",
            "set_aside": "Total Small Business Set-Aside (FAR 19.5)",
        }
    )
    assert amb["result"] in {RESULT_PENDING, RESULT_RETAIN}
    good = cheap_screen_item(
        {
            "title": "16--PARTS KIT,GEARBOX",
            "procurement_type": "Combined Synopsis/Solicitation",
            "deadline_at": "2099-01-01T00:00:00+00:00",
            "set_aside": "Total Small Business Set-Aside (FAR 19.5)",
            "solicitation_number": "SPE4AK27Q0002",
        }
    )
    assert good["result"] == RESULT_RETAIN


def test_workflow_derive_and_gate_ready_for_quote():
    opp = SimpleNamespace(
        status="saved",
        notes="",
        readiness_stage="",
        raw_evidence={"free_source_keep": True},
    )
    stage, _ = derive_workflow_stage(opp)
    assert stage == STAGE_WORTH_INVESTIGATING

    opp2 = SimpleNamespace(
        status="researching",
        notes="",
        readiness_stage="",
        raw_evidence={"advanced_research": {"status": "in_flight"}},
    )
    assert derive_workflow_stage(opp2)[0] == STAGE_IN_PIPELINE

    opp3 = SimpleNamespace(
        status="saved",
        notes="",
        readiness_stage="",
        raw_evidence={"owner_worth_hold": {"reason": "specialized_inspection"}},
    )
    assert derive_workflow_stage(opp3)[0] == STAGE_ON_HOLD

    opp4 = SimpleNamespace(
        status="archived",
        notes="",
        readiness_stage="",
        raw_evidence={},
    )
    assert derive_workflow_stage(opp4)[0] == STAGE_REJECTED

    # Manual Ready for Quote blocked without audit
    blocked = set_workflow_stage(
        SimpleNamespace(status="saved", readiness_stage="", raw_evidence={}),
        STAGE_READY_FOR_QUOTE,
        reason="manual",
        actor="user",
        force=False,
    )
    assert blocked["ok"] is False
    assert blocked["error"] == "completion_audit_required"

    allowed = set_workflow_stage(
        SimpleNamespace(
            status="saved",
            readiness_stage="",
            raw_evidence={"research_checklist": {"last_audit": {"go_ready": True}}},
        ),
        STAGE_READY_FOR_QUOTE,
        reason="audit",
        actor="system",
        force=False,
    )
    assert allowed["ok"] is True
