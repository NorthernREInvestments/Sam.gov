"""Morning hunt list formatting tests (owner: '15 ball valves? 2 buses?')."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from m3.research.hunt_list import format_hunt_row, format_line_items


def _opp(**kw):
    base = dict(
        id="11111111-1111-1111-1111-111111111111",
        title="Supply of valves",
        display_title="Ball valves — City Water Dept",
        buyer_name="City Water Dept",
        quantity=None,
        deadline_at=datetime.now(timezone.utc) + timedelta(days=6),
        readiness_stage="quote_worthy",
        product_category="332911",
        official_url="https://sam.gov/opp/abc/view",
        raw_evidence={
            "dual_pass": {
                "line_items": [
                    {"quantity": "15", "uom": "EA", "description": "Ball valve, 2in, flanged", "mpn": "BV-200"},
                    {"quantity": "2", "uom": "EA", "description": "City transit bus, 35ft", "manufacturer": "Example Motors"},
                ]
            },
            "value_research": {"amount": 145000, "class": "supported_preliminary_estimate"},
            "supplier_research": {"match_count": 0},
        },
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_hunt_row_shows_quantities_and_honest_supplier_state():
    now = datetime.now(timezone.utc)
    row = format_hunt_row(_opp(), task_id="t1", now=now)
    assert row["lines"][0] == "15 EA × Ball valve, 2in, flanged (BV-200)"
    assert row["lines"][1].startswith("2 EA × City transit bus")
    assert row["days_left"] == 6
    assert row["needs_supplier"] is True  # zero matches -> hunt needed, never invented
    assert row["value_amount"] == 145000
    # Dual-pass alone is documents-read territory, not research-complete.
    assert row["research_complete"] is False
    assert "documents_read" in row


def test_line_items_fallback_uses_quantity_and_want():
    opp = _opp(raw_evidence={}, quantity="40", display_title="Chromebooks")
    # what_they_want missing -> falls back to display title
    assert format_line_items(opp) == ["40 × Chromebooks"]
