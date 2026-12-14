"""Absolute OpenAI $2/day and $60/month hard caps + preferred $1.50 band."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest


def test_clamp_daily_and_monthly():
    from m3.research.budget import (
        ABSOLUTE_DAILY_USD,
        ABSOLUTE_MONTHLY_USD,
        clamp_daily_budget_usd,
        clamp_monthly_budget_usd,
    )

    assert clamp_daily_budget_usd(99) == float(ABSOLUTE_DAILY_USD)
    assert clamp_daily_budget_usd(1.5) == 1.5
    assert clamp_monthly_budget_usd(500) == float(ABSOLUTE_MONTHLY_USD)
    assert clamp_monthly_budget_usd(60) == 60.0


def test_update_owner_policy_cannot_exceed_absolute(tmp_path, monkeypatch):
    from m3 import config as cfg
    from m3.research import budget as b

    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    cfg.get_settings.cache_clear()

    policy = MagicMock()
    policy.daily_budget_usd = 1.0
    policy.monthly_budget_usd = 30.0
    policy.per_user_daily_budget_usd = 1.0
    policy.per_job_budget_usd = 0.5
    policy.paid_research_enabled = True

    db = MagicMock()
    with patch.object(b, "ensure_budget_policy", return_value=policy):
        with patch("m3.policy.owner_settings.save_owner_settings"):
            out = b.update_owner_policy(
                db,
                actor_id=MagicMock(),
                daily_budget_usd=50.0,
                monthly_budget_usd=500.0,
            )
    assert float(out.daily_budget_usd) == 2.0
    assert float(out.monthly_budget_usd) == 60.0
    cfg.get_settings.cache_clear()


def test_priority_stage_helper():
    from m3.research.budget import _is_priority_spend

    assert _is_priority_spend({"stage": "dual_pass"}, "dual_pass") is True
    assert _is_priority_spend({"stage": "checklist_triage"}, "checklist_triage") is False
    assert _is_priority_spend({"priority": True}, "anything") is True


def test_batch_suitability_default_off():
    from m3.research.openai_batch import batch_suitability

    out = batch_suitability(stage="historical_validation", deadline_at=None)
    assert out["use_batch"] is False
    assert out["enabled"] is False


def test_keyed_alloc_discovery_cap(tmp_path, monkeypatch):
    from m3 import config as cfg
    from m3.research import sam_budget as sb
    from m3.research import sam_keyed_alloc as alloc

    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("SAM_DAILY_API_BUDGET", "100")
    cfg.get_settings.cache_clear()
    snap = alloc.snapshot()
    assert snap["ceiling"] == 100
    assert snap["quotas"]["discovery"] == 40
    assert snap["quotas"]["historical"] == 30
    assert alloc.discovery_call_cap() == 40
    assert alloc.can_use("discovery", 40) is True
    # Bulk discovery stays on own quota; can_use may flex for one-off calls.
    assert alloc.can_use("discovery", 41) is True  # flex from other unused
    cfg.get_settings.cache_clear()


def test_keyed_alloc_hist_cannot_borrow_discovery(tmp_path, monkeypatch):
    from m3 import config as cfg
    from m3.research import sam_keyed_alloc as alloc

    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("SAM_DAILY_API_BUDGET", "100")
    cfg.get_settings.cache_clear()
    # Exhaust historical + amendments + reserve quotas without touching discovery.
    for _ in range(30):
        alloc.record_use("historical", 1)
    for _ in range(15):
        alloc.record_use("amendments", 1)
    for _ in range(15):
        alloc.record_use("reserve", 1)
    # Historical cannot borrow discovery's remaining 40.
    assert alloc.can_use("historical", 1) is False
    # Discovery can still use its own 40.
    assert alloc.can_use("discovery", 1) is True
    cfg.get_settings.cache_clear()


def test_conservative_reserve_covers_max_output():
    from decimal import Decimal

    from m3.research.budget import (
        conservative_reserve_usd,
        estimate_response_cost,
        max_output_tokens_for,
    )

    max_out = max_output_tokens_for("dual_pass")
    reserve = conservative_reserve_usd(
        model="gpt-4o-mini",
        input_chars=3000,
        system_chars=500,
        max_output_tokens=max_out,
        objective="dual_pass",
    )
    # Worst-case bill at the output cap (no safety pad) must be ≤ reserve.
    worst = estimate_response_cost(
        model="gpt-4o-mini",
        input_tokens=(3000 + 500 + 400) // 3,
        output_tokens=max_out,
        web_search_calls=0,
    )
    assert reserve >= worst
    assert reserve >= Decimal("0.005")


def test_no_unmetered_openai_create_without_reserve_helpers():
    """Guardrail: live call sites import reserve_budget (spot-check key modules)."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "m3" / "research"
    must_check = [
        "dual_pass_analysis.py",
        "every_word_doc_read.py",
        "opportunity_checklist_triage.py",
        "openai_client.py",
        "ai_document_analysis.py",
        "command_center.py",
    ]
    for name in must_check:
        src = (root / name).read_text(encoding="utf-8")
        assert "reserve_budget" in src, f"{name} missing reserve_budget"
        assert "max_output_tokens" in src, f"{name} missing max_output_tokens"
