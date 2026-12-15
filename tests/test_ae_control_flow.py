"""A–E control-flow fixes: no silent idle, barren hist, stale next, doc isolate."""

from m3.research.auto_pipeline import (
    ACTION_DUAL_PASS,
    ACTION_HISTORICAL,
    ACTION_SUPPLIER,
    ACTION_VALUE,
    RESEARCH_STATUS_BLOCKED_DOCUMENTS,
    RESEARCH_STATUS_BLOCKED_NOTICE,
    RESEARCH_STATUS_ELIMINATED,
    RESEARCH_STATUS_PRICING_BARREN,
    _VALUE_PRICING_REQUEUE_MAX,
    _doc_status_blocks_active_capacity,
    _dual_package_fully_covered,
    _hist_barren_no_new_channel,
    _pricing_requeue_exhausted,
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
