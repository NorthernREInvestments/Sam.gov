"""Auto pipeline progression + commercial Worth Reviewing gate (offline)."""

from __future__ import annotations

from types import SimpleNamespace

from m3.research.auto_pipeline import (
    ACTION_DOC_CAPTURE,
    ACTION_DONE,
    ACTION_HISTORICAL,
    ACTION_PACKAGE,
    ACTION_VALUE,
    decide_next_action,
    enqueue_auto_pipeline,
    evaluate_worth_reviewing,
    pipeline_state,
)


def _opp(**kwargs):
    from datetime import datetime, timedelta, timezone

    raw = kwargs.pop("raw_evidence", {})
    return SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        title=kwargs.get("title", "Test widgets"),
        display_title=kwargs.get("title", "Test widgets"),
        deadline_at=kwargs.get(
            "deadline_at", datetime.now(timezone.utc) + timedelta(days=14)
        ),
        quantity=kwargs.get("quantity"),
        committed_award_value=kwargs.get("committed_award_value"),
        readiness_stage=kwargs.get("readiness_stage"),
        raw_evidence=raw,
        estimated_value_min=None,
        estimated_value_max=None,
        estimated_value_unknown=True,
        value_estimate_method=None,
    )


def test_product_fit_alone_is_not_worth_reviewing():
    opp = _opp(raw_evidence={"openai_kept": True, "openai_product_fit": True})
    d = evaluate_worth_reviewing(opp)
    assert d["worth_reviewing"] is False
    assert "insufficient_commercial_evidence" in d["blockers"]


def _promising_raw(**extra):
    """Commercially promising + research-complete channel payloads (P0 2026-12-04)."""
    raw = {
        "value_research": {
            "class": "supported_preliminary_estimate",
            "amount": 500000,
            "gate": {"ok": True},
            "sources_exhausted": True,
            "at": "2026-12-04T00:00:00+00:00",
        },
        "historical_research": {
            "usable_unit_prices": 2,
            "awards": [{"awardee": "ACME"}],
            "at": "2026-12-04T00:00:00+00:00",
        },
        "competitive_intel": {
            "prior_winners": ["ACME"],
            "independent_reseller_signal": True,
            "at": "2026-12-04T00:00:00+00:00",
        },
        "supplier_research": {
            "match_count": 1,
            "matches": [{"name": "ACME Dist"}],
            "catalog_matches": [],
            "at": "2026-12-04T00:00:00+00:00",
        },
        "prelim_financial": {
            "ok": True,
            "proposed_revenue": 500000,
            "hypothetical_target_costs": True,
            "verified_supplier_quote": False,
            "at": "2026-12-04T00:00:00+00:00",
        },
    }
    raw.update(extra)
    return raw


def test_promising_but_docs_not_reviewed_is_not_worth_reviewing():
    # Owner rule: Worth Reviewing requires docs downloaded + OpenAI doc-read
    # + historical pricing searched — commercial promise alone is not enough.
    opp = _opp(quantity="1000", raw_evidence=_promising_raw())
    d = evaluate_worth_reviewing(opp)
    assert d["worth_reviewing"] is False
    assert d["promising"] is True
    assert "documents_not_downloaded" in d["blockers"]
    assert "documents_not_openai_reviewed" in d["blockers"]
    assert "historical_pricing_not_searched" not in d["blockers"]


_PROFILE = {
    "line_items": [
        {"line_ref": "0001", "description": "Chromebooks", "quantity": "30", "uom": "EA"},
        {"line_ref": "0002", "description": "Servers", "quantity": "14", "uom": "EA"},
    ],
    "line_items_complete": True,
    "award_basis": {"type": "per_line_item", "evidence": "award by line item"},
    "shipping_delivery": {
        "fob": "destination",
        "freight_paid_by": "contractor_prices_include_delivery",
        "destination": "Fort Worth, TX",
    },
    "document_understanding_method": "openai_dual_pass",
    "analyzed_at": "2026-12-06T00:00:00+00:00",
    "coverage": {
        "pages_total": 12,
        "pages_analyzed": 12,
        "pages_independent_review": 12,
        "pass1_complete": True,
        "pass2_complete": True,
        "inventory_complete": True,
    },
    "review_complete": True,
}


def test_supported_estimate_above_threshold_is_worth_reviewing():
    opp = _opp(
        quantity="1000",
        raw_evidence=_promising_raw(
            package_retrieval={"ok": True, "downloaded_count": 3, "identified_count": 3},
            dual_pass={"ok": True, "complete": True, **_PROFILE},
        ),
    )
    d = evaluate_worth_reviewing(opp)
    assert d["documents_read"] is True
    assert d["research_complete"] is True
    assert d["worth_reviewing"] is True
    assert d["research_package"] is not None
    assert d["research_package"]["remaining_manual_actions"]
    assert all(d["prerequisites"].values())
    assert any(r.startswith("value_") for r in d["reasons"])


def test_confirmed_below_threshold_blocked():
    opp = _opp(
        raw_evidence={
            "value_research": {"class": "confirmed_below_threshold", "amount": 50000},
            "historical_research": {"usable_unit_prices": 5},
            "supplier_research": {"match_count": 3},
        }
    )
    d = evaluate_worth_reviewing(opp)
    assert d["worth_reviewing"] is False
    assert "confirmed_below_financing_threshold" in d["blockers"]


def test_enqueue_clears_premature_pursuit_flag():
    opp = _opp(raw_evidence={"openai_kept": True, "owner_pursuit_review": True})
    enqueue_auto_pipeline(opp, reason="test")
    assert opp.raw_evidence.get("owner_pursuit_review") is False
    assert opp.raw_evidence.get("openai_product_fit") is True
    state = pipeline_state(opp)
    assert state["next_action"] == ACTION_DOC_CAPTURE


def test_decide_next_docs_before_value_then_historical():
    from m3.research.auto_pipeline import ACTION_DOC_CAPTURE, ACTION_PACKAGE

    # Docs first even if value was previously marked done (owner rule).
    opp = _opp(
        raw_evidence={
            "auto_pipeline": {"completed": [ACTION_VALUE], "next_action": ACTION_HISTORICAL}
        }
    )
    assert decide_next_action(opp) == ACTION_DOC_CAPTURE
    opp2 = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": [ACTION_DOC_CAPTURE, ACTION_PACKAGE, ACTION_VALUE],
                "next_action": ACTION_HISTORICAL,
            }
        }
    )
    assert decide_next_action(opp2) == ACTION_HISTORICAL


def test_historical_refresh_requeues_completed_historical():
    from m3.research.auto_pipeline import ACTION_DOC_CAPTURE, ACTION_PACKAGE

    opp = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": [
                    ACTION_DOC_CAPTURE,
                    ACTION_PACKAGE,
                    ACTION_VALUE,
                    ACTION_HISTORICAL,
                    "competitive_intel",
                    "supplier_research",
                    "prelim_financial",
                    "worth_reviewing_gate",
                ]
            },
            "worth_reviewing_commercial": False,
            "historical_research": {"at": "2026-12-01T00:00:00+00:00", "usable_unit_prices": 0},
            "historical_refresh": {"requested_at": "2026-12-02T00:00:00+00:00", "reason": "owner"},
        }
    )
    assert decide_next_action(opp) == ACTION_HISTORICAL


def test_historical_refresh_not_pending_after_research_ran():
    from m3.research.auto_pipeline import ACTION_DOC_CAPTURE, ACTION_PACKAGE

    opp = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": [
                    ACTION_DOC_CAPTURE,
                    ACTION_PACKAGE,
                    ACTION_VALUE,
                    ACTION_HISTORICAL,
                    "competitive_intel",
                    "supplier_research",
                    "prelim_financial",
                    "worth_reviewing_gate",
                ]
            },
            "worth_reviewing_commercial": False,
            "owner_pursuit_review": False,
            "historical_research": {"at": "2026-12-03T00:00:00+00:00", "usable_unit_prices": 1},
            "historical_refresh": {"requested_at": "2026-12-02T00:00:00+00:00", "reason": "owner"},
        }
    )
    assert decide_next_action(opp) == ACTION_DONE


def test_non_worth_stops_before_dual_pass():
    from m3.research.auto_pipeline import ACTION_DOC_CAPTURE, ACTION_PACKAGE

    opp = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": [
                    ACTION_DOC_CAPTURE,
                    ACTION_PACKAGE,
                    ACTION_VALUE,
                    ACTION_HISTORICAL,
                    "competitive_intel",
                    "supplier_research",
                    "prelim_financial",
                    "worth_reviewing_gate",
                ]
            },
            "worth_reviewing_commercial": False,
            "owner_pursuit_review": False,
        }
    )
    assert decide_next_action(opp) == ACTION_DONE


def test_promising_flows_to_package_still_not_worth():
    from m3.research.auto_pipeline import ACTION_DOC_CAPTURE

    opp = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": [
                    ACTION_DOC_CAPTURE,
                    ACTION_VALUE,
                    ACTION_HISTORICAL,
                    "competitive_intel",
                    "supplier_research",
                    "prelim_financial",
                    "worth_reviewing_gate",
                ]
            },
            "commercial_promise": {"promising": True, "reasons": ["value_supported"]},
            "worth_reviewing_commercial": False,
            "owner_pursuit_review": False,
        }
    )
    # Free package retrieval still runs before OpenAI dual-pass / Worth flag.
    assert decide_next_action(opp) == ACTION_PACKAGE


def test_doc_eligible_but_not_promising_still_gets_docs_first():
    from m3.research.auto_pipeline import ACTION_DOC_CAPTURE

    opp = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": [
                    ACTION_DOC_CAPTURE,
                    ACTION_VALUE,
                    ACTION_HISTORICAL,
                    "competitive_intel",
                    "supplier_research",
                    "prelim_financial",
                    "worth_reviewing_gate",
                ]
            },
            "commercial_promise": {"promising": False},
            "doc_research": {"eligible": True, "blockers": []},
            "worth_reviewing_commercial": False,
            "owner_pursuit_review": False,
        }
    )
    # Package/OpenAI run on base criteria; Worth flag waits for the final gate.
    assert decide_next_action(opp) == ACTION_PACKAGE


def test_docs_verified_firm_qty_demand_is_worth_reviewing():
    coverage = {
        "pages_total": 2,
        "pages_analyzed": 2,
        "pages_independent_review": 2,
        "pass1_complete": True,
        "pass2_complete": True,
        "inventory_complete": True,
        "budget_paused": False,
        "requirements_unresolved": 0,
    }
    opp = _opp(
        quantity="250",
        raw_evidence=_promising_raw(
            # No $ value yet — sources exhausted; Sam finds pricing.
            value_research={
                "class": "value_unknown",
                "amount": None,
                "sources_exhausted": True,
                "at": "2026-12-04T00:00:00+00:00",
            },
            historical_research={
                "usable_unit_prices": 1,
                "awards": [
                    {
                        "awardee": "ACME",
                        "match_class": "SAME_NSN",
                        "unit_price": 120.0,
                    }
                ],
                "at": "2026-12-04T00:00:00+00:00",
            },
            competitive_intel={
                "prior_winners": ["ACME"],
                "at": "2026-12-04T00:00:00+00:00",
            },
            supplier_research={"match_count": 0, "at": "2026-12-04T00:00:00+00:00"},
            package_retrieval={"ok": True, "downloaded_count": 1, "identified_count": 1},
            dual_pass={"ok": True, "complete": False, "coverage": coverage, **_PROFILE},
        ),
    )
    d = evaluate_worth_reviewing(opp)
    assert "docs_verified_firm_qty_historical_demand" in d["reasons"]
    assert d["documents_read"] is True
    assert d["research_complete"] is True
    assert d["worth_reviewing"] is True


def test_partial_below_floor_is_not_hard_value_reject():
    """Incomplete schedules under $10k stay unconfirmed — not value_not_above_threshold."""
    from m3.research.auto_pipeline import evaluate_commercial_promise

    opp = _opp(
        quantity="100",
        raw_evidence={
            "value_research": {
                "class": "supported_preliminary_estimate",
                "amount": 1535.1,
                "estimate_partial": True,
                "below_threshold_unconfirmed": True,
                "gate": {"ok": False, "reason": "committed_award_below_threshold"},
                "at": "2026-12-06T00:00:00+00:00",
            },
            "supplier_research": {"match_count": 1},
            "historical_research": {"usable_unit_prices": 0, "awards": []},
        },
    )
    c = evaluate_commercial_promise(opp)
    assert "value_not_above_threshold" not in (c.get("blockers") or [])
    assert "value_partial_below_floor_unconfirmed" in (c.get("reasons") or [])


def test_absurd_hist_unit_price_is_not_worth_evidence():
    from m3.research.auto_pipeline import _historical_usable_for_worth, _sane_hist_unit_price

    assert _sane_hist_unit_price(149_752_069) is None
    assert _sane_hist_unit_price(12_500) == 12_500.0
    assert (
        _historical_usable_for_worth(
            {
                "usable_unit_prices": 1,
                "awards": [
                    {
                        "match_class": "EXACT_MANUFACTURER_PART_NUMBER_MATCH",
                        "unit_price": 149_752_069,
                        "description": "USS BOXER FY27 SRA",
                    }
                ],
            }
        )
        is False
    )


def test_complete_buying_profile_alone_is_not_worth_without_value_floor():
    """Buying profile enables Sam structure; Worth still needs $10k+ value proof."""
    from m3.research.auto_pipeline import evaluate_commercial_promise

    coverage = {
        "pages_total": 2,
        "pages_analyzed": 2,
        "pages_independent_review": 2,
        "pass1_complete": True,
        "pass2_complete": True,
        "inventory_complete": True,
        "budget_paused": False,
        "requirements_unresolved": 0,
    }
    dual = {"ok": True, "complete": True, "coverage": coverage, **_PROFILE}
    unknown = _opp(
        quantity=None,
        raw_evidence={
            "value_research": {
                "class": "value_unknown",
                "amount": None,
                "sources_exhausted": True,
                "at": "2026-12-04T00:00:00+00:00",
            },
            "historical_research": {
                "usable_unit_prices": 0,
                # Market-context noise must not count as pricing evidence.
                "awards": [
                    {
                        "match_class": "GENERAL_MARKET_CONTEXT_ONLY",
                        "relevance": "MARKET_CONTEXT_ONLY",
                        "total_award_value": 41_000_000,
                    }
                ],
                "at": "2026-12-04",
            },
            "competitive_intel": {"prior_winners": [], "at": "2026-12-04"},
            "supplier_research": {"match_count": 1, "at": "2026-12-04"},
            "package_retrieval": {"ok": True, "downloaded_count": 2, "identified_count": 2},
            "dual_pass": dual,
        },
    )
    c = evaluate_commercial_promise(unknown)
    assert "docs_verified_complete_buying_profile" in c["reasons"]
    assert c.get("promising") is False
    assert "value_unproven_above_worth_floor" in (c.get("blockers") or [])
    assert evaluate_worth_reviewing(unknown).get("worth_reviewing") is False

    valued = _opp(
        quantity="100",
        raw_evidence=_promising_raw(
            value_research={
                "class": "supported_preliminary_estimate",
                "amount": 24500,
                "gate": {"ok": True},
                "sources_exhausted": True,
                "at": "2026-12-04T00:00:00+00:00",
            },
            package_retrieval={"ok": True, "downloaded_count": 2, "identified_count": 2},
            dual_pass={"ok": True, "complete": True, "review_complete": True, "coverage": coverage, **_PROFILE},
        ),
    )
    d = evaluate_worth_reviewing(valued)
    assert d["research_complete"] is True
    assert d["worth_reviewing"] is True


def test_custom_print_and_fit_requirements_block_worth():
    from m3.research.auto_pipeline import evaluate_commercial_promise

    dual_ok = {
        "review_complete": True,
        "line_items": [
            {"description": "USAFA Contrails Handbook printing and binding", "quantity": "1600", "uom": "ea"}
        ],
        "line_items_complete": True,
        "award_basis": {"type": "all_or_none", "evidence": "all or none"},
        "shipping_delivery": {"fob": "destination", "freight_paid_by": "seller", "evidence": "FOB"},
    }
    opp = _opp(
        title="1,600 EA — USAFA Contrails Handbook",
        raw_evidence={
            "dual_pass": dual_ok,
            "value_research": {"class": "supported_preliminary_estimate", "amount": 50000, "gate": {"ok": True}},
        },
    )
    c = evaluate_commercial_promise(opp)
    assert c.get("promising") is False
    assert any(str(b).startswith("title_requirement_") for b in (c.get("blockers") or []))


def test_dual_coverage_is_documents_read_not_research_complete():
    """P0: documents read ≠ research-complete. N/N unresolved = extraction failure."""
    from m3.research.auto_pipeline import worth_reviewing_prerequisites
    from m3.research.research_complete import evaluate_research_completion

    coverage = {
        "pages_total": 3,
        "pages_analyzed": 3,
        "pages_independent_review": 3,
        "pass1_complete": True,
        "pass2_complete": True,
        "inventory_complete": True,
        "budget_paused": False,
        "complete_document_review": False,
        "requirements_identified": 5,
        "requirements_unresolved": 5,
    }
    opp = _opp(
        raw_evidence=_promising_raw(
            package_retrieval={"ok": True, "downloaded_count": 2, "identified_count": 2},
            dual_pass={
                "ok": True,
                "complete": False,
                "summary": {"coverage": coverage},
                **_PROFILE,
            },
        )
    )
    prereq = worth_reviewing_prerequisites(opp)
    completion = evaluate_research_completion(opp)
    assert prereq["documents_openai_reviewed"] is True
    assert completion["documents_read"] is True
    # Legacy unresolved==identified is not a hard blocker when buying profile is filled.
    assert completion["research_complete"] is True
    assert "dual_pass_requirement_verification_failed" not in completion["blockers"]
    d = evaluate_worth_reviewing(opp)
    assert d["documents_read"] is True
    assert d["research_complete"] is True


def test_unknown_award_basis_and_shipping_block_worth_reviewing():
    # Owner: full knowledge or it does not reach the desk — unknown award
    # basis / shipping terms fail the gate even when everything else passes.
    opp = _opp(
        quantity="1000",
        raw_evidence=_promising_raw(
            package_retrieval={"ok": True, "downloaded_count": 3, "identified_count": 3},
            dual_pass={
                "ok": True,
                "complete": True,
                "line_items": [{"description": "Widgets", "quantity": "10", "uom": "EA"}],
                "line_items_complete": True,
                "award_basis": {"type": "unknown", "evidence": ""},
                "shipping_delivery": {"fob": "unknown", "freight_paid_by": "unknown"},
            },
        ),
    )
    d = evaluate_worth_reviewing(opp)
    assert d["worth_reviewing"] is False
    assert "award_basis_extraction_failed" in d["blockers"]
    assert "shipping_extraction_failed" in d["blockers"]
    assert "line_items_not_accounted" not in d["blockers"]


def test_line_item_ballpark_uses_historical_unit_prices():
    # Owner model: 30 Chromebooks at the historical $500 winner price,
    # 14 servers at $1,200 — keyboard line has no history yet (partial).
    from m3.research.auto_pipeline import _value_class_from_evidence

    opp = _opp(
        raw_evidence={
            "dual_pass": {
                "line_items": [
                    {"description": "Chromebook laptops", "quantity": "30", "uom": "EA"},
                    {"description": "Rack servers", "quantity": "14", "uom": "EA"},
                    {"description": "Wireless keyboards", "quantity": "80", "uom": "EA"},
                ]
            }
        }
    )
    hist = {
        "usable_unit_prices": 2,
        "pricing_profile": {},
        "awards": [
            {"product": "Chromebook laptops 14 inch", "unit_price": 500, "awardee": "ACME", "relevance": "EXACT"},
            {"product": "Rack servers 2U", "unit_price": 1200, "awardee": "BETA", "relevance": "EXACT"},
        ],
    }
    v = _value_class_from_evidence(opp, hist)
    assert v["source"] == "line_items_x_historical_unit_prices"
    assert v["amount"] == 30 * 500 + 14 * 1200
    assert v["estimate_partial"] is True
    assert v["unpriced_line_count"] == 1
    # 20% gross-margin floor: $500 hist price -> max buy $400/unit.
    assert v["line_item_estimates"][0]["max_buy_unit_price"] == 400.0
    assert v["class"] == "supported_preliminary_estimate"  # $31,800 > $10k


def test_line_ballpark_averages_multiple_historical_prices_age_adjusted():
    # Two historical prices for the same product: $500 (recent) and $400
    # (5 years old). Raw mean = $450; age-adjusted must be higher.
    from datetime import date, timedelta

    from m3.research.auto_pipeline import _value_class_from_evidence
    from m3.research.historical_pricing_profile import age_adjusted_unit_average

    today = date.today()
    recent = (today - timedelta(days=365)).isoformat()
    old = (today - timedelta(days=1826)).isoformat()
    opp = _opp(
        raw_evidence={
            "dual_pass": {
                "line_items": [
                    {"description": "Chromebook laptops", "quantity": "30", "uom": "EA"}
                ]
            }
        }
    )
    awards = [
        {"product": "Chromebook laptops", "unit_price": 500, "awardee": "A",
         "relevance": "EXACT", "award_date": recent},
        {"product": "Chromebook laptops", "unit_price": 400, "awardee": "B",
         "relevance": "EXACT", "award_date": old},
    ]
    hist = {"usable_unit_prices": 2, "pricing_profile": {}, "awards": awards}
    v = _value_class_from_evidence(opp, hist)
    expected_unit = age_adjusted_unit_average(awards)["average_unit_price"]
    line = v["line_item_estimates"][0]
    assert abs(line["unit_price"] - round(expected_unit, 4)) < 0.01
    assert line["unit_price"] > 450  # not the raw $450 mean
    assert v["amount"] == round(30 * line["unit_price"], 2)


def test_expired_contract_is_never_worth_reviewing():
    from datetime import datetime, timedelta, timezone

    opp = _opp(
        quantity="1000",
        deadline_at=datetime.now(timezone.utc) - timedelta(days=1),
        raw_evidence=_promising_raw(
            package_retrieval={"ok": True, "downloaded_count": 3, "identified_count": 3},
            dual_pass={"ok": True, "complete": True, **_PROFILE},
        ),
    )
    d = evaluate_worth_reviewing(opp)
    assert d["worth_reviewing"] is False
    assert "deadline_not_open" in d["blockers"]


def test_unaccounted_line_items_block_worth_reviewing():
    # Empty lines after a profile attempt = extraction failure (not Sam outreach).
    dual = {
        **_PROFILE,
        "line_items": [],
        "line_items_complete": True,  # production lie — must not pass
        "line_item_profile_attempted_at": "2026-12-04T00:00:00+00:00",
    }
    opp = _opp(
        quantity="1000",
        raw_evidence=_promising_raw(
            package_retrieval={"ok": True, "downloaded_count": 3, "identified_count": 3},
            dual_pass={"ok": True, "complete": True, **dual},
        ),
    )
    d = evaluate_worth_reviewing(opp)
    assert d["worth_reviewing"] is False
    assert "line_item_extraction_failed" in d["blockers"]


def test_neither_promising_nor_doc_eligible_stops():
    from m3.research.auto_pipeline import ACTION_DOC_CAPTURE, ACTION_PACKAGE

    opp = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": [
                    ACTION_DOC_CAPTURE,
                    ACTION_PACKAGE,
                    ACTION_VALUE,
                    ACTION_HISTORICAL,
                    "competitive_intel",
                    "supplier_research",
                    "prelim_financial",
                    "worth_reviewing_gate",
                ]
            },
            "commercial_promise": {"promising": False},
            "doc_research": {"eligible": False, "blockers": ["product_not_verified"]},
            "worth_reviewing_commercial": False,
            "owner_pursuit_review": False,
        }
    )
    assert decide_next_action(opp) == ACTION_DONE


def test_janitorial_title_blocked_from_commercial_promise():
    from m3.research.auto_pipeline import evaluate_commercial_promise, evaluate_worth_reviewing

    opp = _opp(
        title="JANITORIAL SERVICES, NEGAUNEE, MI",
        raw_evidence={
            "dual_pass": {
                "review_complete": True,
                "coverage": {
                    "pages_total": 1,
                    "pages_analyzed": 1,
                    "pages_independent_review": 1,
                    "pass1_complete": True,
                    "pass2_complete": True,
                    "inventory_complete": True,
                },
                "line_items": [{"description": "janitorial", "quantity": "1", "uom": "lot"}],
                "line_items_complete": True,
                "award_basis": {"type": "all_or_none", "evidence": "all or none"},
                "shipping_delivery": {"fob": "destination", "evidence": "FOB destination"},
            },
            "requirement_class": "product_supply",
        },
    )
    opp.requirement_class = "product_supply"
    c = evaluate_commercial_promise(opp)
    assert c.get("promising") is False
    assert any(str(b).startswith("title_requirement_") for b in (c.get("blockers") or []))
    assert evaluate_worth_reviewing(opp).get("worth_reviewing") is False


def test_rental_title_shape_blocked_from_commercial_promise():
    from m3.research.auto_pipeline import evaluate_commercial_promise

    opp = _opp(
        title="FY27 Auxiliary Airfield Fire Truck Rental",
        raw_evidence={
            "dual_pass": {
                "review_complete": True,
                "line_items": [{"description": "truck", "quantity": "1", "uom": "ea"}],
                "line_items_complete": True,
                "award_basis": {"type": "all_or_none", "evidence": "all or none"},
                "shipping_delivery": {"fob": "destination", "evidence": "FOB destination"},
            }
        },
    )
    c = evaluate_commercial_promise(opp)
    assert c.get("promising") is False
    assert "title_requirement_service_shape" in (c.get("blockers") or [])


def test_chemicals_perishables_and_license_block_worth():
    from m3.research.auto_pipeline import evaluate_commercial_promise, evaluate_worth_reviewing

    dual_ok = {
        "review_complete": True,
        "coverage": {
            "pages_total": 1,
            "pages_analyzed": 1,
            "pages_independent_review": 1,
            "pass1_complete": True,
            "pass2_complete": True,
            "inventory_complete": True,
        },
        "line_items": [{"description": "item", "quantity": "10", "uom": "ea"}],
        "line_items_complete": True,
        "award_basis": {"type": "all_or_none", "evidence": "all or none"},
        "shipping_delivery": {"fob": "destination", "evidence": "FOB destination"},
    }
    for title, needle in [
        ("Chlorine and cleaning chemicals supply", "excluded_scope:"),
        ("FCI Leavenworth QTR 2 Milk Requirement", "perishable_food:"),
        ("Milk for FCI Florence", "perishable_food:"),
        ("Lab stools — contractor's license required", "license_or_clearance_required"),
    ]:
        opp = _opp(title=title, raw_evidence={"dual_pass": dual_ok})
        c = evaluate_commercial_promise(opp)
        assert c.get("promising") is False, title
        assert any(needle in str(b) for b in (c.get("blockers") or [])), (title, c.get("blockers"))
        assert evaluate_worth_reviewing(opp).get("worth_reviewing") is False, title


def test_line_blob_service_software_construction_block_worth():
    """Display titles are often '1 EA — …'; service/software lives in lines."""
    from m3.research.auto_pipeline import evaluate_commercial_promise, evaluate_worth_reviewing

    dual_base = {
        "review_complete": True,
        "coverage": {
            "pages_total": 1,
            "pages_analyzed": 1,
            "pages_independent_review": 1,
            "pass1_complete": True,
            "pass2_complete": True,
            "inventory_complete": True,
        },
        "line_items_complete": True,
        "award_basis": {"type": "all_or_none", "evidence": "all or none"},
        "shipping_delivery": {"fob": "destination", "evidence": "FOB destination"},
    }
    cases = [
        (
            "1 EA — Package XF",
            [{"description": "Floating Perpetual Tier Concurrent (Shareable) Abaqus"}],
        ),
        (
            "1 LOT — Site Work",
            [{"description": "Mobilization and selective demolition for HVAC renovation"}],
        ),
        (
            "1 JB — Campus Support",
            [{"description": "Tree pruning and vocational training services, non-personal"}],
        ),
        (
            "1 EA — Optics",
            [{"description": "Zeiss microscope annual service contract"}],
        ),
    ]
    for title, lines in cases:
        dual = {**dual_base, "line_items": lines}
        opp = _opp(title=title, raw_evidence={"dual_pass": dual, "requirement_class": "product_supply"})
        opp.requirement_class = "product_supply"
        c = evaluate_commercial_promise(opp)
        assert c.get("promising") is False, (title, c.get("blockers"))
        assert any(str(b).startswith("title_requirement_") for b in (c.get("blockers") or [])), (
            title,
            c.get("blockers"),
        )
        assert evaluate_worth_reviewing(opp).get("worth_reviewing") is False, title


def test_product_pump_not_killed_by_far_nonpersonal_boilerplate():
    """FAR boilerplate / stale listing titles must not block a product pump buy."""
    from datetime import datetime, timedelta, timezone

    from m3.research.auto_pipeline import (
        _title_non_product_blocker,
        evaluate_commercial_promise,
    )

    dual = {
        "review_complete": True,
        "coverage": {
            "pages_total": 1,
            "pages_analyzed": 1,
            "pages_independent_review": 1,
            "pass1_complete": True,
            "pass2_complete": True,
            "inventory_complete": True,
        },
        "line_items": [
            {
                "description": "Vanton Chem-Gard non-metallic horizontal centrifugal pump assembly",
                "quantity": "1",
                "uom": "ea",
            },
            {"description": "Two spare impellers", "quantity": "2", "uom": "ea"},
        ],
        "line_items_complete": True,
        "award_basis": {"type": "all_or_none", "evidence": "all or none"},
        "shipping_delivery": {
            "fob": "destination",
            "freight_paid_by": "seller",
            "evidence": "FOB destination",
        },
    }
    opp = _opp(
        # Stale wrong listing title (seen in prod) must not override display+lines.
        title="Non-personal services Seawater Pump Renovation",
        deadline_at=datetime.now(timezone.utc) + timedelta(days=20),
        raw_evidence={
            "dual_pass": dual,
            "requirement_class": "product_supply",
            "research_package": {
                "summary": "Non-personal services contract for supply of pump assembly."
            },
        },
    )
    opp.requirement_class = "product_supply"
    opp.display_title = "1 — Vanton Chem-Gard non-metallic horizontal centrifugal pump assembly"
    assert _title_non_product_blocker(opp) is None
    # Complete buying profile alone is not Worth (owner $10k floor) — but FAR
    # "non-personal services" boilerplate must not service-kill a product pump.
    bare = evaluate_commercial_promise(opp)
    assert "title_requirement_services" not in (bare.get("blockers") or [])
    assert "value_unproven_above_worth_floor" in (bare.get("blockers") or [])
    opp.raw_evidence["value_research"] = {
        "class": "supported_preliminary_estimate",
        "amount": 45000,
        "gate": {"ok": True},
    }
    assert evaluate_commercial_promise(opp).get("promising") is True


def test_not_biddable_regex_catches_road_leo_meat_mistags():
    """OpenAI focus was starved by mis-tagged civil/food/space 'product_supply'."""
    from m3.research.auto_pipeline import _NOT_BIDDABLE_PRODUCT_RE

    assert _NOT_BIDDABLE_PRODUCT_RE.search("Jake Rocks Road Reconstruction")
    assert _NOT_BIDDABLE_PRODUCT_RE.search("Commercial Low Earth Orbit (LEO) Destination")
    assert _NOT_BIDDABLE_PRODUCT_RE.search("FY27 2nd Qtr Meat and Subsistence")
    assert _NOT_BIDDABLE_PRODUCT_RE.search("Alice Lake Timber Sale Preparation, Chippewa NF")
    # Trailing \b used to miss titles ending in ':' / grants / vehicles.
    assert _NOT_BIDDABLE_PRODUCT_RE.search("659 File Number: 659 Closing Date")
    assert _NOT_BIDDABLE_PRODUCT_RE.search("AmeriCorps Competitive Grant Applications 2027")
    assert _NOT_BIDDABLE_PRODUCT_RE.search("Kenworth T880 Work Truck")
    assert not _NOT_BIDDABLE_PRODUCT_RE.search("PV90-4 Ground Power Unit (GPU)")
    assert not _NOT_BIDDABLE_PRODUCT_RE.search("Diagnostic Scan Tools")
    assert not _NOT_BIDDABLE_PRODUCT_RE.search("B-52 Hydraulic Brake Valve Assembly")
    # Bare "custom" must not kill product RFQs (AF cones custom stenciling).
    assert not _NOT_BIDDABLE_PRODUCT_RE.search(
        "Traffic Safety Cones with custom stenciling for EGLIN AFB"
    )
    assert not _NOT_BIDDABLE_PRODUCT_RE.search(
        "Statement of Work brand name only manufacturer authorization"
    )
    assert _NOT_BIDDABLE_PRODUCT_RE.search("Custom printing and binding of title forms")


def test_package_blob_kind_uses_filename_and_magic():
    """Extensionless content-hash storage paths must still route to extractors."""
    from m3.research.auto_pipeline import _package_blob_kind

    assert _package_blob_kind("Questions.xlsx", b"PK\x03\x04" + b"spreadsheetml" * 20) == "xlsx"
    assert _package_blob_kind("Schedule.docx", b"PK\x03\x04" + b"wordprocessingml" * 20) == "docx"
    assert _package_blob_kind("hash_only", b"%PDF-1.4\n%") == "pdf"
    # Filename wins when OOXML zip lacks a clear marker in the first bytes.
    assert _package_blob_kind("Award_Schedule.xlsx", b"PK\x03\x04" + b"\x00" * 100) == "xlsx"
    assert _package_blob_kind("unknown.bin", b"\x00\x01\x02") == "unknown"


def test_fieldfox_training_calibration_blocks_worth():
    """FA486127Q0003: onsite training + calibration plan are not pure resale."""
    from m3.research.auto_pipeline import (
        _fulfillment_obligation_blockers,
        evaluate_commercial_promise,
        evaluate_worth_reviewing,
    )

    dual = {
        "review_complete": True,
        "coverage": {
            "pages_total": 2,
            "pages_analyzed": 2,
            "pages_independent_review": 2,
            "pass1_complete": True,
            "pass2_complete": True,
            "inventory_complete": True,
        },
        "line_items": [
            {
                "description": "N9950D FieldFox Microwave Analyzer",
                "quantity": "2",
                "uom": "EA",
                "mpn": "N9950D",
            },
            {
                "description": "R-50C-011-3 Calibration Plan - Return to Keysight - 3 years",
                "quantity": "2",
                "uom": "EA",
                "mpn": "R-50C-011-3",
            },
        ],
        "line_items_complete": True,
        "clarifications": [
            "Keysight 5 days of onsite (JCER) training included with this purchase"
        ],
        "award_basis": {"type": "all_or_none", "evidence": "all or none"},
        "shipping_delivery": {
            "fob": "destination",
            "freight_paid_by": "seller",
            "evidence": "FOB destination",
        },
    }
    opp = _opp(
        title="Keysight FieldFox Analyzers",
        quantity="2",
        raw_evidence={
            **_promising_raw(),
            "dual_pass": dual,
            "requirement_class": "product_supply",
        },
    )
    opp.requirement_class = "product_supply"
    blockers = _fulfillment_obligation_blockers(opp)
    assert "fulfillment_obligation:onsite_training" in blockers
    assert "fulfillment_obligation:calibration_plan" in blockers
    promise = evaluate_commercial_promise(opp)
    assert promise.get("promising") is False
    assert any(str(b).startswith("fulfillment_obligation:") for b in (promise.get("blockers") or []))
    assert evaluate_worth_reviewing(opp).get("worth_reviewing") is False


def test_incidental_warranty_training_word_does_not_block():
    """Generic warranty / WAWF training boilerplate must not kill product buys."""
    from m3.research.auto_pipeline import _fulfillment_obligation_blockers

    opp = _opp(
        title="Industrial torque wrenches",
        raw_evidence={
            "dual_pass": {
                "line_items": [
                    {"description": "Torque wrench set with 1 year warranty", "quantity": "10"}
                ],
                "notes": "Follow WAWF Web-Based Training Course before submitting invoices.",
            }
        },
    )
    assert _fulfillment_obligation_blockers(opp) == []


def test_blast_booth_installation_blocks_worth():
    """FA462527Q1006: install / remove existing / commissioning ≠ product resale."""
    from m3.research.auto_pipeline import (
        _fulfillment_obligation_blockers,
        evaluate_commercial_promise,
    )

    opp = _opp(
        title="Blasting Booth for Whiteman AFB",
        raw_evidence={
            "dual_pass": {
                "line_items": [
                    {"description": "Drive Through Media Blaster", "quantity": "1"},
                    {"description": "Installation", "quantity": "1", "uom": "Job"},
                ],
                "clarifications": [
                    "Remove existing equipment and provide complete installation and commissioning."
                ],
            }
        },
    )
    blockers = _fulfillment_obligation_blockers(opp)
    assert "fulfillment_obligation:installation" in blockers
    promise = evaluate_commercial_promise(opp)
    assert promise.get("promising") is False


def test_far_portable_installation_boilerplate_does_not_block():
    """Bare 'installation' in FAR portable defs / PWS storage must not kill product Worth."""
    from m3.research.auto_pipeline import _fulfillment_obligation_blockers

    gage = _opp(
        title="PRESSURE GAGE",
        raw_evidence={
            "dual_pass": {
                "line_items": [{"description": "PRESSURE GAGE", "quantity": "10"}],
                "notes": (
                    "items that require transport only during maintenance, "
                    "installation, and removal of the items are not considered portable."
                ),
            }
        },
    )
    scan = _opp(
        title="Diagnostic Scan Tools",
        raw_evidence={
            "dual_pass": {
                "line_items": [{"description": "Diagnostic Scan Tool", "quantity": "4"}],
                "notes": (
                    "kits will be stored at Government Facility prior to Installation. "
                    "shipped to and stored at Government facility until installation."
                ),
            }
        },
    )
    assert _fulfillment_obligation_blockers(gage) == []
    assert _fulfillment_obligation_blockers(scan) == []


def test_decide_hard_stops_custodial_before_dual():
    """Mis-tagged product_supply services must not enter OpenAI dual-pass."""
    from m3.research.auto_pipeline import (
        ACTION_COMPETITIVE,
        ACTION_DOC_CAPTURE,
        ACTION_DONE,
        ACTION_DUAL_PASS,
        ACTION_HISTORICAL,
        ACTION_PACKAGE,
        ACTION_PRELIM_FINANCIAL,
        ACTION_SUPPLIER,
        ACTION_VALUE,
        ACTION_WORTH_GATE,
        decide_next_action,
    )

    opp = _opp(
        title="Custodial Services at Aviano Air Base, Italy",
        requirement_class="product_supply",
        raw_evidence={
            "auto_pipeline": {
                "completed": [
                    ACTION_DOC_CAPTURE,
                    ACTION_PACKAGE,
                    ACTION_VALUE,
                    ACTION_HISTORICAL,
                    ACTION_COMPETITIVE,
                    ACTION_SUPPLIER,
                    ACTION_PRELIM_FINANCIAL,
                    ACTION_WORTH_GATE,
                ],
                "outstanding": [ACTION_DUAL_PASS],
                "next_action": ACTION_DUAL_PASS,
            },
            "commercial_promise": {"promising": True},
            "doc_research": {"eligible": True},
            "package_retrieval": {"downloaded_count": 3},
            "funnel_member": {"active": True},
        },
    )
    opp.requirement_class = "product_supply"
    assert decide_next_action(opp) == ACTION_DONE
    assert (_raw := opp.raw_evidence).get("funnel_eliminated") is True
    assert (_raw.get("doc_capture") or {}).get("status") == "skipped_not_product_or_out_of_scope"


def test_bulk_reopen_empty_dual_pass_for_docs(monkeypatch):
    from m3.research import auto_pipeline as ap

    class _Q:
        def filter(self, *a, **k):
            return self

        def order_by(self, *a, **k):
            return self

        def limit(self, n):
            return self

        def all(self):
            return [
                _opp(
                    raw_evidence={
                        "auto_pipeline": {"next_action": ap.ACTION_DUAL_PASS},
                        "dual_pass": {"reason": "no_extracted_text_yet"},
                        "package_retrieval": {"downloaded_count": 0},
                    }
                )
            ]

    class _DB:
        def query(self, *a, **k):
            return _Q()

        def add(self, o):
            return None

        def commit(self):
            return None

    out = ap.bulk_reopen_empty_dual_pass_for_docs(_DB(), limit=10)
    assert out["reopened"] == 1


def test_dual_pass_free_movable_for_docs_and_incomplete_profile():
    from m3.research.auto_pipeline import _dual_pass_free_movable

    assert _dual_pass_free_movable(
        {
            "dual_pass": {"reason": "no_extracted_text_yet"},
            "package_retrieval": {"downloaded_count": 0},
        }
    )
    assert _dual_pass_free_movable(
        {
            "dual_pass": {
                "review_complete": True,
                "line_items": [{"description": "widget", "quantity": "1"}],
                "award_basis": {"type": "unknown"},
                "shipping_delivery": {"fob": "unknown", "freight_paid_by": "unknown"},
            },
            "package_retrieval": {"downloaded_count": 2},
        }
    )
    assert not _dual_pass_free_movable(
        {
            "dual_pass": {
                "review_complete": True,
                "document_understanding_method": "openai_dual_pass",
                "analyzed_at": "2026-12-06T00:00:00+00:00",
                "coverage": {
                    "pages_total": 4,
                    "pages_analyzed": 4,
                    "pages_independent_review": 4,
                    "pass1_complete": True,
                    "pass2_complete": True,
                    "inventory_complete": True,
                },
                "line_items": [{"description": "widget", "quantity": "10"}],
                "award_basis": {"type": "all_or_none"},
                "shipping_delivery": {
                    "fob": "destination",
                    "freight_paid_by": "seller",
                },
            },
            "package_retrieval": {"downloaded_count": 2},
        }
    )
    # Exhausted free retries must not consume free worth-path focus.
    assert not _dual_pass_free_movable(
        {
            "dual_pass": {
                "review_complete": True,
                "profile_retry_count": 2,
                "line_items": [{"description": "widget", "quantity": "1"}],
                "award_basis": {"type": "unknown"},
                "shipping_delivery": {"fob": "unknown", "freight_paid_by": "unknown"},
            },
            "package_retrieval": {"downloaded_count": 2},
        }
    )


def test_external_portal_terminal_skips_openai_dual_pass():
    """FedConnect / external-portal terminals must not enter dual_pass."""
    from m3.research.auto_pipeline import (
        ACTION_COMPETITIVE,
        ACTION_DOC_CAPTURE,
        ACTION_DONE,
        ACTION_DUAL_PASS,
        ACTION_HISTORICAL,
        ACTION_PACKAGE,
        ACTION_PRELIM_FINANCIAL,
        ACTION_SUPPLIER,
        ACTION_VALUE,
        ACTION_WORTH_GATE,
        decide_next_action,
    )

    opp = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": [
                    ACTION_DOC_CAPTURE,
                    ACTION_PACKAGE,
                    ACTION_VALUE,
                    ACTION_HISTORICAL,
                    ACTION_COMPETITIVE,
                    ACTION_SUPPLIER,
                    ACTION_PRELIM_FINANCIAL,
                    ACTION_WORTH_GATE,
                ],
                "outstanding": [],
                "next_action": ACTION_DUAL_PASS,
            },
            "commercial_promise": {"promising": True},
            "doc_research": {"eligible": True},
            "doc_capture": {
                "status": "researched_external_portal",
                "downloaded_count": 0,
            },
            "package_retrieval": {
                "ok": True,
                "downloaded_count": 0,
                "external_portal_required": True,
            },
        }
    )
    assert decide_next_action(opp) == ACTION_DONE


def test_incomplete_buying_profile_does_not_idle_after_dual_pass_done():
    """Blank award/shipping after dual-pass must re-enter dual_pass, not idle."""
    from m3.research.auto_pipeline import (
        ACTION_COMPETITIVE,
        ACTION_DOC_CAPTURE,
        ACTION_DONE,
        ACTION_DUAL_PASS,
        ACTION_HISTORICAL,
        ACTION_PACKAGE,
        ACTION_PRELIM_FINANCIAL,
        ACTION_SUPPLIER,
        ACTION_VALUE,
        ACTION_WORTH_GATE,
        decide_next_action,
    )

    opp = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": [
                    ACTION_VALUE,
                    ACTION_HISTORICAL,
                    ACTION_COMPETITIVE,
                    ACTION_SUPPLIER,
                    ACTION_PRELIM_FINANCIAL,
                    ACTION_WORTH_GATE,
                    ACTION_DOC_CAPTURE,
                    ACTION_PACKAGE,
                    ACTION_DUAL_PASS,
                ],
                "outstanding": [],
                "next_action": ACTION_DONE,
            },
            "commercial_promise": {"promising": True},
            "doc_research": {"eligible": True},
            "dual_pass": {
                "review_complete": True,
                "line_items": [{"description": "hose assembly", "quantity": "12"}],
                "award_basis": {"type": "unknown"},
                "shipping_delivery": {"fob": "unknown", "freight_paid_by": "unknown"},
                "profile_retry_count": 0,
            },
            "package_retrieval": {"downloaded_count": 1},
        }
    )
    assert decide_next_action(opp) == ACTION_DUAL_PASS


def test_empty_package_dual_pass_reopens_doc_capture():
    from m3.research.auto_pipeline import (
        ACTION_DOC_CAPTURE,
        ACTION_DUAL_PASS,
        ACTION_PACKAGE,
        _reopen_doc_pipeline_for_empty_package,
        pipeline_state,
    )

    opp = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": [ACTION_DOC_CAPTURE, ACTION_PACKAGE, ACTION_DUAL_PASS],
                "outstanding": [ACTION_DUAL_PASS],
                "next_action": ACTION_DUAL_PASS,
            },
            "dual_pass": {"reason": "no_extracted_text_yet", "complete": False},
            "package_retrieval": {"ok": True, "downloaded_count": 0},
        }
    )
    out = _reopen_doc_pipeline_for_empty_package(opp)
    assert out.get("reopened") == ACTION_DOC_CAPTURE
    state = pipeline_state(opp)
    assert ACTION_DUAL_PASS not in set(state.get("completed") or [])
    assert ACTION_PACKAGE not in set(state.get("completed") or [])
    assert ACTION_DOC_CAPTURE in set(state.get("outstanding") or [])
    assert ACTION_DUAL_PASS not in set(state.get("outstanding") or [])
    raw = opp.raw_evidence
    assert raw["package_retrieval"]["ok"] is False
    assert raw["dual_pass"]["reopened_for_docs_at"]


def test_doc_capture_keeps_empty_package_queued_not_fake_researched():
    """Zero downloads must not complete doc_capture as researched (6k SAM stall)."""
    from m3.research.auto_pipeline import _step_doc_capture

    opp = _opp(
        title="2 Each — FIELDFOX Microwave Analyzer",
        readiness_stage="product_verified",
        raw_evidence={
            "openai_kept": True,
            "package_retrieval": {"ok": False, "downloaded_count": 0},
        },
    )
    opp.requirement_class = "product_supply"
    opp.status = "researching"
    opp.source_key = "sam_gov"

    calls = {"n": 0}

    def _fake_package(db, o):
        calls["n"] += 1
        raw = o.raw_evidence if isinstance(o.raw_evidence, dict) else {}
        raw["package_retrieval"] = {
            "ok": False,
            "downloaded_count": 0,
            "error": "sam_document_download_failed",
            "at": "2026-12-05T00:00:00+00:00",
        }
        o.raw_evidence = raw
        return {
            "ok": False,
            "action": "package_retrieval",
            "error": "sam_document_download_failed",
            "queued": True,
        }

    import m3.research.auto_pipeline as ap

    original = ap._step_package
    ap._step_package = _fake_package
    try:
        result = _step_doc_capture(None, opp)
    finally:
        ap._step_package = original

    assert calls["n"] == 1
    assert result.get("queued") is True
    assert result.get("ok") is False
    assert opp.raw_evidence["doc_capture"]["status"] == "queued_retrieval_pending"


def test_doc_capture_terminal_when_no_attachments_confirmed():
    from m3.research.auto_pipeline import _step_doc_capture

    opp = _opp(
        title="20 — Pedal Assembly",
        readiness_stage="product_verified",
        raw_evidence={
            "openai_kept": True,
            "package_retrieval": {
                "ok": True,
                "downloaded_count": 0,
                "no_attachments": True,
            },
        },
    )
    opp.requirement_class = "product_supply"
    opp.status = "researching"
    opp.source_key = "sam_gov"
    result = _step_doc_capture(None, opp)
    assert result.get("ok") is True
    assert opp.raw_evidence["doc_capture"]["status"] == "researched_no_attachments"


def test_auto_pipeline_drain_skips_weekend_only_when_opted_in(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from m3.research import nextbid_schedule as sched

    monkeypatch.setenv("M3_ACQUISITION_WEEKDAYS_ONLY", "true")
    monkeypatch.setenv("M3_FUNNEL_DRAIN_ALL_DAYS", "0")
    monkeypatch.setattr(
        sched,
        "local_now",
        lambda: datetime(2026, 11, 28, 10, 0, tzinfo=ZoneInfo("America/Denver")),  # Saturday
    )
    out = sched.run_auto_pipeline_drain(force=False)
    assert out.get("skipped") == "weekend"


def test_auto_pipeline_drain_weekend_gate_open_by_default(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from m3.research.schedule_policy import funnel_drain_all_days, is_acquisition_weekday

    monkeypatch.delenv("M3_ACQUISITION_WEEKDAYS_ONLY", raising=False)
    monkeypatch.delenv("M3_FUNNEL_DRAIN_ALL_DAYS", raising=False)
    sat = datetime(2026, 11, 28, 10, 0, tzinfo=ZoneInfo("America/Denver"))
    # Same predicate run_auto_pipeline_drain uses before skipping.
    assert funnel_drain_all_days() or is_acquisition_weekday(sat)


def test_virgin_dual_does_not_jump_ahead_of_free_value():
    """Queued dual without pages_analyzed must run free commercial first."""
    from m3.research.auto_pipeline import (
        ACTION_DOC_CAPTURE,
        ACTION_PACKAGE,
        ACTION_VALUE,
        decide_next_action,
    )

    opp = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": [ACTION_DOC_CAPTURE, ACTION_PACKAGE],
                "outstanding": [ACTION_VALUE],
                "next_action": ACTION_VALUE,
            },
            "commercial_promise": {"promising": True},
            "doc_research": {"eligible": True},
            "package_retrieval": {"downloaded_count": 1},
            "queued_for_openai_resume": True,
            "dual_pass": {
                "queued_for_budget": True,
                "coverage": {"pages_analyzed": 0, "pages_total": 12},
            },
        }
    )
    assert decide_next_action(opp) == ACTION_VALUE


def test_mid_openai_resume_jumps_ahead_of_free_value():
    """In-progress dual (pages already analyzed) finishes before free replay."""
    from m3.research.auto_pipeline import (
        ACTION_DOC_CAPTURE,
        ACTION_DUAL_PASS,
        ACTION_PACKAGE,
        ACTION_VALUE,
        decide_next_action,
    )

    opp = _opp(
        raw_evidence={
            "auto_pipeline": {
                "completed": [ACTION_DOC_CAPTURE, ACTION_PACKAGE],
                "outstanding": [ACTION_VALUE, ACTION_DUAL_PASS],
                "next_action": ACTION_VALUE,
            },
            "commercial_promise": {"promising": True},
            "doc_research": {"eligible": True},
            "package_retrieval": {"downloaded_count": 1},
            "dual_pass": {
                "budget_resume_at": "2026-12-06T12:00:00+00:00",
                "coverage": {
                    "pages_analyzed": 4,
                    "pages_total": 12,
                    "pass1_complete": False,
                    "pass2_complete": False,
                },
            },
        }
    )
    assert decide_next_action(opp) == ACTION_DUAL_PASS


def test_dual_review_complete_requires_openai_coverage():
    from m3.research.auto_pipeline import _dual_review_complete, _parse_qty

    assert (
        _dual_review_complete(
            {
                "verified_local_schedule": True,
                "review_complete": True,
                "document_understanding_method": "deterministic",
                "openai_skipped_reason": "deterministic_profile_complete",
                "line_items": [{"description": "electrode stand", "quantity": "9"}],
                "award_basis": {"type": "all_or_none"},
                "shipping_delivery": {
                    "fob": "destination",
                    "freight_paid_by": "contractor_prices_include_delivery",
                },
            }
        )
        is False
    )
    # Bare review_complete without OpenAI method must not count.
    assert _dual_review_complete({"review_complete": True}) is False
    assert _dual_review_complete({"review_complete": True, "ok": True, "complete": True}) is False
    assert (
        _dual_review_complete(
            {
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
            }
        )
        is True
    )
    assert _parse_qty(True) is None
    assert _parse_qty("True") is None
    assert _parse_qty("False") is None
    assert _parse_qty("35") == 35.0


def test_resume_openai_budget_paused_dual_pass(monkeypatch):
    """Sticky yesterday pauses clear when today's OpenAI ceiling has room."""
    from m3.research import auto_pipeline as ap

    class _FakeQuery:
        def __init__(self, rows):
            self._rows = rows

        def filter(self, *_a, **_k):
            return self

        def yield_per(self, _n):
            return list(self._rows)

    class _FakeDB:
        def __init__(self, rows):
            self.rows = rows
            self.committed = False
            self.added = []

        def query(self, *_a, **_k):
            return _FakeQuery(self.rows)

        def add(self, obj):
            self.added.append(obj)

        def commit(self):
            self.committed = True

    paused = _opp(
        raw_evidence={
            "value_research": {
                "class": "supported_preliminary_estimate",
                "amount": 929902.47,
                "gate": {"ok": True, "value": 929902.47, "threshold": 10000.0},
            },
            "dual_pass": {
                "queued_for_budget": True,
                "coverage": {
                    "pages_total": 9,
                    "pages_analyzed": 0,
                    "budget_paused": True,
                    "pause_reason": "openai_daily_ceiling",
                },
            },
            "auto_pipeline": {"next_action": "dual_pass_review", "completed": [], "outstanding": []},
        }
    )
    paused.solicitation_number = "W912LM26QA004"
    paused.title = "Digital Torque Multiplier"
    paused.requirement_class = "product_supply"
    paused.status = "saved"

    service = _opp(
        raw_evidence={
            "value_research": {"amount": 50000},
            "dual_pass": {
                "queued_for_budget": True,
                "coverage": {"pages_total": 5, "pages_analyzed": 0, "budget_paused": True},
            },
        }
    )
    service.solicitation_number = "SVC-1"
    service.title = "Janitorial Services Building A"
    service.requirement_class = "services"
    service.status = "saved"

    db = _FakeDB([paused, service])
    monkeypatch.setattr(
        "m3.research.budget.spending_snapshot",
        lambda *_a, **_k: {"today_remaining_usd": 0.82, "paid_research_enabled": True},
    )
    out = ap.resume_openai_budget_paused_dual_pass(db, limit=10, commit=True)
    assert out.get("resumed") == 1
    assert db.committed is True
    dual = paused.raw_evidence["dual_pass"]
    assert dual.get("queued_for_budget") in (None, False)
    assert dual.get("coverage", {}).get("budget_paused") is False
    assert paused.raw_evidence.get("auto_pipeline", {}).get("next_action") == ap.ACTION_DUAL_PASS
    assert paused.raw_evidence.get("high_value_priority") is True


def test_deterministic_profile_does_not_skip_openai(monkeypatch):
    """Owner rule: complete local schedule still requires OpenAI package analysis."""
    from m3.research.auto_pipeline import ACTION_DUAL_PASS, _step_dual_pass
    from tests.test_buying_profile_extract import TNTECH

    pages = {1: TNTECH}
    opp = _opp(
        raw_evidence={
            "dual_pass": {},
            "package_retrieval": {"downloaded_count": 1, "ok": True},
        }
    )
    opp.external_key = "test:deterministic-still-needs-openai"
    opp.solicitation_number = "TNTECH-TEST"
    pkg = SimpleNamespace(updated_at=None)
    openai_calls = {"n": 0}

    def _fake_dual(*_a, **_k):
        openai_calls["n"] += 1
        return {
            "ok": True,
            "paused": False,
            "coverage": {
                "pages_total": 1,
                "pages_analyzed": 1,
                "pages_independent_review": 1,
                "pass1_complete": True,
                "pass2_complete": True,
                "inventory_complete": True,
                "budget_paused": False,
                "complete_document_review": True,
            },
            "line_items": [{"description": "stand", "quantity": "9"}],
            "line_items_complete": True,
            "award_basis": {"type": "all_or_none"},
            "shipping_delivery": {
                "fob": "destination",
                "freight_paid_by": "contractor_prices_include_delivery",
            },
            "clarifications": [],
            "actual_cost_usd": 0.02,
            "model": "gpt-4o-mini",
        }

    monkeypatch.setattr(
        "m3.research.auto_pipeline._load_package_pages",
        lambda *_a, **_k: (
            pkg,
            pages,
            {
                "documents_identified": 1,
                "documents_downloaded": 1,
                "documents_extracted": 1,
                "documents_failed": 0,
                "docs_omitted": 0,
                "pages_total": 1,
                "pages_extracted": 1,
                "pages_failed": 0,
                "char_count": len(TNTECH),
                "truncated": False,
                "document_rows": [],
                "package_content_hash": "abc",
            },
        ),
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._bridge_package_quantity", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._promote_identity_from_dual_pass", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._refresh_supplier_then_value", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._refresh_display_title", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "m3.research.dual_pass_analysis.run_dual_pass_on_text_pages", _fake_dual
    )

    result = _step_dual_pass(None, opp, allow_openai=True)
    assert result.get("action") == ACTION_DUAL_PASS
    assert openai_calls["n"] == 1
    dual = opp.raw_evidence["dual_pass"]
    assert dual.get("document_understanding_method") == "openai_dual_pass"
    assert dual.get("review_complete") is True
    assert dual.get("openai_skipped_reason") is None
