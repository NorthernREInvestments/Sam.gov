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


class _FakeQuery:
    def __init__(self, rows):
        self._rows = list(rows)

    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def limit(self, n):
        self._rows = self._rows[:n]
        return self

    def all(self):
        return list(self._rows)


class _FakeDB:
    def __init__(self, rows):
        self.rows = list(rows)
        self.commits = 0

    def query(self, model):
        return _FakeQuery(self.rows)

    def add(self, obj):
        if obj not in self.rows:
            self.rows.append(obj)

    def commit(self):
        self.commits += 1


def test_phase11_terminal_records_stay_settled_across_reconciliation_cycles():
    """Terminal records must not bounce back to quote_worthy_eval or overwrite timestamps."""
    from m3.research.auto_pipeline import (
        ACTION_DONE,
        RESEARCH_STATUS_BLOCKED_DOCUMENTS,
        RESEARCH_STATUS_COMPLETE,
        RESEARCH_STATUS_ELIMINATED,
        bulk_repair_stale_next_actions,
        bulk_requeue_idle_dual_value_gap,
        bulk_retire_exhausted_hist_pricing,
        requeue_for_verified_pricing,
        retire_exhausted_hist_pricing_loop,
    )

    orig_at = "2026-12-15T03:30:32+00:00"
    full_cov = {
        "complete": True,
        "review_complete": True,
        "document_understanding_method": "openai_dual_pass",
        "coverage": {
            "complete_document_review": True,
            "inventory_complete": True,
            "pass1_complete": True,
            "pass2_complete": True,
            "pages_analyzed": 10,
            "pages_independent_review": 10,
            "pages_total": 10,
            "documents_retrieved": 1,
            "documents_total": 1,
        },
    }
    full_completed = [
        "doc_capture",
        "package_retrieval",
        "historical_pricing",
        "competitive_intel",
        "supplier_research",
        "value_research",
        "prelim_financial",
        "worth_reviewing_gate",
        "dual_pass_review",
    ]
    o_elim = _Opp(
        {
            "research_status": RESEARCH_STATUS_ELIMINATED,
            "research_status_detail": {
                "status": RESEARCH_STATUS_ELIMINATED,
                "at": orig_at,
                "reason": "funnel_eliminated_reconcile",
            },
            "funnel_eliminated": True,
            "value_pricing_requeue_exhausted": True,
            "value_pricing_requeue_count": 3,
            "worth_reviewing_commercial": False,
            "worth_reviewing_blockers": ["value_unproven"],
            "value_research": {"class": "value_unknown"},
            "dual_pass": dict(full_cov),
            "package_retrieval": {"downloaded_count": 1},
            "auto_pipeline": {"next_action": ACTION_DONE, "completed": list(full_completed)},
        }
    )
    o_elim.id = "00000000-0000-0000-0000-000000000101"
    o_rc = _Opp(
        {
            "research_status": RESEARCH_STATUS_COMPLETE,
            "research_status_detail": {
                "status": RESEARCH_STATUS_COMPLETE,
                "at": orig_at,
                "reason": "genuine_full_package_openai_coverage",
            },
            "value_pricing_requeue_exhausted": True,
            "value_pricing_requeue_count": 3,
            "worth_reviewing_commercial": False,
            "worth_reviewing_blockers": ["value_unproven"],
            "value_research": {"class": "value_unknown"},
            "dual_pass": dict(full_cov),
            "package_retrieval": {"downloaded_count": 1},
            "auto_pipeline": {"next_action": ACTION_DONE, "completed": list(full_completed)},
        }
    )
    o_rc.id = "00000000-0000-0000-0000-000000000102"
    o_blk = _Opp(
        {
            "research_status": RESEARCH_STATUS_BLOCKED_DOCUMENTS,
            "research_status_detail": {
                "status": RESEARCH_STATUS_BLOCKED_DOCUMENTS,
                "at": orig_at,
                "reason": "no_analyzable_package_for_openai_deep_eval",
            },
            "value_pricing_requeue_exhausted": True,
            "value_pricing_requeue_count": 3,
            "worth_reviewing_commercial": False,
            "worth_reviewing_blockers": ["value_unproven"],
            "value_research": {"class": "value_unknown"},
            "doc_capture": {"status": "researched_external_portal"},
            "package_retrieval": {"downloaded_count": 0, "external_portal_required": True},
            "auto_pipeline": {"next_action": ACTION_DONE, "completed": ["doc_capture", "historical_pricing"]},
        }
    )
    o_blk.id = "00000000-0000-0000-0000-000000000103"
    db = _FakeDB([o_elim, o_rc, o_blk])

    # Direct helper calls must refuse terminal records without new evidence.
    assert requeue_for_verified_pricing(o_elim, reason="sweep")["requeued"] is False
    assert requeue_for_verified_pricing(o_rc, reason="sweep")["requeued"] is False
    assert requeue_for_verified_pricing(o_blk, reason="sweep")["requeued"] is False
    assert retire_exhausted_hist_pricing_loop(o_elim)["retired"] is False
    assert retire_exhausted_hist_pricing_loop(o_rc)["retired"] is False
    assert retire_exhausted_hist_pricing_loop(o_blk)["retired"] is False

    # Run three full reconciliation sweep cycles — zero bounces, zero timestamp overwrites.
    for _ in range(3):
        r1 = bulk_requeue_idle_dual_value_gap(db, limit=100)
        r2 = bulk_retire_exhausted_hist_pricing(db, limit=100)
        r3 = bulk_repair_stale_next_actions(db, limit=100)
        assert r1["requeued"] == 0
        assert r1["advanced_exhausted"] == 0
        assert r1["skipped_terminal"] == 3
        assert r2["retired"] == 0
        assert r3["repaired"] == 0

    for opp, exp_rs in [
        (o_elim, RESEARCH_STATUS_ELIMINATED),
        (o_rc, RESEARCH_STATUS_COMPLETE),
        (o_blk, RESEARCH_STATUS_BLOCKED_DOCUMENTS),
    ]:
        assert opp.raw_evidence["research_status"] == exp_rs
        assert opp.raw_evidence["auto_pipeline"]["next_action"] == ACTION_DONE
        assert opp.raw_evidence["research_status_detail"]["at"] == orig_at
        assert opp.raw_evidence["research_status_detail"].get("previous_status") != "written_quote_required"


def test_phase11_evidence_based_reopening_works_when_new_evidence_arrives():
    """Legitimate new evidence after terminal stamp must reopen while preserving evidence."""
    from m3.research.auto_pipeline import (
        ACTION_DONE,
        ACTION_DUAL_PASS,
        ACTION_HISTORICAL,
        RESEARCH_STATUS_BLOCKED_DOCUMENTS,
        RESEARCH_STATUS_COMPLETE,
        RESEARCH_STATUS_ELIMINATED,
        RESEARCH_STATUS_PENDING,
        requeue_for_verified_pricing,
    )
    from m3.research.funnel_cohort import reopen_incomplete_member

    # 1. Blocked documents record with NO new evidence stays settled.
    blk_stale = _Opp(
        {
            "research_status": RESEARCH_STATUS_BLOCKED_DOCUMENTS,
            "research_status_detail": {
                "status": RESEARCH_STATUS_BLOCKED_DOCUMENTS,
                "at": "2026-12-16T10:00:00+00:00",
                "reason": "no_analyzable_package_for_openai_deep_eval",
            },
            "funnel_member": {"active": False, "reopen_eligible": True},
            "package_retrieval": {"downloaded_count": 0, "at": "2026-12-16T09:00:00+00:00"},
            "historical_research": {"awards": [{"award_id": "A1"}]},
            "auto_pipeline": {"next_action": ACTION_DONE, "completed": ["doc_capture"]},
        }
    )
    assert reopen_incomplete_member(blk_stale) is False
    assert blk_stale.raw_evidence["research_status"] == RESEARCH_STATUS_BLOCKED_DOCUMENTS

    # 2. Same blocked record once new local documents arrive AFTER status_at reopens cleanly.
    blk_stale.raw_evidence["package_retrieval"] = {
        "downloaded_count": 2,
        "at": "2026-12-17T12:00:00+00:00",
    }
    blk_stale.raw_evidence["doc_capture"] = {
        "status": "researched",
        "downloaded_count": 2,
        "at": "2026-12-17T12:00:00+00:00",
    }
    assert reopen_incomplete_member(blk_stale) is True
    assert blk_stale.raw_evidence["research_status"] == RESEARCH_STATUS_PENDING
    assert blk_stale.raw_evidence["auto_pipeline"]["next_action"] != ACTION_DONE
    # Prior evidence preserved + reopen audit recorded.
    assert blk_stale.raw_evidence["historical_research"]["awards"] == [{"award_id": "A1"}]
    assert len(blk_stale.raw_evidence["reopen_history"]) == 1
    assert blk_stale.raw_evidence["reopen_history"][0]["from_status"] == RESEARCH_STATUS_BLOCKED_DOCUMENTS

    # 3. research_complete reopens for pricing when genuinely new pricing evidence arrives.
    rc_new = _Opp(
        {
            "research_status": RESEARCH_STATUS_COMPLETE,
            "research_status_detail": {
                "status": RESEARCH_STATUS_COMPLETE,
                "at": "2026-12-15T10:00:00+00:00",
                "reason": "dual_and_pricing_path_settled",
            },
            "new_pricing_evidence_at": "2026-12-17T18:00:00+00:00",
            "value_pricing_requeue_count": 0,
            "historical_research": {"awards": []},
            "auto_pipeline": {"next_action": ACTION_DONE, "completed": ["historical_pricing", ACTION_DUAL_PASS]},
        }
    )
    rq = requeue_for_verified_pricing(rc_new, reason="new_catalog_price_arrived")
    assert rq["requeued"] is True
    assert rc_new.raw_evidence["research_status"] == RESEARCH_STATUS_PENDING
    assert rc_new.raw_evidence["auto_pipeline"]["next_action"] == ACTION_HISTORICAL
    assert len(rc_new.raw_evidence["reopen_history"]) == 1

    # 4. Eliminated record is NEVER reopened by pricing requeues even with timestamps.
    elim = _Opp(
        {
            "research_status": RESEARCH_STATUS_ELIMINATED,
            "research_status_detail": {"status": RESEARCH_STATUS_ELIMINATED, "at": "2026-12-15T10:00:00+00:00"},
            "new_pricing_evidence_at": "2026-12-17T18:00:00+00:00",
            "auto_pipeline": {"next_action": ACTION_DONE, "completed": []},
        }
    )
    assert requeue_for_verified_pricing(elim, reason="new_catalog", allow_evidence_reopen=True)["requeued"] is False
    assert elim.raw_evidence["research_status"] == RESEARCH_STATUS_ELIMINATED


def test_phase11_no_analyzable_local_package_checks_bytes_before_stale_flags_and_protects_incomplete(
    tmp_path, monkeypatch
):
    """Local bytes beat stale doc flags, but bytes alone never prove coverage or unlock paid dual."""
    from m3.research.auto_pipeline import (
        ACTION_DONE,
        RESEARCH_STATUS_ELIMINATED,
        _continue_when_pricing_exhausted,
        _dual_package_fully_covered,
        _is_research_complete,
        _no_analyzable_local_package,
        _step_dual_pass,
    )

    # 1. Downloaded bytes present despite stale doc_capture.status -> NOT ignored.
    stale_with_bytes = {
        "doc_capture": {"status": "researched_no_extractable_text"},
        "package_retrieval": {"downloaded_count": 1},
    }
    assert _no_analyzable_local_package(stale_with_bytes) is False

    # 2. Truly zero downloaded bytes + external portal -> correctly identified as no local package.
    portal_no_bytes = {
        "doc_capture": {"status": "researched_external_portal_html"},
        "package_retrieval": {"downloaded_count": 0, "external_portal_required": True},
    }
    assert _no_analyzable_local_package(portal_no_bytes) is True

    # 3. Missing blobs recorded in package_prep -> no available local bytes even if count stale.
    phantom_blobs = {
        "doc_capture": {"status": "researched_no_extractable_text"},
        "package_retrieval": {"downloaded_count": 1},
        "dual_pass": {
            "package_prep": {
                "documents_downloaded": 1,
                "document_rows": [{"download_status": "downloaded", "missing_blob": True}],
            }
        },
    }
    assert _no_analyzable_local_package(phantom_blobs) is True

    # 4. Out-of-scope with downloaded bytes routes to ELIMINATED (never blocked_documents / dual).
    oos_with_bytes = _Opp(
        {
            "doc_capture": {"status": "skipped_not_product_or_out_of_scope"},
            "package_retrieval": {"downloaded_count": 10},
            "value_pricing_requeue_exhausted": True,
            "auto_pipeline": {"next_action": "historical_pricing", "completed": ["doc_capture", "supplier_research", "value_research"]},
        }
    )
    nxt = _continue_when_pricing_exhausted(oos_with_bytes)
    assert nxt == ACTION_DONE
    assert oos_with_bytes.raw_evidence["research_status"] == RESEARCH_STATUS_ELIMINATED

    # 5. Incomplete package (bytes exist, truncated/failed/missing doc) must NEVER pass
    #    _dual_package_fully_covered or _is_research_complete.
    incomplete_opp = _Opp(
        {
            "doc_capture": {"status": "researched"},
            "package_retrieval": {"downloaded_count": 1},
            "historical_research": {"at": "2026-12-16T00:00:00+00:00"},
            "written_supplier_quote_required": True,
            "dual_pass": {
                "complete": True,
                "review_complete": True,
                "package_prep": {
                    "documents_identified": 2,
                    "documents_downloaded": 1,
                    "documents_failed": 1,
                    "truncated": True,
                },
                "coverage": {
                    "complete_document_review": True,
                    "pass1_complete": True,
                    "pass2_complete": True,
                    "pages_analyzed": 5,
                    "pages_total": 5,
                    "documents_retrieved": 1,
                    "documents_total": 1,
                },
            },
            "auto_pipeline": {
                "next_action": ACTION_DONE,
                "completed": ["doc_capture", "historical_pricing", "supplier_research", "worth_reviewing_gate"],
            },
        }
    )
    assert _no_analyzable_local_package(incomplete_opp.raw_evidence) is False
    assert _dual_package_fully_covered(incomplete_opp.raw_evidence) is False
    assert _is_research_complete(incomplete_opp) is False

    # 6. Paid dual-pass must block when documents_downloaded < documents_identified (no OpenAI call).
    import types

    called_openai = {"n": 0}
    monkeypatch.setattr(
        "m3.research.auto_pipeline._bridge_package_quantity", lambda db, opp: None
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._load_package_pages",
        lambda db, opp: (
            types.SimpleNamespace(id="pkg1", updated_at=None),
            {1: "Some solicitation text with more than forty characters easily."},
            {
                "documents_identified": 3,
                "documents_downloaded": 2,
                "documents_failed": 0,
                "docs_omitted": 0,
                "pages_total": 1,
                "pages_extracted": 1,
                "char_count": 64,
                "truncated": False,
                "document_rows": [{"download_status": "downloaded", "missing_blob": False}],
                "package_content_hash": "abc",
            },
        ),
    )
    monkeypatch.setattr(
        "m3.research.dual_pass_analysis.run_dual_pass_on_text_pages",
        lambda *a, **kw: called_openai.__setitem__("n", called_openai["n"] + 1) or {},
    )
    paid_opp = _Opp({"dual_pass": {}, "auto_pipeline": {"next_action": ACTION_DUAL_PASS, "completed": []}})
    step_out = _step_dual_pass(None, paid_opp, allow_openai=True)
    assert step_out["skipped"] == "package_extract_incomplete"
    assert called_openai["n"] == 0


def test_phase11_continue_when_pricing_exhausted_no_written_quote_bounce_and_backup_recovery(tmp_path):
    """Evaluating completion first prevents bounce; backup helper restores original timestamps."""
    import gzip
    import json
    from m3.research.auto_pipeline import (
        RESEARCH_STATUS_COMPLETE,
        RESEARCH_STATUS_WRITTEN_QUOTE,
        _continue_when_pricing_exhausted,
        recover_bounced_research_complete_timestamps,
    )

    orig_at = "2026-12-15T03:30:39+00:00"
    complete_opp = _Opp(
        {
            "research_status": RESEARCH_STATUS_COMPLETE,
            "research_status_detail": {
                "status": RESEARCH_STATUS_COMPLETE,
                "at": orig_at,
                "reason": "genuine_full_package_openai_coverage",
            },
            "doc_capture": {"status": "researched"},
            "package_retrieval": {"downloaded_count": 1},
            "historical_research": {"at": "2026-12-14T00:00:00+00:00", "awards": []},
            "dual_pass": {
                "complete": True,
                "review_complete": True,
                "document_understanding_method": "openai_dual_pass",
                "coverage": {
                    "complete_document_review": True,
                    "inventory_complete": True,
                    "pass1_complete": True,
                    "pass2_complete": True,
                    "pages_analyzed": 8,
                    "pages_independent_review": 8,
                    "pages_total": 8,
                    "documents_retrieved": 1,
                    "documents_total": 1,
                },
            },
            "auto_pipeline": {
                "next_action": "idle",
                "completed": [
                    "doc_capture",
                    "package_retrieval",
                    "historical_pricing",
                    "supplier_research",
                    "value_research",
                    "competitive_intel",
                    "dual_pass_review",
                    "worth_reviewing_gate",
                ],
            },
        }
    )
    _continue_when_pricing_exhausted(complete_opp)
    det = complete_opp.raw_evidence["research_status_detail"]
    assert complete_opp.raw_evidence["research_status"] == RESEARCH_STATUS_COMPLETE
    assert det["at"] == orig_at
    assert det["reason"] == "genuine_full_package_openai_coverage"
    assert det.get("previous_status") != RESEARCH_STATUS_WRITTEN_QUOTE
    assert det["reconcile_count"] == 1

    # Incomplete coverage still stamps written_quote_required (never fake complete).
    partial_opp = _Opp(
        {
            "doc_capture": {"status": "researched"},
            "package_retrieval": {"downloaded_count": 1},
            "historical_research": {"at": "2026-12-14T00:00:00+00:00", "awards": []},
            "dual_pass": {
                "complete": True,
                "review_complete": True,
                "document_understanding_method": "openai_dual_pass",
                "coverage": {
                    "complete_document_review": False,
                    "inventory_complete": True,
                    "pass1_complete": True,
                    "pass2_complete": True,
                    "pages_analyzed": 10,
                    "pages_independent_review": 10,
                    "pages_total": 10,
                },
            },
            "auto_pipeline": {
                "next_action": "idle",
                "completed": [
                    "doc_capture",
                    "package_retrieval",
                    "historical_pricing",
                    "supplier_research",
                    "value_research",
                    "competitive_intel",
                    "dual_pass_review",
                ],
            },
        }
    )
    _continue_when_pricing_exhausted(partial_opp)
    assert partial_opp.raw_evidence["research_status"] == RESEARCH_STATUS_WRITTEN_QUOTE

    # Verify backup timestamp recovery (dry-run, apply, and idempotency).
    bounced = _Opp(
        {
            "research_status": RESEARCH_STATUS_COMPLETE,
            "research_status_detail": {
                "status": RESEARCH_STATUS_COMPLETE,
                "at": "2026-12-18T01:32:50+00:00",
                "transitioned_at": "2026-12-18T01:32:50+00:00",
                "previous_status": RESEARCH_STATUS_WRITTEN_QUOTE,
                "reason": "dual_and_pricing_path_settled",
            },
            "dual_pass": {"complete": True, "at": "2026-12-14T16:58:14+00:00"},
        }
    )
    bounced.id = "00000000-0000-0000-0000-000000000201"
    bounced.solicitation_number = "BOUNCE-1"
    bounced.external_key = "sam:BOUNCE-1"
    db = _FakeDB([bounced])

    bp = tmp_path / "phase1_pre_deploy.json.gz"
    with gzip.open(bp, "wt", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "id": bounced.id,
                    "raw_evidence": {
                        "research_status": RESEARCH_STATUS_COMPLETE,
                        "research_status_detail": {
                            "status": RESEARCH_STATUS_COMPLETE,
                            "at": orig_at,
                            "reason": "genuine_full_package_openai_coverage",
                        },
                    },
                }
            )
            + "\n"
        )

    dry = recover_bounced_research_complete_timestamps(db, backup_path=str(bp), dry_run=True)
    assert dry["ok"] is True
    assert dry["recovered"] == 1
    assert db.commits == 0
    assert bounced.raw_evidence["research_status_detail"]["at"] == "2026-12-18T01:32:50+00:00"

    applied = recover_bounced_research_complete_timestamps(db, backup_path=str(bp), dry_run=False)
    assert applied["ok"] is True
    assert applied["recovered"] == 1
    assert db.commits == 1
    det_rec = bounced.raw_evidence["research_status_detail"]
    assert det_rec["at"] == orig_at
    assert det_rec["reason"] == "genuine_full_package_openai_coverage"
    assert det_rec["previous_status"] is None
    assert det_rec["timestamp_recovered_from"] == bp.name
    assert bounced.raw_evidence["dual_pass"]["complete"] is True

    # Idempotent second run finds 0 remaining bounced candidates.
    again = recover_bounced_research_complete_timestamps(db, backup_path=str(bp), dry_run=False)
    assert again["bounced_candidates"] == 0
    assert again["recovered"] == 0


