"""Public DLA RFQ index parser + activation gate (offline)."""

from pathlib import Path

from m3.research.dla_public import (
    SOURCE_KEY,
    load_index_fixture,
    normalize_dla_rfq_row,
    parse_rfq_index_line,
)
from m3.research.source_allowlist import DEFAULT_ALLOWLIST, can_execute_live_acquisition


FIXTURE = Path(__file__).parent / "fixtures" / "dla_rfq_index_sample.txt"


def test_parse_sample_index_fixture():
    result = load_index_fixture(FIXTURE)
    assert result["ok"] is True
    assert result["raw_rows"] >= 2
    keys = {i["solicitation_number"] for i in result["items"]}
    assert "SPE8E826Q0371" in keys
    first = next(i for i in result["items"] if i["solicitation_number"] == "SPE8E826Q0371")
    assert first["source_key"] == SOURCE_KEY
    assert first["nsn"]
    assert first["quantity"]
    assert first["external_key"].startswith("dla:")


def test_normalize_sets_productish_body():
    row = parse_rfq_index_line(FIXTURE.read_text(encoding="utf-8").splitlines()[0])
    assert row is not None
    item = normalize_dla_rfq_row(row)
    assert "COMPRESSOR" in (item.get("title") or "").upper() or "COMPRESSOR" in (
        item.get("body_text") or ""
    ).upper()


def test_dla_on_allowlist_but_not_live():
    entry = DEFAULT_ALLOWLIST["sources"][SOURCE_KEY]
    assert entry["approved"] is True
    assert entry["live_acquisition"] is False
    # Default allowlist merge alone is not enough — live_acquisition False
    assert can_execute_live_acquisition(SOURCE_KEY) is False
