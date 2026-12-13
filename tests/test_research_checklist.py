"""Persistent research checklist — never 100% with mandatory gaps; GO audit."""

from __future__ import annotations

from types import SimpleNamespace

from m3.research.research_checklist import (
    STATUS_IN_PROGRESS,
    STATUS_NOT_STARTED,
    STATUS_UNAVAILABLE,
    STATUS_VERIFIED,
    completion_audit,
    completion_stats,
    ensure_checklist_skeleton,
    set_item,
    sync_checklist_from_evidence,
)


def _opp(**kwargs):
    base = dict(
        id="00000000-0000-0000-0000-000000000099",
        title="Test Widgets",
        display_title="10 EA — Test Widgets",
        solicitation_number="TEST-1",
        status="saved",
        requirement_class="product_supply",
        contact_email=None,
        readiness_stage=None,
        raw_evidence={},
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_percent_never_100_with_unresolved_mandatory():
    opp = _opp()
    cl = ensure_checklist_skeleton(opp)
    # Verify only one item
    set_item(cl, "solicitation_and_attachments", status=STATUS_VERIFIED, explanation="docs", evidence=[{"n": 1}])
    stats = completion_stats(cl)
    assert stats["percent"] < 100
    assert stats["unresolved_mandatory"]


def test_sync_maps_missing_channels_to_not_started_or_in_progress():
    opp = _opp(raw_evidence={})
    cl = sync_checklist_from_evidence(opp)
    assert "items" in cl
    assert len(cl["items"]) >= 20
    assert cl["items"]["solicitation_and_attachments"]["status"] in {
        STATUS_NOT_STARTED,
        STATUS_IN_PROGRESS,
        STATUS_UNAVAILABLE,
        STATUS_VERIFIED,
    }


def test_completion_audit_blocks_go_when_incomplete():
    opp = _opp(raw_evidence={})
    audit = completion_audit(opp, persist=False)
    assert audit["ok"] is False
    assert audit["research_complete_for_go"] is False
    assert audit["percent"] < 100


def test_full_dual_pass_review_marks_absent_compliance_na():
    """After complete document review, missing licensing/NMR are N/A — not Not Started."""
    from m3.research.research_checklist import STATUS_NA, STATUS_VERIFIED

    opp = _opp(
        raw_evidence={
            "dual_pass": {
                "review_complete": True,
                "complete": True,
                "coverage": {
                    "complete_document_review": True,
                    "pass1_complete": True,
                    "pass2_complete": True,
                    "pages_analyzed": 12,
                    "requirements_unresolved": 0,
                },
                "critical_requirements": {
                    "testing_inspection": [
                        {"page": "1", "text": "Certificate of conformance required", "mandatory": True}
                    ]
                },
                "line_items": [{"description": "Sealant", "quantity": 10, "mpn": "ABC"}],
                "shipping_delivery": {
                    "destination": "Chambersburg, PA",
                    "fob": "destination",
                },
                "award_basis": {"type": "lpta", "evidence": "lowest price"},
            }
        }
    )
    cl = sync_checklist_from_evidence(opp)
    assert cl["items"]["licensing"]["status"] == STATUS_NA
    assert cl["items"]["nonmanufacturer_rule"]["status"] == STATUS_NA
    assert cl["items"]["inspection_testing_install"]["status"] == STATUS_VERIFIED
    assert cl["items"]["amendments_and_qa"]["status"] == STATUS_VERIFIED
