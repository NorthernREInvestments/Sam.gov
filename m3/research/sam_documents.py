"""SAM.gov opportunity document / PDF downloads — separate daily credit budget.

Downloads land in both durable sam_keep/ and the free-pipeline keep layout so
step5 doc-read / step6 promote stay identical to free portals.

Production forensics (2026-12-05):
- 400 = ``Download not available for links`` — never call download for type=link.
- 401 = ``User is not authorized`` — access-restricted files; public v3 + api_key
  cannot fetch them. Stop retries; keep eligible after auth is corrected.
- Public files: unkeyed GET → 303 → S3. Listing is also available unkeyed.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from m3.config import get_settings
from m3.research import sam_budget as budget
from m3.research import sam_download_policy as policy
from m3.research.package import blob_path_for_hash
from m3.research.sam_client import SamBudgetExhausted, SamUnauthorized

SAM_RESOURCES_URL = "https://sam.gov/api/prod/opps/v3/opportunities/{notice_id}/resources"
SAM_FILE_DOWNLOAD_URL = (
    "https://sam.gov/api/prod/opps/v3/opportunities/resources/files/{resource_id}/download"
)

_list_locks: dict[str, threading.Lock] = {}
_list_locks_guard = threading.Lock()


def _doc_dir(notice_id: str) -> Path:
    safe = "".join(c for c in notice_id if c.isalnum() or c in {"-", "_"})[:80] or "unknown"
    p = get_settings().data_root() / "sam_keep" / "documents" / safe
    p.mkdir(parents=True, exist_ok=True)
    return p


def _list_lock(notice_id: str) -> threading.Lock:
    with _list_locks_guard:
        lock = _list_locks.get(notice_id)
        if lock is None:
            lock = threading.Lock()
            _list_locks[notice_id] = lock
        return lock


def _resource_fail_path(notice_id: str, resource_id: str) -> Path:
    safe_r = "".join(c for c in resource_id if c.isalnum() or c in {"-", "_"})[:80]
    return _doc_dir(notice_id) / f"fail_{safe_r}.json"


def _resource_fail_record(notice_id: str, resource_id: str) -> dict[str, Any] | None:
    path = _resource_fail_path(notice_id, resource_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"ok": False, "status_code": 0, "permanent_resource": True}


def _should_skip_failed_resource(rec: dict[str, Any] | None) -> bool:
    if not rec:
        return False
    # Access-restricted stays skipped until explicitly cleared (auth fix).
    if rec.get("correctable_auth") or rec.get("reason") == "access_restricted":
        return not bool(rec.get("cleared"))
    if rec.get("permanent_resource") or rec.get("permanent"):
        return True
    # Retryable failures may be retried after a short backoff (auto recovery).
    if rec.get("retryable") and not rec.get("cleared"):
        try:
            from datetime import datetime, timezone

            at = str(rec.get("at") or "")
            if at:
                when = datetime.fromisoformat(at.replace("Z", "+00:00"))
                age_s = (datetime.now(timezone.utc) - when.astimezone(timezone.utc)).total_seconds()
                if age_s < 3600:
                    return True  # cool down 1h
                return False  # allow retry
        except Exception:
            return False
        return False
    # Unknown / non-retryable prior fail: skip to avoid hammering.
    return True


def _mark_resource_failure(
    notice_id: str,
    resource_id: str,
    *,
    status_code: int,
    bytes_len: int = 0,
    classification: dict[str, Any] | None = None,
    message: str = "",
) -> dict[str, Any]:
    cls = classification or policy.classify_http_failure(
        status_code=status_code, body=message
    )
    payload = {
        "notice_id": notice_id,
        "resource_id": resource_id,
        "status_code": status_code,
        "bytes": bytes_len,
        "at": datetime.now(timezone.utc).isoformat(),
        "message": (message or "")[:400],
        "reason": cls.get("reason"),
        "retryable": bool(cls.get("retryable")),
        "correctable_auth": bool(cls.get("correctable_auth")),
        "permanent_resource": bool(cls.get("permanent_resource")),
        "cleared": False,
    }
    _resource_fail_path(notice_id, resource_id).write_text(
        json.dumps(payload, indent=2),
        encoding="utf-8",
    )
    return payload


def clear_correctable_fail_markers(*, notice_id: str | None = None) -> int:
    """After auth/config fix — clear access-restricted markers so opps stay eligible."""
    root = get_settings().data_root() / "sam_keep" / "documents"
    if not root.exists():
        return 0
    cleared = 0
    dirs = [root / notice_id] if notice_id else [p for p in root.iterdir() if p.is_dir()]
    for d in dirs:
        for path in d.glob("fail_*.json"):
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not (rec.get("correctable_auth") or rec.get("reason") == "access_restricted"):
                continue
            rec["cleared"] = True
            rec["cleared_at"] = datetime.now(timezone.utc).isoformat()
            path.write_text(json.dumps(rec, indent=2), encoding="utf-8")
            cleared += 1
    if cleared:
        policy.clear_circuit(owner=True)
    return cleared


def _flatten_resources_body(body: Any) -> list[dict[str, Any]]:
    resources: list[Any] = []
    if isinstance(body, dict):
        emb = body.get("_embedded")
        if isinstance(emb, dict):
            for key in ("opportunityAttachmentList", "resources", "attachments"):
                val = emb.get(key)
                if isinstance(val, list):
                    resources = val
                    break
        if not resources:
            for key in ("_embedded", "resources", "data", "attachments"):
                val = body.get(key)
                if isinstance(val, list):
                    resources = val
                    break
                if isinstance(val, dict):
                    for nested in val.values():
                        if isinstance(nested, list):
                            resources = nested
                            break
    flat: list[dict[str, Any]] = []
    for res in resources if isinstance(resources, list) else []:
        if not isinstance(res, dict):
            continue
        atts = res.get("attachments")
        if isinstance(atts, list) and atts:
            for att in atts:
                if isinstance(att, dict):
                    flat.append(att)
        else:
            flat.append(res)
    return flat


def _load_cached_resources(notice_id: str) -> dict[str, Any] | None:
    """Reuse any stored listing — prefer today's, else latest on disk."""
    folder = _doc_dir(notice_id)
    today = folder / f"resources_{budget.budget_day_key()}.json"
    path = today if today.exists() else None
    if path is None:
        cands = sorted(folder.glob("resources_*.json"))
        path = cands[-1] if cands else None
    if path is None or not path.exists():
        return None
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    status_code = int(stored.get("status_code") or 0)
    flat = _flatten_resources_body(stored.get("body"))
    return {
        "ok": status_code < 400,
        "status_code": status_code,
        "resources": flat if status_code < 400 else [],
        "store": str(path),
        "reused_paid_listing": True,
        "budget_pdf": budget.pdf_snapshot(),
    }


def inventory_from_resources(
    resources: list[dict[str, Any]] | None,
    *,
    notice_id: str | None = None,
) -> dict[str, Any]:
    """Split a resource list into downloadable files vs external portal links.

    No network — classification only. Used so we never call SAM again just to
    rediscover a web link we already stored.
    """
    files: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []
    for res in resources or []:
        if not isinstance(res, dict):
            continue
        cls = policy.classify_attachment(res)
        rid = str(cls.get("resource_id") or "").strip()
        href = str(res.get("uri") or res.get("url") or res.get("href") or "").strip()
        name = cls.get("name")
        if cls.get("class") == "external_link":
            if href.startswith("http"):
                links.append(
                    {
                        "url": href,
                        "resource_id": rid,
                        "attachment_id": res.get("attachmentId"),
                        "description": name,
                        "type": res.get("type") or "link",
                        "portal": urlparse(href).hostname,
                        "source": "resource_listing",
                    }
                )
            continue
        if cls.get("downloadable") and rid:
            already = bool(
                notice_id and _existing_download_for_resource(notice_id, rid)
            )
            files.append(
                {
                    "resource_id": rid,
                    "name": name,
                    "meta": res,
                    "already_downloaded": already,
                }
            )
            continue
        other.append(
            {
                "resource_id": rid,
                "reason": cls.get("reason") or cls.get("class"),
                "class": cls.get("class"),
            }
        )
    pending = [f for f in files if not f.get("already_downloaded")]
    return {
        "files": files,
        "pending_files": pending,
        "external_links": links,
        "other": other,
        "has_pending_files": bool(pending),
        "link_only": bool(links) and not files,
    }


def cached_resource_inventory(notice_id: str) -> dict[str, Any] | None:
    """Inventory from on-disk resources_*.json only — zero SAM API calls."""
    cached = _load_cached_resources(notice_id)
    if cached is None:
        return None
    inv = inventory_from_resources(
        list(cached.get("resources") or []), notice_id=notice_id
    )
    inv["store"] = cached.get("store")
    inv["from_cache"] = True
    inv["ok"] = bool(cached.get("ok"))
    return inv


def classify_notice_inventory(notice_id: str, *, allow_network: bool = True) -> dict[str, Any]:
    """Free classify: cache first, else public list_resources (no PDF credit).

    Returns inventory dict with ok/from_cache/error. Never downloads files.
    """
    nid = str(notice_id or "").strip()
    if not nid:
        return {"ok": False, "error": "missing_notice_id"}
    inv = cached_resource_inventory(nid)
    if isinstance(inv, dict) and inv.get("ok"):
        return inv
    if not allow_network:
        return {"ok": False, "error": "no_cache", "from_cache": False}
    try:
        listed = list_resources(nid)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"{type(exc).__name__}:{exc}"[:160],
            "from_cache": False,
        }
    if not listed.get("ok"):
        return {
            "ok": False,
            "error": str(listed.get("skipped") or listed.get("reason") or "list_failed")[:160],
            "status_code": listed.get("status_code"),
            "from_cache": False,
        }
    out = inventory_from_resources(
        list(listed.get("resources") or []), notice_id=nid
    )
    out["ok"] = True
    out["from_cache"] = False
    out["listed"] = True
    return out


def external_links_from_stored_item(item: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Collect portal URLs already on the stored solicitation / pipeline item."""
    if not isinstance(item, dict):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(url: str, *, portal: str | None = None, source: str = "stored") -> None:
        u = str(url or "").strip()
        if not u.startswith("http") or u in seen:
            return
        host = (urlparse(u).hostname or "").lower()
        if "sam.gov" in host:
            # SAM file download URLs are not portal web links.
            return
        seen.add(u)
        out.append(
            {
                "url": u,
                "portal": portal or host,
                "type": "stored_link",
                "source": source,
            }
        )

    for u in item.get("document_urls") or []:
        if isinstance(u, str):
            _add(u, source="document_urls")
        elif isinstance(u, dict):
            _add(str(u.get("url") or u.get("href") or ""), source="document_urls")
    for blob in (
        item.get("external_attachment_links"),
        (item.get("sam_documents") or {}).get("external_attachment_links")
        if isinstance(item.get("sam_documents"), dict)
        else None,
        (item.get("package_retrieval") or {}).get("external_attachment_links")
        if isinstance(item.get("package_retrieval"), dict)
        else None,
    ):
        if isinstance(blob, list):
            for entry in blob:
                if isinstance(entry, str):
                    _add(entry, source="external_attachment_links")
                elif isinstance(entry, dict):
                    _add(
                        str(entry.get("url") or entry.get("href") or ""),
                        portal=str(entry.get("portal") or "") or None,
                        source="external_attachment_links",
                    )
    return out


def list_resources(notice_id: str) -> dict[str, Any]:
    """List attachment resources for a notice.

    Uses the public unkeyed v3 resources endpoint (no PDF credit). Concurrent
    workers share one in-flight list per notice via lock + on-disk cache.
    """
    try:
        from m3.research.drain_watchdog import metered_work_allowed

        if not metered_work_allowed():
            return {
                "ok": False,
                "status_code": 0,
                "resources": [],
                "skipped": "watchdog_generation_superseded",
            }
    except Exception:
        pass

    with _list_lock(notice_id):
        cached = _load_cached_resources(notice_id)
        # Prefer today's cache; older cache still usable for classification.
        today_path = _doc_dir(notice_id) / f"resources_{budget.budget_day_key()}.json"
        if cached is not None and today_path.exists():
            policy.bump("list_reused", notice_id=notice_id)
            return cached
        if cached is not None and cached.get("ok"):
            policy.bump("list_reused", notice_id=notice_id)
            return cached

        if not budget.sam_live_authorized():
            raise SamUnauthorized("SAM.gov not authorized for document listing.")
        if policy.circuit_paused():
            return {
                "ok": False,
                "status_code": 0,
                "resources": [],
                "skipped": "circuit_paused",
                "reason": policy.metrics_snapshot().get("circuit", {}).get("reason"),
            }

        from m3.research import sam_http_telemetry as telem

        if telem.backoff_remaining_seconds(telem.TRAFFIC_UNKEYED) > 0:
            telem.wait_if_backing_off(telem.TRAFFIC_UNKEYED)

        url = SAM_RESOURCES_URL.format(notice_id=notice_id)
        # Public unkeyed listing — do not burn keyed API or unkeyed-keep credits.
        with httpx.Client(timeout=60.0) as client:
            resp = client.get(url, headers={"Accept": "application/hal+json"})
            policy.bump("list_requests", notice_id=notice_id)
            raw = resp.text
            resp_headers = {k: v for k, v in resp.headers.items()}
            try:
                body = resp.json()
            except Exception:
                body = {"raw_text": raw[:4000]}
            telem.record_http_event(
                traffic=telem.TRAFFIC_UNKEYED,
                endpoint=url,
                status_code=int(resp.status_code),
                headers=resp_headers,
                body_prefix=raw[:240] if resp.status_code >= 400 else None,
                meta={"op": "list_resources", "notice_id": notice_id},
            )
            if resp.status_code == 429:
                telem.note_http_429(
                    telem.TRAFFIC_UNKEYED,
                    endpoint=url,
                    headers=resp_headers,
                    body_prefix=raw[:400],
                    meta={"op": "list_resources", "notice_id": notice_id},
                )
            path = _doc_dir(notice_id) / f"resources_{budget.budget_day_key()}.json"
            path.write_text(
                json.dumps(
                    {
                        "notice_id": notice_id,
                        "status_code": resp.status_code,
                        "retrieved_at": datetime.now(timezone.utc).isoformat(),
                        "body": body,
                        "auth_mode": "public_unkeyed",
                        "traffic": "unkeyed",
                        "rate_limit_headers": telem.extract_rate_limit_headers(resp_headers)
                        or None,
                    },
                    indent=2,
                    default=str,
                ),
                encoding="utf-8",
            )
            if resp.status_code in {401, 403}:
                policy.pause_circuit(
                    f"resources_list_http_{resp.status_code}_systemic_auth"
                )
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "resources": [],
                    "store": str(path),
                    "skipped": "systemic_auth",
                }
            if resp.status_code == 429:
                return {
                    "ok": False,
                    "status_code": 429,
                    "resources": [],
                    "store": str(path),
                    "skipped": "rate_limited",
                    "reason": "http_429_unkeyed_list",
                }
            if resp.status_code >= 400:
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "resources": [],
                    "store": str(path),
                }
        flat = _flatten_resources_body(body)
        return {
            "ok": True,
            "status_code": resp.status_code,
            "resources": flat,
            "store": str(path),
            "budget_search": budget.search_snapshot(),
            "budget_pdf": budget.pdf_snapshot(),
            "auth_mode": "public_unkeyed",
        }


def _existing_download_for_resource(notice_id: str, resource_id: str) -> dict[str, Any] | None:
    for meta_path in _doc_dir(notice_id).glob("*.meta.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if str(meta.get("resource_id") or "") != str(resource_id):
            continue
        candidate = Path(str(meta_path)[: -len(".meta.json")])
        if candidate.exists() and candidate.stat().st_size > 0:
            content = candidate.read_bytes()
            return {
                "ok": True,
                "path": str(candidate),
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "filename": meta.get("filename") or candidate.name,
                "content_type": meta.get("content_type"),
                "budget_pdf": budget.pdf_snapshot(),
                "reused_paid_download": True,
                "data": content,
            }
    return None


def download_resource_file(
    *,
    notice_id: str,
    resource_id: str,
    filename: str | None = None,
    attachment_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Download one attachment. Costs 1 PDF credit on network attempt.

    Public files: unkeyed v3 download (303→S3). Never call for link-type
    resources. Access-restricted → fail marker without repeat burns.
    """
    try:
        from m3.research.drain_watchdog import metered_work_allowed

        if not metered_work_allowed():
            return {
                "ok": False,
                "status_code": 0,
                "path": None,
                "skipped": "watchdog_generation_superseded",
            }
    except Exception:
        pass

    if attachment_meta:
        classified = policy.classify_attachment(attachment_meta)
        if classified.get("class") == "external_link" or not classified.get("downloadable"):
            reason = str(classified.get("reason") or classified.get("class") or "not_downloadable")
            if classified.get("class") == "external_link":
                policy.bump("skipped_link", reason=reason, notice_id=notice_id)
            elif classified.get("class") == "access_restricted":
                policy.bump("skipped_access_restricted", reason=reason, notice_id=notice_id)
                _mark_resource_failure(
                    notice_id,
                    resource_id,
                    status_code=401,
                    classification={
                        "reason": "access_restricted",
                        "retryable": False,
                        "correctable_auth": True,
                        "permanent_resource": False,
                    },
                    message=reason,
                )
            else:
                policy.bump("download_failed", reason=reason, notice_id=notice_id)
            return {
                "ok": False,
                "status_code": 0,
                "path": None,
                "skipped": reason,
                "classification": classified,
            }

    prior_fail = _resource_fail_record(notice_id, resource_id)
    if _should_skip_failed_resource(prior_fail):
        policy.bump(
            "skipped_permanent",
            reason=str((prior_fail or {}).get("reason") or "prior_fail"),
            notice_id=notice_id,
        )
        return {
            "ok": False,
            "status_code": int((prior_fail or {}).get("status_code") or 0),
            "path": None,
            "skipped": str((prior_fail or {}).get("reason") or "prior_fail"),
            "budget_pdf": budget.pdf_snapshot(),
        }

    reused = _existing_download_for_resource(notice_id, resource_id)
    if reused:
        policy.bump("download_reused", notice_id=notice_id)
        return reused

    gate = policy.allow_pdf_spend(1)
    if not gate.get("ok"):
        skipped = str(gate.get("skipped") or "blocked")
        if skipped == "circuit_paused":
            policy.bump("skipped_circuit", notice_id=notice_id)
        return {
            "ok": False,
            "status_code": 0,
            "path": None,
            "skipped": skipped,
            "reason": gate.get("reason"),
            "budget_pdf": budget.pdf_snapshot(),
        }

    if not budget.sam_live_authorized():
        raise SamUnauthorized("SAM.gov not authorized for document download.")
    from m3.research import sam_http_telemetry as telem

    if telem.backoff_remaining_seconds(telem.TRAFFIC_UNKEYED) > 0:
        telem.wait_if_backing_off(telem.TRAFFIC_UNKEYED)
    ceiling = budget.unkeyed_attachment_daily_budget()
    if not budget.can_spend(budget.KIND_PDF, 1, ceiling=ceiling):
        raise SamBudgetExhausted(
            f"unkeyed_attachment_operational_cap for {budget.budget_day_key()} "
            f"({budget.used_today(budget.KIND_PDF)}/{ceiling}) — "
            f"internal throttle, not GSA keyed API exhaustion "
            f"(proposed ceiling {budget.PROPOSED_UNKEYED_ATTACHMENT_BUDGET})"
        )

    lock = policy.resource_lock(resource_id)
    if not lock.acquire(blocking=False):
        policy.bump("duplicates_suppressed", notice_id=notice_id)
        if not lock.acquire(timeout=120.0):
            return {
                "ok": False,
                "status_code": 0,
                "path": None,
                "skipped": "resource_lock_timeout",
            }

    # Cross-process lock (uvicorn ↔ parallel_lanes) on durable volume.
    from m3.research.sam_budget import _interprocess_lock

    cross_lock_path = (
        get_settings().data_root()
        / "sam_ledger"
        / "resource_locks"
        / f"{resource_id}.lock"
    )
    cross_lock_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        with _interprocess_lock(cross_lock_path):
            return _download_resource_file_locked(
                notice_id=notice_id,
                resource_id=resource_id,
                filename=filename,
                attachment_meta=attachment_meta,
            )
    finally:
        try:
            lock.release()
        except Exception:
            pass


def _download_resource_file_locked(
    *,
    notice_id: str,
    resource_id: str,
    filename: str | None,
    attachment_meta: dict[str, Any] | None,
) -> dict[str, Any]:
    from m3.research import sam_http_telemetry as telem

    # Re-check after locks — another worker/process may have finished.
    reused3 = _existing_download_for_resource(notice_id, resource_id)
    if reused3:
        policy.bump("download_reused", notice_id=notice_id)
        return reused3
    prior3 = _resource_fail_record(notice_id, resource_id)
    if _should_skip_failed_resource(prior3):
        policy.bump("skipped_permanent", notice_id=notice_id)
        return {
            "ok": False,
            "status_code": int((prior3 or {}).get("status_code") or 0),
            "path": None,
            "skipped": str((prior3 or {}).get("reason") or "prior_fail"),
        }

    try:
        from m3.research.drain_watchdog import metered_work_allowed

        if not metered_work_allowed():
            return {
                "ok": False,
                "status_code": 0,
                "path": None,
                "skipped": "watchdog_generation_superseded",
            }
    except Exception:
        pass

    if telem.backoff_remaining_seconds(telem.TRAFFIC_UNKEYED) > 0:
        telem.wait_if_backing_off(telem.TRAFFIC_UNKEYED)

    url = SAM_FILE_DOWNLOAD_URL.format(resource_id=resource_id)
    _ = attachment_meta  # retained for callers / future amendment comparison
    # Public files do not need api_key; keyed calls still 401 on restricted files.
    with httpx.Client(timeout=120.0, follow_redirects=True) as client:
            resp = client.get(url, headers={"Accept": "*/*"})
            content = resp.content or b""
            resp_headers = {k: v for k, v in resp.headers.items()}
            rate_headers = telem.extract_rate_limit_headers(resp_headers)
            err_msg = policy.parse_error_message(content if resp.status_code >= 400 else b"")
            policy.bump("download_attempts", notice_id=notice_id)
            telem.record_http_event(
                traffic=telem.TRAFFIC_UNKEYED,
                endpoint=url,
                status_code=int(resp.status_code),
                headers=resp_headers,
                body_prefix=(err_msg or content[:120].decode("utf-8", "replace"))
                if resp.status_code >= 400
                else None,
                meta={
                    "op": "download",
                    "notice_id": notice_id,
                    "resource_id": resource_id,
                    "bytes": len(content),
                },
            )
            if resp.status_code >= 400 or not content:
                cls = policy.classify_http_failure(
                    status_code=int(resp.status_code or 0), body=content
                )
                if resp.status_code == 429:
                    telem.note_http_429(
                        telem.TRAFFIC_UNKEYED,
                        endpoint=url,
                        headers=resp_headers,
                        body_prefix=err_msg or None,
                        meta={
                            "op": "download",
                            "notice_id": notice_id,
                            "resource_id": resource_id,
                        },
                    )
                _mark_resource_failure(
                    notice_id,
                    resource_id,
                    status_code=int(resp.status_code or 0),
                    bytes_len=len(content),
                    classification=cls,
                    message=err_msg,
                )
                policy.bump(
                    "download_failed",
                    reason=str(cls.get("reason") or f"http_{resp.status_code}"),
                    notice_id=notice_id,
                )
                if cls.get("reason") in {"access_restricted", "authorization"}:
                    policy.note_access_restricted_failure()
                elif cls.get("reason") == "link_not_downloadable":
                    policy.bump("skipped_link", notice_id=notice_id)
                elif cls.get("counts_as_api_limit"):
                    policy.bump("rate_limited", notice_id=notice_id)
                # Unkeyed keep meter: successful files only. Record 429 pressure
                # for telemetry/backoff but do not treat as keyed GSA exhaustion.
                if cls.get("counts_as_api_limit"):
                    budget.record_spend(
                        budget.KIND_PDF,
                        1,
                        meta={
                            "notice_id": notice_id,
                            "resource_id": resource_id,
                            "status": resp.status_code,
                            "bytes": len(content),
                            "auth_mode": "public_unkeyed",
                            "traffic": "unkeyed",
                            "rate_limit_headers": rate_headers or None,
                            "error_message": err_msg[:160] if err_msg else None,
                            "meter_reason": str(cls.get("reason") or "rate_limited"),
                        },
                    )
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "path": None,
                    "reason": cls.get("reason"),
                    "http_class": cls.get("http_class"),
                    "counts_as_api_limit": bool(cls.get("counts_as_api_limit")),
                    "message": err_msg,
                    "correctable_auth": cls.get("correctable_auth"),
                    "rate_limit_headers": rate_headers or None,
                    "budget_pdf": budget.pdf_snapshot(),
                }
            # Success only — durable original before any parse/use.
            budget.record_spend(
                budget.KIND_PDF,
                1,
                meta={
                    "notice_id": notice_id,
                    "resource_id": resource_id,
                    "status": resp.status_code,
                    "bytes": len(content),
                    "auth_mode": "public_unkeyed",
                    "traffic": "unkeyed",
                    "rate_limit_headers": rate_headers or None,
                },
            )
            # Durable original before any parse/use
            digest = hashlib.sha256(content).hexdigest()[:16]
            safe_name = (filename or f"{resource_id}.bin").replace("/", "_").replace("\\", "_")[
                :180
            ]
            out = _doc_dir(notice_id) / f"{digest}_{safe_name}"
            out.write_bytes(content)
            meta_path = Path(str(out) + ".meta.json")
            meta_path.write_text(
                json.dumps(
                    {
                        "notice_id": notice_id,
                        "resource_id": resource_id,
                        "filename": safe_name,
                        "sha256_16": digest,
                        "bytes": len(content),
                        "content_type": resp.headers.get("content-type"),
                        "retrieved_at": datetime.now(timezone.utc).isoformat(),
                        "status_code": resp.status_code,
                        "auth_mode": "public_unkeyed",
                        "traffic": "unkeyed",
                        "rate_limit_headers": rate_headers or None,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            policy.bump("download_success", notice_id=notice_id)
            policy.note_download_success()
            return {
                "ok": True,
                "path": str(out),
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "filename": safe_name,
                "content_type": resp.headers.get("content-type"),
                "budget_pdf": budget.pdf_snapshot(),
                "data": content,
            }


def discover_sam_gov_documents(
    detail_url: str,
    html: str = "",
    *,
    extra_urls: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Free-pipeline discover_docs hook — prefer URLs already on the search hit."""
    _ = detail_url, html
    urls = [u for u in (extra_urls or []) if isinstance(u, str) and u.startswith("http")]
    return [{"source_url": u} for u in list(dict.fromkeys(urls))]


def _resource_id_from_url(url: str) -> str | None:
    path = urlparse(url).path
    parts = [p for p in path.split("/") if p]
    for i, part in enumerate(parts):
        if part in {"files", "download"} and i + 1 < len(parts):
            cand = parts[i + 1]
            if cand not in {"download", "files", "resources"}:
                return cand
    qs = parse_qs(urlparse(url).query)
    for key in ("resourceId", "resource_id", "fileId", "id"):
        if qs.get(key):
            return qs[key][0]
    return None


def _existing_local_docs(notice_id: str) -> list[dict[str, Any]]:
    """Re-read durable sam_keep docs first — never re-buy."""
    folder = _doc_dir(notice_id)
    out: list[dict[str, Any]] = []
    for path in sorted(folder.glob("*")):
        if not path.is_file() or path.name.endswith(".meta.json") or path.suffix == ".json":
            continue
        if path.name.startswith("resources_") or path.name.startswith("fail_"):
            continue
        data = path.read_bytes()
        if not data:
            continue
        h = hashlib.sha256(data).hexdigest()
        name = path.name
        if "_" in name and len(name.split("_", 1)[0]) == 16:
            name = name.split("_", 1)[1]
        out.append(
            {
                "name": name,
                "bytes": len(data),
                "sha256": h,
                "path": str(path),
                "url": f"local://sam_keep/{notice_id}/{path.name}",
                "content_type": "application/octet-stream",
                "reused": True,
                "data": data,
            }
        )
    return out


def download_docs_for_pipeline_item(item: dict[str, Any]) -> dict[str, Any]:
    """Step4 equivalent for SAM — PDF-budgeted downloads into free keep layout.

    Hard rule: AI body triage must authorize FETCH_DOCUMENTS before any PDF spend.
    Always classify via resource listing before calling the download endpoint.
    """
    gate = item.get("docs_fetch_gate") if isinstance(item.get("docs_fetch_gate"), dict) else {}
    if not gate.get("authorized"):
        triage = item.get("triage") if isinstance(item.get("triage"), dict) else {}
        if triage:
            from m3.research.opportunity_checklist_triage import authorize_document_fetch

            gate = authorize_document_fetch(triage, opportunity=None)
        if not gate.get("authorized"):
            return {
                **item,
                "saved_documents": [],
                "failed_documents": [
                    {
                        "error": (
                            "ai_must_authorize_before_pdf:"
                            f"{gate.get('reason') or 'docs_fetch_not_authorized'}"
                        )
                    }
                ],
                "keep_dir": "",
                "docs_fetch_blocked": True,
            }

    notice_id = str(item.get("notice_id") or "").strip()
    sol = str(item.get("solicitation_number") or item.get("external_key") or notice_id or "unknown")
    keep_root = get_settings().data_root() / "free_source_keep"
    dest_dir = keep_root / "by_source" / "sam_gov" / re.sub(r"[^\w\-]+", "_", sol)
    dest_dir.mkdir(parents=True, exist_ok=True)

    saved: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    external_links: list[dict[str, Any]] = []
    if not notice_id:
        return {
            **item,
            "saved_documents": [],
            "failed_documents": [{"error": "missing_notice_id"}],
            "keep_dir": str(dest_dir),
        }

    if policy.circuit_paused():
        return {
            **item,
            "saved_documents": [],
            "failed_documents": [{"error": "sam_circuit_paused", "reason": policy.metrics_snapshot().get("circuit")}],
            "keep_dir": str(dest_dir),
            "skipped": "circuit_paused",
        }

    local_docs = _existing_local_docs(notice_id)
    urls = list(item.get("document_urls") or [])

    # Prefer links already on the stored solicitation — never call SAM just to
    # re-fetch a portal URL we already have.
    external_links.extend(external_links_from_stored_item(item))

    listed_resources: list[dict[str, Any]] = []
    by_rid: dict[str, dict[str, Any]] = {}
    listing_from_cache = False

    cached_inv = cached_resource_inventory(notice_id)
    if cached_inv is not None and cached_inv.get("ok"):
        # Reuse stored listing — zero live list call.
        listing_from_cache = True
        policy.bump("list_reused", notice_id=notice_id)
        for link in cached_inv.get("external_links") or []:
            if isinstance(link, dict):
                external_links.append(link)
                policy.bump("skipped_link", reason="cached_link_no_api", notice_id=notice_id)
        if cached_inv.get("link_only") or not cached_inv.get("has_pending_files"):
            # No pending SAM API downloads — still surface bytes already on disk
            # so packages are not left empty while sam_keep has the files.
            reused_saved: list[dict[str, Any]] = []
            for doc in local_docs:
                data = doc.pop("data", b"")
                h = doc["sha256"]
                name = doc["name"]
                ext = Path(name).suffix.lstrip(".") or "bin"
                blob = blob_path_for_hash(h, ext=ext)
                if not blob.exists():
                    blob.write_bytes(data)
                local = dest_dir / name
                if not local.exists():
                    local.write_bytes(data)
                reused_saved.append({**doc, "blob": str(blob), "path": str(local)})
            seen_ext: set[str] = set()
            unique_external: list[dict[str, Any]] = []
            for link in external_links:
                u = str(link.get("url") or "").strip()
                if not u or u in seen_ext:
                    continue
                seen_ext.add(u)
                unique_external.append(link)
            # Cached "no pending files" with zero local bytes is often stale —
            # Worth funnel starved when we skipped live list forever. Fall
            # through to a live list when the gate authorizes docs.
            if reused_saved or not bool(gate.get("authorized")):
                return {
                    **item,
                    "saved_documents": reused_saved,
                    "failed_documents": [],
                    "external_attachment_links": unique_external,
                    "keep_dir": str(dest_dir),
                    "listing_from_cache": True,
                    "skipped_live_sam": True,
                    "note": "Used stored listing/links; reused local sam_keep bytes when present.",
                }
            # Stale empty cache: drop into live list path below.
            listing_from_cache = False
            cached_inv = None
        if cached_inv is not None:
            # Pending files remain — build downloadable from cache without re-listing.
            for f in cached_inv.get("pending_files") or []:
                meta = f.get("meta") if isinstance(f, dict) else None
                if isinstance(meta, dict):
                    listed_resources.append(meta)
                    rid = str(f.get("resource_id") or "")
                    if rid:
                        by_rid[rid] = {
                            **meta,
                            "_classification": policy.classify_attachment(meta),
                        }
            for f in cached_inv.get("files") or []:
                meta = f.get("meta") if isinstance(f, dict) else None
                if isinstance(meta, dict):
                    rid = str(f.get("resource_id") or "")
                    if rid and rid not in by_rid:
                        by_rid[rid] = {
                            **meta,
                            "_classification": policy.classify_attachment(meta),
                        }
    if cached_inv is None:
        # No stored listing — one live list to discover files vs links.
        try:
            listed = list_resources(notice_id)
            if listed.get("skipped") == "systemic_auth":
                return {
                    **item,
                    "saved_documents": [],
                    "failed_documents": [
                        {"error": "sam_systemic_auth", "status": listed.get("status_code")}
                    ],
                    "keep_dir": str(dest_dir),
                    "skipped": "systemic_auth",
                }
            for res in listed.get("resources") or []:
                if not isinstance(res, dict):
                    continue
                listed_resources.append(res)
                cls = policy.classify_attachment(res)
                rid = str(cls.get("resource_id") or "")
                if rid:
                    by_rid[rid] = {**res, "_classification": cls}
        except SamBudgetExhausted as exc:
            failed.append({"error": f"list_resources_budget:{exc}"})
        except Exception as exc:  # noqa: BLE001
            failed.append({"error": f"list_resources:{type(exc).__name__}:{exc}"})

    downloadable: list[tuple[str, str | None, dict[str, Any] | None]] = []
    seen_rid: set[str] = set()

    for res in listed_resources:
        cls = policy.classify_attachment(res)
        rid = str(cls.get("resource_id") or "")
        href = str(res.get("uri") or res.get("url") or res.get("href") or "")
        name = cls.get("name")
        if cls.get("class") == "external_link":
            policy.bump("skipped_link", notice_id=notice_id)
            if href.startswith("http"):
                external_links.append(
                    {
                        "url": href,
                        "resource_id": rid,
                        "attachment_id": res.get("attachmentId"),
                        "description": name,
                        "type": res.get("type") or "link",
                        "portal": urlparse(href).hostname,
                    }
                )
            continue
        if not cls.get("downloadable"):
            reason = str(cls.get("reason") or cls.get("class"))
            if cls.get("class") == "access_restricted":
                policy.bump("skipped_access_restricted", reason=reason, notice_id=notice_id)
                if rid:
                    _mark_resource_failure(
                        notice_id,
                        rid,
                        status_code=401,
                        classification={
                            "reason": "access_restricted",
                            "retryable": False,
                            "correctable_auth": True,
                            "permanent_resource": False,
                        },
                        message=reason,
                    )
            failed.append({"resource_id": rid, "error": reason, "skipped": True})
            continue
        if rid and rid not in seen_rid:
            seen_rid.add(rid)
            downloadable.append((rid, str(name) if name else None, res))

    # Prefer resourceLinks from search (document_urls) — safe public file URLs.
    # Listing remains authoritative for access/type; when a rid is absent from
    # listing we still queue the download, then rely on list/amendment passes
    # for completeness verification.
    for url in urls:
        host = (urlparse(url).hostname or "").lower()
        if host and "sam.gov" not in host:
            external_links.append({"url": url, "type": "document_url", "portal": host})
            continue
        rid = _resource_id_from_url(url)
        if not rid or rid in seen_rid:
            continue
        meta = by_rid.get(rid)
        if meta is not None:
            cls = meta.get("_classification") or policy.classify_attachment(meta)
            if not cls.get("downloadable"):
                if cls.get("class") == "external_link":
                    policy.bump("skipped_link", notice_id=notice_id)
                continue
            seen_rid.add(rid)
            downloadable.append(
                (rid, unquote(urlparse(url).path.split("/")[-1]) or None, meta)
            )
        else:
            # Search resourceLinks without a listing row — still download; HTTP
            # 401/400 classify access/link. Completeness verified via list cache.
            seen_rid.add(rid)
            downloadable.append(
                (
                    rid,
                    unquote(urlparse(url).path.split("/")[-1]) or None,
                    {
                        "resourceId": rid,
                        "type": "file",
                        "accessLevel": "public",
                        "name": unquote(urlparse(url).path.split("/")[-1]) or rid,
                        "_from_search_resource_links": True,
                    },
                )
            )

    # Dedupe external links
    seen_ext: set[str] = set()
    unique_external: list[dict[str, Any]] = []
    for link in external_links:
        u = str(link.get("url") or "").strip()
        if not u or u in seen_ext:
            continue
        seen_ext.add(u)
        unique_external.append(link)
    external_links = unique_external

    for doc in local_docs:
        data = doc.pop("data", b"")
        h = doc["sha256"]
        name = doc["name"]
        ext = Path(name).suffix.lstrip(".") or "bin"
        blob = blob_path_for_hash(h, ext=ext)
        if not blob.exists():
            blob.write_bytes(data)
        local = dest_dir / name
        if not local.exists():
            local.write_bytes(data)
        saved.append({**doc, "blob": str(blob), "path": str(local)})

    existing_hashes = {s["sha256"] for s in saved}

    for rid, name, meta in downloadable:
        if not budget.can_spend(
            budget.KIND_PDF, 1, ceiling=budget.unkeyed_attachment_daily_budget()
        ):
            failed.append({"resource_id": rid, "error": "unkeyed_attachment_cap"})
            break
        if policy.circuit_paused():
            failed.append({"resource_id": rid, "error": "sam_circuit_paused"})
            break
        try:
            result = download_resource_file(
                notice_id=notice_id,
                resource_id=rid,
                filename=name,
                attachment_meta=meta,
            )
        except SamBudgetExhausted:
            failed.append({"resource_id": rid, "error": "unkeyed_attachment_cap"})
            break
        except Exception as exc:  # noqa: BLE001
            failed.append({"resource_id": rid, "error": f"{type(exc).__name__}:{exc}"})
            continue
        if result.get("skipped") or not result.get("ok"):
            failed.append(
                {
                    "resource_id": rid,
                    "status": result.get("status_code"),
                    "error": result.get("skipped") or result.get("reason") or "download_failed",
                    "correctable_auth": result.get("correctable_auth"),
                }
            )
            continue
        if result.get("reused_paid_download"):
            data = result.get("data") or b""
        else:
            data = result.get("data") or b""
        h = result.get("sha256") or hashlib.sha256(data).hexdigest()
        if h in existing_hashes:
            continue
        fname = result.get("filename") or f"{rid}.bin"
        ext = Path(fname).suffix.lstrip(".") or "bin"
        blob = blob_path_for_hash(h, ext=ext)
        if data and not blob.exists():
            blob.write_bytes(data)
        local = dest_dir / fname
        if data and not local.exists():
            local.write_bytes(data)
        existing_hashes.add(h)
        saved.append(
            {
                "name": fname,
                "bytes": len(data),
                "sha256": h,
                "blob": str(blob),
                "path": str(local),
                "url": SAM_FILE_DOWNLOAD_URL.format(resource_id=rid),
                "content_type": result.get("content_type"),
                "resource_id": rid,
            }
        )

    for s in saved:
        s.pop("data", None)

    try:
        from m3.research.free_source_step_pipeline import real_attachment_docs

        saved = real_attachment_docs(saved)
    except Exception:
        pass

    if saved and downloadable and len(saved) >= 1:
        # Count as complete package when we obtained all downloadable files or
        # at least one file and no hard failures on downloadable targets.
        hard_fail = [
            f
            for f in failed
            if f.get("resource_id")
            and not f.get("skipped")
            and f.get("error") not in {"access_restricted", "type_link", "link_not_downloadable"}
        ]
        if not hard_fail:
            policy.note_complete_package(notice_id)

    return {
        **item,
        "saved_documents": saved,
        "failed_documents": failed,
        "external_attachment_links": external_links,
        "keep_dir": str(dest_dir),
        "listing_from_cache": listing_from_cache,
        "documents_available": (
            "yes"
            if saved
            else ("external_portal" if external_links else item.get("documents_available") or "unknown")
        ),
        "sam_download_metrics": policy.metrics_snapshot(),
    }
