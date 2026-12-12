"""Short lender brief — completeness gate + dated comps + overall bid."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from m3.research.finance_package import (
    assess_package_completeness,
    build_lender_brief,
    extract_dated_comparables,
    owner_approve_for_finance,
)
from m3.research.workflow import STAGE_AWAITING_LENDER, STAGE_READY_FOR_FINANCING


def _base_opp(**extra_raw):
    raw = {
        "workflow": {"stage": STAGE_READY_FOR_FINANCING},
        "value_research": {"amount": 50000},
        "dual_pass": {
            "shipping_delivery": {
                "delivery_days": "21",
                "summary": "21 days ARO",
                "fob": "destination",
                "places": "Base X",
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
                    "award_date": "2024-06-15",
                    "unit_price": 42.5,
                    "awardee": "Prior Vendor LLC",
                    "solicitation_number": "OLD-001",
                    "source": "usaspending",
                },
                {
                    "award_date": "2023-01-10",
                    "unit_price": 40.0,
                    "awardee": "Other Co",
                    "source": "sam_archive",
                },
                {
                    # incomplete — no date — must be excluded
                    "unit_price": 39.0,
                    "awardee": "No Date Inc",
                },
            ]
        },
    }
    raw.update(extra_raw)
    return SimpleNamespace(
        id=uuid4(),
        title="Traffic Cones",
        display_title="Traffic Cones",
        solicitation_number="FA282327Q0008",
        deadline_at=None,
        status="saved",
        readiness_stage="commercially_verified",
        raw_evidence=raw,
    )


def test_dated_comps_exclude_undated():
    opp = _base_opp()
    comps = extract_dated_comparables(opp)
    assert len(comps) == 2
    assert all(c.get("award_date") for c in comps)
    assert all(c.get("unit_price") is not None for c in comps)


def test_incomplete_without_bid_or_comps(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    from m3.research.finance_package import find_plan_for_gaps

    opp = _base_opp(historical_research={"awards": []})
    gate = assess_package_completeness(opp)
    assert gate["complete"] is False
    assert "comparable_price_history_with_dates" in gate["missing"]
    plan = gate.get("find_plan") or find_plan_for_gaps(gate["missing"])
    assert plan["task_count"] >= 1
    assert "invent" in (plan.get("philosophy") or "").lower() or "never invent" in str(plan).lower()
    assert any(t["gap"] == "comparable_price_history_with_dates" for t in plan["tasks"])
    assert "USAspending" in " ".join(plan["tasks"][0].get("sources") or [])

    built = build_lender_brief(opp, overall_bid=48000)
    assert built["ok"] is False
    assert built["error"] == "incomplete_package"


def test_complete_brief_is_short_and_has_sections(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    opp = _base_opp()
    built = build_lender_brief(opp, selected_quote_id="q1", overall_bid=48000, owner_note="Solid path")
    assert built["ok"] is True
    body = built["body_preview"]
    assert "LENDER PARTNERSHIP BRIEF" in body
    assert "HOW WE WORK WITH YOU" in body
    assert "SELECTED SUPPLIER PATH" in body
    assert "COMPARABLE PRICE HISTORY" in body
    assert "2024-06-15" in body
    assert "OUR OVERALL BID" in body
    assert "RISKS, UNKNOWNS" in body
    assert "ACCURACY COMMITMENT" in body
    assert "48,000.00" in body or "48000" in body
    assert "No Date Inc" not in body
    assert built.get("transparency") == "full_disclosure"
    assert built.get("disclosures")
    # Keep partnership brief compact
    assert body.count("\n") < 120


def test_brief_discloses_cheaper_slow_quote(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    opp = _base_opp()
    # Add cheaper but too-slow alternate
    subs = opp.raw_evidence["supplier_quotes"]["submissions"]
    subs.append(
        {
            "quote_id": "q2",
            "supplier_name": "Cheap Slow Co",
            "extended_product_total": 25000,
            "freight_total": 500,
            "total_delivered": 25500,
            "lead_time": "60 days",
            "lead_time_days": 60,
            "at": "2026-12-12T02:00:00+00:00",
        }
    )
    built = build_lender_brief(opp, selected_quote_id="q1", overall_bid=48000)
    assert built["ok"] is True
    body = built["body_preview"]
    assert "Cheap Slow Co" in body
    assert "OTHER WRITTEN QUOTES" in body
    assert any("cheaper" in d.lower() for d in (built.get("disclosures") or []))


def test_approve_blocked_until_complete(tmp_path, monkeypatch):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    opp = _base_opp(historical_research={"awards": []})
    blocked = owner_approve_for_finance(opp, selected_quote_id="q1", overall_bid=48000)
    assert blocked["ok"] is False
    assert blocked["error"] == "incomplete_package"

    opp2 = _base_opp()
    ok = owner_approve_for_finance(
        opp2, selected_quote_id="q1", overall_bid=48000, note="send it"
    )
    assert ok["ok"] is True
    assert ok["stage"] == STAGE_AWAITING_LENDER
    assert ok["comparable_count"] == 2
    assert (opp2.raw_evidence.get("finance_package") or {}).get("completeness_ok") is True
