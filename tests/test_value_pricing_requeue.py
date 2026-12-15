"""Value-gap seats must requeue for verified hist/catalog $ — not invent benches."""

from m3.research.auto_pipeline import (
    ACTION_HISTORICAL,
    _HIST_FALSE_REOPEN_MAX,
    _VALUE_GAP_HOLD_PREFIXES,
    _VALUE_PRICING_REQUEUE_MAX,
    _award_verified_unit_source,
    _count_usable_hist_unit_prices,
    _has_value_gap,
    _historical_usable_for_worth,
    _pricing_requeue_exhausted,
    bulk_reopen_false_research_completions,
    retire_exhausted_hist_pricing_loop,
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


def test_pricing_requeue_exhausted_helpers():
    assert _pricing_requeue_exhausted({}) is False
    assert _pricing_requeue_exhausted({"value_pricing_requeue_count": 2}) is False
    assert _pricing_requeue_exhausted(
        {"value_pricing_requeue_count": _VALUE_PRICING_REQUEUE_MAX}
    ) is True
    assert _pricing_requeue_exhausted({"value_pricing_requeue_exhausted": True}) is True


def test_retire_exhausted_clears_hist_refresh(monkeypatch):
    class _Opp:
        id = "00000000-0000-0000-0000-000000000001"
        status = "researching"
        readiness_stage = None
        raw_evidence = {
            "value_pricing_requeue_count": _VALUE_PRICING_REQUEUE_MAX,
            "value_pricing_requeue_exhausted": True,
            "historical_refresh": {"requested_at": "2099-01-01T00:00:00+00:00"},
            "historical_research": {"at": "2026-01-01T00:00:00+00:00", "usable_unit_prices": 0, "awards": []},
            "auto_pipeline": {
                "completed": [ACTION_HISTORICAL, "supplier_research", "value_research"],
                "next_action": ACTION_HISTORICAL,
            },
            "dual_pass": {"complete": True, "coverage": {"pages_analyzed": 3}},
            "commercial_market_pricing": {"attempted": True},
            "supplier_research": {"research_usable": False},
            "value_research": {"class": "value_unknown"},
            "doc_capture": {"status": "researched", "text_chars": 100},
        }

    opp = _Opp()
    monkeypatch.setattr(
        "m3.research.auto_pipeline._no_analyzable_local_package", lambda raw: False
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline._dual_fully_evaluated", lambda raw: True
    )
    out = retire_exhausted_hist_pricing_loop(opp)
    assert out["retired"] is True
    assert "historical_refresh" not in opp.raw_evidence
    assert ACTION_HISTORICAL in (opp.raw_evidence.get("auto_pipeline") or {}).get("completed", [])
    assert (opp.raw_evidence.get("auto_pipeline") or {}).get("next_action") != ACTION_HISTORICAL


def test_bulk_reopen_skips_exhausted_hist(monkeypatch):
    class _Opp:
        id = "00000000-0000-0000-0000-000000000002"
        status = "researching"
        deadline_at = None
        raw_evidence = {
            "value_pricing_requeue_exhausted": True,
            "value_pricing_requeue_count": _VALUE_PRICING_REQUEUE_MAX,
            "historical_research": {"usable_unit_prices": 0, "awards": []},
            "auto_pipeline": {
                "completed": [ACTION_HISTORICAL],
                "next_action": "idle",
            },
            "dual_pass": {"complete": True, "line_items": [{"qty": 1}]},
        }

    class _Q:
        def filter(self, *a, **k):
            return self

        def order_by(self, *a, **k):
            return self

        def limit(self, *a, **k):
            return self

        def all(self):
            return [_Opp()]

    class _DB:
        def query(self, *a, **k):
            return _Q()

        def add(self, *a, **k):
            return None

        def commit(self):
            return None

    out = bulk_reopen_false_research_completions(_DB(), limit=10)
    assert out["reopened"] == 0
    assert out["skipped_exhausted"] >= 1
    assert _HIST_FALSE_REOPEN_MAX >= 1
