"""TD SYNNEX supplier API client — token URL + probe classification (mocked)."""

from __future__ import annotations

import json
from unittest.mock import patch

from m3.research.supplier_api import (
    SupplierApiCredentials,
    fetch_td_access_token,
    probe_td_synnex,
    sso_token_url_for_api_base,
)


def test_sso_token_url_region():
    assert sso_token_url_for_api_base("https://api.us.tdsynnex.com") == (
        "https://sso.us.tdsynnex.com/oauth2/token"
    )
    assert sso_token_url_for_api_base("https://api.ca.tdsynnex.com") == (
        "https://sso.ca.tdsynnex.com/oauth2/token"
    )


def test_fetch_token_uses_oauth2_path():
    creds = SupplierApiCredentials(
        client_id="cid",
        client_secret="sec",
        api_base_url="https://api.us.tdsynnex.com",
    )
    token_body = json.dumps(
        {"access_token": "tok", "token_type": "Bearer", "expires_in": 3600}
    ).encode()

    def fake_http(method, url, **kwargs):
        assert method == "POST"
        assert url.endswith("/oauth2/token")
        assert "sso.us.tdsynnex.com" in url
        return 200, json.loads(token_body), token_body

    with patch("m3.research.supplier_api._http_json", side_effect=fake_http):
        out = fetch_td_access_token(creds)
    assert out["ok"] is True
    assert out["access_token"] == "tok"


def test_probe_ready_with_webservice_price():
    creds = SupplierApiCredentials(
        client_id="cid",
        client_secret="sec",
        api_base_url="https://api.us.tdsynnex.com",
        supplier_name="TD SYNNEX",
    )

    def fake_http(method, url, **kwargs):
        if url.endswith("/oauth2/token"):
            return (
                200,
                {"access_token": "aaa.bbb.ccc", "expires_in": 100},
                b'{"access_token":"aaa.bbb.ccc"}',
            )
        if "/api/v1/cloud/vendors" in url or "/api/v1/customers" in url:
            return 200, {"data": []}, b'{"data":[]}'
        if "/api/v1/webservice/json/GetPriceAvailability" in url:
            body = {
                "version": 2.0,
                "customerNo": 824619,
                "PriceAvailabilityList": [
                    {
                        "synnexSKU": 5500012,
                        "mfgPN": "PB-GXT34-1500VA",
                        "status": "Active",
                        "description": "UPS",
                        "price": "2190.00",
                    }
                ],
            }
            return 200, body, json.dumps(body).encode()
        return (
            404,
            {"data": {"errorCode": "no_upstream_api_found"}},
            b'{"data":{"errorCode":"no_upstream_api_found"}}',
        )

    with patch("m3.research.supplier_api._http_json", side_effect=fake_http):
        with patch("m3.research.supplier_api._jwt_claims", return_value={"scope": []}):
            out = probe_td_synnex(creds)
    assert out["auth_ok"] is True
    assert out["stellr_ok"] is True
    assert out["hardware_pa_ok"] is True
    assert out["status"] == "ready"
    assert out["price_probe"]["unit_price"] == 2190.0
