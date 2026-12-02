"""Offline tests for federal expansion phases 2–8 foundations."""

from pathlib import Path

from m3.ops.bid_packages import build_checklist
from m3.ops.pricing import evaluate_bid_economics
from m3.research.dla_discovery import run_dla_public_discovery
from m3.research.dual_discovery import contract_first_normalize
from m3.research.historical_intelligence import research_historical_for_item
from m3.research.nextbid_value_audit import run_offline_value_audit
from m3.research.openai_tools import assert_tool_allowed, tool_registry
from m3.web.display import opportunity_jurisdiction


FIXTURE = Path(__file__).parent / "fixtures" / "dla_rfq_index_sample.txt"


def test_dla_discovery_fixture_path_offline(monkeypatch):
    monkeypatch.setattr(
        "m3.research.free_source_step_pipeline.continue_free_source_steps_after_list",
        lambda items, **kwargs: {
            "kept_count": len(items),
            "trashed_count": 0,
            "steps": ["fixture"],
            "kept": items,
            "trashed_sample": [],
        },
    )
    result = run_dla_public_discovery(fixture_path=FIXTURE, read_docs=False, max_workers=1)
    assert result.get("source_key") == "dla_dibbs_public_rfq"
    assert result.get("ok") is True
    assert int(result.get("notices_seen") or 0) >= 1
    assert int(result.get("kept_count") or 0) >= 1


def test_dla_jurisdiction_federal():
    assert opportunity_jurisdiction("dla_dibbs_public_rfq") == "federal"


def test_historical_fixture_awards_not_bid_ready():
    item = {"title": "COMPRESSOR AIR", "nsn": "4730-01-234-5678"}
    result = research_historical_for_item(
        item,
        fixture_awards=[
            {
                "Award Amount": 100000,
                "unit_price": None,
                "pricing_type": "total_contract_award_amount",
                "relevance": "MARKET_CONTEXT_ONLY",
                "Description": "compressor",
            }
        ],
    )
    assert result["ok"] is True
    assert result["supports_bid_ready_pricing"] is False
    assert result["supports_quote_worthy_outreach"] is True


def test_contract_first_provenance():
    item = contract_first_normalize({"title": "Widgets", "external_key": "x:1"})
    assert item["evidence"]["discovery_mode"] == "contract_first"


def test_openai_tool_registry_and_web_search_gate():
    reg = tool_registry()
    assert len(reg["tools"]) >= 8
    assert "automated_bid_submission" in reg["prohibited_actions"]
    assert assert_tool_allowed("pricing_engine")["ok"] is True
    assert assert_tool_allowed("document_analysis", paid_web_search=True)["ok"] is False


def test_bid_checklist_never_auto_submit():
    cl = build_checklist(
        solicitation_complete=True,
        eligibility_verified=True,
        firm_quote=True,
        availability=True,
        delivery=True,
        economics_ok=True,
        financing_confirmed=False,
        pre_award_financing_qualified=True,
        owner_reviewed_binding_award_risk=True,
        compliance_complete=True,
        docs_complete=True,
        company_profile_ok=True,
        amendment_acks=True,
        signatures_required=["owner"],
        form_fill_reliable=True,
    )
    assert cl["auto_submit_prohibited"] is True
    assert "required_signatures" in cl["missing"]
    assert "post_award_financing_confirmation" not in cl["hard_missing"]
    assert cl["completeness_label"] == "needs_manual_completion"


def test_financing_scenario_includes_canonical_economics():
    from m3.ops.financing import calculate_scenario

    calc = calculate_scenario(
        contract_revenue=500_000,
        product_cost=390_000,
        freight=10_000,
        financing_cost=5_000,
    )
    assert "canonical_economics" in calc
    assert calc["canonical_economics"]["calculation_authority"] == "m3.ops.pricing"


def test_nextbid_value_audit_zero_metered():
    report = run_offline_value_audit()
    assert report["ok"] is True
    assert report["metered_calls_used"] == 0
    assert report["do_not_auto_unlock"] is True
    assert report["do_not_auto_cancel_subscription"] is True


def test_pricing_after_financing_floor():
    # Revenue 500k, cost 400k, fees 100k → profit 0 → not above floor
    result = evaluate_bid_economics(
        proposed_bid_value=500_000,
        product_cost=400_000,
        financing_fees=100_000,
        owner_cash_required=0,
    )
    assert result["after_financing_profit_ok"] is False
