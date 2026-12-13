"""Quote-worthy qualification is not research-completeness."""

from types import SimpleNamespace

from m3.research.quote_ready import is_quote_ready, mark_quote_ready
from m3.research.quote_ready_qualification import evaluate_quote_ready_qualification
from m3.research.research_checklist import completion_audit
from m3.research.workflow import STAGE_READY_FOR_QUOTE


def _opp(**kwargs):
    raw = kwargs.pop("raw_evidence", {})
    return SimpleNamespace(
        id="00000000-0000-0000-0000-000000000077",
        title=kwargs.get("title", "Widgets"),
        display_title=kwargs.get("display_title", kwargs.get("title", "Widgets")),
        solicitation_number=kwargs.get("solicitation_number", "X"),
        set_aside=kwargs.get("set_aside"),
        status="saved",
        requirement_class="product_supply",
        raw_evidence=raw,
    )


def test_sealant_idiq_is_nogo():
    opp = _opp(
        title="50 Each — Sealing Compound PR-1664D",
        set_aside="full and open",
        raw_evidence={
            "what_they_want": "Sealing Compounds",
            "doc_capture": {
                "extracted_text": (
                    "PPG Aerospace sealing compounds PR-1664D. This is an IDIQ. "
                    "The guaranteed minimum is $400. Estimated quantities are not guaranteed purchases."
                )
            },
            "dual_pass": {
                "line_items": [{"quantity": 50, "description": "Sealing Compound PR-1664D"}],
                "award_basis": {"type": "per_line_item"},
            },
        },
    )
    q = evaluate_quote_ready_qualification(opp)
    codes = {x["code"] for x in q["nogo"]}
    assert "chemical_commodity" in codes
    assert "idiq_not_pursued" in codes
    assert q["ok"] is False
    mark_quote_ready(opp, reason="test")
    assert is_quote_ready(opp) is False


def test_construction_lump_sum_not_steel_beam_buy():
    opp = _opp(
        title="10 — Steel Beam + General Construction",
        raw_evidence={
            "what_they_want": "ED Suicide Risk Mitigation Fence",
            "doc_capture": {
                "extracted_text": (
                    "Department of Veterans Affairs OFFICE OF CONSTRUCTION AND FACILITIES MANAGEMENT. "
                    "Performance & Payment Bonds must remain effective throughout the construction period."
                )
            },
            "dual_pass": {
                "line_items": [
                    {"quantity": 10, "description": "Steel Beam"},
                    {"quantity": 1, "uom": "lump sum", "description": "General Construction"},
                ]
            },
        },
    )
    q = evaluate_quote_ready_qualification(opp)
    assert any(x["code"] == "construction_not_product" for x in q["nogo"])
    assert q["ok"] is False


def test_mandatory_similar_contracts_nogo():
    opp = _opp(
        title="200 EA — Martingale Collar",
        set_aside="full and open",
        raw_evidence={
            "doc_capture": {
                "extracted_text": (
                    "Offeror must have completed at least three similar contracts exceeding $50,000 each."
                )
            }
        },
    )
    q = evaluate_quote_ready_qualification(opp)
    assert any(x["code"] == "mandatory_past_performance" for x in q["nogo"])


def test_experience_in_three_similar_contracts_nogo():
    opp = _opp(
        title="K9 gear",
        raw_evidence={
            "doc_capture": {
                "extracted_text": (
                    "vendors must also demonstrate experience in at least three (3) contracts "
                    "of similar or superior characteristics to those of this project, with a "
                    "value greater than USD $50,000 each."
                )
            }
        },
    )
    q = evaluate_quote_ready_qualification(opp)
    assert any(x["code"] == "mandatory_past_performance" for x in q["nogo"])


def test_repair_service_not_repair_kit():
    repair = _opp(
        title="FEEDER,AMMUNITION,M",
        raw_evidence={
            "doc_capture": {
                "extracted_text": (
                    "FMS REPAIR This solicitation. Only a firm-fixed price (FFP) for the REPAIR "
                    "of the subject item(s) will be accepted."
                )
            }
        },
    )
    kit = _opp(
        title="Shower mixer cartridge ACORN Valve Repair Kit",
        set_aside="SMALL BUSINESS SET-ASIDE",
        raw_evidence={"doc_capture": {"extracted_text": "Valve Repair Kit compatible with SV16 Series."}},
    )
    rq = evaluate_quote_ready_qualification(repair)
    assert any(x["code"] == "repair_services" for x in rq["nogo"])
    kq = evaluate_quote_ready_qualification(kit)
    assert not any(x["code"] == "repair_services" for x in kq["nogo"])


def test_first_article_and_jcp_are_hold():
    opp = _opp(
        title="1 Lot — First Article Testing",
        set_aside="SMALL BUSINESS SET-ASIDE",
        raw_evidence={
            "doc_capture": {
                "extracted_text": (
                    "First Article Testing is mandatory. To be eligible to gain access to this "
                    "export controlled TDP, an offeror must have a current DD 2345."
                )
            },
            "dual_pass": {
                "critical_requirements": {
                    "first_article": [{"text": "FAR 52.209-3 first article approval", "mandatory": True}],
                    "registration_certification": [{"text": "current DD 2345", "mandatory": True}],
                }
            },
        },
    )
    q = evaluate_quote_ready_qualification(opp)
    codes = {x["code"] for x in q["holds"]}
    assert "specialized_inspection_hold" in codes or "first_article_hold" in codes
    assert "export_controlled_jcp" in codes
    assert q["ok"] is False
    assert q["nogo"] == [] or "repair_services" not in {x["code"] for x in q["nogo"]}


def test_wosb_blocked_when_only_small_business_configured(monkeypatch):
    monkeypatch.setenv("M3_SET_ASIDE_ELIGIBILITY", "small_business")
    from m3.config import get_settings

    get_settings.cache_clear() if hasattr(get_settings, "cache_clear") else None
    opp = _opp(
        title="Emerson actuator",
        set_aside="WOMEN-OWNED",
        raw_evidence={"doc_capture": {"extracted_text": "1 Each stainless steel electro-mech actuator."}},
    )
    q = evaluate_quote_ready_qualification(opp)
    assert any(x["code"] == "set_aside_ineligible" for x in q["nogo"])


def test_completion_audit_does_not_go_on_construction():
    opp = _opp(
        title="Steel Beam fence construction",
        raw_evidence={
            "doc_capture": {"extracted_text": "throughout the construction period"},
            "dual_pass": {
                "review_complete": True,
                "complete": True,
                "coverage": {"complete_document_review": True, "pages_analyzed": 12},
                "line_items": [{"description": "General Construction", "uom": "lump sum", "quantity": 1}],
            },
        },
    )
    audit = completion_audit(opp, persist=False)
    assert audit["ok"] is False
    assert any(str(b).startswith("qualification:") for b in (audit.get("blockers") or []))


def test_far_clause_menu_is_not_idiq():
    opp = _opp(
        title="Lochinvar gas heater spare parts",
        set_aside="SMALL BUSINESS SET-ASIDE",
        raw_evidence={
            "doc_capture": {
                "extracted_text": (
                    "(8) 52.204-15, Service Contract Reporting Requirements for "
                    "Indefinite-Delivery Contracts (Oct 2016). X (9) 52.204-27. "
                    "10A. MODIFICATION OF CONTRACT/ORDER NUMBER 10B. DATED BPA NO. 1."
                )
            }
        },
    )
    q = evaluate_quote_ready_qualification(opp)
    assert not any(x["code"] == "idiq_not_pursued" for x in q["nogo"])


def test_sticky_quote_ready_cleared_by_qualification():
    opp = _opp(
        title="Sealing Compound PR-1664D",
        raw_evidence={
            "quote_ready": True,
            "workflow": {"stage": STAGE_READY_FOR_QUOTE},
            "doc_capture": {"extracted_text": "aerospace sealant PR-1664D IDIQ guaranteed minimum $400"},
        },
    )
    assert is_quote_ready(opp) is False
