"""Live supplier pricing API clients (TD SYNNEX Partner / Stellr OAuth).

Credentials Sam stores on the supplier record:
- api_key = Developer Portal Client ID
- api_secret = Client Secret
- api_base_url = regional API host (default https://api.us.tdsynnex.com)

Auth: POST {sso}/oauth2/token with client_credentials.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

DEFAULT_TD_API_BASE = "https://api.us.tdsynnex.com"
# Partner OpenAPI lists /oauth2/v1/token on sso.us; /oauth2/token also works in prod.
DEFAULT_TD_SSO_TOKEN = "https://sso.us.tdsynnex.com/oauth2/token"
DEFAULT_TD_SSO_TOKEN_V1 = "https://sso.us.tdsynnex.com/oauth2/v1/token"

# Paths that confirm the OAuth app can reach TD SYNNEX (Stellr/cloud surface).
_TD_AUTH_PROBE_PATHS = (
    "/api/v1/cloud/vendors",
    "/api/v1/customers",
    "/api/v1/cloud/customers",
)

# Official Partner API (openapi: TD SYNNEX Partner API).
# Spec checked into m3/research/vendor/td_synnex_partner_openapi.json.
_TD_PRICE_PATH = "/api/v1/webservice/json/GetPriceAvailability"
_TD_AVAIL_PATH = "/api/v1/webservice/json/GetAvailability"
_TD_PRICE_PATHS = (_TD_PRICE_PATH,)


@dataclass(frozen=True)
class SupplierApiCredentials:
    client_id: str
    client_secret: str
    api_base_url: str = DEFAULT_TD_API_BASE
    account_id: str | None = None
    supplier_name: str | None = None


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def credentials_from_supplier(supplier: Any) -> SupplierApiCredentials | None:
    client_id = (getattr(supplier, "api_key", None) or "").strip()
    client_secret = (getattr(supplier, "api_secret", None) or "").strip()
    if not client_id or not client_secret:
        return None
    base = (getattr(supplier, "api_base_url", None) or "").strip() or DEFAULT_TD_API_BASE
    return SupplierApiCredentials(
        client_id=client_id,
        client_secret=client_secret,
        api_base_url=base.rstrip("/"),
        account_id=(getattr(supplier, "api_account_id", None) or "").strip() or None,
        supplier_name=(getattr(supplier, "name", None) or "").strip() or None,
    )


def is_td_synnex_supplier(name: str | None, base_url: str | None = None) -> bool:
    blob = f"{name or ''} {base_url or ''}".lower()
    return "td synnex" in blob or "tdsynnex" in blob or "synnex" in blob


def sso_token_url_for_api_base(api_base_url: str) -> str:
    host = (urlparse(api_base_url).hostname or "").lower()
    if host.startswith("api.ca.") or ".ca." in host:
        return "https://sso.ca.tdsynnex.com/oauth2/token"
    if "api-uat" in host or host.startswith("api-uat."):
        # Sandbox tokens still come from regional SSO in practice; keep US SSO.
        return DEFAULT_TD_SSO_TOKEN
    return DEFAULT_TD_SSO_TOKEN


def _http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    form: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> tuple[int | None, Any, bytes]:
    data: bytes | None = None
    hdrs = dict(headers or {})
    if form is not None:
        data = urlencode(form).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    elif json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, method=method.upper())
    for k, v in hdrs.items():
        req.add_header(k, v)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            parsed: Any = None
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                parsed = None
            return int(resp.status), parsed, raw
    except HTTPError as e:
        raw = b""
        try:
            raw = e.read()
        except Exception:
            raw = str(e).encode("utf-8", errors="replace")
        parsed = None
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            parsed = None
        return int(getattr(e, "code", 0) or 0) or None, parsed, raw
    except URLError as e:
        return None, None, str(e).encode("utf-8", errors="replace")
    except Exception as e:
        return None, None, str(e).encode("utf-8", errors="replace")


def _jwt_claims(token: str) -> dict[str, Any]:
    try:
        part = token.split(".")[1]
        pad = "=" * ((4 - len(part) % 4) % 4)
        return json.loads(base64.urlsafe_b64decode(part + pad))
    except Exception:
        return {}


def fetch_td_access_token(creds: SupplierApiCredentials) -> dict[str, Any]:
    primary = sso_token_url_for_api_base(creds.api_base_url)
    # OpenAPI documents /oauth2/v1/token; keep /oauth2/token as first try (known-good).
    token_urls = [primary]
    if primary.endswith("/oauth2/token"):
        token_urls.append(primary.replace("/oauth2/token", "/oauth2/v1/token"))
    elif primary == DEFAULT_TD_SSO_TOKEN:
        token_urls.append(DEFAULT_TD_SSO_TOKEN_V1)
    form = {
        "grant_type": "client_credentials",
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
    }
    last: dict[str, Any] = {"ok": False, "token_url": primary, "error": "token_request_failed"}
    for token_url in token_urls:
        status, parsed, raw = _http_json("POST", token_url, form=form)
        if status == 200 and isinstance(parsed, dict) and parsed.get("access_token"):
            token = str(parsed["access_token"])
            claims = _jwt_claims(token)
            return {
                "ok": True,
                "token_url": token_url,
                "access_token": token,
                "token_type": parsed.get("token_type") or "Bearer",
                "expires_in": parsed.get("expires_in"),
                "scope": claims.get("scope"),
                "client_id": claims.get("client_id") or claims.get("oauth_client_id"),
            }
        err = ""
        if isinstance(parsed, dict):
            err = str(parsed.get("error_description") or parsed.get("error") or parsed)[:300]
        else:
            err = raw.decode("utf-8", errors="replace")[:300]
        last = {
            "ok": False,
            "token_url": token_url,
            "status": status,
            "error": err or "token_request_failed",
        }
    return last


def _error_code(parsed: Any, raw: bytes) -> str:
    if isinstance(parsed, dict):
        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
        code = data.get("errorCode") or data.get("error") or parsed.get("errorCode")
        if code:
            return str(code)
        msg = str(data.get("errorMessage") or "")
        if "no_upstream" in msg:
            return "no_upstream_api_found"
    text = raw.decode("utf-8", errors="replace")
    if "no_upstream_api_found" in text:
        return "no_upstream_api_found"
    if "No static resource" in text:
        return "static_not_found"
    return ""


def _td_authed_get(creds: SupplierApiCredentials, token: str, path: str) -> tuple[int | None, Any, bytes]:
    url = f"{creds.api_base_url.rstrip('/')}{path}"
    return _http_json(
        "GET",
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
    )


def _td_authed_post(
    creds: SupplierApiCredentials, token: str, path: str, body: dict[str, Any]
) -> tuple[int | None, Any, bytes]:
    url = f"{creds.api_base_url.rstrip('/')}{path}"
    return _http_json(
        "POST",
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
        json_body=body,
    )


def _price_payloads(sku_or_mpn: str, account_id: str | None = None) -> list[dict[str, Any]]:
    """Build GetPriceAvailability bodies per Partner OpenAPI (version 3.0).

    OAuth callers omit customerNo/userName/password — account comes from the token.
    skuList items use synnexSKU (int) and/or mfgPN; up to 100 lines.
    """
    part = sku_or_mpn.strip()
    numeric = part.isdigit()
    payloads: list[dict[str, Any]] = []
    if numeric:
        payloads.append(
            {
                "version": "3.0",
                "skuList": [
                    {"synnexSKU": int(part), "lineNumber": 1, "priceType": "REGULAR"}
                ],
            }
        )
    payloads.append(
        {
            "version": "3.0",
            "skuList": [{"mfgPN": part, "lineNumber": 1}],
        }
    )
    # Compatibility fallbacks used before OpenAPI alignment.
    if numeric:
        payloads.append({"skuList": [{"synnexSKU": part, "qty": 1}]})
    else:
        payloads.append({"skuList": [{"mfgPN": part, "qty": 1}]})
    return payloads


def _pa_rows(parsed: Any) -> list[dict[str, Any]]:
    if not isinstance(parsed, dict):
        return []
    for key in ("PriceAvailabilityList", "priceAvailabilityList", "items", "records"):
        rows = parsed.get(key)
        if isinstance(rows, list):
            return [r for r in rows if isinstance(r, dict)]
    data = parsed.get("data")
    if isinstance(data, dict):
        for key in ("PriceAvailabilityList", "priceAvailabilityList", "records", "items"):
            rows = data.get(key)
            if isinstance(rows, list):
                return [r for r in rows if isinstance(r, dict)]
    return []


def _extract_unit_price(parsed: Any) -> float | None:
    if not isinstance(parsed, dict):
        return None
    if parsed.get("errorMessage"):
        return None
    candidates: list[Any] = []
    for key in ("price", "unitPrice", "resellerPrice", "cost", "netPrice", "yourPrice"):
        if key in parsed:
            candidates.append(parsed.get(key))
    for row in _pa_rows(parsed)[:10]:
        for key in ("price", "unitPrice", "resellerPrice", "cost", "msrp"):
            if key in row:
                candidates.append(row.get(key))
    for c in candidates:
        try:
            v = float(c)
        except Exception:
            continue
        if v > 0:
            return v
    return None


def _pa_response_ok(parsed: Any) -> bool:
    """HTTP 200 can still carry Server.RuntimeError — require a real list or price."""
    if not isinstance(parsed, dict):
        return False
    if parsed.get("errorMessage"):
        return False
    return bool(_pa_rows(parsed)) or _extract_unit_price(parsed) is not None


def probe_td_synnex(creds: SupplierApiCredentials, *, probe_sku: str = "5500012") -> dict[str, Any]:
    """Live connection check: token + Stellr reachability + hardware PA."""
    out: dict[str, Any] = {
        "ok": False,
        "provider": "td_synnex",
        "at": _utc(),
        "api_base_url": creds.api_base_url,
        "auth_ok": False,
        "stellr_ok": False,
        "hardware_pa_ok": False,
        "status": "failed",
        "message": "",
        "next_step": "",
    }
    tok = fetch_td_access_token(creds)
    out["token"] = {
        "ok": bool(tok.get("ok")),
        "token_url": tok.get("token_url"),
        "expires_in": tok.get("expires_in"),
        "scope": tok.get("scope"),
        "error": tok.get("error"),
        "status": tok.get("status"),
    }
    if not tok.get("ok"):
        out["status"] = "auth_failed"
        out["message"] = f"TD SYNNEX login failed: {tok.get('error') or 'invalid credentials'}"
        out["next_step"] = (
            "Confirm Client ID + Client Secret from developer.tdsynnex.com "
            "(Production, United States) and that the base URL is https://api.us.tdsynnex.com."
        )
        return out

    out["auth_ok"] = True
    token = str(tok["access_token"])
    stellr_hits: list[str] = []
    for path in _TD_AUTH_PROBE_PATHS:
        status, parsed, raw = _td_authed_get(creds, token, path)
        if status and status < 400:
            stellr_hits.append(path)
            break
        code = _error_code(parsed, raw)
        if code and code not in {"no_upstream_api_found", "static_not_found"}:
            stellr_hits.append(f"{path}@{status}:{code}")
            break
    out["stellr_ok"] = bool(stellr_hits)
    out["stellr_paths"] = stellr_hits

    pa_detail: dict[str, Any] = {"tried": [], "hit_path": None, "unit_price": None}
    for path in _TD_PRICE_PATHS:
        for body in _price_payloads(probe_sku, creds.account_id)[:2]:
            status, parsed, raw = _td_authed_post(creds, token, path, body)
            code = _error_code(parsed, raw)
            pa_detail["tried"].append({"path": path, "status": status, "error": code or None})
            if status and status < 400 and _pa_response_ok(parsed):
                price = _extract_unit_price(parsed)
                row = (_pa_rows(parsed) or [{}])[0]
                pa_detail["hit_path"] = path
                pa_detail["unit_price"] = price
                pa_detail["sample"] = {
                    "synnexSKU": row.get("synnexSKU"),
                    "mfgPN": row.get("mfgPN"),
                    "status": row.get("status"),
                    "description": row.get("description"),
                }
                out["hardware_pa_ok"] = True
                break
            if status and status < 400 and isinstance(parsed, dict) and parsed.get("errorMessage"):
                pa_detail["reject"] = {
                    "status": status,
                    "error": str(parsed.get("errorMessage")),
                    "detail": str(parsed.get("errorDetail") or "")[:200],
                }
        if out["hardware_pa_ok"]:
            break
    pa_detail["tried"] = pa_detail["tried"][:8]
    out["price_probe"] = pa_detail

    if out["hardware_pa_ok"]:
        out["ok"] = True
        out["status"] = "ready"
        price = pa_detail.get("unit_price")
        out["message"] = (
            f"TD SYNNEX Price & Availability OK"
            + (f" (sample ${price:,.2f})." if isinstance(price, (int, float)) else ".")
        )
        out["next_step"] = "Live hardware price lookups can run during value research."
        return out

    if out["stellr_ok"]:
        out["ok"] = True
        out["status"] = "auth_ok_pa_missing"
        out["message"] = (
            "TD SYNNEX login works, but GetPriceAvailability did not return usable data."
        )
        out["next_step"] = (
            "Confirm Partner API docs path POST /api/v1/webservice/json/GetPriceAvailability "
            "or ask helpdeskus@tdsynnex.com / xmlgroup@tdsynnex.com."
        )
        return out

    out["status"] = "auth_ok_no_apis"
    out["message"] = "Token issued, but no TD SYNNEX API products responded."
    out["next_step"] = (
        "Use the Default Application credentials for your region, or add API products "
        "on the Developer Portal application and retry."
    )
    out["ok"] = True
    return out


def lookup_td_synnex_price(
    creds: SupplierApiCredentials, sku_or_mpn: str
) -> dict[str, Any]:
    """Best-effort live unit price for a TD SKU or manufacturer part number."""
    part = (sku_or_mpn or "").strip()
    if not part:
        return {"ok": False, "error": "missing_part"}
    tok = fetch_td_access_token(creds)
    if not tok.get("ok"):
        return {"ok": False, "error": "auth_failed", "detail": tok.get("error")}
    token = str(tok["access_token"])
    last_detail: dict[str, Any] = {}
    for path in _TD_PRICE_PATHS:
        for body in _price_payloads(part, creds.account_id):
            status, parsed, raw = _td_authed_post(creds, token, path, body)
            if status == 401:
                return {"ok": False, "error": "unauthorized", "path": path}
            code = _error_code(parsed, raw)
            if code in {"no_upstream_api_found", "static_not_found"}:
                break
            if not (status and status < 400):
                continue
            if isinstance(parsed, dict) and parsed.get("errorMessage"):
                last_detail = {
                    "error": "api_error",
                    "detail": str(parsed.get("errorDetail") or parsed.get("errorMessage"))[:240],
                    "path": path,
                }
                continue
            if not _pa_response_ok(parsed):
                continue
            row = (_pa_rows(parsed) or [{}])[0]
            price = _extract_unit_price(parsed)
            row_status = str(row.get("status") or "")
            if price is not None:
                return {
                    "ok": True,
                    "unit_price": price,
                    "path": path,
                    "currency": "USD",
                    "part": part,
                    "synnex_sku": row.get("synnexSKU"),
                    "mfg_pn": row.get("mfgPN"),
                    "description": row.get("description"),
                    "availability_status": row_status,
                    "source": "td_synnex_api",
                    "pricing_tier": "account_supplier_api",
                }
            # Distinguish "TD does not carry this MPN" from parse/entitlement failures.
            if row_status.lower() in {"not found", "notfound", "inactive", "discontinued"}:
                return {
                    "ok": False,
                    "error": "product_not_in_catalog",
                    "path": path,
                    "availability_status": row_status,
                    "synnex_sku": row.get("synnexSKU"),
                    "mfg_pn": row.get("mfgPN") or part,
                    "description": row.get("description"),
                    "part": part,
                }
            return {
                "ok": False,
                "error": "no_price_in_response",
                "path": path,
                "availability_status": row_status,
                "synnex_sku": row.get("synnexSKU"),
                "mfg_pn": row.get("mfgPN"),
                "description": row.get("description"),
                "part": part,
            }
    if last_detail:
        return {"ok": False, **last_detail, "part": part}
    return {"ok": False, "error": "hardware_pa_not_entitled", "part": part}


def probe_supplier_api(supplier: Any) -> dict[str, Any]:
    """Dispatch live probe for a supplier with API credentials on file."""
    if not getattr(supplier, "api_enabled", False):
        return {"ok": False, "status": "disabled", "message": "API access disabled"}
    creds = credentials_from_supplier(supplier)
    if not creds:
        return {
            "ok": False,
            "status": "missing_credentials",
            "message": "Client ID and Client Secret are both required for TD SYNNEX.",
        }
    if is_td_synnex_supplier(creds.supplier_name, creds.api_base_url):
        return probe_td_synnex(creds)
    # Generic: only confirm we can obtain a bearer if secret present (same OAuth shape).
    if re.search(r"tdsynnex\.com", creds.api_base_url, re.I):
        return probe_td_synnex(creds)
    return {
        "ok": True,
        "status": "credentials_saved",
        "provider": "generic",
        "message": "Credentials saved. Live price client is wired for TD SYNNEX; other distributors come next.",
        "at": _utc(),
    }
