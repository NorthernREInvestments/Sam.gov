"""Quote-worthy gate must reject audit failures (HUBZone, food, junk lines, etc.)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest


def _opp(**kwargs):
    now = datetime.now(timezone.utc)
    base = dict(
        id="00000000-0000-0000-0000-000000000001",
        status="saved",
        title="Widget Buy",
        display_title="10 EA — Widget",
        requirement_class="product_supply",
        product_category="general_products",
        set_aside="unrestricted",
        set_aside_verified=True,
        quantity="10",
        deadline_at=now + timedelta(days=10),
        committed_award_value=None,
        raw_evidence={},
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def _dual(*, lines, award_type="per_line_item", fob="destination", freight="government"):
    return {
        "complete": True,
        "ok": True,
        "data": {
            "line_items": lines,
            "award_basis": {"type": award_type, "evidence": "FFP", "page_ref": "1"},
            "shipping_delivery": {
                "fob": fob,
                "freight_paid_by": freight,
                "evidence": "FOB destination",
                "page_ref": "2",
            },
        },
    }


def test_pass_clean_product_lines():
    from m3.research.quote_worthy_gate import evaluate_quote_worthy_evidence

    opp = _opp(
        estimated_value_min=15626.34,
        estimated_value_max=15626.34,
        estimated_value_unknown=False,
        raw_evidence={
            "dual_pass": _dual(
                lines=[
                    {"description": "Industrial workbench", "quantity": "8", "uom": "EA"},
                    {"description": "Heavy-duty workbench", "quantity": "1", "uom": "EA"},
                ]
            ),
            "package_retrieval": {"ok": True, "downloaded_count": 2},
            "value_research": {"amount": 15626.34, "method": "line_items_x_sourced_unit_prices"},
        },
    )
    gate = evaluate_quote_worthy_evidence(opp)
    assert gate["ok"] is True
    assert gate["firm_quantities_verified"] is True


def test_fail_unknown_value():
    from m3.research.quote_worthy_gate import evaluate_quote_worthy_evidence

    opp = _opp(
        estimated_value_unknown=True,
        raw_evidence={
            "dual_pass": _dual(
                lines=[{"description": "Industrial workbench", "quantity": "8", "uom": "EA"}]
            ),
            "package_retrieval": {"ok": True, "downloaded_count": 2},
        },
    )
    gate = evaluate_quote_worthy_evidence(opp)
    assert gate["ok"] is False
    assert "value_unknown_not_quote_worthy" in gate["blockers"]


def test_pass_value_between_3k_and_10k_with_ideal_flag():
    from m3.research.quote_worthy_gate import evaluate_quote_worthy_evidence

    opp = _opp(
        estimated_value_min=4500.0,
        estimated_value_unknown=False,
        raw_evidence={
            "dual_pass": _dual(
                lines=[{"description": "Industrial workbench", "quantity": "8", "uom": "EA"}]
            ),
            "package_retrieval": {"ok": True, "downloaded_count": 2},
            "value_research": {"amount": 4500.0},
        },
    )
    gate = evaluate_quote_worthy_evidence(opp)
    assert gate["ok"] is True
    assert "below_ideal_10k_preference" in gate["unknowns"]
    assert (gate.get("details") or {}).get("value", {}).get("threshold") == 3000.0


def test_fail_value_below_3k():
    from m3.research.quote_worthy_gate import evaluate_quote_worthy_evidence

    opp = _opp(
        estimated_value_min=1500.0,
        estimated_value_unknown=False,
        raw_evidence={
            "dual_pass": _dual(
                lines=[{"description": "Industrial workbench", "quantity": "8", "uom": "EA"}]
            ),
            "package_retrieval": {"ok": True, "downloaded_count": 2},
            "value_research": {"amount": 1500.0},
        },
    )
    gate = evaluate_quote_worthy_evidence(opp)
    assert gate["ok"] is False
    assert "value_below_3k_threshold" in gate["blockers"]


def test_fail_hubzone_set_aside(monkeypatch):
    from m3 import config as cfg
    from m3.research.quote_worthy_gate import evaluate_quote_worthy_evidence

    monkeypatch.setenv("M3_SET_ASIDE_ELIGIBILITY", "small_business")
    cfg.get_settings.cache_clear()
    opp = _opp(
        set_aside="HUBZone",
        raw_evidence={
            "dual_pass": _dual(
                lines=[{"description": "Workbench", "quantity": "8", "uom": "EA"}]
            ),
            "package_retrieval": {"ok": True, "downloaded_count": 2},
        },
    )
    gate = evaluate_quote_worthy_evidence(opp)
    assert gate["ok"] is False
    assert any("set_aside_ineligible" in b for b in gate["blockers"])
    cfg.get_settings.cache_clear()


def test_fail_perishable_bread():
    from m3.research.quote_worthy_gate import evaluate_quote_worthy_evidence

    opp = _opp(
        title="2800 BG — Bread, Whole Wheat, Fresh",
        display_title="2800 BG — Bread, Whole Wheat, Fresh",
        raw_evidence={
            "dual_pass": _dual(
                lines=[
                    {
                        "description": "Bread, Whole Wheat, Unseasoned, Fresh",
                        "quantity": "2800",
                        "uom": "BG",
                    }
                ]
            ),
            "package_retrieval": {"ok": True, "downloaded_count": 2},
        },
    )
    gate = evaluate_quote_worthy_evidence(opp)
    assert gate["ok"] is False
    assert any("perishable" in b or "out_of_scope" in b for b in gate["blockers"])


def test_fail_construction_accessibility():
    from m3.research.quote_worthy_gate import evaluate_quote_worthy_evidence

    opp = _opp(
        title="1 LS — Lowman Office Accessibility Upgrades",
        display_title="1 LS — Lowman Office Accessibility Upgrades",
        raw_evidence={
            "dual_pass": _dual(
                lines=[
                    {
                        "description": "CONSTRUCTION: Lowman Office Accessibility Upgrades, BASE",
                        "quantity": "1",
                        "uom": "LS",
                    }
                ]
            ),
            "package_retrieval": {"ok": True, "downloaded_count": 3},
        },
    )
    gate = evaluate_quote_worthy_evidence(opp)
    assert gate["ok"] is False
    assert any("out_of_scope" in b for b in gate["blockers"])


def test_fail_junk_only_line_items():
    from m3.research.quote_worthy_gate import evaluate_quote_worthy_evidence

    opp = _opp(
        title="1 — O2 Carts Trailer Frame",
        display_title="1 — O2 Carts Trailer Frame",
        raw_evidence={
            "dual_pass": _dual(lines=[{"item": "each", "quantity": "60", "uom": "EA"}]),
            "package_retrieval": {"ok": True, "downloaded_count": 10},
        },
    )
    gate = evaluate_quote_worthy_evidence(opp)
    assert gate["ok"] is False
    assert gate["firm_quantities_verified"] is False


def test_fail_archived_status():
    from m3.research.quote_worthy_gate import evaluate_quote_worthy_evidence

    opp = _opp(
        status="archived",
        raw_evidence={
            "dual_pass": _dual(
                lines=[{"description": "SUV", "quantity": "1", "uom": "EA"}]
            ),
            "package_retrieval": {"ok": True, "downloaded_count": 1},
        },
    )
    gate = evaluate_quote_worthy_evidence(opp)
    assert gate["ok"] is False
    assert any("archived" in b for b in gate["blockers"])


def test_unknown_shipping_does_not_block_quote_worthy():
    from m3.research.quote_worthy_gate import evaluate_quote_worthy_evidence

    opp = _opp(
        estimated_value_min=25000.0,
        estimated_value_unknown=False,
        buyer_name="Dept of Defense CONUS",
        raw_evidence={
            "dual_pass": _dual(
                lines=[{"description": "Hydraulic motor", "quantity": "5", "uom": "EA"}],
                fob="unknown",
                freight="unknown",
            ),
            "package_retrieval": {"ok": True, "downloaded_count": 1},
            "value_research": {"amount": 25000.0},
        },
    )
    gate = evaluate_quote_worthy_evidence(opp)
    assert gate["ok"] is True
    assert "shipping_terms_unknown" not in gate["blockers"]
    assert "shipping_terms" in gate["unknowns"]
    assert gate.get("shipping_required_for_quote_worthy") is False


def test_fail_overseas_shipping_destination():
    from m3.research.quote_worthy_gate import evaluate_quote_worthy_evidence

    dual = _dual(
        lines=[{"description": "Gas heater", "quantity": "2", "uom": "EACH"}],
        fob="destination",
        freight="contractor_prices_include_delivery",
    )
    dual["data"]["shipping_delivery"]["destination"] = "US Embassy Ashgabat, Turkmenistan"
    dual["data"]["shipping_delivery"]["evidence"] = "Deliver overseas to Ashgabat"
    opp = _opp(
        estimated_value_min=15626.34,
        estimated_value_unknown=False,
        buyer_name="State, Department Of.us Embassy Ashgabat",
        title="Gas heaters for embassy",
        display_title="2 EACH — Gas heater",
        raw_evidence={
            "dual_pass": dual,
            "package_retrieval": {"ok": True, "downloaded_count": 1},
            "value_research": {"amount": 15626.34},
        },
    )
    gate = evaluate_quote_worthy_evidence(opp)
    assert gate["ok"] is False
    assert any("overseas_shipping" in b for b in gate["blockers"])


def test_fail_overseas_even_when_us_consolidator_zip_present():
    from m3.research.quote_worthy_gate import evaluate_quote_worthy_evidence

    dual = _dual(
        lines=[{"description": "Forensics camera kit", "quantity": "5", "uom": "EA"}],
        fob="destination",
        freight="government",
    )
    dual["data"]["shipping_delivery"]["destination"] = (
        "US VENDORS: 10800 NW 21st Street, Miami, FL 33172. "
        "LOCAL VENDORS: BODEGA INL, Bogota, Colombia."
    )
    opp = _opp(
        estimated_value_min=185997.88,
        estimated_value_unknown=False,
        buyer_name="american Embassy Bogota - NAS",
        title="Hardware FOR Forensics Photography Labs Bogota",
        display_title="Hardware FOR Forensics Photography Labs Bogota",
        raw_evidence={
            "dual_pass": dual,
            "package_retrieval": {"ok": True, "downloaded_count": 2},
            "value_research": {"amount": 185997.88},
        },
    )
    gate = evaluate_quote_worthy_evidence(opp)
    assert gate["ok"] is False
    assert any("overseas_shipping" in b for b in gate["blockers"])


def test_fail_weak_quantity_string_only():
    """Prior bug: opp.quantity='130' with no usable dual lines still passed."""
    from m3.research.quote_worthy_gate import evaluate_quote_worthy_evidence

    opp = _opp(
        quantity="130",
        raw_evidence={
            "dual_pass": {
                "complete": True,
                "data": {
                    "line_items": [
                        {"description": "Free Trade Agreement country end products", "quantity": None}
                    ],
                    "award_basis": {"type": "per_line_item", "evidence": "x"},
                    "shipping_delivery": {"fob": "destination", "freight_paid_by": "government"},
                },
            },
            "package_retrieval": {"ok": True, "downloaded_count": 1},
        },
    )
    gate = evaluate_quote_worthy_evidence(opp)
    assert gate["ok"] is False
    assert gate["firm_quantities_verified"] is False
