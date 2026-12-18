"""Single-cohort funnel — finish/eliminate, never soft-idle (offline)."""

from __future__ import annotations

from types import SimpleNamespace

from m3.research.funnel_cohort import (
    ACTION_DONE,
    _seed_priority,
    admit_to_funnel,
    cohort_gate_allows,
    is_funnel_finished,
    is_funnel_member,
    is_hard_eliminated,
    maybe_release_if_terminal,
    occupies_funnel_slot,
    progress_depth,
    release_from_funnel,
    reopen_incomplete_member,
)


def _opp(**kwargs):
    raw = kwargs.pop("raw_evidence", {})
    return SimpleNamespace(
        id=kwargs.get("id", "00000000-0000-0000-0000-000000000001"),
        status=kwargs.get("status", "saved"),
        requirement_class=kwargs.get("requirement_class", "product_supply"),
        deadline_at=None,
        raw_evidence=raw,
    )


def test_idle_alone_does_not_release_or_free_slot():
    opp = _opp(
        raw_evidence={
            "funnel_member": {"active": True},
            "auto_pipeline": {"next_action": ACTION_DONE, "completed": ["doc_capture"]},
        }
    )
    assert is_funnel_finished(opp) is False
    assert occupies_funnel_slot(opp) is True
    assert maybe_release_if_terminal(opp) is False
    assert is_funnel_member(opp) is True


def test_worth_finished_releases_slot():
    opp = _opp(
        raw_evidence={
            "funnel_member": {"active": True},
            "worth_reviewing_commercial": True,
            "auto_pipeline": {"next_action": ACTION_DONE},
        }
    )
    assert is_funnel_finished(opp) is True
    assert occupies_funnel_slot(opp) is False
    assert maybe_release_if_terminal(opp) is True
    assert is_funnel_member(opp) is False


def test_parked_hard_eliminates():
    opp = _opp(raw_evidence={"funnel_member": {"active": True}, "parked": True})
    assert is_hard_eliminated(opp) is True
    assert occupies_funnel_slot(opp) is False
    assert maybe_release_if_terminal(opp) is True


def test_reopen_incomplete_idle_member():
    opp = _opp(
        raw_evidence={
            "funnel_member": {"active": True},
            "auto_pipeline": {
                "next_action": ACTION_DONE,
                "completed": [
                    "doc_capture",
                    "package_retrieval",
                    "value_research",
                    "historical_pricing",
                    "competitive_intel",
                    "supplier_research",
                    "prelim_financial",
                    "worth_reviewing_gate",
                    "dual_pass_review",
                ],
                "outstanding": [],
            },
            "historical_research": {"usable_unit_prices": 0},
            "competitive_intel": {},
            "supplier_research": {"match_count": 0},
            "value_research": {"sources_exhausted": False},
            "dual_pass": {"review_complete": False},
        }
    )
    assert reopen_incomplete_member(opp) is True
    na = opp.raw_evidence["auto_pipeline"]["next_action"]
    assert na != ACTION_DONE
    assert is_funnel_member(opp) is True
    assert occupies_funnel_slot(opp) is True


def test_reopen_skips_exhausted_blocked_pricing():
    opp = _opp(
        raw_evidence={
            "funnel_member": {"active": True},
            "research_status": "blocked_documents",
            "value_pricing_requeue_exhausted": True,
            "value_pricing_requeue_count": 3,
            "auto_pipeline": {
                "next_action": ACTION_DONE,
                "completed": [
                    "doc_capture",
                    "package_retrieval",
                    "value_research",
                    "historical_pricing",
                    "supplier_research",
                ],
            },
            "historical_research": {"usable_unit_prices": 0, "at": "2026-12-15T00:00:00+00:00"},
        }
    )
    assert reopen_incomplete_member(opp) is False
    assert opp.raw_evidence["auto_pipeline"]["next_action"] == ACTION_DONE


def test_cohort_full_blocks_doc_backlog_not_finish_wave():
    member = _opp(id="m1", raw_evidence={"funnel_member": {"active": True}})
    doc_outsider = _opp(
        id="o1",
        raw_evidence={"auto_pipeline": {"next_action": "doc_capture", "completed": []}},
    )
    dual_outsider = _opp(
        id="d1",
        raw_evidence={
            "auto_pipeline": {"next_action": "dual_pass_review", "completed": ["doc_capture"]},
            "dual_pass": {"coverage": {"pages_analyzed": 12}},
        },
    )
    worth = _opp(id="w1", raw_evidence={"worth_reviewing_commercial": True})
    assert cohort_gate_allows(member, cohort_full=True, member_ids={"m1"}) is True
    assert cohort_gate_allows(doc_outsider, cohort_full=True, member_ids={"m1"}) is False
    assert cohort_gate_allows(dual_outsider, cohort_full=True, member_ids={"m1"}) is True
    assert cohort_gate_allows(worth, cohort_full=True, member_ids={"m1"}) is True


def test_release_explicit():
    opp = _opp(raw_evidence={"funnel_member": {"active": True}})
    assert release_from_funnel(opp, reason="test_kill") is True
    assert admit_to_funnel(opp, reason="back") is True


def test_furthest_along_admits_before_doc_backlog():
    dual = _opp(
        id="d1",
        raw_evidence={
            "auto_pipeline": {"next_action": "dual_pass_review", "completed": [
                "doc_capture", "package_retrieval", "value_research",
                "historical_pricing", "competitive_intel", "supplier_research",
                "prelim_financial", "worth_reviewing_gate",
            ]},
            "dual_pass": {"coverage": {"pages_analyzed": 20}},
        },
    )
    value = _opp(
        id="v1",
        raw_evidence={"auto_pipeline": {"next_action": "value_research", "completed": ["doc_capture"]}},
    )
    docs = _opp(
        id="c1",
        raw_evidence={"auto_pipeline": {"next_action": "doc_capture", "completed": []}},
    )
    assert progress_depth(dual) < progress_depth(value) < progress_depth(docs)
    ordered = sorted([docs, value, dual], key=_seed_priority)
    assert [o.id for o in ordered] == ["d1", "v1", "c1"]


def test_phase1_blocked_and_complete_release_seats_preserving_evidence():
    # Blocked documents release seat with reopen_eligible=True and keep all evidence.
    blocked = _opp(
        id="b1",
        raw_evidence={
            "funnel_member": {"active": True, "admitted_at": "2026-12-12T00:00:00+00:00"},
            "research_status": "blocked_documents",
            "research_status_detail": {
                "status": "blocked_documents",
                "at": "2026-12-14T10:00:00+00:00",
                "reason": "researched_no_attachments",
            },
            "doc_capture": {"status": "researched_no_attachments", "documents": [{"id": "d1"}]},
            "auto_pipeline": {"next_action": ACTION_DONE, "completed": ["doc_capture"]},
        },
    )
    assert occupies_funnel_slot(blocked) is False
    assert maybe_release_if_terminal(blocked) is True
    assert is_funnel_member(blocked) is False
    assert blocked.raw_evidence["funnel_member"]["reopen_eligible"] is True
    assert blocked.raw_evidence["funnel_member"]["release_reason"] == "research_status:blocked_documents"
    # Documents, research_status, and blocking reason are preserved untouched.
    assert blocked.raw_evidence["doc_capture"]["documents"] == [{"id": "d1"}]
    assert blocked.raw_evidence["research_status_detail"]["reason"] == "researched_no_attachments"
    # Idempotent second call.
    assert maybe_release_if_terminal(blocked) is False
    # Controlled re-admission still works when new info arrives.
    assert admit_to_funnel(blocked, reason="new_attachment_reopen") is True
    assert is_funnel_member(blocked) is True

    # research_complete without worth_reviewing_commercial also releases seat.
    rc = _opp(
        id="rc1",
        raw_evidence={
            "funnel_member": {"active": True},
            "research_status": "research_complete",
            "auto_pipeline": {"next_action": ACTION_DONE, "completed": ["dual_pass_review"]},
        },
    )
    assert occupies_funnel_slot(rc) is False
    assert maybe_release_if_terminal(rc) is True
    assert rc.raw_evidence["funnel_member"]["reopen_eligible"] is False

    # pricing_channels_exhausted when idle releases seat with reopen_eligible=True.
    ex = _opp(
        id="ex1",
        raw_evidence={
            "funnel_member": {"active": True},
            "research_status": "pricing_channels_exhausted",
            "auto_pipeline": {"next_action": ACTION_DONE, "completed": ["historical_pricing"]},
        },
    )
    assert occupies_funnel_slot(ex) is False
    assert maybe_release_if_terminal(ex) is True
    assert ex.raw_evidence["funnel_member"]["reopen_eligible"] is True

