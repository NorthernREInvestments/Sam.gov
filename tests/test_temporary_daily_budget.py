"""Same-day OpenAI ceiling bump + auto-revert (no live spend)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from m3.research import budget as b


def test_enforce_reverts_when_until_passed(tmp_path, monkeypatch):
    path = tmp_path / "openai_temporary_daily_budget.json"
    until = datetime.now(timezone.utc) - timedelta(minutes=1)
    path.write_text(
        json.dumps(
            {
                "authorized": True,
                "daily_usd": 2.0,
                "per_user_daily_usd": 2.0,
                "baseline_daily_usd": 1.0,
                "baseline_per_user_daily_usd": 1.0,
                "until_utc": until.isoformat(),
                "active": True,
                "reverted": False,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(b, "temporary_daily_budget_path", lambda: path)

    policy = MagicMock()
    policy.daily_budget_usd = 2.0
    policy.per_user_daily_budget_usd = 2.0
    db = MagicMock()
    db.query.return_value.order_by.return_value.first.return_value = policy

    with patch("m3.policy.owner_settings.save_owner_settings"):
        out = b.enforce_temporary_daily_budget_window(db)

    assert out["action"] == "reverted_to_baseline"
    assert out["daily_budget_usd"] == 1.0
    assert policy.daily_budget_usd == 1.0
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["reverted"] is True
    assert saved["active"] is False


def test_enforce_stays_active_before_until(tmp_path, monkeypatch):
    path = tmp_path / "openai_temporary_daily_budget.json"
    until = datetime.now(timezone.utc) + timedelta(hours=2)
    path.write_text(
        json.dumps(
            {
                "authorized": True,
                "daily_usd": 2.0,
                "per_user_daily_usd": 2.0,
                "baseline_daily_usd": 1.0,
                "baseline_per_user_daily_usd": 1.0,
                "until_utc": until.isoformat(),
                "active": True,
                "reverted": False,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(b, "temporary_daily_budget_path", lambda: path)

    policy = MagicMock()
    policy.daily_budget_usd = 2.0
    db = MagicMock()
    db.query.return_value.order_by.return_value.first.return_value = policy

    out = b.enforce_temporary_daily_budget_window(db)
    assert out["action"] == "active"
    assert out["daily_usd"] == 2.0
    assert out["seconds_remaining"] > 0
