"""Regression: OOXML .bin sniff + stale missing-field reasons."""

from __future__ import annotations

import io

from m3.research.documents import guess_format, sniff_container_format
from m3.research.enrich import _city_state_from_destination, enrich_opportunity_fields
from m3.research.package import extract_document_bytes


def _minimal_docx_bytes() -> bytes:
    from docx import Document

    doc = Document()
    doc.add_paragraph(
        "SOLICITATION 260237-002 VERTICAL BLINDS. "
        "This invitation for bids requires forty-three vertical blind units with wand control. "
        "Prices shall be quoted F.O.B. destination and delivered inside to Buffalo New York. "
        "All freight cartage and postage charges shall be prepaid and included in the bid price. "
        "Offerors must submit unit pricing per line item with delivery schedule after award."
    )
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_sniff_docx_from_bin_bytes():
    data = _minimal_docx_bytes()
    assert sniff_container_format(data) == "docx"
    assert guess_format("https://sam.gov/api/prod/a78572da0c1d_download", "application/octet-stream", data[:64]) in {
        "unknown",
        "docx",
        "zip",
    }
    # Full-byte extract must recover even when fmt was unknown/.bin
    ex = extract_document_bytes(data, "unknown")
    assert ex.get("ok") is True
    assert ex.get("format") == "docx"
    assert "VERTICAL BLINDS" in (ex.get("text") or "")


def test_city_from_shipping_destination():
    city, state = _city_state_from_destination("95 Franklin St, 13th Floor, Buffalo, NY 14202")
    assert city == "Buffalo"
    assert state == "NY"


def test_enrich_clears_stale_deadline_and_backfills_city():
    item = {
        "title": "VERTICAL BLINDS",
        "deadline_at": "2026-12-11T00:00:00+00:00",
        "geo_state": "NY",
        "quantity": "43",
        "evidence": {
            "field_status": {
                "deadline_at": "not_published",
                "geo_city": "not_published",
            },
            "unavailable_reasons": {
                "deadline_at": "Closing date/time was not present on the listing fields M3 retrieved.",
                "geo_city": "City not published on the retrieved listing.",
                "set_aside": "Set-aside not published on the retrieved listing.",
            },
            "dual_pass": {
                "shipping_delivery": {
                    "destination": "95 Franklin St, 13th Floor, Buffalo, NY 14202",
                }
            },
        },
    }
    out = enrich_opportunity_fields(item)
    assert out["field_status"]["deadline_at"] == "verified"
    assert "deadline_at" not in out["unavailable_reasons"]
    assert out["geo_city"] == "Buffalo"
    assert out["field_status"]["geo_city"] == "verified"
    assert "geo_city" not in out["unavailable_reasons"]
    assert "set_aside" in out["unavailable_reasons"]
