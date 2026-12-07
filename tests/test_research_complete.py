"""P0: Documents read ≠ research-complete ≠ Worth Reviewing."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from m3.research.research_complete import (
    build_research_package,
    evaluate_research_completion,
)


def _opp(**kw):
    raw = kw.pop("raw_evidence", {})
    return SimpleNamespace(
        id="00000000-0000-0000-0000-000000000099",
        title=kw.get("title", "Widgets"),
        display_title=kw.get("title", "Widgets"),
        solicitation_number="SOL-1",
        buyer_name="Agency X",
        source_key="sam_gov",
        official_url="https://sam.gov/opp/x/view",
        set_aside=None,
        readiness_stage="quote_worthy",
        deadline_at=kw.get(
            "deadline_at", datetime.now(timezone.utc) + timedelta(days=10)
        ),
        quantity=kw.get("quantity", "100"),
        raw_evidence=raw,
    )


_PROFILE = {
    "line_items": [
        {"description": "Widget", "quantity": "100", "uom": "EA", "mpn": "W-1"},
    ],
    "line_items_complete": True,
    "award_basis": {"type": "per_line_item", "evidence": "by line"},
    "shipping_delivery": {
        "fob": "destination",
        "freight_paid_by": "contractor_prices_include_delivery",
    },
}


def _full_raw(**extra):
    raw = {
        "value_research": {
            "class": "supported_preliminary_estimate",
            "amount": 120000,
            "sources_exhausted": True,
            "at": "2026-12-04T00:00:00+00:00",
            "gate": {"ok": True},
        },
        "historical_research": {
            "usable_unit_prices": 1,
            "awards": [{"awardee": "Reseller Co"}],
            "at": "2026-12-04T00:00:00+00:00",
        },
        "competitive_intel": {
            "prior_winners": ["Reseller Co"],
            "independent_reseller_signal": True,
            "at": "2026-12-04T00:00:00+00:00",
        },
        "supplier_research": {
            "match_count": 0,
            "matches": [],
            "catalog_matches": [],
            "at": "2026-12-04T00:00:00+00:00",
        },
        "prelim_financial": {
            "ok": True,
            "proposed_revenue": 120000,
            "max_total_landed_cost": 96000,
            "hypothetical_target_costs": True,
            "verified_supplier_quote": False,
            "at": "2026-12-04T00:00:00+00:00",
        },
        "package_retrieval": {"ok": True, "downloaded_count": 2, "identified_count": 2},
        "dual_pass": {
            "ok": True,
            "complete": True,
            "review_complete": True,
            "document_understanding_method": "openai_dual_pass",
            "coverage": {
                "pages_total": 2,
                "pages_analyzed": 2,
                "pages_independent_review": 2,
                "pass1_complete": True,
                "pass2_complete": True,
                "inventory_complete": True,
                "budget_paused": False,
            },
            **_PROFILE,
        },
    }
    raw.update(extra)
    return raw


def test_dual_pass_alone_is_not_research_complete():
    opp = _opp(
        raw_evidence={
            "dual_pass": {
                "ok": True,
                "complete": True,
                "review_complete": True,
                "document_understanding_method": "openai_dual_pass",
                "coverage": {
                    "pages_total": 2,
                    "pages_analyzed": 2,
                    "pages_independent_review": 2,
                    "pass1_complete": True,
                    "pass2_complete": True,
                    "inventory_complete": True,
                    "budget_paused": False,
                },
                **_PROFILE,
            },
            "package_retrieval": {"ok": True, "downloaded_count": 1},
        }
    )
    c = evaluate_research_completion(opp)
    assert c["documents_read"] is True
    assert c["research_complete"] is False
    assert "historical_pricing_not_searched" in c["blockers"]
    assert "supplier_research_missing" in c["blockers"]


def test_verified_local_schedule_alone_is_not_documents_read():
    opp = _opp(
        raw_evidence={
            "dual_pass": {
                **_PROFILE,
                "verified_local_schedule": True,
                "document_understanding_method": "deterministic",
                "review_complete": True,
                "openai_skipped_reason": "deterministic_profile_complete",
            },
            "package_retrieval": {"ok": True, "downloaded_count": 1},
        }
    )
    c = evaluate_research_completion(opp)
    assert c["documents_read"] is False
    assert "documents_not_openai_reviewed" in c["blockers"]


def test_durable_local_package_counts_when_ledger_says_zero():
    """SAM list-budget exhaust must not erase already-kept local package bytes."""
    dual = {
        **_PROFILE,
        "verified_local_schedule": True,
        "complete": True,
    }
    raw = _full_raw(
        dual_pass=dual,
        package_retrieval={"ok": False, "downloaded_count": 0, "error": "list_resources_budget"},
    )
    raw["package_text"] = "x" * 500
    raw["case"] = {
        "package_docs": [{"name": "sol.pdf", "download_status": "downloaded", "chars": 500}],
        "source_text": "x" * 500,
    }
    c = evaluate_research_completion(_opp(raw_evidence=raw))
    assert "documents_not_downloaded" not in c["blockers"]
    assert c["checks"]["documents_downloaded"]["status"] == "pass"
    assert c["checks"]["documents_downloaded"]["durable_local_package"] is True


def test_full_channels_exhausted_is_research_complete():
    c = evaluate_research_completion(_opp(raw_evidence=_full_raw()))
    assert c["documents_read"] is True
    assert c["research_complete"] is True
    assert "no_supplier_or_catalog_match_yet" in c["exhausted_incomplete"]


def test_legacy_unresolved_equals_identified_is_not_owner_todo():
    """Legacy not_yet_reviewed ledger ≠ Sam outreach; buying profile still gates."""
    dual = {
        "ok": True,
        "complete": False,
        "coverage": {
            "pages_total": 2,
            "pages_analyzed": 2,
            "pages_independent_review": 2,
            "pass1_complete": True,
            "pass2_complete": True,
            "inventory_complete": True,
            "budget_paused": False,
            "requirements_identified": 9,
            "requirements_unresolved": 9,
        },
        **_PROFILE,
    }
    c = evaluate_research_completion(_opp(raw_evidence=_full_raw(dual_pass=dual)))
    assert c["documents_read"] is True
    # Buying profile present → research can complete; ledger N/N is an artifact.
    assert c["research_complete"] is True
    assert "dual_pass_requirement_verification_failed" not in c["blockers"]
    assert "requirement_verification" not in (c.get("extraction_failures") or [])
    assert c["checks"]["mandatory_requirements"]["legacy_unresolved_equals_identified"] is True


def test_blank_shipping_after_dual_pass_is_extraction_failure():
    dual = {
        **_PROFILE,
        "shipping_delivery": {"fob": "unknown", "freight_paid_by": "unknown"},
        "line_item_profile_attempted_at": "2026-12-04T00:00:00+00:00",
    }
    c = evaluate_research_completion(_opp(raw_evidence=_full_raw(dual_pass=dual)))
    assert c["research_complete"] is False
    assert "shipping_extraction_failed" in c["blockers"]
    assert "shipping" in c["extraction_failures"]
    pkg = build_research_package(_opp(raw_evidence=_full_raw(dual_pass=dual)))
    assert any("SOFTWARE RETRY REQUIRED" in a for a in pkg["remaining_manual_actions"])
    assert not any("figure out shipping" in a.lower() for a in pkg["remaining_manual_actions"])


def test_fob_destination_implies_contractor_freight():
    """FOB destination without freight_paid_by is not an incomplete profile."""
    from m3.research.research_complete import shipping_terms_ok

    ok, fob, freight = shipping_terms_ok(
        {"fob": "destination", "freight_paid_by": "unknown"}
    )
    assert ok is True
    assert fob == "destination"
    assert freight == "contractor_prices_include_delivery"
    ok2, fob2, fr2 = shipping_terms_ok(
        {
            "fob": "unknown",
            "freight_paid_by": "unknown",
            "destination": "Whiteman AFB",
            "delivery_days": "120 days After Receipt of Contract Order",
        }
    )
    assert ok2 is True
    assert fob2 == "destination"
    assert fr2 == "contractor_prices_include_delivery"
    dual = {
        **_PROFILE,
        "shipping_delivery": {"fob": "destination", "freight_paid_by": "unknown"},
        "line_item_profile_attempted_at": "2026-12-04T00:00:00+00:00",
    }
    c = evaluate_research_completion(_opp(raw_evidence=_full_raw(dual_pass=dual)))
    assert "shipping_extraction_failed" not in c["blockers"]
    assert c["checks"]["shipping"]["status"] == "pass"


def test_award_type_aliases_are_not_extraction_failures():
    from m3.research.research_complete import normalize_award_type

    assert normalize_award_type("low_price_technically_acceptable") == (
        "lowest_price_technically_acceptable"
    )
    assert normalize_award_type("multiple_award") == "multiple_award"
    assert normalize_award_type("Indefinite Delivery/Indefinite Quantity") == (
        "indefinite_delivery"
    )
    assert normalize_award_type("comparative_evaluation") == "comparative_best_value"
    assert normalize_award_type("best_value") == "comparative_best_value"
    dual = {
        **_PROFILE,
        "award_basis": {
            "type": "low_price_technically_acceptable",
            "evidence": "LPTA",
        },
        "line_item_profile_attempted_at": "2026-12-04T00:00:00+00:00",
    }
    c = evaluate_research_completion(_opp(raw_evidence=_full_raw(dual_pass=dual)))
    assert "award_basis_extraction_failed" not in c["blockers"]
    assert c["checks"]["award_basis"]["status"] == "pass"


def test_research_package_lists_manual_actions():
    pkg = build_research_package(_opp(raw_evidence=_full_raw()))
    assert pkg["opportunity_summary"]["solicitation_number"] == "SOL-1"
    assert pkg["supplier_and_product"]["match_count"] == 0
    assert any("supplier" in a.lower() for a in pkg["remaining_manual_actions"])
    assert pkg["financial_research"]["hypothetical_target_costs"] is True
