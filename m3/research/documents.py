"""Reusable document text extraction for classification evidence (Stage 4)."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from m3.research.http_util import fetch_text

# Bump whenever extraction logic (OCR page preservation, docx/xlsx limits,
# form-field handling) changes so cached extracted text automatically refreshes.
EXTRACTION_VERSION = "doc_extract_v2_20261218"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def extraction_cache_dir() -> Path:
    from m3.config import get_settings

    root = get_settings().data_root() / "extracted_doc_cache"
    root.mkdir(parents=True, exist_ok=True)
    return root


def extraction_cache_path(
    content_hash: str, *, version: str | None = None
) -> Path:
    ver = str(version or EXTRACTION_VERSION)
    h = re.sub(r"[^a-fA-F0-9]", "", str(content_hash or "")).lower()
    if len(h) < 8:
        h = hashlib.sha256(str(content_hash or "").encode("utf-8")).hexdigest()
    ver_safe = re.sub(r"[^A-Za-z0-9._-]", "_", ver)
    sub = extraction_cache_dir() / h[:2] / h[2:4]
    sub.mkdir(parents=True, exist_ok=True)
    return sub / f"{h}_{ver_safe}.json.gz"


def load_extracted_document_cache(
    content_hash: str, *, version: str | None = None
) -> dict[str, Any] | None:
    """Load persisted extracted pages if hash + extraction_version match."""
    if not content_hash:
        return None
    ver = str(version or EXTRACTION_VERSION)
    path = extraction_cache_path(content_hash, version=ver)
    if not path.is_file():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return None
        if str(data.get("content_hash") or "") != str(content_hash):
            return None
        if str(data.get("extraction_version") or "") != ver:
            return None
        raw_pages = data.get("pages")
        if not isinstance(raw_pages, dict):
            return None
        pages: dict[int, str] = {}
        for k, v in raw_pages.items():
            try:
                pages[int(k)] = str(v or "")
            except (TypeError, ValueError):
                continue
        out = dict(data)
        out["pages"] = pages
        out["cache_hit"] = True
        return out
    except Exception:
        return None


def _is_transient_extraction_failure(result: dict[str, Any]) -> bool:
    method = str(result.get("method") or "").lower()
    if method.startswith("extract_error:") or method.startswith("load_error:"):
        return True
    ocr_meta = result.get("ocr_meta") if isinstance(result.get("ocr_meta"), dict) else {}
    reason = str(ocr_meta.get("reason") or result.get("reason") or "").lower()
    if reason in {
        "pypdfium2_not_installed",
        "pytesseract_or_pillow_not_installed",
    } or reason.startswith("ocr_error:"):
        return True
    if ocr_meta.get("error"):
        return True
    return False


def save_extracted_document_cache(
    content_hash: str,
    payload: dict[str, Any],
    *,
    version: str | None = None,
) -> Path | None:
    """Atomically persist extracted pages keyed by content_hash + version."""
    if not content_hash or not isinstance(payload, dict):
        return None
    if _is_transient_extraction_failure(payload):
        return None
    ver = str(version or EXTRACTION_VERSION)
    path = extraction_cache_path(content_hash, version=ver)
    pages_raw = payload.get("pages") if isinstance(payload.get("pages"), dict) else {}
    serializable = {
        **payload,
        "content_hash": str(content_hash),
        "extraction_version": ver,
        "pages": {str(int(k)): str(v or "") for k, v in sorted(pages_raw.items(), key=lambda kv: int(kv[0]))},
        "cached_at": _utc_now_iso(),
    }
    serializable.pop("cache_hit", None)
    tmp_path = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".ext_", suffix=".tmp", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        os.close(fd)
        with gzip.open(tmp_path, "wt", encoding="utf-8", compresslevel=6) as fh:
            json.dump(serializable, fh, ensure_ascii=False)
        os.replace(tmp_path, path)
        return path
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
        return None


def _clean(text: str, limit: int = 12000) -> str:
    text = (text or "").replace("\x00", "")
    text = "".join(ch for ch in text if ch in "\n\t" or ord(ch) >= 32)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] if limit and limit > 0 else text


def extract_html_text(html: str) -> str:
    text = re.sub(r"(?is)<script[^>]*>.*?</script>", " ", html or "")
    text = re.sub(r"(?is)<style[^>]*>.*?</style>", " ", text)
    text = re.sub(r"(?is)<noscript[^>]*>.*?</noscript>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return _clean(text)


# One corrupt/huge PDF must not hang the funnel drain thread indefinitely.
_PDF_EXTRACT_TIMEOUT_SEC = 45
_PDF_MAX_PAGES = 80


def extract_pdf_form_fields(data: bytes) -> dict[str, Any]:
    """Read AcroForm checkbox / field values (selected vs Off).

    Printed SF-1449 titles often say WOSB while block-10 checkboxes are the
    real acquisition selection. Text extract alone misses those marks.
    """
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        fields = reader.get_fields() or {}
    except Exception:
        return {"ok": False, "fields": {}, "lines": []}
    normalized: dict[str, str] = {}
    lines: list[str] = []
    for name, meta in fields.items():
        key = str(name or "").strip()
        if not key:
            continue
        if isinstance(meta, dict):
            raw_val = meta.get("/V")
        else:
            raw_val = getattr(meta, "value", None) or getattr(meta, "V", None)
        if raw_val is None:
            continue
        val = str(raw_val).replace("/", "").strip()
        if not val:
            continue
        # Normalize common PDF checkbox tokens for downstream regexes.
        low = val.lower()
        if low in {"off", "no", "false", "0"}:
            norm = "Off"
        elif low in {"yes", "on", "true", "1", "x"}:
            norm = "Yes"
        else:
            norm = val
        flat_key = re.sub(r"[^A-Za-z0-9]+", "", key).lower()
        normalized[flat_key] = norm
        lines.append(f"{flat_key}: {norm}")
        lines.append(f"{key}: {norm}")
    return {"ok": bool(lines), "fields": normalized, "lines": lines}


def _pdf_form_fields_blob(data: bytes) -> str:
    extracted = extract_pdf_form_fields(data)
    if not extracted.get("lines"):
        return ""
    return "\n--- PDF_FORM_FIELDS ---\n" + "\n".join(extracted["lines"][:200])


def _pdf_text_any(data: bytes, *, max_pages: int | None = _PDF_MAX_PAGES) -> str:
    """PDF text via pdfminer when present, else pypdf (both pure extractors).

    ``max_pages=None`` extracts the full document (dual-pass / package analysis).
    Classification callers keep the default cap so one corrupt PDF cannot thrash.
    Appends AcroForm field selections so set-aside checkboxes are visible.
    """
    form_blob = _pdf_form_fields_blob(data)
    try:
        from pdfminer.high_level import extract_text as pdf_extract

        if max_pages is None:
            body = pdf_extract(io.BytesIO(data)) or ""
        else:
            # page_numbers caps work on huge/corrupt streams that otherwise thrash.
            pages = list(range(max(1, int(max_pages))))
            try:
                body = pdf_extract(io.BytesIO(data), page_numbers=pages) or ""
            except TypeError:
                body = pdf_extract(io.BytesIO(data)) or ""
        return f"{body}\n{form_blob}".strip() if form_blob else body
    except ImportError:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        out: list[str] = []
        limit = len(reader.pages) if max_pages is None else max(1, int(max_pages))
        for i, page in enumerate(reader.pages):
            if i >= limit:
                break
            out.append(page.extract_text() or "")
        body = "\n".join(out)
        return f"{body}\n{form_blob}".strip() if form_blob else body


_PDF_PROC_SLOTS = threading.BoundedSemaphore(int(os.getenv("M3_PDF_EXTRACT_PROCS") or "8"))
_pdf_mp_ctx = None


def _pdf_ctx():
    global _pdf_mp_ctx
    if _pdf_mp_ctx is None:
        import multiprocessing as mp

        try:
            _pdf_mp_ctx = mp.get_context("forkserver")
            mp.set_forkserver_preload(["pypdf", "m3.research.documents"])
        except (ValueError, RuntimeError):
            _pdf_mp_ctx = mp.get_context("spawn")
    return _pdf_mp_ctx


def _pdf_child(conn, data: bytes, max_pages: int | None, per_page: bool) -> None:
    try:
        if per_page:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            conn.send(("ok", [(page.extract_text() or "") for page in reader.pages]))
        else:
            conn.send(("ok", _pdf_text_any(data, max_pages=max_pages)))
    except BaseException as exc:  # noqa: BLE001
        try:
            conn.send(("err", f"{type(exc).__name__}:{exc}"[:200]))
        except Exception:
            pass
    finally:
        conn.close()


def _run_pdf_child(
    data: bytes, *, max_pages: int | None, per_page: bool, timeout_sec: float
) -> Any:
    """Parse in a child process: pure-Python PDF parsing holds the GIL and, in a
    thread, cannot be killed on timeout — abandoned parses starved every other
    in-app lane (downloads, DB, OpenAI) on 2026-12-09."""
    with _PDF_PROC_SLOTS:
        ctx = _pdf_ctx()
        parent, child = ctx.Pipe(duplex=False)
        proc = ctx.Process(
            target=_pdf_child, args=(child, data, max_pages, per_page), daemon=True
        )
        proc.start()
        child.close()
        try:
            if not parent.poll(timeout_sec):
                raise TimeoutError(f"pdf_extract_timeout_{int(timeout_sec)}s")
            status, payload = parent.recv()
        except EOFError as exc:
            raise RuntimeError("pdf_extract_child_died") from exc
        finally:
            if proc.is_alive():
                proc.kill()
            proc.join(5)
            parent.close()
    if status != "ok":
        raise RuntimeError(str(payload))
    return payload


def _pdf_text_any_timed(
    data: bytes, *, max_pages: int | None = _PDF_MAX_PAGES, timeout_sec: float | None = None
) -> str:
    """PDF extract in a killable child process; TimeoutError past the budget.

    Small PDFs run in-process first — child spawn/fork was dominating the
    OpenAI step budget on Railway when extract ran before reserve. Child
    process remains the path for large blobs so a stuck parse can be killed.
    """
    wait_s = float(timeout_sec if timeout_sec is not None else _PDF_EXTRACT_TIMEOUT_SEC)
    # ~1.5 MB: typical solicitation PDFs; avoid multiprocess tax on the hot path.
    if len(data) <= 1_500_000:
        try:
            return str(_pdf_text_any(data, max_pages=max_pages) or "")
        except Exception:
            pass
    try:
        return str(
            _run_pdf_child(data, max_pages=max_pages, per_page=False, timeout_sec=wait_s) or ""
        )
    except Exception:
        # Child died / timed out — last-chance in-process extract so OCR is not
        # the only recovery when pdfminer/pypdf can still read the bytes.
        return str(_pdf_text_any(data, max_pages=max_pages) or "")


def _pdf_pages_timed(data: bytes, *, timeout_sec: float) -> list[str]:
    if len(data) <= 1_500_000:
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            return [(page.extract_text() or "") for page in reader.pages]
        except Exception:
            pass
    try:
        return list(
            _run_pdf_child(data, max_pages=None, per_page=True, timeout_sec=timeout_sec) or []
        )
    except Exception:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        return [(page.extract_text() or "") for page in reader.pages]


def extract_pdf_pages_for_analysis(
    data: bytes,
    *,
    allow_ocr: bool = True,
    ocr_max_pages: int | None = None,
    timeout_sec: float = 90.0,
) -> dict[str, Any]:
    """Split a PDF into 1-indexed page texts for OpenAI dual-pass.

    Does not apply a silent character ceiling. Page/OCR limits are reported in
    ``meta`` so incomplete extraction remains a blocker, never a silent pass.
    Preserves exact 1-indexed page numbering across both text-extracted and
    OCR-extracted (including hybrid) PDFs.
    """
    content_hash = hashlib.sha256(data).hexdigest()
    pages: dict[int, str] = {}
    method = "pdfminer"
    failed_pages: list[int] = []
    ocr_meta: dict[str, Any] = {}
    pdf_page_count: int | None = None
    truncated_pages = False
    pages_ocr_count = 0

    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        pdf_page_count = len(reader.pages)
    except Exception:
        pdf_page_count = None

    form_blob = _pdf_form_fields_blob(data)
    try:
        text = _pdf_text_any_timed(data, max_pages=None, timeout_sec=timeout_sec)
        method = "pdfminer"
    except Exception as exc:
        text = ""
        method = f"extract_error:{type(exc).__name__}"

    # Prefer form-feed page breaks; drop trailing empty artifact produced by
    # pdfminer's trailing '\f' when pdf_page_count matches len(parts) - 1.
    parts = [p for p in (text or "").split("\f")]
    if pdf_page_count and len(parts) == pdf_page_count + 1 and not parts[-1].strip():
        parts = parts[:-1]
    if len(parts) == 1 and pdf_page_count and pdf_page_count > 1:
        # No form feeds — fall back to per-page extract when available.
        try:
            parts = _pdf_pages_timed(data, timeout_sec=timeout_sec) or [text or ""]
            method = "pypdf_pages"
        except Exception:
            parts = [text or ""]

    for i, part in enumerate(parts, start=1):
        cleaned = _clean(part, limit=0)
        # Attach AcroForm selections to page 1 so dual-pass / qualification see them.
        if i == 1 and form_blob and "PDF_FORM_FIELDS" not in cleaned:
            cleaned = _clean(f"{cleaned}\n{form_blob}", limit=0)
        pages[i] = cleaned
        if not cleaned.strip():
            failed_pages.append(i)
    if not pages and form_blob:
        pages[1] = _clean(form_blob, limit=0)

    thin = sum(len(v) for v in pages.values()) < 40
    if thin and allow_ocr:
        try:
            from m3.research.extract_fields import ocr_pdf_bytes

            ocr = ocr_pdf_bytes(
                data,
                max_pages=ocr_max_pages,
                max_chars=None,
                preserve_pages=True,
            )
            ocr_meta = {
                k: ocr.get(k)
                for k in ("pages_ocrd", "method", "reason", "truncated", "page_count")
                if k in (ocr or {})
            }
            if pdf_page_count is None and int(ocr.get("page_count") or 0) > 0:
                pdf_page_count = int(ocr.get("page_count") or 0)
            ocr_pages = ocr.get("pages") if isinstance(ocr.get("pages"), dict) else {}
            if ocr.get("ok") and (ocr_pages or ocr.get("text")):
                if ocr_pages:
                    pages = {int(k): _clean(str(v or ""), limit=0) for k, v in sorted(ocr_pages.items(), key=lambda kv: int(kv[0]))}
                else:
                    ocr_parts = [p for p in str(ocr["text"]).split("\f") if p is not None]
                    if not ocr_parts:
                        ocr_parts = [str(ocr["text"])]
                    pages = {i: _clean(p, limit=0) for i, p in enumerate(ocr_parts, start=1)}
                if form_blob and 1 in pages and "PDF_FORM_FIELDS" not in pages[1]:
                    pages[1] = _clean(f"{pages[1]}\n{form_blob}", limit=0)
                method = "ocr_fallback"
                pages_ocr_count = int(ocr.get("pages_ocrd") or len(pages))
                failed_pages = [i for i, v in pages.items() if not str(v).strip()]
                if ocr.get("truncated") or (pdf_page_count and pages_ocr_count < pdf_page_count):
                    truncated_pages = True
                    for pno in range(1, (pdf_page_count or pages_ocr_count) + 1):
                        if pno not in pages:
                            pages[pno] = ""
                            if pno not in failed_pages:
                                failed_pages.append(pno)
        except Exception as ocr_exc:
            ocr_meta = {"error": type(ocr_exc).__name__}
    elif (not thin) and allow_ocr and failed_pages:
        # Hybrid PDF: some pages had embedded text and some were scanned images.
        # OCR only the blank pages while preserving exact 1-indexed page numbers.
        try:
            from m3.research.extract_fields import ocr_pdf_bytes

            ocr = ocr_pdf_bytes(
                data,
                max_pages=ocr_max_pages,
                max_chars=None,
                page_numbers=list(failed_pages),
                preserve_pages=True,
            )
            ocr_pages = ocr.get("pages") if isinstance(ocr.get("pages"), dict) else {}
            if ocr_pages:
                ocr_meta = {
                    k: ocr.get(k)
                    for k in ("pages_ocrd", "method", "reason", "truncated")
                    if k in (ocr or {})
                }
                recovered = 0
                for pno, txt in ocr_pages.items():
                    cleaned_p = _clean(str(txt or ""), limit=0)
                    if cleaned_p:
                        pages[int(pno)] = cleaned_p
                        recovered += 1
                pages_ocr_count = int(ocr.get("pages_ocrd") or 0)
                if recovered > 0:
                    method = f"{method}+ocr_hybrid"
                failed_pages = [i for i, v in sorted(pages.items()) if not str(v).strip()]
                if ocr.get("truncated"):
                    truncated_pages = True
        except Exception:
            pass

    if pdf_page_count and len(pages) < pdf_page_count:
        truncated_pages = True
        for pno in range(1, pdf_page_count + 1):
            pages.setdefault(pno, "")
            if not str(pages[pno]).strip() and pno not in failed_pages:
                failed_pages.append(pno)

    pages_extracted = sum(1 for v in pages.values() if str(v).strip())
    page_count = pdf_page_count or len(pages)
    if pages_extracted <= 0:
        quality = "failed" if str(method).startswith("extract_error:") else "empty"
    elif truncated_pages:
        quality = "partial"
    elif "hybrid" in str(method):
        quality = "hybrid_ocr_complete"
    elif str(method) == "ocr_fallback":
        quality = "ocr_complete"
    else:
        quality = "complete"

    return {
        "ok": bool(pages_extracted > 0),
        "pages": pages,
        "page_count": page_count,
        "pages_extracted": pages_extracted,
        "pages_failed": sorted(set(failed_pages)),
        "pages_ocr_count": pages_ocr_count,
        "method": method,
        "content_hash": content_hash,
        "extraction_version": EXTRACTION_VERSION,
        "extraction_quality": quality,
        "truncated_pages": truncated_pages,
        "ocr_meta": ocr_meta,
        "char_count": sum(len(v) for v in pages.values()),
    }


def extract_pdf_text(
    data: bytes, *, allow_ocr: bool = True, max_chars: int = 12000
) -> dict[str, Any]:
    """Extract PDF text. ``max_chars`` defaults to 12k for cheap classification;
    dual-pass / package research should pass a much higher limit — shipping and
    award clauses often sit past the first few pages (owner 2026-12-04).

    Extract runs under a hard timeout so one corrupt PDF cannot freeze the
    unattended drain worker.
    """
    try:
        text = _pdf_text_any_timed(data)
        cleaned = _clean(text, limit=max_chars)
        if len(cleaned) >= 40:
            return {"ok": True, "text": cleaned, "format": "pdf", "reason": None, "method": "pdfminer"}
        # OCR fallback for scanned / image PDFs (Build 002H)
        if allow_ocr:
            try:
                from m3.research.extract_fields import ocr_pdf_bytes

                ocr = ocr_pdf_bytes(data, max_pages=5)
                if ocr.get("ok") and ocr.get("text"):
                    return {
                        "ok": True,
                        "text": _clean(str(ocr["text"]), limit=max_chars),
                        "format": "pdf",
                        "reason": None,
                        "method": "ocr_fallback",
                        "ocr_meta": {k: ocr.get(k) for k in ("pages_ocrd", "method")},
                    }
                return {
                    "ok": False,
                    "reason": ocr.get("reason") or "pdf_little_or_no_extractable_text_may_be_scanned",
                    "text": cleaned,
                    "format": "pdf",
                }
            except Exception as ocr_exc:
                return {
                    "ok": False,
                    "reason": f"pdf_thin_ocr_error:{type(ocr_exc).__name__}",
                    "text": cleaned,
                    "format": "pdf",
                }
        return {
            "ok": False,
            "reason": "pdf_little_or_no_extractable_text_may_be_scanned",
            "text": cleaned,
            "format": "pdf",
        }
    except Exception as exc:
        return {"ok": False, "reason": f"pdf_extract_error:{type(exc).__name__}", "text": "", "format": "pdf"}


def extract_docx_text(data: bytes, *, max_chars: int | None = 12000) -> dict[str, Any]:
    """Extract DOCX paragraphs and tables.

    Pass ``max_chars=None`` (or ``0``) for full-document dual-pass analysis so
    no solicitation requirement is silently truncated.
    """
    try:
        import docx  # python-docx

        doc = docx.Document(io.BytesIO(data))
        parts = [p.text for p in doc.paragraphs if p.text]
        for table in doc.tables:
            for row in table.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        limit = 0 if max_chars is None else int(max_chars)
        text = _clean("\n".join(parts), limit=limit)
        return {"ok": bool(text), "text": text, "format": "docx", "reason": None if text else "empty_docx"}
    except Exception as exc:
        return {"ok": False, "reason": f"docx_extract_error:{type(exc).__name__}", "text": "", "format": "docx"}


_QTY_HEADER_RE = re.compile(
    r"(?i)^("
    r"quantity|qty\.?|est\.?\s*qty|estimated\s+(?:quantity|usage|qty|annual\s+usage)|"
    r"annual\s+(?:usage|qty|quantity)|estimated\s+usage|usage|order\s+qty|"
    r"qty\s+required|required\s+qty|no\.?\s*of\s*units|units?"
    r")$"
)
_ITEM_HEADER_RE = re.compile(
    r"(?i)^(item\s+description|description|item|product|commodity|grade/?type|grade|type)$"
)
_UOM_HEADER_RE = re.compile(r"(?i)^(uom|u/?m|unit(?:\s+of\s+measure)?|units?)$")


def _xlsx_map_headers(lower_cells: list[str]) -> dict[str, int]:
    header_idx: dict[str, int] = {}
    for j, h in enumerate(lower_cells):
        h = (h or "").strip()
        if not h:
            continue
        if _QTY_HEADER_RE.match(h) and "quantity" not in header_idx:
            header_idx["quantity"] = j
        elif _ITEM_HEADER_RE.match(h) and "item" not in header_idx:
            header_idx["item"] = j
        elif _UOM_HEADER_RE.match(h) and "uom" not in header_idx:
            header_idx["uom"] = j
        elif re.match(r"(?i)^bag\s*weight$", h) and "bag_weight" not in header_idx:
            header_idx["bag_weight"] = j
        elif h in {"#", "item #", "line", "line #", "line no", "line no.", "line number"}:
            header_idx.setdefault("line", j)
    return header_idx


def _cell_bag_weight(cells: list[Any], header_idx: dict[str, int]) -> float | None:
    if "bag_weight" not in header_idx or header_idx["bag_weight"] >= len(cells):
        return None
    raw = cells[header_idx["bag_weight"]]
    if raw is None or str(raw).strip() == "":
        return None
    try:
        val = float(str(raw).strip().replace(",", ""))
    except ValueError:
        return None
    return val if val > 0 else None


def _schedule_row(
    *,
    quantity: float,
    uom: str,
    item: str,
    sheet: str,
    bag_weight: float | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {"quantity": quantity, "uom": uom, "item": item, "sheet": sheet}
    if bag_weight is not None:
        row["bag_weight"] = bag_weight
    return row


def extract_xls_text(
    data: bytes,
    *,
    max_chars: int | None = 40000,
    max_rows_per_sheet: int | None = 400,
    max_sheets: int | None = 8,
) -> dict[str, Any]:
    """Extract legacy .xls cell text via xlrd. Never utf-8-decode OLE bytes."""
    try:
        import xlrd
    except ImportError:
        return {
            "ok": False,
            "reason": "xls_needs_xlrd",
            "text": "",
            "format": "xls",
        }
    try:
        book = xlrd.open_workbook(file_contents=data)
        parts: list[str] = []
        sheet_pages: dict[int, str] = {}
        qty_lines: list[str] = []
        schedule_rows: list[dict[str, Any]] = []
        sheets = book.sheets() if max_sheets is None else book.sheets()[:max_sheets]
        for s_idx, sheet in enumerate(sheets, start=1):
            sheet_parts: list[str] = [f"[worksheet:{sheet.name}]"]
            parts.append(f"[worksheet:{sheet.name}]")
            header_idx: dict[str, int] = {}
            nrows = int(sheet.nrows) if max_rows_per_sheet is None else min(int(sheet.nrows), int(max_rows_per_sheet))
            for r in range(nrows):
                cells: list[Any] = []
                for c in range(int(sheet.ncols)):
                    val = sheet.cell_value(r, c)
                    if val is None or val == "":
                        cells.append(None)
                    else:
                        cells.append(val)
                nonempty = [str(c) for c in cells if c is not None and str(c).strip()]
                if not nonempty:
                    continue
                lower_cells = [str(c or "").strip().lower() for c in cells]
                if not header_idx:
                    mapped = _xlsx_map_headers(lower_cells)
                    if "quantity" in mapped or any(
                        h in lower_cells
                        for h in (
                            "item description",
                            "item",
                            "bid/no bid decision",
                            "grade/type",
                            "facility name & address",
                        )
                    ):
                        header_idx = mapped
                row_line = " | ".join(nonempty)
                parts.append(row_line)
                sheet_parts.append(row_line)
                if "quantity" in header_idx:
                    qcell = cells[header_idx["quantity"]] if header_idx["quantity"] < len(cells) else None
                    if qcell is not None and re.search(r"^\s*[\d,]+(?:\.\d+)?\s*$", str(qcell)):
                        item = ""
                        if "item" in header_idx and header_idx["item"] < len(cells) and cells[header_idx["item"]]:
                            item = str(cells[header_idx["item"]]).strip()[:80]
                        uom = "EA"
                        if "uom" in header_idx and header_idx["uom"] < len(cells) and cells[header_idx["uom"]]:
                            uom = str(cells[header_idx["uom"]]).strip() or "EA"
                        qnum = str(qcell).strip().replace(",", "")
                        bag_w = _cell_bag_weight(cells, header_idx)
                        qty_lines.append(
                            f"Quantity: {qnum} {uom}"
                            + (f" bag_weight:{bag_w:g}" if bag_w else "")
                            + (f" line_item:{item}" if item else "")
                        )
                        try:
                            qf = float(qnum)
                        except ValueError:
                            qf = None
                        if qf is not None and qf > 0:
                            schedule_rows.append(
                                _schedule_row(
                                    quantity=qf,
                                    uom=uom,
                                    item=item,
                                    sheet=sheet.name,
                                    bag_weight=bag_w,
                                )
                            )
            sheet_text = "\n".join(sheet_parts).replace("\x00", "")
            sheet_text = "".join(ch for ch in sheet_text if ch in "\n\t" or ord(ch) >= 32).strip()
            if sheet_text:
                sheet_pages[s_idx] = sheet_text
        schedule_summary = summarize_schedule_quantities(schedule_rows)
        if qty_lines:
            seen: set[str] = set()
            uniq: list[str] = []
            for q in qty_lines[:120]:
                if q not in seen:
                    seen.add(q)
                    uniq.append(q)
            summary_lines = []
            if schedule_summary.get("title_quantity"):
                summary_lines.append(f"SCHEDULE_TOTAL_QUANTITY: {schedule_summary['title_quantity']}")
            if schedule_summary.get("line_count"):
                summary_lines.append(f"SCHEDULE_LINE_COUNT: {schedule_summary['line_count']}")
            parts = ["[extracted_quantity_lines]", *summary_lines, *uniq, *parts]
        raw = "\n".join(parts)
        text = (raw or "").replace("\x00", "")
        text = "".join(ch for ch in text if ch in "\n\t" or ord(ch) >= 32)
        if max_chars is not None and max_chars > 0 and len(text) > max_chars:
            text = text[:max_chars]
        return {
            "ok": bool(text),
            "text": text,
            "pages": sheet_pages or ({1: text} if text else {}),
            "format": "xls",
            "reason": None if text else "empty_xls",
            "quantity_lines": qty_lines[:80] if qty_lines else [],
            "schedule_rows": schedule_rows[:200],
            "schedule_summary": schedule_summary,
        }
    except Exception as exc:
        return {
            "ok": False,
            "reason": f"xls_extract_error:{type(exc).__name__}",
            "text": "",
            "format": "xls",
        }


def extract_xlsx_text(
    data: bytes,
    *,
    max_chars: int | None = 40000,
    max_rows_per_sheet: int | None = 400,
    max_sheets: int | None = 8,
) -> dict[str, Any]:
    """Extract spreadsheet text preserving sheet/row structure for quantity schedules.

    Also emits affirmative Quantity: N lines when a Quantity / Estimated Usage
    column (with optional UoM) is present in pricing / bid-response sheets.
    Pass ``max_chars=None, max_rows_per_sheet=None, max_sheets=None`` for
    untruncated full-document dual-pass analysis.
    """
    # Legacy BIFF .xls must not go through openpyxl / utf-8 decode.
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return extract_xls_text(
            data,
            max_chars=max_chars,
            max_rows_per_sheet=max_rows_per_sheet,
            max_sheets=max_sheets,
        )
    try:
        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        parts: list[str] = []
        sheet_pages: dict[int, str] = {}
        qty_lines: list[str] = []
        schedule_rows: list[dict[str, Any]] = []
        sheets = wb.worksheets if max_sheets is None else wb.worksheets[:max_sheets]
        for s_idx, ws in enumerate(sheets, start=1):
            sheet_parts: list[str] = [f"[worksheet:{ws.title}]"]
            parts.append(f"[worksheet:{ws.title}]")
            header_idx: dict[str, int] = {}
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if max_rows_per_sheet is not None and i > int(max_rows_per_sheet):
                    break
                cells = list(row)
                nonempty = [str(c) for c in cells if c is not None and str(c).strip()]
                if not nonempty:
                    continue
                lower_cells = [str(c or "").strip().lower() for c in cells]
                # Header detection — Quantity OR Estimated Usage / Annual Usage, etc.
                if not header_idx:
                    mapped = _xlsx_map_headers(lower_cells)
                    if "quantity" in mapped or any(
                        h in lower_cells
                        for h in (
                            "item description",
                            "item",
                            "bid/no bid decision",
                            "grade/type",
                            "facility name & address",
                        )
                    ):
                        header_idx = mapped
                line = " | ".join(nonempty)
                parts.append(line)
                sheet_parts.append(line)
                # Explicit Quantity / Estimated Usage column
                if "quantity" in header_idx:
                    qcell = cells[header_idx["quantity"]] if header_idx["quantity"] < len(cells) else None
                    if qcell is not None and re.search(r"^\s*[\d,]+(?:\.\d+)?\s*$", str(qcell)):
                        item = ""
                        if "item" in header_idx and header_idx["item"] < len(cells) and cells[header_idx["item"]]:
                            item = str(cells[header_idx["item"]]).strip()[:80]
                        uom = "EA"
                        if "uom" in header_idx and header_idx["uom"] < len(cells) and cells[header_idx["uom"]]:
                            uom = str(cells[header_idx["uom"]]).strip() or "EA"
                        qnum = str(qcell).strip().replace(",", "")
                        bag_w = _cell_bag_weight(cells, header_idx)
                        qty_lines.append(
                            f"Quantity: {qnum} {uom}"
                            + (f" bag_weight:{bag_w:g}" if bag_w else "")
                            + (f" line_item:{item}" if item else "")
                        )
                        try:
                            qf = float(qnum)
                        except ValueError:
                            qf = None
                        if qf is not None and qf > 0:
                            schedule_rows.append(
                                _schedule_row(
                                    quantity=qf,
                                    uom=uom,
                                    item=item,
                                    sheet=ws.title,
                                    bag_weight=bag_w,
                                )
                            )
                # Pricing sheets often encode ordered counts as trailing (N) in item text
                for cell in nonempty:
                    m = re.search(
                        r"(?i)^(.{8,120}?)\((\d{1,5})\)\s*$",
                        cell.strip(),
                    )
                    if m and not re.search(r"(?i)\b(lb|lbs|inch|inches|mm|cm|volt|amp|watt|year|gvwr)\b", m.group(1)):
                        # e.g. "Nike Practice Soccer Balls Size: 5 (30)"
                        qty_lines.append(
                            f"Quantity: {m.group(2)} EA line_item:{m.group(1).strip()[:80]}"
                        )
                        schedule_rows.append(
                            _schedule_row(
                                quantity=float(m.group(2)),
                                uom="EA",
                                item=m.group(1).strip()[:80],
                                sheet=ws.title,
                            )
                        )
            sheet_text = "\n".join(sheet_parts).replace("\x00", "")
            sheet_text = "".join(ch for ch in sheet_text if ch in "\n\t" or ord(ch) >= 32).strip()
            if sheet_text:
                sheet_pages[s_idx] = sheet_text
        schedule_summary = summarize_schedule_quantities(schedule_rows)
        if qty_lines:
            # Deduplicate while preserving order
            seen: set[str] = set()
            uniq: list[str] = []
            for q in qty_lines[:120]:
                if q not in seen:
                    seen.add(q)
                    uniq.append(q)
            summary_lines = []
            if schedule_summary.get("title_quantity"):
                summary_lines.append(f"SCHEDULE_TOTAL_QUANTITY: {schedule_summary['title_quantity']}")
            if schedule_summary.get("line_count"):
                summary_lines.append(f"SCHEDULE_LINE_COUNT: {schedule_summary['line_count']}")
            # Prepend quantity lines so _clean truncation cannot drop them
            parts = ["[extracted_quantity_lines]", *summary_lines, *uniq, *parts]
        # Keep newlines in quantity block — use a higher limit and preserve structure.
        raw = "\n".join(parts)
        text = (raw or "").replace("\x00", "")
        text = "".join(ch for ch in text if ch in "\n\t" or ord(ch) >= 32)
        if max_chars is not None and max_chars > 0 and len(text) > max_chars:
            text = text[:max_chars]
        return {
            "ok": bool(text),
            "text": text,
            "pages": sheet_pages or ({1: text} if text else {}),
            "format": "xlsx",
            "reason": None if text else "empty_xlsx",
            "quantity_lines": qty_lines[:80] if qty_lines else [],
            "schedule_rows": schedule_rows[:200],
            "schedule_summary": schedule_summary,
        }
    except Exception as exc:
        return {"ok": False, "reason": f"xlsx_extract_error:{type(exc).__name__}", "text": "", "format": "xlsx"}


def _detect_blob_kind_for_cache(filename: str, data: bytes) -> str:
    low = (filename or "").lower()
    if data[:4] == b"%PDF" or low.endswith(".pdf"):
        return "pdf"
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        if low.endswith(".xls"):
            return "xls"
        return "ole_binary"
    if data[:2] == b"PK":
        if low.endswith(".xlsx") or b"xl/workbook.xml" in data[:8192]:
            return "xlsx"
        if low.endswith(".docx") or b"word/document.xml" in data[:8192]:
            return "docx"
        if low.endswith(".zip"):
            return "zip"
    if low.endswith(".xlsx"):
        return "xlsx"
    if low.endswith(".xls"):
        return "xls"
    if low.endswith(".docx"):
        return "docx"
    if low.endswith((".txt", ".csv", ".tsv")):
        return "text"
    if low.endswith((".html", ".htm")):
        return "html"
    return "unknown"


def extract_document_pages_cached(
    data: bytes,
    *,
    filename: str = "",
    blob_kind: str | None = None,
    allow_ocr: bool = True,
    ocr_max_pages: int | None = None,
    timeout_sec: float = 90.0,
    force_refresh: bool = False,
    version: str | None = None,
) -> dict[str, Any]:
    """Extract full 1-indexed pages with persistent content-hash + version cache.

    - Keyed by SHA-256 of actual document bytes and ``version`` so any change to
      document content or extraction logic automatically invalidates stale cache.
    - Preserves original bytes untouched, exact 1-indexed page numbers, OCR
      metadata, and extraction quality.
    - Applies NO silent character ceiling on PDF/DOCX/XLSX/XLS text.
    """
    ver = str(version or EXTRACTION_VERSION)
    content_hash = hashlib.sha256(data).hexdigest()
    if not force_refresh:
        cached = load_extracted_document_cache(content_hash, version=ver)
        if cached is not None:
            return cached

    kind = (blob_kind or "").strip().lower()
    if not kind or kind == "unknown":
        kind = _detect_blob_kind_for_cache(filename, data)

    result: dict[str, Any]
    if kind == "pdf" or data[:4] == b"%PDF":
        result = extract_pdf_pages_for_analysis(
            data,
            allow_ocr=allow_ocr,
            ocr_max_pages=ocr_max_pages,
            timeout_sec=timeout_sec,
        )
        result["blob_kind"] = "pdf"
    elif kind in {"xlsx", "xls"}:
        res = extract_xlsx_text(
            data,
            max_chars=None,
            max_rows_per_sheet=None,
            max_sheets=None,
        )
        pages_dict = res.get("pages") if isinstance(res.get("pages"), dict) else {}
        if not pages_dict and str(res.get("text") or "").strip():
            pages_dict = {1: str(res.get("text") or "")}
        pages = {int(k): str(v or "") for k, v in sorted(pages_dict.items(), key=lambda kv: int(kv[0]))}
        pages_ext = sum(1 for v in pages.values() if str(v).strip())
        result = {
            "ok": bool(res.get("ok") and pages_ext > 0),
            "pages": pages,
            "page_count": len(pages),
            "pages_extracted": pages_ext,
            "pages_failed": [k for k, v in pages.items() if not str(v).strip()],
            "pages_ocr_count": 0,
            "method": str(res.get("format") or kind),
            "content_hash": content_hash,
            "extraction_version": version,
            "extraction_quality": "complete" if pages_ext > 0 else "empty",
            "truncated_pages": False,
            "ocr_meta": {},
            "char_count": sum(len(v) for v in pages.values()),
            "blob_kind": str(res.get("format") or kind),
            "reason": res.get("reason"),
        }
    elif kind == "docx":
        res = extract_docx_text(data, max_chars=None)
        txt = str(res.get("text") or "").strip()
        pages = {1: txt} if txt else {}
        result = {
            "ok": bool(res.get("ok") and txt),
            "pages": pages,
            "page_count": 1 if txt else 0,
            "pages_extracted": 1 if txt else 0,
            "pages_failed": [] if txt else [1],
            "pages_ocr_count": 0,
            "method": "docx",
            "content_hash": content_hash,
            "extraction_version": version,
            "extraction_quality": "complete" if txt else "empty",
            "truncated_pages": False,
            "ocr_meta": {},
            "char_count": len(txt),
            "blob_kind": "docx",
            "reason": res.get("reason"),
        }
    elif kind in {"text", "html"}:
        decoded = data.decode("utf-8", errors="replace")
        txt = extract_html_text(decoded) if kind == "html" else _clean(decoded, limit=0)
        pages = {1: txt} if txt else {}
        result = {
            "ok": bool(txt),
            "pages": pages,
            "page_count": 1 if txt else 0,
            "pages_extracted": 1 if txt else 0,
            "pages_failed": [] if txt else [1],
            "pages_ocr_count": 0,
            "method": kind,
            "content_hash": content_hash,
            "extraction_version": version,
            "extraction_quality": "complete" if txt else "empty",
            "truncated_pages": False,
            "ocr_meta": {},
            "char_count": len(txt),
            "blob_kind": kind,
            "reason": None if txt else f"empty_{kind}",
        }
    else:
        result = {
            "ok": False,
            "pages": {},
            "page_count": 0,
            "pages_extracted": 0,
            "pages_failed": [],
            "pages_ocr_count": 0,
            "method": f"unsupported:{kind}",
            "content_hash": content_hash,
            "extraction_version": version,
            "extraction_quality": "failed",
            "truncated_pages": False,
            "ocr_meta": {},
            "char_count": 0,
            "blob_kind": kind,
            "reason": f"unsupported_format:{kind}",
        }

    result["content_hash"] = content_hash
    result["extraction_version"] = ver
    result["cache_hit"] = False
    result["extracted_at"] = _utc_now_iso()
    if result.get("ok") and not _is_transient_extraction_failure(result):
        save_extracted_document_cache(content_hash, result, version=ver)
    return result


_UOM_WORDS = {
    "BG": "bags",
    "BAG": "bags",
    "BAGS": "bags",
    "CS": "cases",
    "CASE": "cases",
    "CASES": "cases",
    "EA": "each",
    "EACH": "each",
    "RL": "rolls",
    "RLS": "rolls",
    "BX": "boxes",
    "BOX": "boxes",
    "KIT": "kits",
    "KITS": "kits",
    "TH": "each",
    "FT": "ft",
    "GAL": "gallons",
    "GALLON": "gallons",
    "LB": "lb",
    "LBS": "lb",
}


def _format_count(total: float) -> str:
    if float(total).is_integer():
        return f"{int(total):,}"
    return f"{total:g}"


def _human_uom_phrase(uom: str, *, bag_weight: float | None = None) -> str:
    code = str(uom or "").strip()
    word = _UOM_WORDS.get(code.upper()) or code
    if word == "bags" and bag_weight is not None and bag_weight > 0:
        w = int(bag_weight) if float(bag_weight).is_integer() else bag_weight
        return f"{w}lb bags"
    return word


def summarize_schedule_quantities(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Collapse schedule rows into a title-friendly quantity string."""
    if not rows:
        return {}
    by_uom: dict[str, float] = {}
    bag_weights: dict[str, set[float]] = {}
    for r in rows:
        uom = str(r.get("uom") or "EA").strip() or "EA"
        try:
            q = float(r.get("quantity") or 0)
        except (TypeError, ValueError):
            continue
        if q <= 0:
            continue
        by_uom[uom] = by_uom.get(uom, 0.0) + q
        bw = r.get("bag_weight")
        if bw is not None:
            try:
                bag_weights.setdefault(uom, set()).add(float(bw))
            except (TypeError, ValueError):
                pass
    if not by_uom:
        return {"line_count": len(rows)}
    code_parts: list[str] = []
    human_parts: list[str] = []
    uniform_bag: float | None = None
    for uom, total in by_uom.items():
        code_parts.append(f"{_format_count(total)} {uom}")
        weights = bag_weights.get(uom) or set()
        bw = next(iter(weights)) if len(weights) == 1 else None
        if bw is not None and str(uom).upper() in {"BG", "BAG", "BAGS"}:
            uniform_bag = bw
        human_parts.append(
            f"{_format_count(total)} {_human_uom_phrase(uom, bag_weight=bw)}"
        )
    code_qty = " + ".join(code_parts)
    # Prefer human wording when we can say "9,062 40lb bags" (single bag UoM).
    if len(by_uom) == 1:
        only_uom = next(iter(by_uom))
        if str(only_uom).upper() in {"BG", "BAG", "BAGS"}:
            title_qty = human_parts[0]
        elif human_parts[0].lower() != code_qty.lower():
            title_qty = human_parts[0]
        else:
            title_qty = code_qty
    else:
        title_qty = code_qty
    return {
        "line_count": len(rows),
        "totals_by_uom": {k: (int(v) if float(v).is_integer() else v) for k, v in by_uom.items()},
        "title_quantity": title_qty,
        "title_quantity_code": code_qty,
        "bag_weight_lb": (
            int(uniform_bag) if uniform_bag is not None and float(uniform_bag).is_integer() else uniform_bag
        ),
        "is_multi_line": len(rows) >= 2,
    }


_USELESS_AI_QTY = re.compile(
    r"(?i)^("
    r"unknown|n/?a|none|null|tbd|not\s+specified\.?|see\s+(?:bid|docs?|attachment|schedule)|"
    r"approximate(?:\s+and\s+not\s+guaranteed)?.*|"
    r"various\s+quantit(?:y|ies).*|"
    r"not\s+explicitly\s+mentioned\.?"
    r")\s*$"
)


def quantity_is_unspecified(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, (list, dict)) and not value:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) <= 0
    text = str(value).strip()
    if not text:
        return True
    return bool(_USELESS_AI_QTY.match(text))


def merge_schedule_summaries(summaries: list[dict[str, Any]]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for s in summaries:
        if not s:
            continue
        totals = s.get("totals_by_uom") or {}
        bag_w = s.get("bag_weight_lb")
        if isinstance(totals, dict) and totals:
            for uom, total in totals.items():
                try:
                    q = float(total)
                except (TypeError, ValueError):
                    continue
                if q > 0:
                    row: dict[str, Any] = {"quantity": q, "uom": uom}
                    if bag_w is not None and str(uom).upper() in {"BG", "BAG", "BAGS"}:
                        try:
                            row["bag_weight"] = float(bag_w)
                        except (TypeError, ValueError):
                            pass
                    rows.append(row)
            continue
        title_q = str(s.get("title_quantity") or "").strip()
        if title_q:
            # "9,062 40lb bags" or "9,062 BG"
            m_bag = re.match(
                r"^\s*([\d,]+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)lb\s+bags?\s*$",
                title_q,
                flags=re.IGNORECASE,
            )
            if m_bag:
                rows.append(
                    {
                        "quantity": float(m_bag.group(1).replace(",", "")),
                        "uom": "BG",
                        "bag_weight": float(m_bag.group(2)),
                    }
                )
                continue
            for part in re.split(r"\s*\+\s*", title_q):
                m = re.match(r"^\s*([\d,]+(?:\.\d+)?)\s+(\S+)\s*$", part)
                if m:
                    rows.append(
                        {
                            "quantity": float(m.group(1).replace(",", "")),
                            "uom": m.group(2),
                        }
                    )
    return summarize_schedule_quantities(rows)


def schedule_quantity_from_paths(paths: list[Any]) -> dict[str, Any]:
    """Deterministic quantity from local bid sheets (xlsx/xls). No OpenAI."""
    from pathlib import Path

    summaries: list[dict[str, Any]] = []
    all_lines: list[str] = []
    for raw in paths:
        path = Path(raw)
        if not path.is_file():
            continue
        low = path.name.lower()
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if low.endswith((".xlsx", ".xlsm")) or (data[:2] == b"PK" and low.endswith((".xlsx", ".xlsm"))):
            ex = extract_xlsx_text(data)
        elif low.endswith(".xls") or data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
            ex = extract_xls_text(data)
        else:
            continue
        if ex.get("schedule_summary"):
            summaries.append(ex["schedule_summary"])
        for line in ex.get("quantity_lines") or []:
            if line not in all_lines:
                all_lines.append(line)
    # Prefer the richest single sheet (bag weight / most lines) when one already has it.
    best = None
    if summaries:
        best = max(
            summaries,
            key=lambda s: (
                1 if s.get("bag_weight_lb") else 0,
                s.get("line_count") or 0,
                1 if s.get("title_quantity") else 0,
            ),
        )
    summary = merge_schedule_summaries(summaries)
    if best and best.get("title_quantity"):
        # Keep human phrase from the best sheet when merge would strip bag weight wording.
        if best.get("bag_weight_lb") and "lb bag" in str(best.get("title_quantity") or "").lower():
            summary = {**summary, **{k: best[k] for k in best if k in {
                "title_quantity", "title_quantity_code", "bag_weight_lb", "line_count", "totals_by_uom", "is_multi_line"
            }}}
    if summary:
        summary = {**summary, "quantity_lines": all_lines[:80], "source": "bid_sheet_schedule"}
    return summary


def prefer_schedule_quantity(ai_quantity: Any, schedule: dict[str, Any] | None) -> Any:
    """Hard rule: bid-sheet schedule wins over AI 'Not specified' / empty."""
    title_q = str((schedule or {}).get("title_quantity") or "").strip()
    if not title_q:
        return ai_quantity
    if quantity_is_unspecified(ai_quantity):
        return title_q
    # Prefer schedule total when AI only echoed a vague estimate phrase.
    ai_text = str(ai_quantity).strip()
    if re.search(r"(?i)\b(not\s+specified|see\s+attachment|various)\b", ai_text):
        return title_q
    return ai_quantity


def extract_csv_or_txt(data: bytes) -> dict[str, Any]:
    try:
        text = data.decode("utf-8", errors="replace")
    except Exception:
        text = data.decode("latin-1", errors="replace")
    cleaned = _clean(text)
    return {"ok": bool(cleaned), "text": cleaned, "format": "text", "reason": None if cleaned else "empty_text"}


def sniff_container_format(data: bytes) -> str | None:
    """Detect pdf/docx/xlsx/zip from bytes when URL/extension/content-type are missing or .bin."""
    if not data:
        return None
    if data.startswith(b"%PDF"):
        return "pdf"
    if data.startswith(b"PK"):
        try:
            import zipfile

            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = zf.namelist()
            lower = [n.lower() for n in names]
            if any(n.startswith("word/") for n in lower) or "word/document.xml" in lower:
                return "docx"
            if any(n.startswith("xl/") for n in lower) or "xl/workbook.xml" in lower:
                return "xlsx"
            if any(n.startswith("ppt/") for n in lower):
                return "pptx"
            return "zip"
        except Exception:
            return "zip"
    # Legacy OLE compound (.doc / .xls) — no text extractor wired yet
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        return "ole"
    return None


def guess_format(url: str, content_type: str = "", magic: bytes = b"") -> str:
    path = urlparse(url or "").path.lower()
    ct = (content_type or "").lower()
    if path.endswith(".pdf") or "pdf" in ct or magic.startswith(b"%PDF"):
        return "pdf"
    if path.endswith(".docx") or "wordprocessingml" in ct:
        return "docx"
    if path.endswith((".xlsx", ".xls")) or "spreadsheetml" in ct or "excel" in ct:
        return "xlsx"
    if path.endswith((".csv", ".txt")) or "text/csv" in ct or "text/plain" in ct:
        return "text"
    if "html" in ct or path.endswith((".html", ".htm")) or (magic[:1] == b"<" or b"<html" in magic[:200].lower()):
        return "html"
    # SAM / portal downloads often land as .bin with a correct body — sniff when we have enough bytes.
    if magic:
        sniffed = sniff_container_format(magic) if len(magic) >= 128 else (
            "pdf" if magic.startswith(b"%PDF") else None
        )
        if sniffed and sniffed not in {"ole", "pptx"}:
            return sniffed
        if sniffed == "zip" and len(magic) < 128:
            # Short PK prefix alone is ambiguous; caller should re-sniff full bytes.
            pass
    return "unknown"


def fetch_and_extract(url: str, *, timeout: float = 18.0) -> dict[str, Any]:
    """Fetch a URL and extract classification-relevant text. Never claims success on failure."""
    if not url or not str(url).startswith("http"):
        return {"ok": False, "reason": "missing_or_invalid_url", "text": "", "url": url}
    # Skip raw Socrata JSON endpoints as "documents"
    if ".json" in url.split("?")[0].lower() and "resource/" in url:
        return {"ok": False, "reason": "socrata_json_not_document", "text": "", "url": url}
    cache_key = "doc_extract:" + hashlib.sha256(url.encode()).hexdigest()[:24]
    try:
        # Binary-capable fetch via http_util text path may mangle PDFs — use urllib for bytes
        import urllib.request

        from m3.config import get_settings

        req = urllib.request.Request(
            url,
            headers={"User-Agent": "M3SupplyResearch/2.0 (+classification-evidence)"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=timeout or get_settings().research_timeout_seconds) as resp:
            status = getattr(resp, "status", 200) or 200
            ctype = resp.headers.get("Content-Type", "")
            data = resp.read(8_000_000)
            final = resp.geturl()
        if status >= 400:
            return {"ok": False, "reason": f"http_status_{status}", "text": "", "url": final, "cache_key": cache_key}
        fmt = guess_format(final, ctype, data[:32])
        if fmt == "pdf":
            out = extract_pdf_text(data)
        elif fmt == "docx":
            out = extract_docx_text(data)
        elif fmt == "xlsx":
            out = extract_xlsx_text(data)
        elif fmt == "text":
            out = extract_csv_or_txt(data)
        elif fmt == "html":
            text = extract_html_text(data.decode("utf-8", errors="replace"))
            out = {
                "ok": len(text) >= 40,
                "text": text,
                "format": "html",
                "reason": None if len(text) >= 40 else "html_too_thin",
            }
        else:
            # Try HTML then text
            try:
                text = extract_html_text(data.decode("utf-8", errors="replace"))
                if len(text) >= 40:
                    out = {"ok": True, "text": text, "format": "html", "reason": None}
                else:
                    out = extract_csv_or_txt(data)
            except Exception:
                out = {"ok": False, "reason": "unsupported_or_binary", "text": "", "format": fmt}
        out["url"] = final
        out["cache_key"] = cache_key
        out["content_type"] = ctype
        return out
    except Exception as exc:
        # Fallback to text fetch for HTML pages
        try:
            status, final, html = fetch_text(url, timeout=timeout)
            if status < 400 and html:
                text = extract_html_text(html)
                return {
                    "ok": len(text) >= 40,
                    "text": text,
                    "format": "html",
                    "url": final,
                    "cache_key": cache_key,
                    "reason": None if len(text) >= 40 else "html_too_thin",
                }
        except Exception:
            pass
        return {
            "ok": False,
            "reason": f"fetch_error:{type(exc).__name__}",
            "text": "",
            "url": url,
            "cache_key": cache_key,
        }


def find_attachment_urls(html: str, base_url: str) -> list[str]:
    """Pull likely solicitation attachment links from a detail HTML page."""
    from urllib.parse import urljoin

    hrefs = re.findall(r'href=["\']([^"\']+)["\']', html or "", flags=re.I)
    out: list[str] = []
    seen: set[str] = set()
    for h in hrefs:
        abs_u = urljoin(base_url, h)
        low = abs_u.lower()
        if any(low.split("?")[0].endswith(ext) for ext in (".pdf", ".docx", ".xlsx", ".xls", ".csv", ".txt", ".doc")):
            if abs_u not in seen:
                seen.add(abs_u)
                out.append(abs_u)
        elif re.search(r"(?i)(attachment|document|download|solicitation|specification|addendum)", low):
            if abs_u not in seen and abs_u.startswith("http"):
                seen.add(abs_u)
                out.append(abs_u)
    return out[:12]
