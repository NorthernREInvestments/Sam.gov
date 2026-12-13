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


def test_naics_products_only_no_services_chemicals_perishables(monkeypatch):
    from m3.research.product_discovery_config import EXCLUDED_NAICS_CODES

    monkeypatch.delenv("NAICS_CODES", raising=False)
    codes = product_naics_from_env_or_default()
    # Utility service, pharma/chemical, cleaning-chemical, chemical wholesale,
    # ready-mix (perishable) codes must never be discovery targets.
    for bad in ("221122", "325412", "325413", "325414", "325611", "325612", "424690", "327320"):
        assert bad in EXCLUDED_NAICS_CODES
        assert bad not in codes
        assert bad not in PRODUCT_NAICS_CODES
    assert not set(codes) & LEGACY_FACILITIES_SERVICE_NAICS


def test_env_naics_excluded_codes_are_stripped(monkeypatch):
    monkeypatch.setenv("NAICS_CODES", "334111,325611,221122,423610")
    codes = product_naics_from_env_or_default()
    assert "334111" in codes and "423610" in codes
    assert "325611" not in codes and "221122" not in codes


def test_excluded_scope_reason_hits_owner_exclusions():
    from m3.research.product_discovery_config import excluded_scope_reason

    assert excluded_scope_reason("Bulk Chemicals for Water Treatment")
    assert excluded_scope_reason("Herbicide Application Chemicals")
    assert excluded_scope_reason("Supply and Delivery of Petroleum Products")
    assert excluded_scope_reason("Diesel Fuel 2027")
    assert excluded_scope_reason("Gasoline Fuel 2027")
    assert excluded_scope_reason("Fluids and Lubricants for Automobiles")
    assert excluded_scope_reason("Sealing Compound PR-1664D")
    assert excluded_scope_reason("Aerospace sealant kits")
    # Fuel hardware stays in scope.
    assert excluded_scope_reason("Diesel Fuel Filter Kit") is None
    assert excluded_scope_reason("Fuel Pump Assembly") is None
    # Maintenance / installation / service wording is NOT a hard kill: mixed
    # product+service buys go to OpenAI, which judges separable product.
    assert excluded_scope_reason("Preventive Maintenance Services for HVAC") is None
    assert excluded_scope_reason("Furnish and Install Generators") is None
    assert excluded_scope_reason("Janitorial Service Contract") is None
    assert excluded_scope_reason("Portable Air Conditioners") is None
    assert excluded_scope_reason("Generator, 400 Amp, DC") is None
    assert excluded_scope_reason("Circuit Breaker, 100A") is None


def test_hard_to_source_and_overseas_scope():
    from m3.research.product_discovery_config import (
        excluded_scope_reason,
        hard_to_source_part_reason,
        overseas_shipping_reject_reason,
    )

    # Very specific / hard-to-source out.
    assert hard_to_source_part_reason("C-130 Aircraft Parts Kit")
    assert hard_to_source_part_reason("Landing Gear for C130")
    assert hard_to_source_part_reason("MIL-SPEC Packing Seal")
    assert hard_to_source_part_reason("O-Ring per MIL-STD-417")
    assert hard_to_source_part_reason("Source Controlled Packing")
    assert hard_to_source_part_reason("No commercial equivalent seal")
    assert excluded_scope_reason("F-16 Avionics Module LRU")
    # Ambiguous short tokens must NOT false-kill commercial titles.
    assert hard_to_source_part_reason("Natchez Trace Parkway B-1 Campground") is None
    assert hard_to_source_part_reason("Purchase Sweeper Truck Airport") is None
    assert hard_to_source_part_reason("Urology Equipment Site Prep CSI project") is None
    # Commercially available commodity parts stay in.
    assert hard_to_source_part_reason("O-Ring, Packing, Commercial") is None
    assert hard_to_source_part_reason("Commercially Available Gasket Assortment") is None
    assert excluded_scope_reason("O-Ring Kit, Various Sizes") is None
    assert excluded_scope_reason("COTS Office Chairs") is None
    # Place-name Apache is not the AH-64.
    assert hard_to_source_part_reason("Fort Apache Agency - UTVs") is None
    assert hard_to_source_part_reason("AH-64 Apache Tail Rotor")
    # Overseas / OCONUS ship-to out; domestic US stays in.
    assert overseas_shipping_reject_reason("Ship to Ramstein AB, Germany")
    assert overseas_shipping_reject_reason("Delivery OCONUS Japan")
    assert overseas_shipping_reject_reason("Ship to APO AE 09094")
    assert overseas_shipping_reject_reason("Deliver to Denver, CO 80202") is None
    assert excluded_scope_reason("Generators FOB Destination Fort Bragg, NC") is None


def test_hard_to_source_from_free_docs_ignores_packaging_milstd():
    from m3.research.product_discovery_config import hard_to_source_from_free_docs

    # Common DoD packaging boilerplate must not kill a commercial buy.
    assert (
        hard_to_source_from_free_docs(
            "Commercial O-Ring Assortment",
            "Marking shall be in accordance with MIL-STD-129. Pack per MIL-STD-2073.",
        )
        is None
    )
    # Platform / mil-spec in the free PDF text still kills.
    assert hard_to_source_from_free_docs(
        "Packing",
        "This solicitation is for C-130 aircraft parts kit NSN 1234.",
    )
    assert hard_to_source_from_free_docs(
        "Seal",
        "Item is source controlled. No commercial equivalent authorized.",
    )
    assert hard_to_source_from_free_docs(
        "Supplies",
        "Ship to: Ramstein AB, Germany",
    )
    # Packaging barrier / film specs are not the product buy.
    assert (
        hard_to_source_from_free_docs(
            "Gyroscope, Rate",
            "Preserve and pack in accordance with MIL-PRF-121. Mark per MIL-STD-129.",
        )
        is None
    )
    # Free-doc body must not kill on place names or lone section "B-2" labels.
    assert (
        hard_to_source_from_free_docs(
            "Fort Apache Agency - UTVs",
            "Buyer: Fort Apache Agency. Deliver UTVs to the motor pool.",
        )
        is None
    )
    assert (
        hard_to_source_from_free_docs(
            "ARSR4 Collector Power Supply Test Station",
            "See Attachment B-2 for wiring diagrams. No aircraft parts.",
        )
        is None
    )
    assert hard_to_source_from_free_docs(
        "Power Supply",
        "Replacement power module for B-2 Spirit airframe.",
    )
