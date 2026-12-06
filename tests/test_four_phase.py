"""Four-phase workflow, schedule binding, public supplier search, and cost math.

Benchmark part numbers and quantities are not encoded in the engine. Fixtures
below are synthetic documents used to prove the parser reads the line it is given.
"""

from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from m3.config import get_settings
from m3.policy.qualification import classify_value_lane
from m3.research.case_flow import advance_four_phase
from m3.research.document_cost import explain_document_cost
from m3.research.external_packages import assess_external_page, retrieve_public_external_packages
from m3.research.extract_fields import (
    bind_model_lines_to_source,
    parse_of336_brand_column_schedule,
    parse_purchasing_schedule,
)
from m3.research.supplier_site_search import search_suppliers_for_lines


def _opp(**kwargs):
    raw = kwargs.pop("raw_evidence", {})
    return SimpleNamespace(
        id="00000000-0000-0000-0000-0000000000aa",
        title=kwargs.get("title", "Widgets"),
        display_title=kwargs.get("title", "Widgets"),
        solicitation_number=kwargs.get("solicitation_number", "TEST-1"),
        status=kwargs.get("status", "saved"),
        requirement_class=kwargs.get("requirement_class", "product"),
        readiness_stage=kwargs.get("readiness_stage", "product_verified"),
        deadline_at=kwargs.get("deadline_at", datetime.now(timezone.utc) + timedelta(days=20)),
        quantity=kwargs.get("quantity"),
        raw_evidence=raw,
        estimated_value_unknown=True,
    )


SCHEDULE = """
0001 ALPHA PUMP ASSEMBLY 20 EA
0002 BRAVO CONTROL UNIT 10 EA
0003 CHARGER ACCESSORY 10 EA
All or none award.
FOB destination. Freight prepaid.
"""


def test_schedule_binds_quantity_to_its_own_line():
    parsed = parse_purchasing_schedule(SCHEDULE)
    rows = {(row["description"], row["quantity"]) for row in parsed["line_items"]}
    assert ("ALPHA PUMP ASSEMBLY", "20") in rows
    assert ("BRAVO CONTROL UNIT", "10") in rows
    assert ("CHARGER ACCESSORY", "10") in rows
    assert all(row["quantity_on_line"] for row in parsed["line_items"])
    assert parsed["award_basis"]["type"] == "all_or_none"
    assert parsed["shipping_delivery"]["fob"] == "destination"
    accessory = [row for row in parsed["line_items"] if "CHARGER" in row["description"]]
    assert accessory[0]["accessory"] is True


def test_quantity_elsewhere_in_the_document_does_not_attach():
    text = "The building has 20 doors.\n0004 CABLE ASSEMBLY\n"
    parsed = parse_purchasing_schedule(text)
    assert parsed["line_items"] == []
    assert parsed["incomplete_rows"]
    assert parsed["incomplete_rows"][0]["reason"] == "line_has_no_quantity"
    bound = bind_model_lines_to_source(
        text,
        [{"description": "CABLE ASSEMBLY", "quantity": "20"}],
    )
    assert bound["line_items"] == []
    assert bound["dropped"][0]["reason"] == "quantity_not_on_same_line_as_description"


def test_form_header_quantity_is_not_a_buy():
    parsed = parse_purchasing_schedule("21. QUANTITY 22. UNIT 23. UNIT PRICE\n")
    assert parsed["line_items"] == []


OF336_PAGE_BREAK = """
ITEM NO. (A) 00001 00002 00003 SUPPLIES/SERVICES (B)
'BRAND NAME OR EQUAL TO' PLATE, POLE BUTT GROUNDING, BLACKBURN GP110
'BRAND NAME OR EQUAL TO' STAPLES, 2 INCH GALVANIZED, MILWAUKEE MPU2-960
'BRAND NAME OR EQUAL TO' ANCHOR, SQUARE SHANK, AB CHANCE 012642EJ
50 EA 5 BX 60 EA Continued...
OPTIONAL FORM 336
ITEM NO. (A) 00004 SUPPLIES/SERVICES (B)
'BRAND NAME OR EQUAL TO' WIRE, COPPER #2 SOLID SOFT DRAWN BARE
QUANTITY (C) UNIT (D) 12000 FT UNIT PRICE (E) AMOUNT (F)
TOLERANCE ALLOWED: +/- 5%
All or none award. FOB destination.
"""


def test_of336_page_break_qty_columns_zip_to_brand_lines():
    rows = parse_of336_brand_column_schedule(OF336_PAGE_BREAK)
    assert rows is not None
    assert len(rows) == 4
    by_desc = {row["description"][:20]: row for row in rows}
    assert by_desc["PLATE, POLE BUTT GRO"]["quantity"] == "50"
    assert by_desc["STAPLES, 2 INCH GALV"]["quantity"] == "5"
    assert by_desc["STAPLES, 2 INCH GALV"]["uom"] == "BX"
    assert by_desc["ANCHOR, SQUARE SHANK"]["quantity"] == "60"
    assert by_desc["WIRE, COPPER #2 SOLI"]["quantity"] == "12000"
    assert by_desc["WIRE, COPPER #2 SOLI"]["uom"] == "FT"
    parsed = parse_purchasing_schedule(OF336_PAGE_BREAK)
    assert parsed["complete"] is True
    assert len(parsed["line_items"]) == 4


def test_of336_mismatch_does_not_shift_partial_zip():
    text = (
        "'BRAND NAME OR EQUAL TO' PLATE, POLE BUTT GROUNDING, BLACKBURN GP110 "
        "'BRAND NAME OR EQUAL TO' STAPLES, MILWAUKEE MPU2-960 "
        "50 EA Continued..."
    )
    assert parse_of336_brand_column_schedule(text) is None
    parsed = parse_purchasing_schedule(text)
    assert any(
        row.get("reason") == "of336_brand_qty_column_mismatch"
        for row in parsed["incomplete_rows"]
    )
    assert parsed["complete"] is False


def test_engine_source_does_not_hardcode_benchmark_answers():
    import m3.research.case_flow as flow
    import m3.research.external_packages as external
    import m3.research.supplier_site_search as sites

    blob = "\n".join(
        inspect.getsource(fn)
        for fn in (
            flow.advance_four_phase,
            flow._decide,
            parse_purchasing_schedule,
            bind_model_lines_to_source,
            sites.search_suppliers_for_lines,
            external.retrieve_public_external_packages,
        )
    )
    for secret in ("KRSC325MPBO", "EEHD754", "N9950D", "PV90-4", "8531538"):
        assert secret not in blob


def test_unknown_value_is_not_below_retention_and_primary_is_a_preference():
    unknown = classify_value_lane(None, value_class="value_unknown")
    assert unknown["lane"] == "unestablished"
    assert unknown["known"] is False
    small = classify_value_lane(5000, value_class="confirmed_below_threshold")
    assert small["lane"] == "below_retention"
    mid = classify_value_lane(67058, value_class="supported_preliminary_estimate")
    assert mid["lane"] == "retention"
    assert mid["retention_eligible"] is True
    assert mid["primary_pursuit"] is False
    large = classify_value_lane(115610, value_class="supported_preliminary_estimate")
    assert large["lane"] == "primary"


def test_planner_pad_is_not_the_structured_text_cost():
    explained = explain_document_cost(pages=12, text_chars=24000, model="gpt-4o-mini")
    assert explained["planner_dual_pass_usd"] >= explained["structured_text_usd"]
    assert explained["structured_text_usd"] < 0.05
    assert "calibrated" in explained["discrepancy"].lower() or "commit_spend" in explained["discrepancy"]
    assert explained["actual_usd"] is None


def test_four_phase_order_reads_documents_before_research():
    seen: list[str] = []
    opp = _opp(raw_evidence={"case": {"source_text": SCHEDULE}})

    def runner(name):
        def _run(_opp):
            seen.append(name)

        return _run

    runners = {name: runner(name) for name in ("historical", "competitive", "supplier", "value", "financial")}
    phases = []
    for _ in range(4):
        result = advance_four_phase(None, opp, allow_openai=False, runners=runners)
        phases.append(result["phase"])
    assert phases == ["find", "understand", "research", "decide"]
    assert seen == ["historical", "competitive", "supplier", "value", "financial"]
    assert opp.raw_evidence["case"]["find"]["unknown_value_rejected"] is False
    assert opp.raw_evidence["dual_pass"]["verified_local_schedule"] is True
    assert opp.raw_evidence["case"]["document_cost"]["actual_usd"] == 0


def test_four_phase_research_invokes_dual_pass_openai(monkeypatch):
    """Production four-phase must call dual-pass; deterministic schedule is not enough."""
    calls = {"n": 0}

    def _fake_dual(db, opp, *, allow_openai):
        calls["n"] += 1
        raw = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
        raw["dual_pass"] = {
            "review_complete": True,
            "document_understanding_method": "openai_dual_pass",
            "coverage": {
                "pages_total": 1,
                "pages_analyzed": 1,
                "pages_independent_review": 1,
                "pass1_complete": True,
                "pass2_complete": True,
                "inventory_complete": True,
                "budget_paused": False,
            },
            "line_items": [{"description": "ALPHA PUMP ASSEMBLY", "quantity": "20"}],
            "award_basis": {"type": "all_or_none"},
            "shipping_delivery": {
                "fob": "destination",
                "freight_paid_by": "contractor_prices_include_delivery",
            },
            "verified_local_schedule": True,
        }
        opp.raw_evidence = raw
        return {"ok": True, "complete": True, "action": "dual_pass_review"}

    monkeypatch.setattr("m3.research.auto_pipeline._step_dual_pass", _fake_dual)
    for name in (
        "_step_historical",
        "_step_competitive",
        "_step_supplier",
        "_step_value_research",
        "_step_prelim_financial",
    ):
        monkeypatch.setattr(f"m3.research.auto_pipeline.{name}", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(
        "m3.research.supplier_site_search.search_suppliers_for_lines",
        lambda **k: {"hits": [], "prices_found": 0, "attempted": [], "attempted_count": 0, "blockers": []},
    )
    opp = _opp(
        raw_evidence={
            "case": {
                "find_done": True,
                "understand_done": True,
                "source_text": SCHEDULE,
            },
            "package_retrieval": {"downloaded_count": 1, "ok": True},
            "dual_pass": {
                "verified_local_schedule": True,
                "line_items": [{"description": "ALPHA PUMP ASSEMBLY", "quantity": "20"}],
            },
        }
    )
    opp.buyer_name = "Agency"
    opp.external_key = "test:four-phase-dual"

    class _Q:
        def filter(self, *_a, **_k):
            return self

        def all(self):
            return []

    class _DB:
        def query(self, *_a, **_k):
            return _Q()

    # Fake db so production dual-pass branch runs (runners=None).
    result = advance_four_phase(_DB(), opp, allow_openai=True, runners=None)
    assert result.get("phase") == "research"
    assert calls["n"] == 1
    assert opp.raw_evidence["case"].get("openai_coverage_pending") is None
    assert opp.raw_evidence["dual_pass"]["document_understanding_method"] == "openai_dual_pass"


def test_legacy_does_not_run_while_four_phase_is_busy():
    from datetime import datetime, timezone

    from m3.research.auto_pipeline import advance_one

    opp = _opp(
        raw_evidence={
            "case": {
                "busy": "four_phase",
                "busy_at": datetime.now(timezone.utc).isoformat(),
            }
        }
    )
    result = advance_one(None, opp, allow_openai=False)
    assert result["skipped"] == "four_phase_in_progress"
    assert result["advanced"] is False


def test_four_phase_idle_falls_through_when_ladder_still_has_dual(monkeypatch):
    """Closed/idle four-phase must not leave funnel dual seats un-advanced."""
    from m3.research import auto_pipeline as ap
    from m3.research.auto_pipeline import ACTION_DUAL_PASS, advance_one

    monkeypatch.setenv("FOUR_PHASE_RESEARCH_ENABLED", "true")
    get_settings.cache_clear()

    def _idle_four(db, opp, allow_openai=True):
        return {
            "ok": True,
            "action": "idle",
            "phase": "idle",
            "advanced": False,
            "phase_now": "idle",
            "workflow": "four_phase",
        }

    monkeypatch.setattr("m3.research.case_flow.advance_four_phase", _idle_four)
    monkeypatch.setattr(ap, "decide_next_action", lambda _o: ACTION_DUAL_PASS)
    monkeypatch.setattr(
        ap,
        "_step_dual_pass",
        lambda _db, _opp, allow_openai=True: {
            "ok": True,
            "action": ACTION_DUAL_PASS,
            "complete": True,
            "reused": True,
        },
    )
    monkeypatch.setattr(
        ap,
        "_step_value_research",
        lambda _opp: {"ok": True, "action": ap.ACTION_VALUE},
    )
    monkeypatch.setattr(
        ap,
        "apply_worth_reviewing_flag",
        lambda _opp: {"worth_reviewing": False, "promising": False, "blockers": []},
    )

    class _DB:
        def add(self, *_a, **_k):
            return None

        def rollback(self):
            return None

    opp = _opp(
        raw_evidence={
            "case": {"closed": "not_worth", "decide_done": True, "research_done": True},
            "auto_pipeline": {"next_action": ACTION_DUAL_PASS, "outstanding": [ACTION_DUAL_PASS]},
            "dual_pass": {
                "review_complete": True,
                "document_understanding_method": "openai_dual_pass",
                "coverage": {
                    "pages_total": 1,
                    "pages_analyzed": 1,
                    "pages_independent_review": 1,
                    "pass1_complete": True,
                    "pass2_complete": True,
                    "inventory_complete": True,
                },
                "line_items": [{"description": "widget", "quantity": "1"}],
                "award_basis": {"type": "all_or_none"},
                "shipping_delivery": {"fob": "destination", "freight_paid_by": "seller"},
            },
        }
    )
    opp.committed_award_value = None
    result = advance_one(_DB(), opp, allow_openai=True)
    case = (opp.raw_evidence or {}).get("case") or {}
    assert case.get("closed") in (None, "")
    assert result.get("action") == ACTION_DUAL_PASS or result.get("advanced") is True
    get_settings.cache_clear()
    monkeypatch.delenv("FOUR_PHASE_RESEARCH_ENABLED", raising=False)


def test_undated_busy_lock_is_treated_as_stale():
    """Crash/redeploy must not leave an undated busy lock forever."""
    from m3.research.case_flow import _busy_stale

    assert _busy_stale({"busy": "four_phase"}) is True
    assert _busy_stale({"busy": "legacy", "busy_at": ""}) is True


def test_four_phase_persists_case_progress_on_opportunity():
    """Nested case mutations must be published back onto raw_evidence."""
    opp = _opp(raw_evidence={"case": {}})
    result = advance_four_phase(None, opp, allow_openai=False)
    assert result.get("phase") == "find"
    case = (opp.raw_evidence or {}).get("case") or {}
    assert case.get("find_done") is True
    assert case.get("workflow") == "four_phase"


def test_undercount_checkpoint_survives_round_trip(tmp_path):
    from m3.research.four_phase_pilot import (
        load_undercount_checkpoint,
        save_undercount_checkpoint,
    )

    path = tmp_path / "undercount.json"
    state = {
        "status": "paused_runtime",
        "offset": 40,
        "downloaded_packages_scanned": 40,
        "scanned_package_ids": ["a", "b"],
        "of336_undercount": [{"id": "1", "sol": "X", "delta_lines": 5}],
        "scan_errors": [{"error": "ssl"}],
        "last_cause": "max_runtime_seconds=90; resume to continue",
    }
    save_undercount_checkpoint(state, path)
    loaded = load_undercount_checkpoint(path)
    assert loaded["status"] == "paused_runtime"
    assert loaded["offset"] == 40
    assert loaded["of336_undercount_n"] == 1
    assert loaded["total_unique_affected"] == 1
    assert loaded["last_cause"].startswith("max_runtime")


def test_flag_off_does_not_enter_four_phase(monkeypatch):
    from m3.research.auto_pipeline import advance_one

    monkeypatch.delenv("FOUR_PHASE_RESEARCH_ENABLED", raising=False)
    get_settings.cache_clear()
    opp = _opp(deadline_at=datetime.now(timezone.utc) - timedelta(days=1))
    result = advance_one(None, opp, allow_openai=False)
    assert result.get("workflow") != "four_phase"
    get_settings.cache_clear()


def test_login_wall_is_not_searched_and_public_search_returns_a_price():
    calls: list[str] = []

    def fetch(url: str):
        calls.append(url)
        if url.endswith("/robots.txt"):
            return 200, url, "User-agent: *\nDisallow:\n"
        if url.endswith("/catalog"):
            return 200, url, '<form action="/search" method="get"><input name="q"></form>'
        if "q=ABC123" in url:
            return 200, url, "ABC123 list price $19.50 in stock"
        return 404, url, ""

    gated = SimpleNamespace(name="Gated Supply", catalog_url="https://gated.example/catalog", catalog_login_required=True)
    public = SimpleNamespace(name="Open Supply", catalog_url="https://open.example/catalog", catalog_login_required=False)
    result = search_suppliers_for_lines(
        lines=[{"mpn": "ABC123", "description": "Demo part"}],
        suppliers=[gated, public],
        fetch_text=fetch,
        catalog_lookup=lambda mpn: [{"published_price": "10.00", "supplier": "Uploaded Catalog", "availability": "12"}],
    )
    assert not any("gated.example" in url for url in calls)
    assert result["prices_found"] >= 2
    sources = {hit["source"] for hit in result["hits"]}
    assert "imported_catalog" in sources
    assert "public_search" in sources
    assert any(b["outcome"] == "authentication_required" for b in result["blockers"])
    assert result["firm_quote"] is False


def test_external_login_is_terminal_and_a_public_pdf_is_saved_once():
    login = assess_external_page(
        "https://www.fedconnect.net/package",
        200,
        "<html>Please sign in or log in to continue</html>",
    )
    assert login["outcome"] == "authentication_required"
    assert login["retry"] is False
    assert "upload" in login["action"].lower()

    calls = {"n": 0}

    def fetch_text(url: str):
        calls["n"] += 1
        return 200, url, '<a href="https://files.example/spec.pdf">spec.pdf</a>'

    def fetch_bytes(url: str):
        calls["n"] += 1
        return 200, url, b"%PDF-1.4 demo", "application/pdf"

    links = [{"url": "https://www.fedconnect.net/public"}]
    first = retrieve_public_external_packages(links, fetch_text=fetch_text, fetch_bytes=fetch_bytes)
    assert first["saved"]
    second = retrieve_public_external_packages(
        links,
        fetch_text=fetch_text,
        fetch_bytes=fetch_bytes,
        prior=first["attempts"],
    )
    assert calls["n"] == 2
    assert second["saved"] == []
