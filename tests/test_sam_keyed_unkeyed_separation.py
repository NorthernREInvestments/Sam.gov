"""Keyed vs unkeyed SAM accounting, date clamp, exhaustion evidence rules."""

from __future__ import annotations

import json
import os
from datetime import date, timedelta
from unittest.mock import patch

import pytest


def test_clamp_posted_window_rejects_over_one_year():
    from m3.research.sam_client import clamp_posted_window

    end = date(2026, 12, 13)
    start = end - timedelta(days=400)
    clamped_from, clamped_to = clamp_posted_window(start, end)
    assert clamped_to == end
    assert (clamped_to - clamped_from).days == 364


def test_unkeyed_budget_prefers_dedicated_env(monkeypatch, tmp_path):
    from m3 import config as cfg
    from m3.research import sam_budget as budget

    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("SAM_UNKEYED_ATTACHMENT_BUDGET", "2500")
    monkeypatch.setenv("SAM_PDF_DOWNLOAD_BUDGET", "900")
    cfg.get_settings.cache_clear()
    assert budget.unkeyed_attachment_daily_budget() == 2500
    assert budget.pdf_daily_budget() == 2500
    cfg.get_settings.cache_clear()


def test_soft_ignore_does_not_hard_stop_at_1000(monkeypatch, tmp_path):
    from m3 import config as cfg
    from m3.research import sam_budget as budget

    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("SAM_PDF_DOWNLOAD_BUDGET", "900")
    monkeypatch.setenv("SAM_PDF_IGNORE_SOFT_CAP", "1")
    monkeypatch.setenv("SAM_UNKEYED_SOFT_IGNORE_CEILING", "5000")
    cfg.get_settings.cache_clear()
    # Simulate 1200 keeps — old logic blocked at 1000; new allows until safety valve.
    budget.record_spend(budget.KIND_PDF, 1200, meta={"t": "bulk"})
    assert budget.can_spend(budget.KIND_PDF, 1, ceiling=900) is True
    budget.record_spend(budget.KIND_PDF, 3800, meta={"t": "more"})  # total 5000
    assert budget.can_spend(budget.KIND_PDF, 1, ceiling=900) is False
    cfg.get_settings.cache_clear()


def test_exhaustion_report_requires_429_evidence(monkeypatch, tmp_path):
    from m3 import config as cfg
    from m3.research import sam_budget as budget
    from m3.research import sam_http_telemetry as telem

    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("SAM_DAILY_API_BUDGET", "100")
    monkeypatch.setenv("SAM_PDF_DOWNLOAD_BUDGET", "900")
    cfg.get_settings.cache_clear()
    budget.record_spend(budget.KIND_SEARCH, 100, meta={"status": 200})
    # Hit the configured unkeyed ceiling (900 in this test env).
    budget.record_spend(budget.KIND_PDF, 900, meta={"status": 200})
    rep = telem.exhaustion_report()
    assert rep["keyed"]["ceiling_reached"] is True
    assert rep["keyed"]["gsa_daily_quota_exhausted"] is False
    assert rep["unkeyed"]["ceiling"] == 900
    assert rep["unkeyed"]["ceiling_reached"] is True
    assert rep["unkeyed"]["gsa_daily_quota_exhausted"] is False
    assert rep["unkeyed"]["operational_cap_only"] is True
    assert rep["never_report_api_exhaustion_without_429"] is True
    cfg.get_settings.cache_clear()


def test_http_telemetry_records_rate_headers(monkeypatch, tmp_path):
    from m3 import config as cfg
    from m3.research import sam_http_telemetry as telem

    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    cfg.get_settings.cache_clear()
    telem.record_http_event(
        traffic=telem.TRAFFIC_UNKEYED,
        endpoint="https://sam.gov/api/prod/opps/v3/opportunities/resources/files/x/download",
        status_code=200,
        headers={"Content-Type": "application/pdf", "X-RateLimit-Remaining": "999"},
        meta={"op": "download"},
    )
    path = tmp_path / "sam_ledger" / "sam_http_requests.jsonl"
    assert path.is_file()
    row = json.loads(path.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert row["traffic"] == "unkeyed"
    assert row["status_code"] == 200
    assert row["rate_limit_headers"]["x-ratelimit-remaining"] == "999"
    cfg.get_settings.cache_clear()


def test_note_429_arms_backoff(monkeypatch, tmp_path):
    from m3 import config as cfg
    from m3.research import sam_http_telemetry as telem

    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    cfg.get_settings.cache_clear()
    telem.clear_rate_limit_backoff()
    ev = telem.note_http_429(
        telem.TRAFFIC_KEYED,
        endpoint="https://api.sam.gov/opportunities/v2/search",
        headers={"Retry-After": "2"},
        body_prefix="Too Many Requests",
    )
    assert ev["retry_after_seconds"] == 2.0
    assert telem.backoff_remaining_seconds(telem.TRAFFIC_KEYED) > 0
    assert telem.has_429_evidence_today(telem.TRAFFIC_KEYED) is True
    rep = telem.exhaustion_report()
    assert rep["keyed"]["gsa_daily_quota_exhausted"] is True
    telem.clear_rate_limit_backoff()
    cfg.get_settings.cache_clear()
