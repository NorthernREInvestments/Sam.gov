"""Public retrieval for solicitation files that are not SAM attachments.

FedConnect and similar portals are often a link, not a file. A public file
link is downloaded once. A login wall or a dead URL is a blocker with the
exact next action, and that URL is not requested again.
"""

from __future__ import annotations

import hashlib
from typing import Any, Callable
from urllib.parse import urlparse

from m3.research.package import _looks_like_login_html, discover_attachments_from_html

FetchText = Callable[[str], tuple[int, str, str]]
FetchBytes = Callable[[str], tuple[int, str, bytes, str]]

_TERMINAL = {"authentication_required", "invalid_url", "no_public_file", "saved", "policy_blocked"}


def _portal_name(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if "fedconnect" in host:
        return "FedConnect"
    return host or "external portal"


def assess_external_page(url: str, status: int, html: str) -> dict[str, Any]:
    portal = _portal_name(url)
    if status in {400, 404, 410}:
        return {
            "url": url,
            "outcome": "invalid_url",
            "retry": False,
            "action": (
                f"{portal} returned HTTP {status}. This URL is not a file. "
                "Confirm the solicitation on the portal and upload the package on this opportunity. "
                "Do not request this URL again."
            ),
        }
    body = html or ""
    if status in {401, 403} or _looks_like_login_html(body.encode("utf-8", errors="ignore"), "text/html"):
        return {
            "url": url,
            "outcome": "authentication_required",
            "retry": False,
            "action": (
                f"{portal} requires a signed-in session. Download the solicitation package there "
                "and upload the files on this opportunity. Automated login is not attempted."
            ),
        }
    files = []
    for item in discover_attachments_from_html(body, url) or []:
        href = str(item.get("source_url") or item.get("url") or item.get("href") or "")
        if href.lower().split("?")[0].endswith((".pdf", ".docx", ".xlsx", ".zip")):
            files.append(href)
    if files:
        return {
            "url": url,
            "outcome": "public_files",
            "files": files[:8],
            "retry": False,
            "action": "Public document links were found and can be saved once.",
        }
    return {
        "url": url,
        "outcome": "no_public_file",
        "retry": False,
        "action": (
            f"{portal} loaded and exposed no public document file. "
            "Upload the solicitation package on this opportunity. Do not request this page again."
        ),
    }


def retrieve_public_external_packages(
    links: list[dict[str, Any]],
    *,
    fetch_text: FetchText | None = None,
    fetch_bytes: FetchBytes | None = None,
    prior: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Try each external link at most once unless a later amendment changes the URL."""
    done = {
        str(row.get("url") or ""): row
        for row in (prior or [])
        if isinstance(row, dict) and row.get("outcome") in _TERMINAL
    }
    attempts: list[dict[str, Any]] = list(prior or [])
    saved: list[dict[str, Any]] = []
    texts: list[str] = []
    for link in links or []:
        if not isinstance(link, dict):
            continue
        url = str(link.get("url") or "").strip()
        if not url:
            continue
        previous = done.get(url)
        if previous:
            continue
        if fetch_text is None or not url.lower().startswith("https://"):
            row = {
                "url": url,
                "outcome": "unsupported_url",
                "retry": False,
                "action": "Only public https links are fetched. Upload the file on this opportunity.",
            }
            attempts.append(row)
            done[url] = row
            continue
        try:
            status, _final, html = fetch_text(url)
        except Exception as exc:  # noqa: BLE001
            row = {
                "url": url,
                "outcome": "fetch_failed",
                "retry": True,
                "action": f"The portal request failed ({type(exc).__name__}). One later retry is allowed.",
            }
            attempts.append(row)
            continue
        assessed = assess_external_page(url, status, html or "")
        if assessed["outcome"] == "public_files" and fetch_bytes is not None:
            kept_files = []
            stored_now: list[dict[str, Any]] = []
            for file_url in assessed.get("files") or []:
                try:
                    f_status, _, data, ctype = fetch_bytes(file_url)
                except Exception as exc:  # noqa: BLE001
                    kept_files.append({"url": file_url, "error": type(exc).__name__})
                    continue
                is_file = data.startswith((b"%PDF", b"PK"))
                if f_status != 200 or not is_file:
                    kept_files.append({"url": file_url, "status": f_status, "saved": False})
                    continue
                digest = hashlib.sha256(data).hexdigest()
                row = {
                    "url": file_url,
                    "sha256": digest,
                    "bytes": len(data),
                    "content_type": ctype,
                    "data": data,
                }
                stored_now.append(row)
                saved.append(row)
                kept_files.append({"url": file_url, "sha256": digest, "bytes": len(data), "saved": True})
            assessed = {
                **assessed,
                "outcome": "saved" if stored_now else "no_public_file",
                "files": kept_files,
            }
            if not stored_now:
                assessed["action"] = (
                    "The page linked files, but none were a public PDF we could store. "
                    "Upload the package on this opportunity."
                )
        attempts.append({k: v for k, v in assessed.items() if k != "data"})
        done[url] = assessed
    return {
        "attempts": attempts,
        "saved": [{"url": s["url"], "sha256": s["sha256"], "bytes": s["bytes"]} for s in saved],
        "payloads": saved,
        "blocked": [
            row
            for row in attempts
            if row.get("outcome") in {"authentication_required", "invalid_url", "no_public_file"}
        ],
    }
