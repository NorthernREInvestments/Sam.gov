"""Guards for the 2026-12-18 pool-exhaustion / repair-elimination incident."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from m3.research import auto_pipeline as ap


def test_dual_pass_in_progress_detects_partial_run():
    assert ap._dual_pass_in_progress({"dual_pass": {"in_progress": True}}) is True
    assert ap._dual_pass_in_progress({"dual_pass": {"in_progress": "true"}}) is True


def test_dual_pass_in_progress_false_when_complete_or_absent():
    assert ap._dual_pass_in_progress({"dual_pass": {"in_progress": False}}) is False
    assert ap._dual_pass_in_progress({"dual_pass": {}}) is False
    assert ap._dual_pass_in_progress({}) is False


@pytest.mark.parametrize(
    "env_value,expected",
    [(None, 8), ("", 8), ("4", 4), ("0", 1), ("99", 16), ("junk", 8)],
)
def test_free_step_worker_cap_default_and_clamp(monkeypatch, env_value, expected):
    if env_value is None:
        monkeypatch.delenv("M3_FREE_STEP_WORKERS", raising=False)
    else:
        monkeypatch.setenv("M3_FREE_STEP_WORKERS", env_value)
    assert ap.free_step_worker_cap() == expected


def test_bulk_repair_skips_elimination_while_dual_pass_running():
    """SPRDL1-style case: funnel flag set, dual-pass still in progress -> not eliminated."""
    opp = SimpleNamespace(
        id="opp-1",
        status="saved",
        deadline_at=None,
        raw_evidence={
            "funnel_eliminated": True,
            "research_status": "",
            "dual_pass": {"in_progress": True, "segments_processed": 16, "segments_total": 17},
        },
    )
    db = MagicMock()
    (
        db.query.return_value.filter.return_value.filter.return_value
        .order_by.return_value.limit.return_value.all.return_value
    ) = [opp]

    result = ap.bulk_repair_incorrect_idle(db, limit=10)

    assert result["skipped_active_dual"] == 1
    assert result["eliminated"] == 0
    assert opp.raw_evidence["research_status"] == ""
    assert "research_status" in opp.raw_evidence
