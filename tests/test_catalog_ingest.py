"""Catalog CSV/Excel parsing and upload visibility helpers."""

from __future__ import annotations

from m3.services import catalog_filename_allowed, parse_catalog_csv, parse_catalog_rows


def test_catalog_filename_allowed():
    assert catalog_filename_allowed("list.CSV")
    assert catalog_filename_allowed("list.xlsx")
    assert catalog_filename_allowed("list.xlsm")
    assert catalog_filename_allowed("list.pdf")
    assert not catalog_filename_allowed("list.zip")
    assert not catalog_filename_allowed("list.docx")


def test_parse_catalog_csv_global_industrial_style_headers():
    raw = (
        "Item #,Manufacturer Part Number,Description,Your Price\n"
        "GI-100,MPN-ABC,Workbench steel,129.99\n"
        "GI-200,MPN-DEF,Shelf unit,89.50\n"
    ).encode("utf-8")
    rows = parse_catalog_csv(raw)
    assert len(rows) == 2
    assert rows[0]["supplier_sku"] == "GI-100"
    assert rows[0]["mpn"] == "MPN-ABC"
    assert rows[0]["published_price"] == 129.99
    assert rows[1]["description"] == "Shelf unit"


def test_parse_catalog_rows_skips_blank():
    rows = parse_catalog_rows(
        [
            {"sku": "", "description": ""},
            {"sku": "A1", "description": "Widget", "price": "$12.00"},
        ]
    )
    assert len(rows) == 1
    assert rows[0]["supplier_sku"] == "A1"
    assert rows[0]["published_price"] == 12.0
