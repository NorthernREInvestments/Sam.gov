"""SAM HTTP telemetry — keyed vs unkeyed, status codes, rate-limit headers.

Evidence rule: never claim SAM daily API exhaustion without a recorded HTTP 429
(or equivalent rate-limit body) for the traffic class in question.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from m3.config import get_settings
from m3.research import sam_budget as budget

_LOCK = threading.RLock()

TRAFFIC_KEYED = "keyed"
TRAFFIC_UNKEYED = "unkeyed"

# Headers GSA / intermediaries may return on throttle (case-insensitive match).
_RATE_HEADER_NAMES = (
    "retry-after",
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
    "ratelimit-limit",
    "ratelimit-remaining",
    "ratelimit-reset",
    "x-rate-limit-limit",
    "x-rate-limit-remaining",
    "x-rate-limit-reset",
)

# In-process backoff state (also mirrored into ledger for other processes).
_backoff_until: dict[str, float] = {TRAFFIC_KEYED: 0.0, TRAFFIC_UNKEYED: 0.0}
_last_429: dict[str, dict[str, Any]] = {}


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _log_path() -> Path:
    p = get_settings().data_root() / "sam_ledger" / "sam_http_requests.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _state_path() -> Path:
    p = get_settings().data_root() / "sam_ledger" / "sam_rate_limit_state.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def extract_rate_limit_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    lower = {str(k).lower(): str(v) for k, v in headers.items()}
    out: dict[str, str] = {}
    for name in _RATE_HEADER_NAMES:
        if name in lower and lower[name]:
            out[name] = lower[name][:120]
    return out


def parse_retry_after_seconds(headers: Mapping[str, str] | None, *, default: float = 60.0) -> float:
    rates = extract_rate_limit_headers(headers)
    raw = (rates.get("retry-after") or "").strip()
    if not raw:
        return float(default)
    try:
        return max(1.0, min(3600.0, float(raw)))
    except ValueError:
        return float(default)


def _load_state() -> dict[str, Any]:
    path = _state_path()
    if not path.exists():
        return {"backoff_until": {}, "last_429": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"backoff_until": {}, "last_429": {}}


def _save_state() -> None:
    payload = {
        "at": _utc(),
        "day": budget.budget_day_key(),
        "backoff_until": dict(_backoff_until),
        "last_429": dict(_last_429),
    }
    path = _state_path()
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def _sync_backoff_from_disk() -> None:
    stored = _load_state()
    bu = stored.get("backoff_until") or {}
    for key in (TRAFFIC_KEYED, TRAFFIC_UNKEYED):
        try:
            disk_v = float(bu.get(key) or 0.0)
        except Exception:
            disk_v = 0.0
        _backoff_until[key] = max(float(_backoff_until.get(key) or 0.0), disk_v)
    last = stored.get("last_429") or {}
    if isinstance(last, dict):
        for key, val in last.items():
            if isinstance(val, dict):
                _last_429[key] = val


def note_http_429(
    traffic: str,
    *,
    endpoint: str,
    status_code: int = 429,
    headers: Mapping[str, str] | None = None,
    body_prefix: str | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a real rate-limit response and arm backoff for that traffic class."""
    traffic = TRAFFIC_KEYED if traffic == TRAFFIC_KEYED else TRAFFIC_UNKEYED
    rates = extract_rate_limit_headers(headers)
    wait = parse_retry_after_seconds(headers, default=60.0)
    # Mild escalation if Retry-After missing: 60 → 120 → 300 capped.
    prior = _last_429.get(traffic) or {}
    streak = int(prior.get("streak") or 0) + 1
    if "retry-after" not in rates:
        wait = float(min(300.0, 60.0 * (2 ** min(streak - 1, 2))))
    until = time.time() + wait
    evidence = {
        "at": _utc(),
        "traffic": traffic,
        "endpoint": str(endpoint)[:240],
        "status_code": int(status_code),
        "rate_limit_headers": rates,
        "retry_after_seconds": wait,
        "backoff_until_epoch": until,
        "body_prefix": (body_prefix or "")[:400] or None,
        "streak": streak,
        "meta": meta or {},
    }
    with _LOCK:
        _sync_backoff_from_disk()
        _backoff_until[traffic] = max(float(_backoff_until.get(traffic) or 0.0), until)
        _last_429[traffic] = evidence
        _save_state()
    return evidence


def clear_rate_limit_backoff(traffic: str | None = None) -> None:
    with _LOCK:
        keys = [TRAFFIC_KEYED, TRAFFIC_UNKEYED] if traffic is None else [traffic]
        for key in keys:
            _backoff_until[key] = 0.0
        _save_state()


def backoff_remaining_seconds(traffic: str) -> float:
    with _LOCK:
        _sync_backoff_from_disk()
        until = float(_backoff_until.get(traffic) or 0.0)
    return max(0.0, until - time.time())


def wait_if_backing_off(traffic: str, *, max_sleep: float = 120.0) -> float:
    """Sleep for remaining backoff (capped). Returns seconds slept."""
    remain = backoff_remaining_seconds(traffic)
    if remain <= 0:
        return 0.0
    sleep_for = min(remain, max_sleep)
    time.sleep(sleep_for)
    return sleep_for


def record_http_event(
    *,
    traffic: str,
    endpoint: str,
    method: str = "GET",
    status_code: int,
    headers: Mapping[str, str] | None = None,
    body_prefix: str | None = None,
    meta: dict[str, Any] | None = None,
) -> None:
    """Append one durable HTTP observation (jsonl). Never raises to callers."""
    try:
        rates = extract_rate_limit_headers(headers)
        row = {
            "at": _utc(),
            "day": budget.budget_day_key(),
            "traffic": traffic,
            "method": method,
            "endpoint": str(endpoint)[:300],
            "status_code": int(status_code or 0),
            "rate_limit_headers": rates or None,
            "body_prefix": (body_prefix or "")[:240] or None,
            "meta": meta or {},
        }
        path = _log_path()
        with _LOCK:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, default=str) + "\n")
            # Bound file size (~8 MB soft trim keep last ~4 MB).
            try:
                if path.stat().st_size > 8_000_000:
                    text = path.read_text(encoding="utf-8", errors="ignore")
                    path.write_text(text[-4_000_000:], encoding="utf-8")
            except Exception:
                pass
    except Exception as exc:  # noqa: BLE001
        print(f"sam_http_telemetry record_failed: {type(exc).__name__}:{exc}", flush=True)


def last_429_evidence(traffic: str | None = None) -> dict[str, Any] | None:
    with _LOCK:
        _sync_backoff_from_disk()
        if traffic:
            return dict(_last_429.get(traffic) or {}) or None
        # Prefer most recent across classes
        items = [v for v in _last_429.values() if isinstance(v, dict) and v.get("at")]
        if not items:
            return None
        items.sort(key=lambda x: str(x.get("at") or ""), reverse=True)
        return dict(items[0])


def has_429_evidence_today(traffic: str | None = None) -> bool:
    """True only when a 429 was recorded for today (Denver budget day)."""
    day = budget.budget_day_key()
    try:
        state = _load_state()
        if state.get("day") == day:
            last = state.get("last_429") or {}
            if traffic:
                if last.get(traffic):
                    return True
            elif last:
                return True
    except Exception:
        pass
    path = _log_path()
    if not path.exists():
        return False
    try:
        data = path.read_bytes()
        tail = data[-500_000:].decode("utf-8", errors="ignore")
        for line in reversed(tail.splitlines()):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if row.get("day") != day:
                continue
            if int(row.get("status_code") or 0) != 429:
                continue
            if traffic and row.get("traffic") != traffic:
                continue
            return True
    except Exception:
        return False
    return False


def exhaustion_report() -> dict[str, Any]:
    """Structured status for UI/logs — never equates internal caps with GSA 429."""
    keyed_ceil = budget.search_daily_budget()
    keyed_used = budget.used_today(budget.KIND_SEARCH)
    unkeyed_ceil = budget.unkeyed_attachment_daily_budget()
    unkeyed_used = budget.used_today(budget.KIND_PDF)
    keyed_429 = has_429_evidence_today(TRAFFIC_KEYED)
    unkeyed_429 = has_429_evidence_today(TRAFFIC_UNKEYED)
    return {
        "day": budget.budget_day_key(),
        "keyed": {
            "label": "api.sam.gov Opportunities (api_key)",
            "used": keyed_used,
            "ceiling": keyed_ceil,
            "ceiling_reached": keyed_ceil > 0 and keyed_used >= keyed_ceil,
            "http_429_evidence_today": keyed_429,
            "backoff_remaining_seconds": backoff_remaining_seconds(TRAFFIC_KEYED),
            "last_429": last_429_evidence(TRAFFIC_KEYED),
            # Owner keyed ceiling ≠ proven GSA daily exhaustion.
            "gsa_daily_quota_exhausted": bool(keyed_429),
            "gsa_daily_quota_exhausted_note": (
                "True only with recorded HTTP 429 on keyed traffic today."
                if keyed_429
                else "No keyed HTTP 429 recorded today — do not report GSA quota exhausted."
            ),
        },
        "unkeyed": {
            "label": "sam.gov public attachment list/download (no api_key)",
            "used": unkeyed_used,
            "ceiling": unkeyed_ceil,
            "ceiling_reached": unkeyed_ceil > 0 and unkeyed_used >= unkeyed_ceil,
            "http_429_evidence_today": unkeyed_429,
            "backoff_remaining_seconds": backoff_remaining_seconds(TRAFFIC_UNKEYED),
            "last_429": last_429_evidence(TRAFFIC_UNKEYED),
            "gsa_daily_quota_exhausted": bool(unkeyed_429),
            "operational_cap_only": True,
            "proposed_ceiling": budget.PROPOSED_UNKEYED_ATTACHMENT_BUDGET,
            "note": (
                "Internal unkeyed ceiling is an operational throttle, not proof of "
                "GSA keyed API entitlement use."
            ),
        },
        "never_report_api_exhaustion_without_429": True,
    }
