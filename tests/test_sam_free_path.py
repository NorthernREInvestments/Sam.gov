"""SAM.gov follows free-source stepped path after max search payload."""

from unittest.mock import patch

from m3.research.free_source_step_pipeline import (
    FREE_SOURCE_SPECS,
    free_only_source_keys,
    step2_regex_screen,
)
from m3.research.sam_client import normalize_sam_opportunity


def test_normalize_keeps_resource_links_and_body():
    raw = {
        "noticeId": "abc-123",
        "title": "Office Chairs",
        "solicitationNumber": "W911-25-R-0001",
        "fullParentPathName": "DEPT OF DEFENSE",
        "responseDeadLine": "2026-12-15",
        "naicsCode": "337214",
        "type": "Solicitation",
        "uiLink": "https://sam.gov/opp/abc-123",
        "active": "Yes",
        "resourceLinks": [
            "https://sam.gov/api/prod/opps/v3/opportunities/resources/files/r1/download",
            "https://sam.gov/api/prod/opps/v3/opportunities/resources/files/r2/download",
        ],
        "description": "Agency seeks office chairs and desks.",
        "placeOfPerformance": {"city": {"name": "Denver"}, "state": {"code": "CO"}},
    }
    item = normalize_sam_opportunity(raw)
    assert item["external_key"] == "sam:abc-123"
    assert item["documents_available"] == "yes"
    assert len(item["document_urls"]) == 2
    assert "office chairs" in (item["body_text"] or "").lower()
    assert item["description_text"]
    assert item["source_key"] == "sam_gov"
    assert item["geo_state"] == "CO"


def test_normalize_description_url_without_inline():
    raw = {
        "noticeId": "n1",
        "title": "Widgets",
        "description": "https://api.sam.gov/opportunities/v2/opportunities/n1",
        "resourceLinks": None,
        "active": "Yes",
    }
    item = normalize_sam_opportunity(raw)
    assert item["description_url"].startswith("https://")
    assert item["documents_available"] == "unknown"
    assert "Widgets" in (item["body_text"] or "")


def test_sam_gov_in_specs_but_not_free_daily():
    assert "sam_gov" in FREE_SOURCE_SPECS
    assert FREE_SOURCE_SPECS["sam_gov"].get("paid_api") is True
    assert FREE_SOURCE_SPECS["sam_gov"].get("detail_mode") == "api_text"
    assert "sam_gov" not in free_only_source_keys()


def test_regex_screen_keeps_productish_sam_title():
    items = [
        {
            "title": "Office Chairs and Desks",
            "external_key": "sam:1",
            "deadline_at": "2099-01-01T00:00:00+00:00",
            "listing_status": "active",
        }
    ]
    out = step2_regex_screen(items)
    assert out["kept_count"] == 1


def test_regex_screen_free_portal_also_lets_openai_judge_mixes():
    def item(key, title):
        return {
            "title": title,
            "external_key": key,
            "deadline_at": "2099-01-01T00:00:00+00:00",
            "listing_status": "active",
            "source_key": "nebraska_spb",
        }

    items = [
        item("n:c", "Bulk Chemicals and Solvents"),
        item("n:m", "HVAC Maintenance Services"),
        item("n:i", "Furnish and Install Generators"),
        item("n:g", "Generator, 400 Amp, DC"),
    ]
    out = step2_regex_screen(items, source_key="nebraska_spb")
    kept_titles = [i["title"] for i in out["kept"]]
    assert "Bulk Chemicals and Solvents" not in kept_titles
    # Product+service mixes reach OpenAI on free portals too — titles don't decide.
    assert "HVAC Maintenance Services" in kept_titles
    assert "Furnish and Install Generators" in kept_titles
    assert "Generator, 400 Amp, DC" in kept_titles


def test_regex_screen_drops_owner_exclusions_before_openai_for_sam():
    def item(key, title):
        return {
            "title": title,
            "external_key": key,
            "deadline_at": "2099-01-01T00:00:00+00:00",
            "listing_status": "active",
            "source_key": "sam_gov",
        }

    items = [
        item("sam:c", "Bulk Chemicals and Solvents"),
        item("sam:m", "HVAC Maintenance Services"),
        item("sam:i", "Furnish and Install Fencing"),
        item("sam:p", "Fresh Produce and Dairy Products"),
        item("sam:g", "Generator, 400 Amp, DC"),
    ]
    out = step2_regex_screen(items, source_key="sam_gov")
    kept_titles = [i["title"] for i in out["kept"]]
    # Chemicals/perishables die on title; product+service mixes survive to
    # OpenAI, which reads the full solicitation for separable product.
    assert kept_titles == [
        "HVAC Maintenance Services",
        "Furnish and Install Fencing",
        "Generator, 400 Amp, DC",
    ]
    reasons = " ".join(i["trash_reason"] for i in out["trashed"])
    assert "excluded_scope" in reasons
    assert "perishable_food" in reasons


def test_discovery_feeds_continue_after_list():
    from m3.research import sam_discovery as disc

    fake_items = [
        {
            "external_key": "sam:x",
            "notice_id": "x",
            "title": "Steel Cabinets",
            "document_urls": ["https://example.com/a.pdf"],
            "body_text": "Agency buying steel cabinets",
            "listing_status": "active",
            "deadline_at": "2099-06-01T00:00:00+00:00",
            "source_key": "sam_gov",
        }
    ]
    with (
        patch.object(disc.budget, "sam_live_authorized", return_value=True),
        patch.object(disc.budget, "search_daily_budget", return_value=100),
        patch.object(disc.budget, "remaining_today", return_value=50),
        patch.object(disc.budget, "search_snapshot", return_value={"remaining": 49}),
        patch.object(disc.budget, "pdf_snapshot", return_value={"remaining": 250}),
        patch.object(disc, "default_naics_codes", return_value=[""]),
        patch.object(
            disc,
            "_collect_search_items",
            return_value=(fake_items, {"calls_used": 1, "notices_seen": 1, "naics_attempted": ["ALL"], "errors": []}),
        ),
        patch(
            "m3.research.free_source_step_pipeline.continue_free_source_steps_after_list",
            return_value={"kept_count": 1, "trashed_count": 0, "steps": [], "kept": [], "trashed_sample": []},
        ) as cont,
    ):
        result = disc.run_federal_sam_discovery(None, max_calls=5, read_docs=True, broad_sweep=False)
    assert result["ok"] is True
    assert result["path"] == "free_source_steps"
    assert result["kept_count"] == 1
    cont.assert_called_once()
    args, kwargs = cont.call_args
    assert args[0] == fake_items
    assert kwargs["source_key"] == "sam_gov"
    assert kwargs["read_docs"] is True


def test_discovery_default_broad_sweep_no_naics_gate():
    from m3.research import sam_discovery as disc

    fake_items = [{"external_key": "sam:y", "notice_id": "y", "title": "Pumps"}]
    with (
        patch.object(disc.budget, "sam_live_authorized", return_value=True),
        patch.object(disc.budget, "search_daily_budget", return_value=1000),
        patch.object(disc.budget, "remaining_today", return_value=900),
        patch.object(disc.budget, "search_snapshot", return_value={"remaining": 899}),
        patch.object(disc.budget, "pdf_snapshot", return_value={"remaining": 250}),
        patch.object(
            disc,
            "_collect_broad_search_items",
            return_value=(
                fake_items,
                {
                    "calls_used": 12,
                    "notices_seen": 1,
                    "naics_attempted": ["ALL"],
                    "strategy": "broad_paged_no_naics",
                    "total_records": 11500,
                    "pages": 12,
                    "errors": [],
                },
            ),
        ) as broad,
        patch.object(disc, "_collect_search_items") as legacy,
        patch(
            "m3.research.free_source_step_pipeline.continue_free_source_steps_after_list",
            return_value={"kept_count": 1, "trashed_count": 0, "steps": [], "kept": [], "trashed_sample": []},
        ),
    ):
        result = disc.run_federal_sam_discovery(None, max_calls=None, read_docs=False)
    broad.assert_called_once()
    # Call cap = remaining daily budget (900), not an artificial per-slot cap.
    assert broad.call_args.kwargs["max_calls"] == 900
    legacy.assert_not_called()
    assert result["rotation"]["strategy"] == "broad_daily_windows_no_naics"
    assert result["rotation"]["total_records"] == 11500


def test_broad_collect_pages_until_short_page():
    from m3.research import sam_discovery as disc

    pages = {
        0: {"items": [{"external_key": "sam:1"}, {"external_key": "sam:2"}], "total_records": 3},
        2: {"items": [{"external_key": "sam:3"}], "total_records": 3},
    }

    def fake_search(*, naics_code=None, limit, offset, posted_from, posted_to, ptype=None):
        assert naics_code is None
        assert posted_from == posted_to  # one posted-day at a time (SAM 1,000 cap)
        return pages[offset]

    with patch.object(disc, "search_opportunities", side_effect=fake_search):
        items, meta = disc._collect_broad_search_items(max_calls=750, limit_per_call=2, days_back=0)
    assert [i["external_key"] for i in items] == ["sam:1", "sam:2", "sam:3"]
    assert meta["calls_used"] == 2
    assert meta["total_records"] == 3
    assert meta["strategy"] == "broad_daily_windows_no_naics"
