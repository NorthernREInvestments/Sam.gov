"""Back-to-back NextBid metered errors → emergency stop + audit. No live calls."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from m3.research import nextbid_controller as ctrl
from m3.research.nextbid_killswitch import clear_emergency_stop, engage_emergency_stop, emergency_stop_status


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXTBID_ENABLED", "true")
    monkeypatch.setenv("NEXTBID_EMERGENCY_STOP", "false")
    monkeypatch.setenv("NEXTBID_API_KEY", "test_key_not_real")
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    from m3.config import get_settings

    get_settings.cache_clear()
    clear_emergency_stop(owner_authorized=True)
    ctrl.reset_metered_error_streak()
    ctrl.write_owner_authorization(authorized=True, note="test_b2b")
    ctrl.save_budget_state(
        {
            "day": str(__import__("datetime").date.today()),
            "day_used": 0,
            "month_used_local": 0,
            "jobs": {},
            "account_remaining": 5000,
            "account_used": 1000,
            "account_allowance": 6000,
            "reconciled_provider_used": 1000,
            "local_metered_since_reconcile": 0,
            "provider_discrepancy_stop": False,
        }
    )
    token = ctrl.set_acquisition_decision(ctrl.approved_test_acquisition_decision())
    yield
    ctrl.reset_acquisition_decision(token)
    ctrl.reset_metered_error_streak()
    get_settings.cache_clear()


def _error_resp(status: int) -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.status_code = status
    mock_resp.headers = {"x-quota-remaining": "4999", "x-usage-used": "1001", "x-units": "1"}
    mock_resp.text = f'{{"ok":false,"status":{status}}}'
    mock_resp.json.return_value = {"ok": False, "status": status}
    return mock_resp


def test_two_consecutive_5xx_trips_emergency_stop(monkeypatch):
    monkeypatch.setattr(ctrl, "check_provider_usage_discrepancy", lambda **kw: None)
    with patch("m3.research.nextbid_response_store.persist_paid_response", return_value=None), patch(
        "m3.research.nextbid_response_store.lookup_cached_response", return_value=None
    ), patch(
        "m3.research.nextbid_response_store.try_begin_inflight", return_value=True
    ), patch(
        "m3.research.nextbid_response_store.end_inflight", return_value=None
    ), patch.object(ctrl, "_http") as http_factory:
        client = MagicMock()
        client.request.return_value = _error_resp(503)
        http_factory.return_value = client

        with pytest.raises(ctrl.NextBidControllerError, match="back_to_back_metered_errors"):
            ctrl.metered_request(
                "GET",
                "/opportunities",
                job_id="job-b2b",
                endpoint="search",
                params={"q": "a"},
                use_cache=False,
                max_retries=1,
            )

    st = emergency_stop_status()
    assert st.get("file_flag") and st["file_flag"].get("engaged")
    assert st["file_flag"].get("reason") == "back_to_back_metered_errors"
    audit = ctrl._error_audit_path()
    assert audit.exists()
    body = audit.read_text(encoding="utf-8")
    assert "back_to_back_metered_errors" in body
    assert "503" in body


def test_success_resets_streak(monkeypatch):
    monkeypatch.setattr(ctrl, "check_provider_usage_discrepancy", lambda **kw: None)
    ok = MagicMock()
    ok.status_code = 200
    ok.headers = {"x-quota-remaining": "4998", "x-usage-used": "1002", "x-units": "1"}
    ok.text = '{"ok":true,"results":[]}'
    ok.json.return_value = {"ok": True, "results": []}

    with patch("m3.research.nextbid_response_store.persist_paid_response", return_value=None), patch(
        "m3.research.nextbid_response_store.lookup_cached_response", return_value=None
    ), patch(
        "m3.research.nextbid_response_store.try_begin_inflight", return_value=True
    ), patch(
        "m3.research.nextbid_response_store.end_inflight", return_value=None
    ), patch.object(ctrl, "_http") as http_factory:
        client = MagicMock()
        # one error then success — streak must clear
        client.request.side_effect = [_error_resp(500), ok]
        http_factory.return_value = client

        with pytest.raises(ctrl.NextBidControllerError, match="request_failed"):
            ctrl.metered_request(
                "GET",
                "/opportunities",
                job_id="job-b2b-1",
                endpoint="search",
                params={"q": "err1"},
                use_cache=False,
                max_retries=0,
            )
        assert ctrl.metered_error_streak_status()["streak"] == 1

        out = ctrl.metered_request(
            "GET",
            "/opportunities",
            job_id="job-b2b-2",
            endpoint="search",
            params={"q": "ok"},
            use_cache=False,
            max_retries=0,
        )
        assert out.get("ok") is True
        assert ctrl.metered_error_streak_status()["streak"] == 0
