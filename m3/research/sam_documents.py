"""SAM.gov opportunity document / PDF downloads — separate daily credit budget.

Downloads land in both durable sam_keep/ and the free-pipeline keep layout so
step5 doc-read / step6 promote stay identical to free portals.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from m3.config import get_settings
from m3.research import sam_budget as budget
from m3.research.package import blob_path_for_hash
from m3.research.sam_client import SamBudgetExhausted, SamUnauthorized

SAM_RESOURCES_URL = "https://sam.gov/api/prod/opps/v3/opportunities/{notice_id}/resources"
SAM_FILE_DOWNLOAD_URL = (
    "https://sam.gov/api/prod/opps/v3/opportunities/resources/files/{resource_id}/download"
)


def _doc_dir(notice_id: str) -> Path:
    safe = "".join(c for c in notice_id if c.isalnum() or c in {"-", "_"})[:80] or "unknown"
    p = get_settings().data_root() / "sam_keep" / "documents" / safe
    p.mkdir(parents=True, exist_ok=True)
    return p


def _resource_fail_path(notice_id: str, resource_id: str) -> Path:
    safe_r = "".join(c for c in resource_id if c.isalnum() or c in {"-", "_"})[:80]
    return _doc_dir(notice_id) / f"fail_{safe_r}.json"


def _resource_permanently_failed(notice_id: str, resource_id: str) -> dict[str, Any] | None:
    path = _resource_fail_path(notice_id, resource_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"ok": False, "status_code": 0, "permanent": True}


def _mark_resource_permanent_failure(
    notice_id: str, resource_id: str, *, status_code: int, bytes_len: int = 0
) -> None:
    path = _resource_fail_path(notice_id, resource_id)
    path.write_text(
        json.dumps(
            {
                "notice_id": notice_id,
                "resource_id": resource_id,
                "status_code": status_code,
                "bytes": bytes_len,
                "permanent": True,
                "at": datetime.now(timezone.utc).isoformat(),
                "reason": "http_client_or_auth_error_do_not_retry",
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def _load_cached_resources(notice_id: str) -> dict[str, Any] | None:
    """Reuse today's paid listing — never re-buy the same resources list."""
    path = _doc_dir(notice_id) / f"resources_{budget.budget_day_key()}.json"
    if not path.exists():
        return None
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    body = stored.get("body")
    status_code = int(stored.get("status_code") or 0)
    resources: list[Any] = []
    if isinstance(body, dict):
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
    return {
        "ok": status_code < 400,
        "status_code": status_code,
        "resources": flat if status_code < 400 else [],
        "store": str(path),
        "reused_paid_listing": True,
        "budget_pdf": budget.pdf_snapshot(),
    }


def list_resources(notice_id: str) -> dict[str, Any]:
    """List attachment resources for a notice. Costs 1 attachment credit.

    Owner budget model (2026-12-03): of 1,000 daily SAM calls, 900 belong
    to attachment work (listing + downloads share that pool) and 100 are
    reserved for searches/descriptions/manual work. Listing attachments
    is part of retrieving them, so it draws from the attachment pool —
    not the search reserve.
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
    cached = _load_cached_resources(notice_id)
    if cached is not None:
        return cached
    if not budget.sam_live_authorized():
        raise SamUnauthorized("SAM.gov not authorized for document listing.")
    ceiling = budget.pdf_daily_budget()
    if not budget.can_spend(budget.KIND_PDF, 1, ceiling=ceiling):
        raise SamBudgetExhausted("SAM attachment budget exhausted — cannot list resources.")
    api_key = budget.sam_api_key()
    url = SAM_RESOURCES_URL.format(notice_id=notice_id)
    with httpx.Client(timeout=60.0) as client:
        resp = client.get(url, params={"api_key": api_key})
        budget.record_spend(
            budget.KIND_PDF, 1, meta={"endpoint": "resources", "notice_id": notice_id}
        )
        raw = resp.text
        try:
            body = resp.json()
        except Exception:
            body = {"raw_text": raw[:4000]}
        # Persist listing
        path = _doc_dir(notice_id) / f"resources_{budget.budget_day_key()}.json"
        path.write_text(
            json.dumps(
                {
                    "notice_id": notice_id,
                    "status_code": resp.status_code,
                    "retrieved_at": datetime.now(timezone.utc).isoformat(),
                    "body": body,
                },
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
        if resp.status_code >= 400:
            return {"ok": False, "status_code": resp.status_code, "resources": [], "store": str(path)}
    resources: list[Any] = []
    if isinstance(body, dict):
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
    # SAM v3 often nests file attachments under each opportunity resource object.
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
    return {
        "ok": True,
        "status_code": resp.status_code,
        "resources": flat,
        "store": str(path),
        "budget_search": budget.search_snapshot(),
        "budget_pdf": budget.pdf_snapshot(),
    }


def download_resource_file(
    *,
    notice_id: str,
    resource_id: str,
    filename: str | None = None,
) -> dict[str, Any]:
    """Download one attachment. Costs 1 PDF credit. Bytes saved before return."""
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
    prior_fail = _resource_permanently_failed(notice_id, resource_id)
    if prior_fail:
        return {
            "ok": False,
            "status_code": int(prior_fail.get("status_code") or 0),
            "path": None,
            "skipped": "permanent_download_failure",
            "budget_pdf": budget.pdf_snapshot(),
        }
    # Never re-buy a resource we already kept (paid=kept).
    for meta_path in _doc_dir(notice_id).glob("*.meta.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if str(meta.get("resource_id") or "") == str(resource_id):
            # meta path is ``{file}.meta.json`` → sibling durable original.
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
    if not budget.sam_live_authorized():
        raise SamUnauthorized("SAM.gov not authorized for document download.")
    ceiling = budget.pdf_daily_budget()
    if not budget.can_spend(budget.KIND_PDF, 1, ceiling=ceiling):
        raise SamBudgetExhausted(
            f"SAM PDF/document budget exhausted for {budget.budget_day_key()} "
            f"({budget.used_today(budget.KIND_PDF)}/{ceiling})."
        )
    api_key = budget.sam_api_key()
    url = SAM_FILE_DOWNLOAD_URL.format(resource_id=resource_id)
    with httpx.Client(timeout=120.0, follow_redirects=True) as client:
        resp = client.get(url, params={"api_key": api_key})
        content = resp.content
        budget.record_spend(
            budget.KIND_PDF,
            1,
            meta={
                "notice_id": notice_id,
                "resource_id": resource_id,
                "status": resp.status_code,
                "bytes": len(content or b""),
            },
        )
        if resp.status_code >= 400 or not content:
            # 401/400 (and empty bodies) must not be retried — they burned today.
            if int(resp.status_code or 0) in {400, 401, 403, 404} or not content:
                _mark_resource_permanent_failure(
                    notice_id,
                    resource_id,
                    status_code=int(resp.status_code or 0),
                    bytes_len=len(content or b""),
                )
            return {
                "ok": False,
                "status_code": resp.status_code,
                "path": None,
                "budget_pdf": budget.pdf_snapshot(),
            }
        # Durable original before any parse/use
        digest = hashlib.sha256(content).hexdigest()[:16]
        safe_name = (filename or f"{resource_id}.bin").replace("/", "_").replace("\\", "_")[:180]
        out = _doc_dir(notice_id) / f"{digest}_{safe_name}"
        out.write_bytes(content)
        meta_path = out.with_suffix(out.suffix + ".meta.json")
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
                },
                indent=2,
            ),
            encoding="utf-8",
        )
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
    # .../resources/files/{id}/download or .../download/{id}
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
        if path.name.startswith("resources_"):
            continue
        data = path.read_bytes()
        if not data:
            continue
        h = hashlib.sha256(data).hexdigest()
        name = path.name
        # Strip leading digest_ prefix if present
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
    if not notice_id and str(item.get("external_key") or "").startswith("sam:"):
        notice_id = str(item.get("external_key"))[4:]
    sol = str(item.get("solicitation_number") or item.get("external_key") or notice_id or "unknown")
    keep_root = get_settings().data_root() / "free_source_keep"
    dest_dir = keep_root / "by_source" / "sam_gov" / re.sub(r"[^\w\-]+", "_", sol)
    dest_dir.mkdir(parents=True, exist_ok=True)

    saved: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    if not notice_id:
        return {
            **item,
            "saved_documents": [],
            "failed_documents": [{"error": "missing_notice_id"}],
            "keep_dir": str(dest_dir),
        }

    # Prefer already-paid local bytes
    local_docs = _existing_local_docs(notice_id)
    urls = list(item.get("document_urls") or [])
    resource_ids: list[tuple[str, str | None]] = []
    external_links: list[dict[str, Any]] = []

    def _is_external_link_resource(res: dict[str, Any]) -> bool:
        """FedConnect / portal pointers are type=link with size 0 — not files."""
        rtype = str(res.get("type") or "").strip().lower()
        if rtype in {"link", "url", "external", "external_link"}:
            return True
        try:
            size = int(res.get("size") or 0)
        except Exception:
            size = 0
        uri = str(res.get("uri") or res.get("url") or res.get("href") or "")
        if size <= 0 and uri.startswith("http") and "sam.gov" not in uri.lower():
            return True
        return False

    if not urls and not local_docs:
        # Last resort — list resources (1 attachment credit)
        try:
            listed = list_resources(notice_id)
            for res in listed.get("resources") or []:
                if not isinstance(res, dict):
                    continue
                href = (
                    res.get("uri")
                    or res.get("url")
                    or res.get("href")
                    or res.get("downloadUrl")
                )
                if _is_external_link_resource(res):
                    if isinstance(href, str) and href.startswith("http"):
                        external_links.append(
                            {
                                "url": href,
                                "resource_id": res.get("resourceId") or res.get("id"),
                                "attachment_id": res.get("attachmentId"),
                                "description": res.get("description") or res.get("name"),
                                "type": res.get("type") or "link",
                                "portal": urlparse(href).hostname,
                            }
                        )
                    continue
                rid = str(
                    res.get("resourceId")
                    or res.get("attachmentId")
                    or res.get("id")
                    or res.get("fileId")
                    or ""
                ).strip()
                name = res.get("name") or res.get("fileName") or res.get("title")
                if rid:
                    resource_ids.append((rid, str(name) if name else None))
                if isinstance(href, str) and href.startswith("http") and "sam.gov" in href.lower():
                    urls.append(href)
        except SamBudgetExhausted as exc:
            failed.append({"error": f"list_resources_budget:{exc}"})
        except Exception as exc:  # noqa: BLE001
            failed.append({"error": f"list_resources:{type(exc).__name__}:{exc}"})

    for url in urls:
        # Never treat FedConnect/portal HTML shells as SAM file downloads.
        host = (urlparse(url).hostname or "").lower()
        if host and "sam.gov" not in host:
            external_links.append({"url": url, "type": "document_url", "portal": host})
            continue
        rid = _resource_id_from_url(url)
        if rid:
            resource_ids.append((rid, unquote(urlparse(url).path.split("/")[-1]) or None))

    # Dedupe resource ids
    seen_rid: set[str] = set()
    unique_resources: list[tuple[str, str | None]] = []
    for rid, name in resource_ids:
        if rid in seen_rid:
            continue
        seen_rid.add(rid)
        unique_resources.append((rid, name))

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

    # Start with reused locals mirrored into keep layout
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

    for rid, name in unique_resources:
        if not budget.can_spend(budget.KIND_PDF, 1, ceiling=budget.pdf_daily_budget()):
            failed.append({"resource_id": rid, "error": "pdf_budget_exhausted"})
            break
        try:
            result = download_resource_file(notice_id=notice_id, resource_id=rid, filename=name)
        except SamBudgetExhausted:
            failed.append({"resource_id": rid, "error": "pdf_budget_exhausted"})
            break
        except Exception as exc:  # noqa: BLE001
            failed.append({"resource_id": rid, "error": f"{type(exc).__name__}:{exc}"})
            continue
        if not result.get("ok"):
            failed.append(
                {
                    "resource_id": rid,
                    "status": result.get("status_code"),
                    "error": "download_failed",
                }
            )
            continue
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

    # Drop raw bytes from return (pipeline only needs paths/hashes)
    for s in saved:
        s.pop("data", None)

    try:
        from m3.research.free_source_step_pipeline import real_attachment_docs

        saved = real_attachment_docs(saved)
    except Exception:
        pass

    return {
        **item,
        "saved_documents": saved,
        "failed_documents": failed,
        "external_attachment_links": external_links,
        "keep_dir": str(dest_dir),
        "documents_available": (
            "yes"
            if saved
            else ("external_portal" if external_links else item.get("documents_available") or "unknown")
        ),
    }
