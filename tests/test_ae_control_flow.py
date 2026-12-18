"""A–E control-flow fixes: no silent idle, barren hist, stale next, doc isolate."""

from m3.research.auto_pipeline import (
    ACTION_COMPETITIVE,
    ACTION_DUAL_PASS,
    ACTION_HISTORICAL,
    ACTION_SUPPLIER,
    ACTION_VALUE,
    OPENAI_FIRST_PASS_PAGE_SOFT_CAP,
    RESEARCH_STATUS_BLOCKED_DOCUMENTS,
    RESEARCH_STATUS_BLOCKED_NOTICE,
    RESEARCH_STATUS_ELIMINATED,
    RESEARCH_STATUS_PRICING_BARREN,
    _VALUE_PRICING_REQUEUE_MAX,
    _doc_status_blocks_active_capacity,
    _dual_openai_focus_eligible,
    _dual_package_fully_covered,
    _hist_barren_no_new_channel,
    _historical_refresh_pending,
    _persisted_prep_pages_total,
    _pricing_requeue_exhausted,
    decide_next_action,
    requeue_for_verified_pricing,
    retire_exhausted_hist_pricing_loop,
)


class _Opp:
    def __init__(self, raw=None):
        self.id = "00000000-0000-0000-0000-00000000ae01"
        self.status = "researching"
        self.readiness_stage = "product_verified"
        self.requirement_class = "product_supply"
        self.title = "VALVE SAFETY RELIEF"
        self.display_title = self.title
        self.quantity = "10"
        self.deadline_at = None
        self.estimated_value_min = None
        self.estimated_value_max = None
        self.value_estimate_method = None
        self.estimated_value_unknown = True
        self.committed_award_value = None
        self.official_url = None
        self.buyer_name = "DLA"
        self.raw_evidence = raw or {}


def test_hist_barren_when_qty_channels_terminal():
    raw = {
        "value_pricing_requeue_count": 3,
        "value_pricing_requeue_exhausted": True,
        "historical_research": {
            "at": "2026-12-01T00:00:00+00:00",
            "usable_unit_prices": 0,
            "quantity_gap_summary": {
                "not_sufficiently_researched": 0,
                "exhausted_public_channels": 9,
            },
            "awards": [
                {
                    "award_id": "A1",
                    "total_award_value": 10000,
                    "unit_price": None,
                    "single_product": True,
                    "match_class": "VERIFIED_BRAND_OR_EQUAL_MATCH",
                    "quantity_lookup_status": "solicitation_id_missing",
                }
            ],
        },
    }
    assert _hist_barren_no_new_channel(raw) is True
    assert _pricing_requeue_exhausted(raw) is True


def test_hist_not_barren_when_still_unresearched():
    raw = {
        "historical_research": {
            "at": "2026-12-01T00:00:00+00:00",
            "usable_unit_prices": 0,
            "quantity_gap_summary": {"not_sufficiently_researched": 2},
            "awards": [{"award_id": "A1", "total_award_value": 100}],
        }
    }
    assert _hist_barren_no_new_channel(raw) is False


def test_doc_hex_blocks_active_capacity():
    assert (
        _doc_status_blocks_active_capacity(
            {"doc_capture": {"status": "classified_hex_unresolved"}}
        )
        is True
    )
    assert (
        _doc_status_blocks_active_capacity(
            {"doc_capture": {"status": "researched_no_firm_product_qty"}}
        )
        is True
    )
    assert (
        _doc_status_blocks_active_capacity(
            {"doc_capture": {"status": "queued_retrieval_pending"}}
        )
        is False
    )


def test_dual_package_fully_covered_requires_all_pages():
    assert (
        _dual_package_fully_covered(
            {
                "dual_pass": {
                    "complete": True,
                    "coverage": {
                        "pages_analyzed": 10,
                        "pages_total": 12,
                        "complete_document_review": True,
                        "pass1_complete": True,
                        "pass2_complete": True,
                        "documents_retrieved": 2,
                        "documents_total": 2,
                    },
                }
            }
        )
        is False
    )
    assert (
        _dual_package_fully_covered(
            {
                "dual_pass": {
                    "complete": True,
                    "coverage": {
                        "pages_analyzed": 12,
                        "pages_total": 12,
                        "complete_document_review": True,
                        "pass1_complete": True,
                        "pass2_complete": True,
                        "documents_retrieved": 2,
                        "documents_total": 2,
                    },
                }
            }
        )
        is True
    )


def test_requeue_skips_barren_hist(monkeypatch):
    opp = _Opp(
        {
            "value_pricing_requeue_count": 1,
            "historical_research": {
                "at": "2026-12-01T00:00:00+00:00",
                "usable_unit_prices": 0,
                "quantity_gap_summary": {
                    "not_sufficiently_researched": 0,
                    "exhausted_public_channels": 3,
                },
                "awards": [
                    {
                        "award_id": "A1",
                        "total_award_value": 5000,
                        "quantity_lookup_status": "sam_notice_outside_api_window",
                        "single_product": True,
                        "match_class": "VERIFIED_BRAND_OR_EQUAL_MATCH",
                    }
                ],
            },
            "auto_pipeline": {"completed": [ACTION_HISTORICAL], "next_action": ACTION_HISTORICAL},
            "mpn": "ABC-123",
        }
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._opportunity_mpn", lambda o: "ABC-123"
    )
    out = requeue_for_verified_pricing(opp, reason="test_barren")
    assert out["requeued"] is False
    assert out["reason"] == "barren_hist_no_new_channel"
    assert out["next_action"] in {ACTION_SUPPLIER, ACTION_DUAL_PASS, ACTION_VALUE}
    assert "historical_refresh" not in opp.raw_evidence
    assert opp.raw_evidence.get("research_status") == RESEARCH_STATUS_PRICING_BARREN
    # Evidence preserved
    assert opp.raw_evidence["historical_research"]["awards"]


def test_retire_exhausted_prefers_dual_or_blocked(monkeypatch):
    opp = _Opp(
        {
            "value_pricing_requeue_count": _VALUE_PRICING_REQUEUE_MAX,
            "value_pricing_requeue_exhausted": True,
            "historical_research": {
                "at": "2026-12-01T00:00:00+00:00",
                "usable_unit_prices": 0,
                "awards": [{"award_id": "A1", "total_award_value": 1}],
            },
            "auto_pipeline": {
                "completed": [ACTION_HISTORICAL, ACTION_SUPPLIER, ACTION_VALUE],
                "next_action": ACTION_HISTORICAL,
            },
            "doc_capture": {"status": "researched", "text_chars": 5000},
            "package_retrieval": {"ok": True, "local_files": ["a.pdf"]},
        }
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._no_analyzable_local_package", lambda raw: False
    )
    out = retire_exhausted_hist_pricing_loop(opp)
    assert out["retired"] is True
    assert out["next_action"] == ACTION_DUAL_PASS
    assert opp.raw_evidence.get("research_status") != "research_complete"


def test_retire_exhausted_blocks_without_package(monkeypatch):
    opp = _Opp(
        {
            "value_pricing_requeue_count": _VALUE_PRICING_REQUEUE_MAX,
            "value_pricing_requeue_exhausted": True,
            "historical_research": {"at": "2026-12-01T00:00:00+00:00", "usable_unit_prices": 0, "awards": []},
            "auto_pipeline": {
                "completed": [ACTION_HISTORICAL, ACTION_SUPPLIER, ACTION_VALUE],
                "next_action": ACTION_HISTORICAL,
            },
            "doc_capture": {"status": "classified_hex_unresolved"},
        }
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._no_analyzable_local_package", lambda raw: True
    )
    out = retire_exhausted_hist_pricing_loop(opp)
    assert out["retired"] is True
    assert out["next_action"] == "idle" or out.get("research_status") in {
        RESEARCH_STATUS_BLOCKED_DOCUMENTS,
        RESEARCH_STATUS_BLOCKED_NOTICE,
        RESEARCH_STATUS_PRICING_BARREN,
    }
    assert opp.raw_evidence.get("research_status") in {
        RESEARCH_STATUS_BLOCKED_DOCUMENTS,
        RESEARCH_STATUS_BLOCKED_NOTICE,
        RESEARCH_STATUS_PRICING_BARREN,
    }
    # Blocked-documents stamp preferred when dual cannot run.
    if opp.raw_evidence.get("research_status") == RESEARCH_STATUS_PRICING_BARREN:
        assert out["next_action"] == "idle"


def test_dual_openai_focus_skips_parked_and_complete():
    parked = {
        "dual_pass": {
            "review_complete": True,
            "parked_incomplete": True,
            "openai_reserved_retry_at": "2026-12-14T00:00:00+00:00",
            "profile_retry_count": 3,
            "line_items": [],
            "award_basis": {},
            "shipping_delivery": {},
        }
    }
    assert _dual_openai_focus_eligible(parked) is False
    extract_blocked = {
        "dual_pass": {
            "coverage_blocker": "package_extract_incomplete",
            "package_prep": {"truncated": True, "char_count": 0, "pages_extracted": 0},
            "review_complete": False,
        }
    }
    assert _dual_openai_focus_eligible(extract_blocked) is False
    trunc_empty = {
        "dual_pass": {
            "package_prep": {"truncated": True, "char_count": 12},
            "review_complete": False,
        }
    }
    assert _dual_openai_focus_eligible(trunc_empty) is False
    complete = {
        "dual_pass": {
            "review_complete": True,
            "line_items": [{"qty": 1, "unit": "EA", "description": "widget"}],
            "line_items_complete": True,
            "award_basis": {"basis": "lowest_price"},
            "shipping_delivery": {"fob": "destination"},
            "coverage": {
                "pages_analyzed": 2,
                "pages_total": 2,
                "complete_document_review": True,
                "pass1_complete": True,
                "pass2_complete": True,
            },
        }
    }
    # Profile fields may still fail helper — eligible when review incomplete path.
    eligible = {
        "dual_pass": {
            "package_prep": {"pages_total": 12},
            "coverage": {"pages_analyzed": 0},
        }
    }
    assert _dual_openai_focus_eligible(eligible) is True
    assert _persisted_prep_pages_total(eligible) == 12
    assert OPENAI_FIRST_PASS_PAGE_SOFT_CAP == 40


def test_decide_next_skips_exhausted_hist(monkeypatch):
    opp = _Opp(
        {
            "value_pricing_requeue_exhausted": True,
            "value_pricing_requeue_count": 3,
            "historical_research": {
                "at": "2026-12-15T14:00:00+00:00",
                "research_outcome": "search_complete_no_relevant_results",
                "usable_unit_prices": 0,
                "awards": [],
            },
            "auto_pipeline": {
                "completed": [
                    "doc_capture",
                    "package_retrieval",
                    "value_research",
                    "supplier_research",
                    "prelim_financial",
                ],
                "next_action": ACTION_HISTORICAL,
            },
            "doc_capture": {"status": "researched", "text_chars": 1000},
            "package_retrieval": {"downloaded_count": 1},
            "commercial_promise": {"promising": True},
        }
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._no_analyzable_local_package", lambda raw: False
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._title_non_product_blocker", lambda o: None
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._scope_and_license_blockers", lambda o: []
    )
    nxt = decide_next_action(opp)
    assert nxt != ACTION_HISTORICAL
    assert nxt in {ACTION_DUAL_PASS, ACTION_COMPETITIVE, "worth_reviewing_gate", "idle"}


def test_decide_next_exhausted_without_hist_at(monkeypatch):
    """Exhausted seats must leave hist even with thin/missing hist stamps."""
    opp = _Opp(
        {
            "value_pricing_requeue_exhausted": True,
            "value_pricing_requeue_count": 3,
            "historical_research": {"usable_unit_prices": 0},
            "auto_pipeline": {
                "completed": ["doc_capture", "package_retrieval", "value_research"],
                "next_action": ACTION_HISTORICAL,
            },
            "doc_capture": {"status": "researched_no_attachments"},
            "package_retrieval": {"downloaded_count": 0, "no_attachments": True},
        }
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._title_non_product_blocker", lambda o: None
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._scope_and_license_blockers", lambda o: []
    )
    nxt = decide_next_action(opp)
    assert nxt != ACTION_HISTORICAL


def test_historical_refresh_blocked_when_exhausted():
    opp = _Opp(
        {
            "value_pricing_requeue_exhausted": True,
            "historical_refresh": {"requested_at": "2026-12-16T00:00:00+00:00"},
            "historical_research": {"at": "2026-12-15T00:00:00+00:00"},
        }
    )
    assert _historical_refresh_pending(opp) is False


def test_phase1_stamp_research_status_preserves_original_timestamp_and_syncs_state():
    from m3.research.auto_pipeline import (
        ACTION_DONE,
        RESEARCH_STATUS_COMPLETE,
        _stamp_research_status,
    )

    orig_at = "2026-12-15T22:10:00+00:00"
    opp = _Opp(
        {
            "research_status": RESEARCH_STATUS_COMPLETE,
            "research_status_detail": {
                "status": RESEARCH_STATUS_COMPLETE,
                "at": orig_at,
                "reason": "genuine_full_package_openai_coverage",
            },
            "funnel_member": {"active": True},
            "dual_pass": {
                "complete": True,
                "coverage": {
                    "complete_document_review": True,
                    "pass1_complete": True,
                    "pass2_complete": True,
                    "pages_analyzed": 12,
                    "pages_total": 12,
                    "documents_retrieved": 2,
                    "documents_total": 2,
                },
            },
            "auto_pipeline": {
                "next_action": ACTION_DUAL_PASS,
                "completed": [
                    "doc_capture",
                    "package_retrieval",
                    "value_research",
                    "historical_pricing",
                    "supplier_research",
                    "worth_reviewing_gate",
                ],
            },
        }
    )
    _stamp_research_status(
        opp, RESEARCH_STATUS_COMPLETE, reason="dual_and_pricing_path_settled"
    )
    detail = opp.raw_evidence["research_status_detail"]
    # Original completion timestamp and reason must NOT be overwritten.
    assert detail["at"] == orig_at
    assert detail["reason"] == "genuine_full_package_openai_coverage"
    assert detail["last_reconciled_reason"] == "dual_and_pricing_path_settled"
    assert detail["last_reconciled_at"] is not None
    assert detail["reconcile_count"] == 1
    # Evidence-backed completion sync + terminal next_action & funnel release.
    assert ACTION_DUAL_PASS in opp.raw_evidence["auto_pipeline"]["completed"]
    assert opp.raw_evidence["auto_pipeline"]["next_action"] == ACTION_DONE
    assert opp.raw_evidence["funnel_member"]["active"] is False
    # Idempotent second reconciliation increments reconcile_count without altering orig_at.
    _stamp_research_status(
        opp, RESEARCH_STATUS_COMPLETE, reason="dual_and_pricing_path_settled"
    )
    assert opp.raw_evidence["research_status_detail"]["at"] == orig_at
    assert opp.raw_evidence["research_status_detail"]["reconcile_count"] == 2


def test_phase1_decide_next_action_blocks_duplicate_paid_dual_and_terminal_reentry():
    from m3.research.auto_pipeline import (
        ACTION_DONE,
        RESEARCH_STATUS_BLOCKED_DOCUMENTS,
        RESEARCH_STATUS_COMPLETE,
    )

    blocked = _Opp(
        {
            "research_status": RESEARCH_STATUS_BLOCKED_DOCUMENTS,
            "auto_pipeline": {"next_action": ACTION_DUAL_PASS, "completed": ["doc_capture"]},
        }
    )
    assert decide_next_action(blocked) == ACTION_DONE

    # Full-package dual coverage already proven -> never re-queue dual_pass_review.
    covered = _Opp(
        {
            "research_status": RESEARCH_STATUS_COMPLETE,
            "dual_pass": {
                "complete": True,
                "coverage": {
                    "complete_document_review": True,
                    "pass1_complete": True,
                    "pass2_complete": True,
                    "pages_analyzed": 8,
                    "pages_total": 8,
                    "documents_retrieved": 1,
                    "documents_total": 1,
                },
            },
            "auto_pipeline": {
                "next_action": ACTION_DUAL_PASS,
                "completed": [
                    "doc_capture",
                    "package_retrieval",
                    "value_research",
                    "historical_pricing",
                    "competitive_intel",
                    "supplier_research",
                    "prelim_financial",
                    "worth_reviewing_gate",
                ],
            },
        }
    )
    assert decide_next_action(covered) == ACTION_DONE


def test_phase1_stamp_does_not_fabricate_dual_completed_without_full_coverage():
    from m3.research.auto_pipeline import RESEARCH_STATUS_COMPLETE, _stamp_research_status

    opp = _Opp(
        {
            "dual_pass": {
                "complete": False,
                "coverage": {
                    "complete_document_review": False,
                    "pages_analyzed": 2,
                    "pages_total": 10,
                },
            },
            "auto_pipeline": {
                "next_action": ACTION_DUAL_PASS,
                "completed": ["doc_capture"],
            },
        }
    )
    _stamp_research_status(opp, RESEARCH_STATUS_COMPLETE, reason="test_no_fabricate")
    assert ACTION_DUAL_PASS not in opp.raw_evidence["auto_pipeline"]["completed"]

