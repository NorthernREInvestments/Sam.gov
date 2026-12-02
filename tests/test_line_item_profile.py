"""Line-item / award-basis / shipping profile: prompts ask, code keeps."""

from __future__ import annotations

from m3.research.dual_pass_analysis import (
    LINE_ITEM_PROFILE_PROMPT,
    PASS1_PROMPT,
    PASS2_PROMPT,
    merge_line_items,
    merge_structured,
    structured_conflict,
)


def test_prompts_demand_every_line_item_and_award_and_shipping():
    for prompt in (PASS1_PROMPT, PASS2_PROMPT, LINE_ITEM_PROFILE_PROMPT):
        assert "line_items" in prompt
        assert "award_basis" in prompt
        assert "shipping_delivery" in prompt
        assert "all_or_none" in prompt
    # The owner's example: separate products are separate line items.
    assert "Chromebooks" in LINE_ITEM_PROFILE_PROMPT
    assert "never group" in LINE_ITEM_PROFILE_PROMPT.lower()


def test_merge_line_items_keeps_every_distinct_line():
    items = merge_line_items(
        [],
        [
            {"line_ref": "0001", "description": "Chromebooks", "quantity": "30", "uom": "EA"},
            {"line_ref": "0002", "description": "Servers", "quantity": "14", "uom": "EA"},
            {"line_ref": "0003", "description": "Wireless keyboards", "quantity": "80", "uom": "EA"},
            {"line_ref": "0004", "description": "USB mice", "quantity": "80", "uom": "EA"},
        ],
    )
    assert len(items) == 4
    # Re-sighting the same line (pass 2) must not duplicate it.
    items = merge_line_items(
        items,
        [{"line_ref": "0001", "description": "Chromebooks", "quantity": "30", "uom": "EA"}],
    )
    assert len(items) == 4
    # A later sighting may fill a missing quantity.
    items = merge_line_items(
        items,
        [{"line_ref": "0005", "description": "Docking stations", "quantity": "", "uom": "EA"}],
    )
    items = merge_line_items(
        items,
        [{"line_ref": "0005", "description": "Docking stations", "quantity": "22", "uom": "EA"}],
    )
    assert len(items) == 5
    assert items[-1]["quantity"] == "22"


def test_ui_title_shows_number_and_product():
    from m3.web.titles import ui_list_title

    items = [
        {"line_ref": "0001", "description": "Chromebooks", "quantity": "30", "uom": "EA"},
        {"line_ref": "0002", "description": "Servers", "quantity": "14", "uom": "EA"},
        {"line_ref": "0003", "description": "Wireless keyboards", "quantity": "80", "uom": "EA"},
        {"line_ref": "0004", "description": "USB mice", "quantity": "80", "uom": "EA"},
    ]
    title = ui_list_title(line_items=items, official_title="IT Equipment")
    assert title.startswith("30 EA — Chromebooks")
    assert "3 more lines" in title
    single = ui_list_title(line_items=items[:1], official_title="IT Equipment")
    assert single == "30 EA — Chromebooks"
    ugly = ui_list_title(
        line_items=[{"description": "Ice Melt", "quantity": "840.00000", "uom": "EA"}],
        official_title="Ice Melt",
    )
    assert ugly == "840 EA — Ice Melt"
    # Pre-document fallback still shows number + product.
    pre = ui_list_title(quantity="500 EA", what_they_want="Ball Valves", official_title="Valves")
    assert pre.startswith("500 EA")


def test_merge_structured_unknown_never_overwrites_known():
    known = merge_structured({}, {"type": "per_line_item", "evidence": "award by line"})
    assert known["type"] == "per_line_item"
    still = merge_structured(known, {"type": "unknown", "evidence": ""})
    assert still["type"] == "per_line_item"
    filled = merge_structured({"type": "unknown"}, {"type": "all_or_none", "evidence": "must bid all"})
    assert filled["type"] == "all_or_none"
    assert structured_conflict(known, {"type": "all_or_none"}) is not None
    assert structured_conflict(known, {"type": "unknown"}) is None
