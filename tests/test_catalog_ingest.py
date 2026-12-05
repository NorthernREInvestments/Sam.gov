"""Catalog CSV/Excel parsing and upload visibility helpers."""

from __future__ import annotations

from pathlib import Path

from m3.services import (
    catalog_filename_allowed,
    catalog_import_mode,
    catalog_max_bytes,
    catalog_product_kwargs,
    iter_catalog_mapped_rows,
    parse_catalog_csv,
    parse_catalog_rows,
)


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


def test_parse_catalog_csv_grainger_headers():
    raw = (
        "Grainger Part Number,Manufacturer Part Number,Brand,Item Description,List Price\n"
        "1A234,ABC-9,3M,Safety glasses,12.50\n"
    ).encode("utf-8")
    rows = parse_catalog_csv(raw)
    assert len(rows) == 1
    assert rows[0]["supplier_sku"] == "1A234"
    assert rows[0]["mpn"] == "ABC-9"
    assert rows[0]["brand"] == "3M"
    assert rows[0]["description"] == "Safety glasses"
    assert rows[0]["published_price"] == 12.50


def test_catalog_max_bytes_fits_reported_grainger_file():
    # Windows reports this catalog as 373,378 KB.
    reported = 373_378 * 1024
    assert catalog_max_bytes() >= reported
    assert catalog_import_mode("grainger.csv", reported) == "background"
    assert catalog_import_mode("grainger.xlsx", reported) == "store"
    assert catalog_import_mode("small.csv", 1024) == "sync"


def test_iter_catalog_rows_from_disk(tmp_path: Path):
    path = tmp_path / "grainger.csv"
    path.write_text("SKU,Price\nA,1.5\nB,2\n", encoding="utf-8")
    rows = list(iter_catalog_mapped_rows(path, "grainger.csv", "text/csv"))
    assert [r["supplier_sku"] for r in rows] == ["A", "B"]
    assert rows[0]["published_price"] == 1.5


def test_catalog_product_fields_clip_long_mpn():
    fields = catalog_product_kwargs(
        {
            "row_index": 0,
            "mpn": "X" * 200,
            "supplier_sku": "SKU1",
            "description": "Widget",
            "published_price": 3.0,
            "extraction_uncertain": False,
            "raw": {"mpn": "Y" * 800},
        }
    )
    assert len(fields["mpn"]) == 128
    assert fields["supplier_sku"] == "SKU1"
    assert len(fields["raw"]["mpn"]) == 500


def test_catalog_upload_form_has_progress_and_raised_limit():
    root = Path(__file__).resolve().parents[1]
    for rel in (
        "m3/web/templates/supplier_detail.html",
        "m3/web/templates/ops/supplier_detail.html",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        assert "data-catalog-upload" in text
        assert "Max 50" not in text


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
