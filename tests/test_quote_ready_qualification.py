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


def test_sealing_cmpd_title_abbreviation_is_chemical():
    opp = _opp(
        title="SEALING CMPD",
        set_aside="SMALL BUSINESS SET-ASIDE",
        raw_evidence={"doc_capture": {"extracted_text": "NSN SEALING CMPD"}},
    )
    q = evaluate_quote_ready_qualification(opp)
    assert any(x["code"] == "chemical_commodity" for x in q["nogo"])


def test_goo_gone_is_chemical():
    opp = _opp(
        title="GOO GONE",
        set_aside="SMALL BUSINESS SET-ASIDE",
        raw_evidence={"doc_capture": {"extracted_text": "GOO GONE adhesive remover"}},
    )
    q = evaluate_quote_ready_qualification(opp)
    assert any(x["code"] == "chemical_commodity" for x in q["nogo"])


def test_pr16378658_sf18_is_not_set_aside_nogo():
    """SAM/SF-18: THIS RFQ _ IS x IS NOT A SMALL BUSINESS SET-ASIDE → not Quote Ready."""
    opp = _opp(
        solicitation_number="PR16378658",
        title="Residential Critical Equipment Spare Parts",
        set_aside="SMALL BUSINESS SET-ASIDE",  # sticky wrong label from keyword
        raw_evidence={
            "doc_capture": {
                "extracted_text": (
                    "STANDARD FORM 18. THIS RFQ _ IS x IS NOT A SMALL BUSINESS SET-ASIDE. "
                    "Furnish the following spare parts."
                )
            }
        },
    )
    q = evaluate_quote_ready_qualification(opp)
    assert any(x["code"] == "unrestricted_competition" for x in q["nogo"])
    assert q["ok"] is False


def test_n322_unrestricted_checkbox_not_wosb_form_title():
    """SF-1449 WOSB form title + block 10 unrestricted Yes / WOSB Off → unrestricted."""
    opp = _opp(
        solicitation_number="N3220527Q7065",
        title="Commercial products",
        set_aside="WOSB",
        raw_evidence={
            "doc_capture": {
                "extracted_text": (
                    "WOMEN-OWNED SMALL BUSINESS (WOSB) SOLICITATION/CONTRACT/ORDER "
                    "FOR COMMERCIAL PRODUCTS AND COMMERCIAL SERVICES. "
                    "--- PDF_FORM_FIELDS ---\n"
                    "10unrestrictedcheckbox: Yes\n"
                    "10smallbusinesscheckbox: Off\n"
                    "10wosbcheckbox: Off\n"
                    "52.219-1 Small Business Program Representations."
                )
            }
        },
    )
    q = evaluate_quote_ready_qualification(opp)
    assert any(x["code"] == "unrestricted_competition" for x in q["nogo"])
    assert not any(x["code"] == "set_aside_ineligible" and "wosb" in str(x.get("detail", "")).lower() for x in q["nogo"])


def test_off_checkbox_alone_is_not_unrestricted():
    """WOSB Off on a total SB set-aside must not invent unrestricted."""
    from m3.research.extract_fields import extract_set_aside_decision

    decision = extract_set_aside_decision(
        "10smallbusinesscheckbox: Yes\n10wosbcheckbox: Off\nTHIS ACQUISITION IS SET ASIDE FOR SMALL BUSINESS"
    )
    assert decision.get("status") != "unrestricted"
    assert "small business" in str(decision.get("set_aside") or "").lower() or decision.get("status") in {
        "program",
        "small_business",
    }


def test_legitimate_product_sb_set_aside_not_false_reject(monkeypatch):
    monkeypatch.setenv("M3_SET_ASIDE_ELIGIBILITY", "small_business")
    from m3.config import get_settings

    if hasattr(get_settings, "cache_clear"):
        get_settings.cache_clear()
    opp = _opp(
        title="200 EA — Stainless Steel Hex Bolts ASTM A193",
        set_aside="SMALL BUSINESS SET-ASIDE",
        raw_evidence={
            "doc_capture": {
                "extracted_text": (
                    "THIS RFQ x IS _ IS NOT A SMALL BUSINESS SET-ASIDE. "
                    "Firm quantity 200 each stainless steel hex bolts. "
                    "FOB destination. Commercial items; no specialized testing."
                )
            },
            "dual_pass": {
                "line_items": [{"quantity": 200, "uom": "EA", "description": "Hex Bolts ASTM A193"}],
                "award_basis": {"type": "per_line_item"},
            },
        },
    )
    q = evaluate_quote_ready_qualification(opp)
    assert q["nogo"] == []
    assert q["holds"] == []
    assert q["ok"] is True


def test_missing_set_aside_evidence_is_not_pass():
    opp = _opp(
        title="Widgets",
        set_aside=None,
        raw_evidence={"doc_capture": {"extracted_text": "Buy 10 widgets FOB origin."}},
    )
    q = evaluate_quote_ready_qualification(opp)
    assert any(x["code"] == "set_aside_ineligible" for x in q["nogo"])
    assert q["ok"] is False


def test_openai_every_page_incomplete_without_full_coverage():
    opp = _opp(
        title="Widgets",
        set_aside="SMALL BUSINESS SET-ASIDE",
        raw_evidence={
            "dual_pass": {
                "coverage": {
                    "pages_total": 40,
                    "pages_analyzed": 12,
                    "pages_independent_review": 12,
                    "pass1_complete": False,
                    "pass2_complete": False,
                    "complete_document_review": False,
                },
                "critical_requirements": {"licensing": []},
            }
        },
    )
    from m3.research.research_checklist import sync_checklist_from_evidence

    cl = sync_checklist_from_evidence(opp)
    item = (cl.get("items") or {}).get("openai_every_page") or {}
    assert item.get("status") != "Verified"
    lic = (cl.get("items") or {}).get("licensing") or {}
    assert lic.get("status") != "Not Applicable"
