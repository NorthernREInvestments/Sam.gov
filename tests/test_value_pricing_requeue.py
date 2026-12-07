"""Value-gap seats must requeue for verified hist/catalog $ — not invent benches."""

from m3.research.auto_pipeline import (
    _VALUE_GAP_HOLD_PREFIXES,
    _award_verified_unit_source,
    _count_usable_hist_unit_prices,
    _has_value_gap,
    _historical_usable_for_worth,
)


def test_has_value_gap_blocker():
    assert _has_value_gap(["value_unproven_above_worth_floor"], {}) is True
    assert _has_value_gap(["insufficient_commercial_evidence"], {}) is True
    assert _has_value_gap(["deadline_not_open"], {}) is False


def test_has_value_gap_audit_hold_reason():
    raw = {"owner_worth_hold_reason": "audit_demote_unverified_commercial_bench"}
    assert _has_value_gap([], raw) is True
    assert any(
        raw["owner_worth_hold_reason"].startswith(p) for p in _VALUE_GAP_HOLD_PREFIXES
    )


def test_has_value_gap_unknown_after_docs():
    raw = {
        "documents_read": True,
        "value_research": {"class": "value_unknown", "amount": None},
        "dual_pass": {},
    }
    assert _has_value_gap([], raw) is True


def test_bench_awards_never_count_as_verified():
    bench = {
        "award_id": "BENCH-N6426727Q4013",
        "source": "commercial_or_manufacturer_price",
        "unit_price": 25000.0,
        "quantity_verified": True,
        "match_class": "comparable",
    }
    assert _award_verified_unit_source(bench) is False
    assert _count_usable_hist_unit_prices([bench]) == 0
    assert _historical_usable_for_worth({"awards": [bench]}) is False


def test_usaspending_award_counts_as_verified():
    real = {
        "award_id": "1305M225P0226",
        "source": "usaspending",
        "source_url": "https://www.usaspending.gov/award/CONT_AWD_1305M225P0226_1330_-NONE-_-NONE-",
        "unit_price": 2540.0,
        "quantity_verified": True,
        "match_class": "exact_product",
    }
    assert _award_verified_unit_source(real) is True
    assert _count_usable_hist_unit_prices([real]) == 1
    assert _historical_usable_for_worth({"awards": [real]}) is True
