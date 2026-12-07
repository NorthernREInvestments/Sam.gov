"""Value-gap seats must requeue for verified hist/catalog $ — not invent benches."""

from m3.research.auto_pipeline import (
    _VALUE_GAP_HOLD_PREFIXES,
    _has_value_gap,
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
