"""In-app funnel self-repair: historical identity + repair lane wiring (offline)."""

import pytest

from m3.models import Opportunity
from m3.research import parallel_lanes
from m3.research.auto_pipeline import _step_historical


def test_historical_search_uses_line_item_nsn(monkeypatch):
    captured: dict = {}

    def fake_research(item, **_kw):
        captured.update(item)
        raise RuntimeError("captured")

    monkeypatch.setattr(
        "m3.research.historical_intelligence.research_historical_for_item", fake_research
    )
    opp = Opportunity(
        title="F-16 Monitor, Waveform",
        raw_evidence={
            "dual_pass": {
                "line_items": [
                    {"nsn": None, "description": "CDRL"},
                    {"nsn": "6625-01-399-6871", "quantity": "4", "manufacturer": "BAE"},
                ]
            }
        },
    )
    with pytest.raises(RuntimeError, match="captured"):
        _step_historical(opp)
    assert captured["nsn"] == "6625-01-399-6871"
    assert captured["manufacturer"] == "BAE"


def test_worth_entered_at_only_moves_on_transition(monkeypatch):
    from m3.research import auto_pipeline as ap

    verdict = {"worth_reviewing": True, "blockers": [], "value_amount": 50000, "value_class": "supported"}
    monkeypatch.setattr(ap, "evaluate_worth_reviewing", lambda _o: dict(verdict))
    monkeypatch.setattr(ap, "evaluate_commercial_promise", lambda _o: {"promising": True})
    opp = Opportunity(
        title="Widgets",
        raw_evidence={"value_research": {"amount": 50000, "class": "supported", "source": "buyer_published"}},
    )
    ap.apply_worth_reviewing_flag(opp)
    first = opp.raw_evidence["worth_entered_at"]
    ap.apply_worth_reviewing_flag(opp)
    assert opp.raw_evidence["worth_entered_at"] == first
    assert [h["event"] for h in opp.raw_evidence["worth_history"]] == ["entered"]

    verdict.update(worth_reviewing=False, blockers=["value_unproven_above_worth_floor"])
    ap.apply_worth_reviewing_flag(opp)
    assert "worth_entered_at" not in opp.raw_evidence
    assert opp.raw_evidence["worth_history"][-1]["event"] == "left"


def test_worth_entered_display_marks_recent_as_new():
    from datetime import datetime, timedelta, timezone

    from m3.web.display import worth_entered_display

    recent = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    label, is_new = worth_entered_display(recent)
    assert label and label.endswith("CT") and is_new
    _, old_new = worth_entered_display("2026-12-07T02:03:21+00:00")
    assert old_new is False
    assert worth_entered_display(None) == (None, False)


def test_overhaul_kit_is_a_product_not_a_service():
    from m3.research.auto_pipeline import _NOT_BIDDABLE_PRODUCT_RE

    assert not _NOT_BIDDABLE_PRODUCT_RE.search("Warping Capstan Overhaul KIT")
    assert _NOT_BIDDABLE_PRODUCT_RE.search("Engine overhaul and repair")


def test_web_list_price_prices_matching_line_only():
    from m3.research.auto_pipeline import _line_item_value_estimates

    opp = Opportunity(
        title="Security Equipment",
        raw_evidence={
            "dual_pass": {
                "complete": True,
                "line_items": [
                    {"description": "Evolv Express Dual Lane", "quantity": "5"},
                    {"description": "Handheld Metal Detectors", "quantity": "10"},
                    {"description": "Metal Detectors Training", "quantity": "1"},
                ],
            },
            "web_list_prices": {
                "matches": [
                    {
                        "description": "Handheld Metal Detectors",
                        "published_price": 250.0,
                        "source_url": "https://example.com/wand",
                        "price_basis": "web_list_price_equivalent",
                    }
                ]
            },
        },
    )
    est = {e["description"]: e for e in _line_item_value_estimates(opp, None)}
    assert est["Handheld Metal Detectors"]["line_total"] == 2500.0
    assert est["Handheld Metal Detectors"]["price_source"].startswith("catalog_published_price")
    assert est["Evolv Express Dual Lane"]["line_total"] is None
    assert est["Metal Detectors Training"]["line_total"] is None


def test_standalone_biddable_product_rule():
    from m3.research.auto_pipeline import _standalone_biddable_blocker

    ups = Opportunity(
        title="The Replacement of 5 UPS Battery Systems and Chargers",
        raw_evidence={"dual_pass": {
            "award_basis": {"type": "all_or_none"},
            "line_items": [{"description": "Switchgear UPS battery system 1", "quantity": "24"}],
        }},
    )
    assert _standalone_biddable_blocker(ups) == "no_standalone_biddable_product:all_or_none_with_service"

    traps = Opportunity(
        title="Big Pig Traps",
        raw_evidence={"dual_pass": {
            "award_basis": {"type": "all_or_none"},
            "line_items": [{"description": "Big Pig Traps", "quantity": "30"}, {"description": "Shipping", "quantity": "1"}],
        }},
    )
    assert _standalone_biddable_blocker(traps) is None

    vr_lines = [
        {"description": "VirTra V-300 4K - ProTruss", "quantity": "1"},
        {"description": "VirTra V-300 Installation/Training", "quantity": "1"},
        {"description": "Annual Service Plan", "quantity": "1"},
    ]
    vr = Opportunity(
        title="VR Training",
        raw_evidence={"dual_pass": {"award_basis": {"type": "per_line_item"}, "line_items": vr_lines}},
    )
    assert _standalone_biddable_blocker(vr) == "no_standalone_biddable_product:no_product_line_over_10k"
    vr.raw_evidence["web_list_prices"] = {"matches": [{
        "description": "VirTra V-300 4K - ProTruss", "published_price": 120000.0,
        "source_url": "https://example.com/v300", "price_basis": "web_list_price_exact",
    }]}
    assert _standalone_biddable_blocker(vr) is None

    services_only = Opportunity(
        title="Simulator support",
        raw_evidence={"dual_pass": {"award_basis": {"type": "per_line_item"},
                                    "line_items": [{"description": "Annual Service Plan", "quantity": "1"}]}},
    )
    assert _standalone_biddable_blocker(services_only) == "no_standalone_biddable_product:all_lines_service"


def test_sheet_duplicates_keep_distinct_solicitations_and_amendments():
    from m3.research.sam_sheet import _is_removed, dedupe_items, is_amendment_of

    items = [
        {"external_key": "sam:a", "notice_id": "a", "title": "53--GASKET", "solicitation_number": "SPE1", "posted_at": "2026-12-01"},
        {"external_key": "sam:b", "notice_id": "b", "title": "53--GASKET", "solicitation_number": "SPE2", "posted_at": "2026-12-01"},
        {"external_key": "sam:c", "notice_id": "c", "title": "53--GASKET", "solicitation_number": "SPE1", "posted_at": "2026-12-05"},
    ]
    kept, removed = dedupe_items(items)
    assert removed == 1
    assert {(k["solicitation_number"], k["notice_id"]) for k in kept} == {("SPE1", "c"), ("SPE2", "b")}

    from datetime import datetime

    prior = Opportunity(title="Big Pig Traps", solicitation_number="124PSA27Q0069",
                        posted_at=datetime(2026, 12, 1))
    repeat = {"title": "Big Pig Traps", "posted_at": "2026-12-01"}
    newer = {"title": "Big Pig Traps", "posted_at": "2026-12-08"}
    amended = {"title": "Big Pig Traps - Amendment 0001", "posted_at": "2026-12-01"}
    assert not is_amendment_of(repeat, prior)
    assert is_amendment_of(newer, prior)
    assert is_amendment_of(amended, prior)

    eliminated = Opportunity(status="saved", raw_evidence={"funnel_eliminated": True})
    dup = Opportunity(status="archived", notes="SCRAPPED:exact_title_duplicate", raw_evidence={})
    expired = Opportunity(status="archived", raw_evidence={"archived_reason": "past_deadline_hide"})
    assert _is_removed(eliminated) and not _is_removed(dup) and not _is_removed(expired)


def test_five_day_lead_window_scraps_close_deadlines(monkeypatch):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    from m3.research.free_source_step_pipeline import past_deadline_scrap_reason

    monkeypatch.delenv("M3_MIN_LEAD_DAYS", raising=False)
    denver = ZoneInfo("America/Denver")
    now = datetime(2026, 12, 12, 23, 0, tzinfo=denver).astimezone(timezone.utc)
    assert past_deadline_scrap_reason(
        {"deadline_at": "2026-12-11T18:00:00-07:00"}, now=now
    ).startswith("past_deadline")
    assert past_deadline_scrap_reason(
        {"deadline_at": "2026-12-15T12:00:00-07:00"}, now=now
    ).startswith("closes_within_5_days")
    # Owner example: discovered Dec 12, closes Dec 17 → pass (5 calendar days).
    assert (
        past_deadline_scrap_reason(
            {"deadline_at": "2026-12-17T09:00:00-07:00"}, now=now
        )
        is None
    )
    assert past_deadline_scrap_reason({}) is None


def test_amendment_alert_flags_worth_row_once():
    from datetime import datetime

    from m3.research.sam_sheet import flag_amendment_alert

    o = Opportunity(title="Big Pig Traps", solicitation_number="124PSA27Q0069", status="saved",
                    deadline_at=datetime(2026, 12, 20), raw_evidence={"worth_reviewing_commercial": True})
    item = {"external_key": "sam:new", "posted_at": "2026-12-08", "deadline_at": "2026-12-27"}
    assert flag_amendment_alert(o, item)
    w = o.raw_evidence["listing_change_watch"]
    assert w["change_unresolved"] and w["last_change_reasons"] == ["amendment_posted", "deadline_changed"]
    assert o.raw_evidence["needs_owner_review"]
    assert not flag_amendment_alert(o, item)


def test_web_price_acceptance_rejects_mirrors_and_mismatched_quotes():
    from m3.research.auto_pipeline import _accept_web_price_items

    lines = [{"description": "Big Pig Traps", "quantity": "30"}, {"description": "Valve stem fastener", "quantity": "2"},
             {"description": "Tire machine", "quantity": "1"}]
    parsed = {"items": [
        {"line": 0, "unit_price": 5695.0, "source_url": "https://bigpigtrap.com/collections/big-pig-traps",
         "product_match": "exact", "evidence": "Panel Trap w/HogEye Camera From $5,695.00 USD"},
        {"line": 1, "unit_price": 8600.0, "source_url": "https://sam.directory/opportunities/48-retainer",
         "product_match": "exact", "evidence": "Last paid $8,600.00 Jun 17, 2021"},
        {"line": 2, "unit_price": 9535.0, "source_url": "https://www.autozonepro.com/catalog.pdf#page=3",
         "product_match": "exact", "evidence": "HOFEEWB765AP $6,539.99"},
    ]}
    got = _accept_web_price_items(parsed, lines, None)
    assert [m["description"] for m in got] == ["Big Pig Traps"]
    guess = {"items": [{"line": 0, "unit_price": 5000.0, "source_url": "https://shop.example/m",
                        "product_match": "exact", "evidence": "Based on typical monitors (~$5,000-$10,000 each)"}]}
    assert _accept_web_price_items(guess, lines, None) == []
    assert _accept_web_price_items(parsed, lines, {"https://other.example/x"}) == []
    assert len(_accept_web_price_items(parsed, lines, {"https://bigpigtrap.com/collections/big-pig-traps?x=1"})) == 1


def test_web_price_searches_products_not_solicitations():
    from types import SimpleNamespace

    from m3.research.auto_pipeline import _accept_web_price_items, _web_price_lines, _web_price_prompt

    raw = {"dual_pass": {"line_items": [
        {"description": "each", "quantity": "4"},
        {"description": "Miller XMT 350 Welder", "quantity": "20", "mpn": "907161"},
        {"description": "Miller XMT 350 Welder", "quantity": "20", "mpn": "907161"},
        {"description": "Shipping and Handling", "quantity": "1"},
        {"description": "Option Quantity Welders", "quantity": "5"},
    ]}}
    lines = _web_price_lines(raw)
    assert [li["description"] for li in lines] == ["Miller XMT 350 Welder"]
    prompt = _web_price_prompt(SimpleNamespace(title="Combined Synopsis W912CH27RA053"), lines)
    assert "W912CH27RA053" not in prompt and "907161" in prompt
    mirror = {"items": [{"line": 0, "unit_price": 6500.0, "source_url": "https://samclerk.com/opportunity/x",
                         "product_match": "exact", "evidence": "$6,500"}]}
    assert _accept_web_price_items(mirror, lines, None) == []


def test_web_price_exact_needs_the_line_part_number():
    from m3.research.auto_pipeline import _accept_web_price_items, _web_price_lines

    lines = [{"description": "VirTra V-300 4K - ProTruss", "mpn": "2000307"},
             {"description": "VirTra V-300 Installation/Training", "mpn": "8000300"}]
    url = "https://d3n9y02raazwpg.cloudfront.net/pcbgov/list.pdf#page=49"
    parsed = {"items": [
        {"line": 0, "unit_price": 160292.53, "source_url": url, "product_match": "exact",
         "evidence": "VirTra V-300 (w/ 1-year warranty) 1300000 V-300LE-1 $160,292.53"},
        {"line": 1, "unit_price": 7643.13, "source_url": url, "product_match": "exact",
         "evidence": "VirTra V-300 Installation/Training 8000300 V-300-INSTL $7,643.13"},
    ]}
    got = _accept_web_price_items(parsed, lines, None)
    assert [m["price_basis"] for m in got] == ["web_list_price_equivalent", "web_list_price_exact"]
    addr = {"dual_pass": {"line_items": [{"description": "000000 Delivery Address: Federal Bureau of Prisons MSTC Aurora"}]}}
    assert _web_price_lines(addr) == []


def test_overhaul_parts_kits_are_products_but_overhaul_work_is_not():
    from m3.research.auto_pipeline import service_shape_hit

    assert not service_shape_hit("PARTS KIT,VALVE,OVERHAUL; NSN: 1660-00-442-2007")
    assert not service_shape_hit("ANT Mobile Marine Diesel Engine Overhaul Parts Hull #643502")
    assert service_shape_hit("USNS JOHN LEWIS (T-AO 205) Regular Overhaul/Dry-Docking Availability")
    assert service_shape_hit("F117-PW-100 Engine Overhaul and SCM")
    assert service_shape_hit("Part Kit, Overhaul - support services")
    assert service_shape_hit("USSOCOM Open Call for the Program Manager Family of Special Operations Vehicles Rodeo 2027")


def test_historical_review_verdicts_only_reject_or_quote_quantities():
    from m3.research.auto_pipeline import (
        _award_verified_unit_source,
        apply_historical_verdicts,
        historical_review_pending,
    )

    priced = {"award_id": "A1", "source": "usaspending", "unit_price": 24260.0, "total_award_value": 509460.0, "quantity": 21,
              "quantity_source": "usaspending_award_detail_description", "relevance": "QUALIFIED_COMPARABLE",
              "description": "21 EA F-16 POWER SUPPLIES"}
    unpriced = {"award_id": "A2", "total_award_value": 50000.0, "relevance": "QUALIFIED_COMPARABLE",
                "description": "F-16 POWER SUPPLY P/N 123, QTY 10 EA"}
    invented = {"award_id": "A3", "total_award_value": 90000.0, "relevance": "QUALIFIED_COMPARABLE",
                "description": "F-16 POWER SUPPLY"}
    raw = {"historical_research": {"awards": [priced, unpriced, invented]}}
    assert _award_verified_unit_source(priced) and historical_review_pending(raw)

    verdicts = {
        "A1": {"same_product": "different", "relevant": False, "reason": "different P/N"},
        "A2": {"same_product": "exact", "relevant": True, "quantity": 10, "quantity_is_single_product": True,
               "quantity_quote": "QTY 10 EA"},
        "A3": {"same_product": "exact", "relevant": True, "quantity": 3, "quantity_is_single_product": True,
               "quantity_quote": "3 units"},
    }
    apply_historical_verdicts(raw["historical_research"]["awards"], verdicts)
    assert priced["relevance"] == "IRRELEVANT" and not _award_verified_unit_source(priced)
    assert unpriced["unit_price"] == 5000.0 and unpriced["quantity_source"] == "ai_reviewed_award_description"
    assert invented.get("unit_price") is None
    raw["historical_validation"] = {"verdicts": verdicts}
    assert not historical_review_pending(raw)


def test_review_keys_in_brackets_and_part_numbered_buys_need_the_part_number():
    from types import SimpleNamespace

    from m3.research.auto_pipeline import _title_non_product_blocker, apply_historical_verdicts

    award = {"award_id": "SPRHA419C0006", "source": "usaspending", "unit_price": 24260.0, "quantity": 21,
             "quantity_source": "usaspending_award_detail_description", "relevance": "QUALIFIED_COMPARABLE",
             "description": "21 EA F-16 POWER SUPPLIES"}
    verdict = {"[SPRHA419C0006]": {"same_product": "exact", "relevant": True}}
    apply_historical_verdicts([award], verdict, {"31293075", "6130014571188"})
    assert award["ai_validation"]["same_product"] == "unclear" and award["relevance"] == "MARKET_CONTEXT_ONLY"
    named = dict(award, relevance="QUALIFIED_COMPARABLE", description="21 EA PN 3129307-5 POWER SUPPLY")
    apply_historical_verdicts([named], verdict, {"31293075"})
    assert named["relevance"] == "QUALIFIED_COMPARABLE"

    noi = SimpleNamespace(title="Quantitative Multiplex Cytokine and Chemokine Profiling Services", display_title=None,
                          solicitation_number="USUHS_NoticeOfIntent_Cytokine_Profiling", raw_evidence={})
    assert _title_non_product_blocker(noi) == "title_requirement_notice_of_intent"


def test_supply_class_prefix_is_not_a_quantity_and_agency_does_not_shadow_product():
    from types import SimpleNamespace

    from m3.research.auto_pipeline import _current_solicitation_quantity
    from m3.research.historical_intelligence import build_keywords_from_opportunity

    o = SimpleNamespace(quantity=None, display_title="48--SNUBBER Assembly, va",
                        raw_evidence={"what_they_want": "48--SNUBBER ASSEMBLY,VA"})
    assert _current_solicitation_quantity(o) is None
    o.raw_evidence = {"what_they_want": "26 EA — Power Supply F-16"}
    assert _current_solicitation_quantity(o) == 26.0
    assert build_keywords_from_opportunity({"title": "48--SNUBBER ASSEMBLY,VA", "buyer": "Dept OF Defense"}) == ["SNUBBER ASSEMBLY"]


def test_web_list_price_batch_respects_owner_lock(monkeypatch):
    from m3.policy import owner_settings
    from m3.research.auto_pipeline import run_web_list_price_batch

    monkeypatch.setattr(
        owner_settings,
        "load_owner_settings",
        lambda: {"openai_paid_web_search_authorized": True, "openai_web_price_lookup_authorized": False},
    )
    out = run_web_list_price_batch(limit=2)
    assert out["skipped"] == "paid_web_search_not_authorized" and out["looked_up"] == 0


def test_repair_lane_is_supervised():
    import inspect

    src = inspect.getsource(parallel_lanes._supervisor_main)
    assert '("repair", lambda: _repair_loop(stop))' in src
