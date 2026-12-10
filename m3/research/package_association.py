"""Associate solicitation freeze rows with stored document packages (Build 002Q).

Root cause of prior zero package recovery:
- Most product rows already share external_key with packages; association worked.
- Stored excerpts were often portal chrome / stubs (e.g. Mesa employee portal HTML),
  so quantity extraction returned nothing — not a missing key join.
- A minority used alternate keys (Georgia gt:ga:… vs hash, SF missing packages,
  truncated query strings) and need SN / normalized-URL / opportunity-id joins.

Does not download. Recovers evidence only from existing DB rows + local blobs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


from m3.models import SolicitationPackage
from m3.research.documents import extract_pdf_text
from m3.research.reprocess import collect_package_text

_ID_QUERY_KEYS = (
    "id",
    "number",
    "folder",
    "folder_name",
    "bid",
    "bidid",
    "doc",
    "docid",
    "event",
    "esource",
    "esourcenumber",
    "solicitation",
    "opportunity",
    "year",
    "sid",
)


def _is_junk_text(text: str) -> bool:
    from m3.research.document_quality import is_junk_package_excerpt

    return is_junk_package_excerpt(text)


def _hint_quantity_fields(pkg: SolicitationPackage) -> dict[str, Any]:
    hint = pkg.classification_hint or {}
    detail = pkg.detail_fields or {}
    qty = hint.get("quantity") or detail.get("extracted_quantity")
    if qty in (None, "", "unknown"):
        pipe = hint.get("procurement_pipeline") or {}
        qty = pipe.get("quantity")
    if qty in (None, "", "unknown"):
        return {}
    out: dict[str, Any] = {
        "quantity": qty,
        "quantity_kind": hint.get("quantity_kind")
        or detail.get("extracted_quantity_kind")
        or "fixed",
        "quantity_semantic": hint.get("quantity_semantic")
        or (hint.get("procurement_pipeline") or {}).get("quantity_semantic")
        or "ORDERED_QUANTITY",
        "quantity_evidence": list(
            hint.get("quantity_evidence")
            or detail.get("extracted_quantity_evidence")
            or (hint.get("procurement_pipeline") or {}).get("quantity_evidence")
            or []
        )[:8]
        + ["recovered_from_package_classification_hint"],
    }
    return out


def recover_text_from_package(pkg: SolicitationPackage, *, max_chars: int = 80_000) -> dict[str, Any]:
    """Prefer stored excerpts; re-read local PDF blobs when excerpts are junk/thin."""
    excerpt = collect_package_text(pkg, max_chars=max_chars)
    source = "package_excerpt"
    text = excerpt
    if _is_junk_text(excerpt):
        parts: list[str] = []
        for doc in pkg.documents or []:
            path = doc.storage_path
            if not path:
                continue
            p = Path(path)
            if not p.exists():
                continue
            try:
                data = p.read_bytes()
            except OSError:
                continue
            if not data.startswith(b"%PDF"):
                # HTML blob — skip chrome; keep only if longer unique body later
                continue
            extracted = extract_pdf_text(data, allow_ocr=False)
            if extracted.get("ok") and extracted.get("text"):
                parts.append(str(extracted["text"]))
            if sum(len(x) for x in parts) >= max_chars:
                break
        if parts:
            text = "\n\n".join(parts)[:max_chars]
            source = "reextracted_pdf_blob"
        else:
            source = "junk_or_thin_excerpt_no_pdf"
    return {
        "text": text or "",
        "text_source": source,
        "document_text_len": len((text or "").strip()),
        "junk_excerpt": _is_junk_text(excerpt),
        "package_status": pkg.package_status,
        "downloaded_count": pkg.downloaded_count or 0,
        "external_key": pkg.external_key,
        "solicitation_number": pkg.solicitation_number,
        "official_url": pkg.authoritative_url,
        "title": pkg.title,
        "source_key": pkg.source_key,
        **_hint_quantity_fields(pkg),
    }


