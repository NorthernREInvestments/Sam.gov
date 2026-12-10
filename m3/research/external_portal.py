"""Follow public external portal links (NECO, etc.) as solicitation evidence.

SAM often returns a portal URL instead of PDF bytes. That is not a dead end —
the HTML page frequently has firm qty, NSN, FOB, and deadline. Fetching these
links is free (no SAM Opportunities API credits).

Every portal HTML page must also be checked for attachments: "Additional
Documents" / Attachments indexes and direct PDF/DOCX/XLSX/ZIP links (same host).
NECO ``necoattach.aspx`` is the common case; the same chase runs for all portals.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from m3.research.http_util import USER_AGENT, validate_public_https_url

_NECO_HOSTS = {"www.neco.navy.mil", "neco.navy.mil"}
_NECO_BASE = "https://www.neco.navy.mil"
_NECO_ATTACH_INDEX_RE = re.compile(
    r"""(?i)href=["']([^"']*necoattach\.aspx\?[^"']+)["']"""
)
# Owner: any portal HTML may link attachments — catch by common labels.
_DOCS_ANCHOR_RE = re.compile(
    r"""(?is)<a\b[^>]*href=["']([^"']+)["'][^>]*>\s*[^<]*"""
    r"""(?:Additional\s+Documents?|Attachments?|View\s+Documents?|"""
    r"""Download\s+(?:Documents?|Files?|Attachments?)|Supporting\s+Documents?|"""
    r"""Solicitation\s+Documents?|Attached\s+Files?)[^<]*</a>"""
)
_NECO_FILE_HREF_RE = re.compile(
    r"""(?i)href=["']([^"']*necoattach/[^"']+\.(?:pdf|docx?|xlsx?|zip))["']"""
)
_GENERIC_FILE_HREF_RE = re.compile(
    r"""(?i)href=["']([^"']+\.(?:pdf|docx?|xlsx?|zip))["']"""
)
_FILE_EXT_RE = re.compile(r"(?i)\.(?:pdf|docx?|xlsx?|zip)(?:$|\?)")
_SOL_FROM_URL_RE = re.compile(
    r"(?i)[?&](?:soln(?:13)?|sol)=([A-Za-z0-9\-]+)"
)


def _same_portal_host(candidate: str, page_url: str | None) -> bool:
    """Allow same host (or NECO sibling) — never chase random off-portal ads."""
    try:
        ch = (urlparse(candidate).hostname or "").lower()
        ph = (urlparse(page_url or "").hostname or "").lower()
    except Exception:
        return False
    if not ch:
        return False
    if ch in _NECO_HOSTS or ch.endswith(".neco.navy.mil"):
        return True
    if not ph:
        return True  # no page host — still require public HTTPS via validate later
    if ch == ph:
        return True
    # www. vs apex
    if ch.removeprefix("www.") == ph.removeprefix("www."):
        return True
    return False


def is_neco_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in _NECO_HOSTS or host.endswith(".neco.navy.mil")


def fetch_portal_html(url: str, *, timeout: float = 30.0) -> dict[str, Any]:
    """Fetch portal HTML. Prefers curl on Windows — NECO rejects plain httpx/SSL."""
    try:
        safe = validate_public_https_url(url)
    except Exception as exc:
        return {"ok": False, "error": f"url_rejected:{exc}", "url": url}

    # Prefer curl — NECO/DIBBS often break plain httpx TLS in slim containers.
    curl_candidates = []
    if sys.platform.startswith("win"):
        curl_candidates.append("curl.exe")
    else:
        curl_candidates.extend(["curl", "/usr/bin/curl"])
    curl = next((c for c in curl_candidates if shutil.which(c) or Path(c).is_file()), None)
    curl_error: str | None = None
    if curl:
        from m3.research.http_util import temp_path

        tmp = temp_path("m3_portal_")
        try:
            cmd = [
                curl,
                "-sL",
                "-A",
                USER_AGENT,
                "-H",
                "Accept: text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "--max-time",
                str(max(5, int(timeout))),
                "-o",
                str(tmp),
                "-w",
                "%{http_code}\n%{url_effective}",
                safe,
            ]
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 8)
            meta = (proc.stdout or b"").decode("utf-8", errors="replace").strip().splitlines()
            status = 0
            final = safe
            if meta:
                try:
                    status = int(meta[0].strip())
                except ValueError:
                    status = 0
            if len(meta) > 1 and meta[1].startswith("http"):
                final = meta[1].strip()
            body = tmp.read_text(encoding="utf-8", errors="replace") if tmp.exists() else ""
            if status and status < 400 and body:
                return {
                    "ok": True,
                    "status": status,
                    "url": final,
                    "html": body,
                    "via": "curl",
                }
            err_tail = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[:160]
            curl_error = f"http_{status or '0'}" + (f":{err_tail}" if err_tail else "")
        except Exception as exc:  # noqa: BLE001
            curl_error = f"{type(exc).__name__}:{exc}"
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    # Last resort: httpx (often fails SSL on NECO when curl is missing).
    try:
        from m3.research.http_util import fetch_text

        status, final, text = fetch_text(safe, timeout=timeout)
        if status < 400 and text:
            return {"ok": True, "status": status, "url": final, "html": text, "via": "httpx"}
        return {
            "ok": False,
            "error": f"http_{status}" + (f";curl:{curl_error}" if curl_error else ""),
            "url": final,
            "via": "httpx",
        }
    except Exception as exc:  # noqa: BLE001
        detail = f"{type(exc).__name__}:{exc}"
        if curl_error:
            detail = f"{detail};curl:{curl_error}"
        elif curl is None:
            detail = f"{detail};curl_missing"
        return {"ok": False, "error": detail, "url": safe}


def _strip_tags(html: str) -> str:
    text = re.sub(r"(?is)<script[^>]*>.*?</script>", " ", html)
    text = re.sub(r"(?is)<style[^>]*>.*?</style>", " ", text)
    text = re.sub(r"(?is)<[^>]+>", " ", text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def extract_portal_attachment_index_urls(
    html: str, *, page_url: str | None = None
) -> list[str]:
    """Find attachment-index links on any portal HTML (NECO Additional Documents, etc.)."""
    base = page_url or _NECO_BASE
    out: list[str] = []
    seen: set[str] = set()

    def _add(href: str, *, require_attachish: bool) -> None:
        h = (href or "").strip()
        if not h or h.startswith("#") or h.lower().startswith("javascript:"):
            return
        full = urljoin(base, h)
        if full in seen:
            return
        if not _same_portal_host(full, page_url):
            return
        low = full.lower()
        if require_attachish and not re.search(
            r"(?i)necoattach|attach|document|download|file", low
        ):
            return
        # Direct files belong in the file list, not the index list.
        if _FILE_EXT_RE.search(low.split("#")[0]):
            return
        seen.add(full)
        out.append(full)

    for m in _NECO_ATTACH_INDEX_RE.finditer(html or ""):
        _add(m.group(1) or "", require_attachish=False)
    for m in _DOCS_ANCHOR_RE.finditer(html or ""):
        _add(m.group(1) or "", require_attachish=True)
    return out


def extract_neco_additional_document_index_urls(
    html: str, *, page_url: str | None = None
) -> list[str]:
    """Alias — NECO + generic portal attachment index links."""
    return extract_portal_attachment_index_urls(html, page_url=page_url)


# Stamp after a real on-page attachments chase. Pre-change portal HTML lacks this.
PORTAL_ATTACH_PASS = "v2"


def portal_html_missing_additional_docs(doc_capture: dict[str, Any] | None) -> bool:
    """True when portal/HTML work has not completed the attachments double-check.

    Owner: we cannot afford to miss attachments on anything done before the
    chase shipped. Any portal terminal without ``portal_addl_docs_pass=v2``
    must be reopened — do **not** trust note text or a missing addl blob.
    """
    dc = doc_capture if isinstance(doc_capture, dict) else {}
    st = str(dc.get("status") or "")
    if st not in {
        "researched_external_portal_html",
        "researched_external_portal",
        "external_portal_fetch_failed",
    }:
        return False
    return str(dc.get("portal_addl_docs_pass") or "") != PORTAL_ATTACH_PASS


def extract_portal_attachment_file_urls(
    html: str, *, page_url: str | None = None
) -> list[dict[str, str]]:
    """Parse PDF/DOCX/XLSX/ZIP hrefs on a portal page (same host only)."""
    base = page_url or _NECO_BASE
    files: list[dict[str, str]] = []
    seen: set[str] = set()
    for rx in (_NECO_FILE_HREF_RE, _GENERIC_FILE_HREF_RE):
        for m in rx.finditer(html or ""):
            href = (m.group(1) or "").strip()
            if not href or href.startswith("#"):
                continue
            full = urljoin(base, href)
            if full in seen:
                continue
            if not _same_portal_host(full, page_url):
                continue
            seen.add(full)
            name = Path(urlparse(full).path).name or "portal_attachment.bin"
            files.append({"url": full, "name": name})
    # Broader discovery (attachment/download path tokens without file ext).
    try:
        from m3.research.documents import find_attachment_urls

        for u in find_attachment_urls(html or "", base)[:20]:
            if u in seen:
                continue
            if not _same_portal_host(u, page_url):
                continue
            low = u.lower().split("#")[0]
            if not _FILE_EXT_RE.search(low):
                # Index-ish paths handled separately.
                continue
            seen.add(u)
            name = Path(urlparse(u).path).name or "portal_attachment.bin"
            files.append({"url": u, "name": name})
    except Exception:
        pass
    return files


def extract_neco_attachment_file_urls(
    html: str, *, page_url: str | None = None
) -> list[dict[str, str]]:
    """Alias — portal attachment file URLs (NECO + same-host generic)."""
    return extract_portal_attachment_file_urls(html, page_url=page_url)


def fetch_portal_bytes(url: str, *, timeout: float = 45.0) -> dict[str, Any]:
    """Download binary attachment bytes (PDF etc.) via curl — free, no SAM credits."""
    try:
        safe = validate_public_https_url(url)
    except Exception as exc:
        return {"ok": False, "error": f"url_rejected:{exc}", "url": url}

    curl = "curl.exe" if sys.platform.startswith("win") else "curl"
    if not shutil.which(curl):
        return {"ok": False, "error": "curl_missing", "url": safe}

    from m3.research.http_util import temp_path

    tmp = temp_path("m3_portal_bin_")
    try:
        cmd = [
            curl,
            "-sL",
            "-A",
            USER_AGENT,
            "-H",
            "Accept: application/pdf,*/*",
            "--max-time",
            str(max(8, int(timeout))),
            "-o",
            str(tmp),
            "-w",
            "%{http_code}",
            safe,
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 10)
        try:
            status = int((proc.stdout or b"").decode("utf-8", errors="replace").strip() or "0")
        except ValueError:
            status = 0
        data = tmp.read_bytes() if tmp.exists() else b""
        if status and status < 400 and data:
            return {
                "ok": True,
                "status": status,
                "url": safe,
                "data": data,
                "bytes": len(data),
                "via": "curl",
            }
        return {
            "ok": False,
            "error": f"http_{status or '0'}",
            "url": safe,
            "bytes": len(data),
            "via": "curl",
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}", "url": safe}
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def _portal_docs_dir(solicitation_number: str | None = None) -> Path:
    from m3.config import get_settings

    sol = re.sub(r"[^A-Za-z0-9._-]", "_", str(solicitation_number or "unknown"))[:64]
    root = get_settings().data_root() / "portal_docs" / sol
    root.mkdir(parents=True, exist_ok=True)
    return root


def capture_portal_attachments(
    html: str,
    *,
    page_url: str | None = None,
    solicitation_number: str | None = None,
    timeout: float = 45.0,
    max_files: int = 8,
) -> dict[str, Any]:
    """Follow on-page attachment links → download files to durable portal_docs.

    Works for NECO Additional Documents **and** any same-host portal HTML with
    PDF/DOCX/XLSX/ZIP (or Attachments/Documents index pages). Free — no SAM API.
    Bytes are written before return (keep-before-use).
    """
    index_urls = extract_portal_attachment_index_urls(html, page_url=page_url)
    file_urls = extract_portal_attachment_file_urls(html, page_url=page_url)
    index_attempts: list[dict[str, Any]] = []
    for idx in index_urls[:3]:
        # Index URL that is already a file.
        if _FILE_EXT_RE.search((idx or "").lower().split("#")[0]):
            name = Path(urlparse(idx).path).name or "portal_attachment.bin"
            file_urls.append({"url": idx, "name": name})
            index_attempts.append({"url": idx, "ok": True, "error": None, "direct_file": True})
            continue
        fetched = fetch_portal_html(idx, timeout=min(30.0, timeout))
        attempt = {"url": idx, "ok": bool(fetched.get("ok")), "error": fetched.get("error")}
        index_attempts.append(attempt)
        if not fetched.get("ok"):
            continue
        idx_html = str(fetched.get("html") or "")
        idx_url = str(fetched.get("url") or idx)
        file_urls.extend(
            extract_portal_attachment_file_urls(idx_html, page_url=idx_url)
        )
        # Nested "Additional Documents" style indexes (one level).
        for nested in extract_portal_attachment_index_urls(idx_html, page_url=idx_url)[:2]:
            if nested == idx or nested in {a.get("url") for a in index_attempts}:
                continue
            if _FILE_EXT_RE.search((nested or "").lower().split("#")[0]):
                name = Path(urlparse(nested).path).name or "portal_attachment.bin"
                file_urls.append({"url": nested, "name": name})
                continue
            nested_got = fetch_portal_html(nested, timeout=min(25.0, timeout))
            index_attempts.append(
                {
                    "url": nested,
                    "ok": bool(nested_got.get("ok")),
                    "error": nested_got.get("error"),
                    "nested": True,
                }
            )
            if nested_got.get("ok"):
                file_urls.extend(
                    extract_portal_attachment_file_urls(
                        str(nested_got.get("html") or ""),
                        page_url=str(nested_got.get("url") or nested),
                    )
                )

    # De-dupe file URLs
    seen: set[str] = set()
    unique_files: list[dict[str, str]] = []
    for f in file_urls:
        u = f.get("url") or ""
        if not u or u in seen:
            continue
        seen.add(u)
        unique_files.append(f)

    saved: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    store = _portal_docs_dir(solicitation_number)
    for f in unique_files[: max(1, int(max_files))]:
        url = f["url"]
        name = f.get("name") or Path(urlparse(url).path).name or "attachment.bin"
        dest = store / name
        # Local reuse — never re-download identical kept file.
        if dest.exists() and dest.stat().st_size > 0:
            data = dest.read_bytes()
            saved.append(
                {
                    "name": name,
                    "url": url,
                    "path": str(dest),
                    "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "reused": True,
                    "content_type": "application/pdf"
                    if name.lower().endswith(".pdf")
                    else None,
                }
            )
            continue
        got = fetch_portal_bytes(url, timeout=timeout)
        if not got.get("ok") or not got.get("data"):
            failed.append(
                {
                    "name": name,
                    "url": url,
                    "error": got.get("error") or "empty_body",
                }
            )
            continue
        data = bytes(got["data"])
        # Persist before use.
        dest.write_bytes(data)
        saved.append(
            {
                "name": name,
                "url": url,
                "path": str(dest),
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "reused": False,
                "content_type": "application/pdf"
                if name.lower().endswith(".pdf")
                else None,
            }
        )

    return {
        "ok": bool(saved) or (not unique_files and not index_urls),
        "index_urls": index_urls,
        "index_attempts": index_attempts,
        "identified": unique_files[: max(1, int(max_files))],
        "saved": saved,
        "failed": failed,
        "store": str(store),
        "note": "Portal HTML attachments — free capture, no SAM credits.",
    }


def capture_neco_additional_documents(
    html: str,
    *,
    page_url: str | None = None,
    solicitation_number: str | None = None,
    timeout: float = 45.0,
    max_files: int = 8,
) -> dict[str, Any]:
    """Alias — capture attachments from any portal HTML (NECO included)."""
    return capture_portal_attachments(
        html,
        page_url=page_url,
        solicitation_number=solicitation_number,
        timeout=timeout,
        max_files=max_files,
    )


def parse_neco_html(html: str, *, source_url: str | None = None) -> dict[str, Any]:
    """Extract firm qty / NSN / FOB / deadline from a NECO Auto Solicitation page."""
    raw = html or ""
    text = _strip_tags(raw)
    out: dict[str, Any] = {
        "ok": True,
        "source": "neco_portal_html",
        "source_url": source_url,
        "text_chars": len(text),
    }
    # Surface Additional Documents index for downstream capture.
    addl = extract_neco_additional_document_index_urls(raw, page_url=source_url)
    if addl:
        out["additional_documents_index_urls"] = addl

    # Prefer sub-line "5 Each" style firm buy qty over packaging "1 Unit".
    qty = None
    uom = None
    m = re.search(
        r"Quantity\s*[:\|]?\s*(\d+(?:\.\d+)?)\s*(Each|EA|Set|SE|Kit|KT|Pair|PR)\b",
        text,
        re.I,
    )
    if m:
        qty = float(m.group(1))
        uom = m.group(2).upper()
        if uom == "EACH":
            uom = "EA"
    if qty is None:
        m = re.search(
            r"Quantity:</[^>]*>\s*<[^>]*>\s*(?:&nbsp;|\s)*(\d+(?:\.\d+)?)\s*(?:&nbsp;|\s)*(Each|EA|Unit)?",
            raw,
            re.I,
        )
        if m:
            qty = float(m.group(1))
            uom = (m.group(2) or "EA").upper()
            if uom in {"EACH", "UNIT"}:
                uom = "EA" if uom == "EACH" else "EA"
    if qty is not None:
        out["quantity"] = qty
        out["unit_of_measure"] = uom or "EA"
        out["quantity_basis"] = "firm"

    nsn = None
    m = re.search(
        r"National Stock Number\s*[:\|]?\s*([0-9]{4}[\s\-]?[0-9]{2}[\s\-]?[0-9]{3}[\s\-]?[0-9]{4})",
        text,
        re.I,
    )
    if m:
        nsn = re.sub(r"[\s\-]", "", m.group(1))
        out["nsn"] = nsn

    m = re.search(r"Nomenclature\s*[:\|]?\s*([A-Z0-9][^|]{3,80})", text, re.I)
    if m:
        out["nomenclature"] = m.group(1).strip()[:120]

    m = re.search(
        r"FOB Point\s*[:\|]?\s*(Origin|Destination)(?:\s*\([^)]+\))?",
        text,
        re.I,
    )
    if m:
        out["fob_point"] = m.group(1).title()
    m = re.search(r"Shipment Payment\s*[:\|]?\s*([^|]{3,60})", text, re.I)
    if m:
        out["shipment_payment"] = m.group(1).strip()[:80]

    m = re.search(
        r"Quote to be Received By\s*[:\|]?\s*([A-Za-z]{3},\s*[A-Za-z]{3}\s+\d{1,2},\s*\d{4}\s+\d{1,2}:\d{2}\s*[ap]m)",
        text,
        re.I,
    )
    if m:
        out["quote_deadline_text"] = m.group(1).strip()

    m = re.search(r"Contract Type\s*[:\|]?\s*([^|]{3,60})", text, re.I)
    if m:
        out["contract_type"] = m.group(1).strip()[:80]

    m = re.search(r"Purchase Category\s*[:\|]?\s*([^|]{3,60})", text, re.I)
    if m:
        out["purchase_category"] = m.group(1).strip()[:80]

    # Keep a compact evidence blob for dual-pass / valuation.
    out["evidence_text"] = text[:12000]
    out["parsed_fields"] = {
        k: out.get(k)
        for k in (
            "quantity",
            "unit_of_measure",
            "nsn",
            "nomenclature",
            "fob_point",
            "shipment_payment",
            "quote_deadline_text",
            "contract_type",
        )
        if out.get(k) is not None
    }
    return out


def research_external_portal_links(
    links: list[dict[str, Any] | str] | None,
    *,
    timeout: float = 30.0,
    solicitation_number: str | None = None,
) -> dict[str, Any]:
    """Fetch + parse public portal links. No SAM API credits."""
    urls: list[str] = []
    for item in links or []:
        if isinstance(item, str) and item.startswith("http"):
            urls.append(item.strip())
        elif isinstance(item, dict):
            u = str(item.get("url") or "").strip()
            if u.startswith("http"):
                urls.append(u)
    # De-dupe
    seen: set[str] = set()
    ordered: list[str] = []
    for u in urls:
        if u in seen:
            continue
        seen.add(u)
        ordered.append(u)

    attempts: list[dict[str, Any]] = []
    best: dict[str, Any] | None = None
    best_html: str | None = None
    best_page_url: str | None = None
    sol_hint: str | None = str(solicitation_number or "").strip() or None
    for url in ordered[:5]:
        fetched = fetch_portal_html(url, timeout=timeout)
        attempt = {"url": url, "ok": bool(fetched.get("ok")), "error": fetched.get("error")}
        if not fetched.get("ok"):
            attempts.append(attempt)
            continue
        html = str(fetched.get("html") or "")
        page_url = str(fetched.get("url") or url)
        if is_neco_url(url) or "neco" in url.lower() or "Auto Solicitation" in html:
            parsed = parse_neco_html(html, source_url=page_url)
            # Pull solicitation # from URL for durable store path (?sol= or ?soln=).
            m_sol = _SOL_FROM_URL_RE.search(page_url or url)
            if m_sol:
                sol_hint = m_sol.group(1)
        else:
            # Generic: keep text for qty extract downstream.
            text = _strip_tags(html)
            parsed = {
                "ok": True,
                "source": "external_portal_html",
                "source_url": page_url,
                "text_chars": len(text),
                "evidence_text": text[:12000],
            }
            from m3.research.historical_quantity import extract_single_quantity_from_text

            found = extract_single_quantity_from_text(text[:8000])
            if found and found.get("quantity"):
                parsed["quantity"] = float(found["quantity"])
                parsed["unit_of_measure"] = found.get("unit_of_measure") or "EA"
                parsed["quantity_basis"] = "firm"
        # Every portal page: surface attachment indexes / direct files.
        addl_idxs = extract_portal_attachment_index_urls(html, page_url=page_url)
        if addl_idxs:
            parsed["additional_documents_index_urls"] = addl_idxs
        file_hits = extract_portal_attachment_file_urls(html, page_url=page_url)
        if file_hits:
            parsed["direct_attachment_urls"] = file_hits
        attempt["parsed_fields"] = parsed.get("parsed_fields") or {
            k: parsed.get(k) for k in ("quantity", "nsn") if parsed.get(k) is not None
        }
        attempts.append(attempt)
        take = False
        if best is None:
            take = True
        elif parsed.get("quantity") and not best.get("quantity"):
            take = True
        elif parsed.get("quantity") and best.get("quantity"):
            try:
                take = float(parsed["quantity"]) >= float(best["quantity"])
            except Exception:
                take = False
        if take:
            best = parsed
            best_html = html
            best_page_url = page_url
        if best and best.get("quantity") and best.get("nsn"):
            break

    # Owner rule: every portal HTML must be checked for attachments (indexes +
    # direct files). HTML text alone is not enough when the page links docs.
    attachments: dict[str, Any] | None = None
    if best is not None and best_html:
        page_u = best_page_url or str(best.get("source_url") or "")
        attachments = capture_portal_attachments(
            best_html,
            page_url=page_u,
            solicitation_number=sol_hint,
            timeout=timeout,
        )
        best["additional_documents"] = {
            "index_urls": attachments.get("index_urls") or [],
            "saved": [
                {
                    "name": s.get("name"),
                    "url": s.get("url"),
                    "path": s.get("path"),
                    "bytes": s.get("bytes"),
                    "sha256": s.get("sha256"),
                    "reused": s.get("reused"),
                }
                for s in (attachments.get("saved") or [])
            ],
            "failed": attachments.get("failed") or [],
            "identified_count": len(attachments.get("identified") or []),
            "downloaded_count": len(attachments.get("saved") or []),
        }

    return {
        "ok": bool(best),
        "result": best,
        "attempts": attempts,
        "tried": len(attempts),
        "attachments": attachments,
        "note": "Public portal HTML + Additional Documents — no SAM Opportunities API credits used.",
    }


def neco_url_from_solicitation(solicitation_number: str | None) -> str | None:
    """Build the common NECO soln deep-link when SAM only gave a solicitation #."""
    sol = re.sub(r"[^A-Za-z0-9]", "", str(solicitation_number or ""))
    if not sol:
        return None
    # Navy NAVSUP-style solicitations commonly appear on NECO.
    if not sol.upper().startswith("N00") and not sol.upper().startswith("N001"):
        return None
    return f"https://www.neco.navy.mil/biz_ops/840-v5soln.aspx?soln={sol}"
