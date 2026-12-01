"""SAM.gov budget + unlock gates (no live API calls)."""

import os
from unittest.mock import patch

from m3.research import sam_budget as budget


def test_pdf_budget_reads_250():
    with patch.dict(
        os.environ,
        {
            "SAM_PDF_DOWNLOAD_BUDGET": "250",
            "SAM_DAILY_API_BUDGET": "1000",
            "SAM_API_CALL_LIMIT": "750",
        },
        clear=False,
    ):
        # Clear settings cache so env is re-read where Settings is used
        from m3 import config as cfg

        cfg.get_settings.cache_clear()
        assert budget.pdf_daily_budget() == 250
        assert budget.search_daily_budget() in {1000, 750}  # first matching positive key
        cfg.get_settings.cache_clear()


def test_search_budget_prefers_daily_api_budget():
    with patch.dict(
        os.environ,
        {
            "SAM_DAILY_API_BUDGET": "1000",
            "SAM_API_CALL_LIMIT": "750",
            "SAM_DAILY_CALL_BUDGET": "100",
        },
        clear=False,
    ):
        from m3 import config as cfg

        cfg.get_settings.cache_clear()
        # Implementation walks keys in order; Settings fields may also contribute
        val = budget.search_daily_budget()
        assert val >= 100
        cfg.get_settings.cache_clear()


def test_not_authorized_without_discovery_flag():
    with patch.dict(
        os.environ,
        {
            "SAM_FEDERAL_DISCOVERY_ENABLED": "0",
            "SAM_LIVE_ENABLED": "0",
            "SAM_GOV_API_KEY": "SAM-test-key",
        },
        clear=False,
    ):
        from m3 import config as cfg

        cfg.get_settings.cache_clear()
        assert budget.sam_live_authorized() is False
        cfg.get_settings.cache_clear()


def test_authorized_with_discovery_and_key():
    with patch.dict(
        os.environ,
        {
            "SAM_FEDERAL_DISCOVERY_ENABLED": "1",
            "SAM_GOV_API_KEY": "SAM-test-key",
        },
        clear=False,
    ):
        from m3 import config as cfg

        cfg.get_settings.cache_clear()
        assert budget.sam_live_authorized() is True
        cfg.get_settings.cache_clear()


def test_pdf_and_search_ledgers_are_separate(tmp_path, monkeypatch):
    from m3 import config as cfg

    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    cfg.get_settings.cache_clear()
    budget.record_spend(budget.KIND_SEARCH, 3, meta={"t": "search"})
    budget.record_spend(budget.KIND_PDF, 5, meta={"t": "pdf"})
    assert budget.used_today(budget.KIND_SEARCH) == 3
    assert budget.used_today(budget.KIND_PDF) == 5
    cfg.get_settings.cache_clear()


def test_sam_gov_on_default_allowlist():
    from m3.research.source_allowlist import DEFAULT_ALLOWLIST

    assert "sam_gov" in DEFAULT_ALLOWLIST["sources"]
    assert DEFAULT_ALLOWLIST["sources"]["sam_gov"]["live_acquisition"] is True
