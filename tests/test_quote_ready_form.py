"""Quote Ready Contracts — in-app Samantha quote form with shipping."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from m3.research.quote_ready import (
    build_quote_package,
    is_quote_ready,
    mark_quote_ready,
    product_title,
    submit_supplier_quote,
)
from m3.research.workflow import STAGE_READY_FOR_FINANCING, STAGE_READY_FOR_QUOTE


class _FakeDB:
    def __init__(self):
        self.added = []

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()


def test_product_title_and_quote_ready_flag():
    opp = SimpleNamespace(
        title="16--PARTS KIT,GEARBOX",
        display_title=None,
        status="saved",
        readiness_stage="",
        raw_evidence={},
    )
    assert "PARTS KIT" in product_title(opp) or "GEARBOX" in product_title(opp)
    assert is_quote_ready(opp) is False
    mark_quote_ready(opp, reason="test")
    assert is_quote_ready(opp) is True
    assert opp.raw_evidence.get("quote_ready") is True
    assert (opp.raw_evidence.get("workflow") or {}).get("stage") == STAGE_READY_FOR_QUOTE


def test_build_package_includes_shipping_sections():
    opp = SimpleNamespace(
        id=uuid4(),
        title="Samsung Video Wall Monitors",
        display_title="Samsung Video Wall Monitors",
        solicitation_number="1333MJ27Q0012",
        deadline_at=None,
        status="saved",
        readiness_stage="",
        raw_evidence={
            "quote_ready": True,
            "dual_pass": {
                "line_items": [
                    {"description": "Samsung VH55HX-E", "quantity": 9, "uom": "EA"}
                ],
                "shipping_delivery": {
                    "places": "325 Broadway, Boulder CO 80305",
                    "fob": "destination",
                    "summary": "FOB destination within 60 days",
                },
            },
            "supplier_research": {
                "candidates": [
                    {"name": "TD SYNNEX", "email": "Samsung3@tdsynnex.com"},
                ]
            },
        },
    )
    pkg = build_quote_package(opp)
    assert pkg["product"] == "Samsung Video Wall Monitors"
    assert "1333MJ27Q0012" in pkg["rfq_line"]
    assert "Boulder" in pkg["ship_to"]
    assert pkg["suppliers_to_call"][0]["name"] == "TD SYNNEX"
    assert "9" in pkg["exact_requirement"][0]


def test_submit_shipping_moves_to_financing_without_profit_gate():
    oid = uuid4()
    opp = SimpleNamespace(
        id=oid,
        title="Samsung Video Wall Monitors",
        display_title="Samsung Video Wall Monitors",
        solicitation_number="1333MJ27Q0012",
        deadline_at=None,
        status="saved",
        readiness_stage="quote_worthy",
        raw_evidence={
            "quote_ready": True,
            "value_research": {"amount": 50000},
            "workflow": {"stage": STAGE_READY_FOR_QUOTE},
        },
    )
    db = _FakeDB()
    # Missing freight → not financing yet
    r1 = submit_supplier_quote(
        db,
        opp,
        {
            "supplier_name": "TD SYNNEX",
            "extended_product_total": "40000",
        },
        actor_id=uuid4(),
    )
    assert r1["ok"] is True
    assert r1["stage"] != STAGE_READY_FOR_FINANCING

    # Thin / negative margin still goes to underwriting — owner decides
    # Lead time required for firm quote (delivery check).
    opp2 = SimpleNamespace(
        id=uuid4(),
        title="Samsung Video Wall Monitors",
        display_title="Samsung Video Wall Monitors",
        solicitation_number="1333MJ27Q0012",
        deadline_at=None,
        status="saved",
        readiness_stage="quote_worthy",
        raw_evidence={
            "quote_ready": True,
            "value_research": {"amount": 42000},
            "workflow": {"stage": STAGE_READY_FOR_QUOTE},
        },
    )
    db2 = _FakeDB()
    r_missing_lead = submit_supplier_quote(
        db2,
        opp2,
        {
            "supplier_name": "TD SYNNEX",
            "extended_product_total": "41000",
            "freight_cost": "1500",
            "freight_terms": "FOB destination",
        },
        actor_id=uuid4(),
    )
    assert r_missing_lead["ok"] is True
    assert r_missing_lead["firm"] is False
    assert r_missing_lead["lead_time_recorded"] is False

    r2 = submit_supplier_quote(
        db2,
        opp2,
        {
            "supplier_name": "TD SYNNEX",
            "extended_product_total": "41000",
            "freight_cost": "1500",
            "freight_terms": "FOB destination",
            "shipping_method": "LTL",
            "lead_time": "14 days",
            "payment_terms": "Net 30",
            "lender_can_pay_supplier": "yes",
        },
        actor_id=uuid4(),
    )
    assert r2["ok"] is True
    assert r2["shipping_accounted"] is True
    assert r2["lead_time_recorded"] is True
    assert r2["owner_reviews_all_quotes"] is True
    assert r2["passed_margin_gate"] is False
    assert r2["stage"] == STAGE_READY_FOR_FINANCING
    assert (opp2.raw_evidence.get("supplier_quotes") or {}).get("received") is True
    assert r2["quote_count"] >= 2
