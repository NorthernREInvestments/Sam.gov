"""Product discovery configuration — no facilities-only defaults."""

from m3.research.product_discovery_config import (
    LEGACY_FACILITIES_SERVICE_NAICS,
    PRODUCT_NAICS_CODES,
    discovery_config_snapshot,
    looks_like_sources_sought_or_rfi,
    product_naics_from_env_or_default,
)
from m3.research.sam_client import default_naics_codes


def test_product_naics_not_legacy_facilities_only(monkeypatch):
    monkeypatch.setenv(
        "NAICS_CODES",
        "561720,561210,561730,561710,562111",
    )
    codes = product_naics_from_env_or_default()
    assert codes
    assert not all(c in LEGACY_FACILITIES_SERVICE_NAICS for c in codes)
    assert "334111" in codes or codes[0] in PRODUCT_NAICS_CODES


def test_default_naics_codes_runtime_uses_product_set(monkeypatch):
    monkeypatch.setenv("NAICS_CODES", "561720,561210")
    codes = default_naics_codes()
    assert "561720" not in codes or "334111" in codes
    assert len(codes) >= 10


def test_sources_sought_not_biddable():
    assert looks_like_sources_sought_or_rfi(
        {"title": "Request for Information - Blanket Warming Cabinets", "solicitation_number": "RFI1"}
    )
    assert looks_like_sources_sought_or_rfi(
        {"title": "Nitrile Gloves", "solicitation_number": "Nitrile_Exam_Gloves_Sources_Sought"}
    )
    assert not looks_like_sources_sought_or_rfi(
        {"title": "COMPRESSOR, MARC350A", "solicitation_number": "N0010426QTA04", "procurement_type": "Solicitation"}
    )


def test_discovery_snapshot_railway_keys():
    snap = discovery_config_snapshot()
    assert snap["do_not_auto_deploy"] is True
    assert "RESEARCH_DAILY_BUDGET_USD" in snap["railway_env_required"]
