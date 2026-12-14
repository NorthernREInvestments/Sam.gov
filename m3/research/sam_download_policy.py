"""SAM attachment download policy — gates, circuit breaker, metrics, locks.

Root-cause classes (2026-12-05 production forensics):
- HTTP 400 ``Download not available for links`` → link-type / portal pointers
  must never call the file download endpoint.
- HTTP 401 ``User is not authorized to download the attachment`` → real files
  that the public v3 endpoint cannot fetch (access restricted). Correctable
  only with additional auth; do not burn credits retrying; keep opportunity
  eligible after auth is fixed (clearable fail marker).
- Public files download unkeyed via 303→S3; api_key does not fix 401s.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings
from m3.research import sam_budget as budget

_LOCK = threading.RLock()
_resource_locks: dict[str, threading.Lock] = {}
_resource_locks_guard = threading.Lock()

# In-process day metrics (also mirrored into ledger snapshot).
_metrics: dict[str, Any] = {
    "day": None,
    "requests": 0,
    "list_requests": 0,
    "list_reused": 0,
    "download_attempts": 0,
    "download_success": 0,
    "download_reused": 0,
    "download_failed": 0,
    "duplicates_suppressed": 0,
    "skipped_link": 0,
    "skipped_access_restricted": 0,
    "skipped_permanent": 0,
    "skipped_circuit": 0,
    "skipped_validation_hold": 0,
    "rate_limited": 0,
    "fail_by_reason": {},
    "fail_by_http_class": {},
    "unique_notices_ok": [],
    "unique_notices_attempted": [],
    "complete_packages": 0,
}

_circuit: dict[str, Any] = {
    "paused": False,
    "reason": None,
    "at": None,
    "consecutive_access_restricted": 0,
}

# After daily reset: require a small successful sample before full queue.
_VALIDATION_CREDITS = int(os.getenv("SAM_PDF_VALIDATION_CREDITS") or "20")
_VALIDATION_MIN_OK = int(os.getenv("SAM_PDF_VALIDATION_MIN_OK") or "3")
_CIRCUIT_ACCESS_RESTRICTED_STREAK = int(
    os.getenv("SAM_PDF_ACCESS_RESTRICTED_STREAK") or "5"
)


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _policy_path() -> Path:
    p = get_settings().data_root() / "sam_ledger" / "download_policy.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _ensure_day() -> None:
    day = budget.budget_day_key()
    with _LOCK:
        if _metrics.get("day") != day:
            _metrics.clear()
            _metrics.update(
                {
                    "day": day,
                    "requests": 0,
                    "list_requests": 0,
                    "list_reused": 0,
                    "download_attempts": 0,
                    "download_success": 0,
                    "download_reused": 0,
                    "download_failed": 0,
                    "duplicates_suppressed": 0,
                    "skipped_link": 0,
                    "skipped_access_restricted": 0,
                    "skipped_permanent": 0,
                    "skipped_circuit": 0,
                    "skipped_validation_hold": 0,
                    "rate_limited": 0,
                    "fail_by_reason": {},
                    "fail_by_http_class": {},
                    "unique_notices_ok": [],
                    "unique_notices_attempted": [],
                    "complete_packages": 0,
                }
            )
            _circuit.update(
                {
                    "paused": False,
                    "reason": None,
                    "at": None,
                    "consecutive_access_restricted": 0,
                }
            )
            # Load persisted circuit/validation from disk for this day.
            try:
                stored = json.loads(_policy_path().read_text(encoding="utf-8"))
            except Exception:
                stored = {}
            if stored.get("day") == day:
                if stored.get("circuit"):
                    _circuit.update(dict(stored["circuit"]))
                if isinstance(stored.get("metrics"), dict):
                    for k, v in stored["metrics"].items():
                        if k in _metrics and k not in {"unique_notices_ok", "unique_notices_attempted"}:
                            _metrics[k] = v
                    for key in ("unique_notices_ok", "unique_notices_attempted"):
                        vals = stored["metrics"].get(key) or []
                        if isinstance(vals, list):
                            _metrics[key] = list(dict.fromkeys(vals))[-200:]


def _persist() -> None:
    """Atomic write with unique temp + inter-process lock.

    Concurrent workers used to share ``download_policy.tmp``; one thread's
    ``replace`` deleted the file another was about to rename → FileNotFoundError
    bubbled out of ``bump()`` and aborted live ``list_resources`` / downloads.
    """
    payload = {
        "day": _metrics.get("day"),
        "circuit": dict(_circuit),
        "metrics": {
            **{k: v for k, v in _metrics.items() if not isinstance(v, list)},
            "unique_notices_ok": list(_metrics.get("unique_notices_ok") or [])[-200:],
            "unique_notices_attempted": list(_metrics.get("unique_notices_attempted") or [])[-200:],
            "fail_by_reason": dict(_metrics.get("fail_by_reason") or {}),
        },
        "validation": validation_snapshot(),
        "at": _utc(),
    }
    path = _policy_path()
    try:
        from m3.research.sam_budget import _interprocess_lock

        lock_path = path.with_suffix(path.suffix + ".lock")
        with _interprocess_lock(lock_path):
            fd, tmp_name = tempfile.mkstemp(
                prefix=f"{path.stem}.",
                suffix=".tmp",
                dir=str(path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, indent=2, default=str)
                Path(tmp_name).replace(path)
            except Exception:
                try:
                    Path(tmp_name).unlink(missing_ok=True)
                except Exception:
                    pass
                raise
    except Exception as exc:  # noqa: BLE001
        # Never let metrics I/O kill a live SAM download/list.
        print(f"sam_download_policy persist_failed: {type(exc).__name__}:{exc}", flush=True)


def resource_lock(resource_id: str) -> threading.Lock:
    rid = str(resource_id or "")
    with _resource_locks_guard:
        lock = _resource_locks.get(rid)
        if lock is None:
            lock = threading.Lock()
            _resource_locks[rid] = lock
        return lock


def classify_attachment(res: dict[str, Any]) -> dict[str, Any]:
    """Return downloadability for one SAM attachment/resource object."""
    rtype = str(res.get("type") or "").strip().lower()
    try:
        size = int(res.get("size") or 0)
    except Exception:
        size = 0
    uri = str(res.get("uri") or res.get("url") or res.get("href") or "")
    access = str(res.get("accessStatus") or res.get("accessLevel") or "").strip().lower()
    export_controlled = str(res.get("exportControlled") or "0").strip() in {"1", "true", "yes"}
    explicit = str(res.get("explicitAccess") or "0").strip() in {"1", "true", "yes"}
    rid = str(
        res.get("resourceId") or res.get("resource_id") or res.get("id") or ""
    ).strip()
    name = res.get("name") or res.get("fileName") or res.get("title") or res.get("description")

    if rtype in {"link", "url", "external", "external_link"}:
        return {
            "class": "external_link",
            "downloadable": False,
            "resource_id": rid,
            "name": name,
            "uri": uri,
            "reason": "type_link",
        }
    if size <= 0 and uri.startswith("http") and "sam.gov" not in uri.lower():
        return {
            "class": "external_link",
            "downloadable": False,
            "resource_id": rid,
            "name": name,
            "uri": uri,
            "reason": "external_uri_zero_size",
        }
    if access and access not in {"public", "active"}:
        return {
            "class": "access_restricted",
            "downloadable": False,
            "resource_id": rid,
            "name": name,
            "reason": f"access_{access}",
            "access": access,
        }
    if export_controlled or explicit:
        return {
            "class": "access_restricted",
            "downloadable": False,
            "resource_id": rid,
            "name": name,
            "reason": "export_or_explicit_access",
        }
    if rtype and rtype not in {"file", "attachment", "document", "pdf", ""}:
        # Unknown non-file type — do not guess with a paid download.
        return {
            "class": "unsupported_type",
            "downloadable": False,
            "resource_id": rid,
            "name": name,
            "reason": f"type_{rtype}",
        }
    if not rid:
        return {
            "class": "missing_resource_id",
            "downloadable": False,
            "resource_id": "",
            "name": name,
            "reason": "missing_resource_id",
        }
    return {
        "class": "file",
        "downloadable": True,
        "resource_id": rid,
        "name": name,
        "size": size,
        "access": access or "public",
    }


def parse_error_message(body: bytes | str | None) -> str:
    text = ""
    if isinstance(body, bytes):
        text = body.decode("utf-8", errors="replace")
    elif isinstance(body, str):
        text = body
    text = (text or "").strip()
    if not text:
        return ""
    try:
        data = json.loads(text)
        err = data.get("errors") if isinstance(data, dict) else None
        if isinstance(err, dict):
            return str(err.get("message") or err.get("details") or text)[:240]
        if isinstance(data, dict):
            return str(data.get("message") or data.get("detail") or text)[:240]
    except Exception:
        pass
    return text[:240]


def classify_http_failure(*, status_code: int, body: bytes | str | None = None) -> dict[str, Any]:
    """Classify SAM download HTTP failures — do not conflate classes.

    Only ``429`` means rate/allowance limit for the daily-limit probe.
    401/403 = access restricted; 400 link = wasted-call class we must skip
    before download; 404 = missing; 5xx = SAM server.
    """
    msg = parse_error_message(body).lower()
    code = int(status_code or 0)
    if code == 429:
        return {
            "reason": "rate_limited",
            "http_class": "rate_limit",
            "counts_as_api_limit": True,
            "retryable": True,
            "correctable_auth": False,
            "permanent_resource": False,
        }
    if code == 400 and ("link" in msg or "not available for links" in msg):
        return {
            "reason": "link_not_downloadable",
            "http_class": "bad_request_link",
            "counts_as_api_limit": False,
            "retryable": False,
            "correctable_auth": False,
            "permanent_resource": True,
        }
    if code == 400:
        return {
            "reason": "bad_request",
            "http_class": "bad_request",
            "counts_as_api_limit": False,
            "retryable": False,
            "correctable_auth": False,
            "permanent_resource": True,
        }
    if code == 401:
        return {
            "reason": "access_restricted",
            "http_class": "unauthorized",
            "counts_as_api_limit": False,
            "retryable": False,
            "correctable_auth": True,
            "permanent_resource": False,
        }
    if code == 403:
        return {
            "reason": "access_restricted",
            "http_class": "forbidden",
            "counts_as_api_limit": False,
            "retryable": False,
            "correctable_auth": True,
            "permanent_resource": False,
        }
    if code == 404:
        return {
            "reason": "not_found",
            "http_class": "not_found",
            "counts_as_api_limit": False,
            "retryable": False,
            "correctable_auth": False,
            "permanent_resource": True,
        }
    if code in {500, 502, 503, 504} or code >= 500:
        return {
            "reason": f"server_{code}",
            "http_class": "server_error",
            "counts_as_api_limit": False,
            "retryable": True,
            "correctable_auth": False,
            "permanent_resource": False,
        }
    if code >= 400:
        return {
            "reason": f"http_{code}",
            "http_class": "other_client_error",
            "counts_as_api_limit": False,
            "retryable": False,
            "correctable_auth": False,
            "permanent_resource": True,
        }
    return {
        "reason": "empty_or_unknown",
        "http_class": "unknown",
        "counts_as_api_limit": False,
        "retryable": False,
        "correctable_auth": False,
        "permanent_resource": False,
    }


def circuit_paused() -> bool:
    _ensure_day()
    with _LOCK:
        return bool(_circuit.get("paused"))


def pause_circuit(reason: str) -> None:
    _ensure_day()
    with _LOCK:
        _circuit["paused"] = True
        _circuit["reason"] = str(reason)[:200]
        _circuit["at"] = _utc()
    _persist()
    print(f"sam_download_policy CIRCUIT_PAUSE reason={reason}", flush=True)


def clear_circuit(*, owner: bool = False) -> None:
    """Clear pause. Owner/auth fix path — opportunities stay eligible."""
    _ensure_day()
    with _LOCK:
        _circuit["paused"] = False
        _circuit["reason"] = None
        _circuit["at"] = None
        _circuit["consecutive_access_restricted"] = 0
        if owner:
            _circuit["cleared_by_owner_at"] = _utc()
    _persist()


def note_access_restricted_failure() -> None:
    _ensure_day()
    with _LOCK:
        _circuit["consecutive_access_restricted"] = int(
            _circuit.get("consecutive_access_restricted") or 0
        ) + 1
        streak = int(_circuit["consecutive_access_restricted"])
    if streak >= _CIRCUIT_ACCESS_RESTRICTED_STREAK:
        pause_circuit(
            f"access_restricted_streak_{streak}_stop_burning_pdf_credits"
        )
    else:
        _persist()


def note_download_success() -> None:
    _ensure_day()
    with _LOCK:
        _circuit["consecutive_access_restricted"] = 0
    _persist()


def validation_snapshot() -> dict[str, Any]:
    _ensure_day()
    used = int(budget.used_today(budget.KIND_PDF))
    # Reused don't count toward validation of live path; prefer live successes.
    live_ok = int(_metrics.get("download_success") or 0)
    passed = live_ok >= _VALIDATION_MIN_OK
    return {
        "validation_credits": _VALIDATION_CREDITS,
        "validation_min_ok": _VALIDATION_MIN_OK,
        "pdf_used": used,
        "live_download_success": live_ok,
        "passed": passed,
        # Hold unrestricted queue until live validation passes — never open
        # the floodgates merely because validation credits were burned.
        "hold_unrestricted": not passed,
        "mode": "unrestricted" if passed else "validation",
    }


def allow_pdf_spend(units: int = 1) -> dict[str, Any]:
    """Gate before any PDF-metered network call."""
    _ensure_day()
    if circuit_paused():
        return {
            "ok": False,
            "skipped": "circuit_paused",
            "reason": _circuit.get("reason"),
        }
    ceiling = budget.unkeyed_attachment_daily_budget()
    if not budget.can_spend(budget.KIND_PDF, units, ceiling=ceiling):
        return {
            "ok": False,
            "skipped": "unkeyed_attachment_cap",
            "reason": "operational_cap_not_gsa_keyed_quota",
        }
    snap = validation_snapshot()
    live_ok = int(snap.get("live_download_success") or 0)
    used = int(snap.get("pdf_used") or 0)
    # Spent the validation sample without enough successes → hard stop.
    if (not snap.get("passed")) and used >= _VALIDATION_CREDITS:
        pause_circuit(
            f"validation_failed_live_ok={live_ok}_need={_VALIDATION_MIN_OK}_used={used}"
        )
        return {
            "ok": False,
            "skipped": "circuit_paused",
            "reason": _circuit.get("reason"),
            "validation": snap,
        }
    # During validation hold, still allow spends (schedule limits queue size).
    return {"ok": True, "validation": snap}


def validation_blocks_unrestricted_queue() -> bool:
    """True when drain should only process a tiny SAM doc sample."""
    return bool(validation_snapshot().get("hold_unrestricted"))


def bump(metric: str, n: int = 1, *, reason: str | None = None, notice_id: str | None = None) -> None:
    _ensure_day()
    with _LOCK:
        _metrics[metric] = int(_metrics.get(metric) or 0) + int(n)
        _metrics["requests"] = int(_metrics.get("requests") or 0) + (int(n) if metric in {
            "list_requests",
            "download_attempts",
        } else 0)
        if reason:
            fr = _metrics.setdefault("fail_by_reason", {})
            fr[reason] = int(fr.get(reason) or 0) + int(n)
        if metric in {
            "rate_limited",
            "skipped_link",
            "skipped_access_restricted",
            "download_failed",
        }:
            hc = _metrics.setdefault("fail_by_http_class", {})
            # reason often equals http class label for these bumps
            key = reason or metric
            hc[key] = int(hc.get(key) or 0) + int(n)
        if notice_id:
            key = "unique_notices_ok" if metric in {"download_success", "download_reused"} else "unique_notices_attempted"
            lst = list(_metrics.get(key) or [])
            if notice_id not in lst:
                lst.append(notice_id)
            _metrics[key] = lst[-500:]
    _persist()


def note_complete_package(notice_id: str) -> None:
    _ensure_day()
    with _LOCK:
        _metrics["complete_packages"] = int(_metrics.get("complete_packages") or 0) + 1
        lst = list(_metrics.get("unique_notices_ok") or [])
        if notice_id and notice_id not in lst:
            lst.append(notice_id)
        _metrics["unique_notices_ok"] = lst[-500:]
    _persist()


def metrics_snapshot() -> dict[str, Any]:
    _ensure_day()
    with _LOCK:
        m = {k: (list(v) if isinstance(v, list) else v) for k, v in _metrics.items()}
        m["circuit"] = dict(_circuit)
    # Ledger file reads stay outside _LOCK — every download worker waits on it.
    m["unique_notices_ok_count"] = len(m.get("unique_notices_ok") or [])
    m["unique_notices_attempted_count"] = len(m.get("unique_notices_attempted") or [])
    used = int(budget.used_today(budget.KIND_PDF))
    pkgs = int(m.get("complete_packages") or 0)
    m["api_requests_per_complete_package"] = round(used / pkgs, 2) if pkgs > 0 else None
    m["validation"] = validation_snapshot()
    return m
