"""Follow public external portal links (NECO, etc.) as solicitation evidence.

SAM often returns a portal URL instead of PDF bytes. That is not a dead end —
the HTML page frequently has firm qty, NSN, FOB, and deadline. Fetching these
links is free (no SAM Opportunities API credits).

NECO also hosts an "Additional Documents" index (``necoattach.aspx``) with the
solicitation PDF — those bytes must be captured into durable storage too.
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
# Owner screenshot: "Click here for Additional Documents" — catch by label too.
_ADDITIONAL_DOCS_ANCHOR_RE = re.compile(
    r"""(?is)<a\b[^>]*href=["']([^"']+)["'][^>]*>\s*[^<]*Additional\s+Documents[^<]*</a>"""
)
_NECO_FILE_HREF_RE = re.compile(
    r"""(?i)href=["']([^"']*necoattach/[^"']+\.(?:pdf|docx?|xlsx?|zip))["']"""
)
_GENERIC_FILE_HREF_RE = re.compile(
    r"""(?i)href=["']([^"']+\.(?:pdf|docx?|xlsx?|zip))["']"""
)
_SOL_FROM_URL_RE = re.compile(
    r"(?i)[?&](?:soln(?:13)?|sol)=([A-Za-z0-9\-]+)"
)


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

    curl = "curl.exe" if sys.platform.startswith("win") else "curl"
    if shutil.which(curl):
        tmp = Path(tempfile.mkstemp(prefix="m3_portal_")[1])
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
            return {
                "ok": False,
                "error": f"http_{status or '0'}",
                "url": final,
                "via": "curl",
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}:{exc}", "url": safe}
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    # Last resort: httpx (often fails SSL on NECO).
    try:
        from m3.research.http_util import fetch_text

        status, final, text = fetch_text(safe, timeout=timeout)
        if status < 400 and text:
            return {"ok": True, "status": status, "url": final, "html": text, "via": "httpx"}
        return {"ok": False, "error": f"http_{status}", "url": final, "via": "httpx"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}", "url": safe}


def _strip_tags(html: str) -> str:
    text = re.sub(r"(?is)<script[^>]*>.*?</script>", " ", html)
    text = re.sub(r"(?is)<style[^>]*>.*?</style>", " ", text)
    text = re.sub(r"(?is)<[^>]+>", " ", text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def extract_neco_additional_document_index_urls(
    html: str, *, page_url: str | None = None
) -> list[str]:
    """Find NECO ``Click here for Additional Documents`` index links."""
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
        low = full.lower()
        if require_attachish and (
            "necoattach" not in low and "attach" not in low and "document" not in low
        ):
            return
        seen.add(full)
        out.append(full)

    for m in _NECO_ATTACH_INDEX_RE.finditer(html or ""):
        _add(m.group(1) or "", require_attachish=False)
    for m in _ADDITIONAL_DOCS_ANCHOR_RE.finditer(html or ""):
        _add(m.group(1) or "", require_attachish=True)
    return out


def portal_html_missing_additional_docs(doc_capture: dict[str, Any] | None) -> bool:
    """True when portal HTML was kept but Additional Documents were never chased.

    Older HTML-only runs stamped ``researched_external_portal_html`` with qty/text
    and never followed the circled NECO ``Additional Documents`` link.
    """
    dc = doc_capture if isinstance(doc_capture, dict) else {}
    if str(dc.get("status") or "") != "researched_external_portal_html":
        return False
    addl = dc.get("additional_documents")
    if isinstance(addl, dict):
        # Capture already ran (even if zero files / empty index).
        return False
    epr = (
        dc.get("external_portal_research")
        if isinstance(dc.get("external_portal_research"), dict)
        else {}
    )
    blob = " ".join(
        str(x or "")
        for x in (
            epr.get("source"),
            epr.get("source_url"),
            epr.get("note"),
            dc.get("extracted_text"),
        )
    ).lower()
    links = dc.get("external_attachment_links") or []
    for item in links[:8]:
        if isinstance(item, str):
            blob += " " + item.lower()
        elif isinstance(item, dict):
            blob += " " + str(item.get("url") or "").lower()
    if "neco" not in blob:
        return False
    if "additional documents" in str(epr.get("note") or "").lower():
        return False
    return True


def extract_neco_attachment_file_urls(
    html: str, *, page_url: str | None = None
) -> list[dict[str, str]]:
    """Parse Attached Files table on ``necoattach.aspx`` into absolute file URLs."""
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
            # Stay on NECO — never chase off-portal ads.
            try:
                host = (urlparse(full).hostname or "").lower()
            except Exception:
                continue
            if host not in _NECO_HOSTS and not host.endswith(".neco.navy.mil"):
                continue
            seen.add(full)
            name = Path(urlparse(full).path).name or "neco_attachment.bin"
            files.append({"url": full, "name": name})
    return files


def fetch_portal_bytes(url: str, *, timeout: float = 45.0) -> dict[str, Any]:
    """Download binary attachment bytes (PDF etc.) via curl — free, no SAM credits."""
    try:
        safe = validate_public_https_url(url)
    except Exception as exc:
        return {"ok": False, "error": f"url_rejected:{exc}", "url": url}

    curl = "curl.exe" if sys.platform.startswith("win") else "curl"
    if not shutil.which(curl):
        return {"ok": False, "error": "curl_missing", "url": safe}

    tmp = Path(tempfile.mkstemp(prefix="m3_portal_bin_")[1])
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


def capture_neco_additional_documents(
    html: str,
    *,
    page_url: str | None = None,
    solicitation_number: str | None = None,
    timeout: float = 45.0,
    max_files: int = 8,
) -> dict[str, Any]:
    """Follow NECO Additional Documents → download PDFs to durable portal_docs.

    Free (no SAM API). Bytes are written before return (keep-before-use).
    """
    index_urls = extract_neco_additional_document_index_urls(html, page_url=page_url)
    # Also accept being passed the attach page HTML directly.
    file_urls = extract_neco_attachment_file_urls(html, page_url=page_url)
    index_attempts: list[dict[str, Any]] = []
    for idx in index_urls[:3]:
        fetched = fetch_portal_html(idx, timeout=min(30.0, timeout))
        attempt = {"url": idx, "ok": bool(fetched.get("ok")), "error": fetched.get("error")}
        index_attempts.append(attempt)
        if not fetched.get("ok"):
            continue
        file_urls.extend(
            extract_neco_attachment_file_urls(
                str(fetched.get("html") or ""),
                page_url=str(fetched.get("url") or idx),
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
        "note": "NECO Additional Documents — free portal capture, no SAM credits.",
    }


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
            # Same rule as NECO: outside HTML may still have attachment links.
            addl_idxs = extract_neco_additional_document_index_urls(
                html, page_url=page_url
            )
            if addl_idxs:
                parsed["additional_documents_index_urls"] = addl_idxs
            file_hits = extract_neco_attachment_file_urls(html, page_url=page_url)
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

    # Always chase Additional Documents / on-page file links from the winning
    # portal page (free). Owner: HTML-only is not enough when the page links
    # attachments (NECO "Click here for Additional Documents", etc.).
    attachments: dict[str, Any] | None = None
    if best is not None and best_html:
        page_u = best_page_url or str(best.get("source_url") or "")
        neco_like = (
            is_neco_url(page_u)
            or best.get("additional_documents_index_urls")
            or "neco" in str(best.get("source") or "").lower()
            or "neco" in page_u.lower()
        )
        if neco_like or best.get("direct_attachment_urls") or best.get(
            "additional_documents_index_urls"
        ):
            attachments = capture_neco_additional_documents(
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
