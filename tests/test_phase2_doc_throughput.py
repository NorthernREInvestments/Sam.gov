"""Phase 2 regression suite — Document Processing & Research Throughput.

Covers every required Phase 2 scenario with deterministic fixtures and mocked
paid calls (zero live OpenAI / SAM network calls):
  1. Small packages (<40 pages)
  2. Packages exceeding 40, 100, and 500 pages
  3. Packages exceeding 1,000 pages
  4. Scanned documents requiring OCR (multi-page preservation & hybrid PDFs)
  5. Multiple attachments and amendments (provenance + per-doc coverage)
  6. Missing or incomplete documents (hard-blocked; never false-complete)
  7. Conflicting requirements across segments and amendments
  8. Persistent extracted-text caching & invalidation on content/version change
  9. Interrupted analysis, API error guard, and restart recovery (zero data loss)
 10. Daily budget exhaustion ($1.50/$2.00/$60) and next-day resumption
 11. Concurrent worker claims (cross-process atomic lease & stale-lease recovery)
 12. Fair scheduling, timeout separation, evidence-backed completion & duplicate-call prevention
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from m3.config import Settings, get_settings
from m3.research import auto_pipeline as ap
from m3.research import document_coverage as dc
from m3.research import documents as docs_mod
from m3.research import drain_watchdog as dw
from m3.research import dual_pass_analysis as dpa
from m3.research import extract_fields as ef


# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated_data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point M3 data_root() at an isolated temp directory for caches, ledgers, and leases."""
    monkeypatch.setattr(Settings, "data_root", lambda self: tmp_path)
    get_settings.cache_clear()
    return tmp_path


def _make_pages(n: int, *, prefix: str = "SOLICITATION PAGE", chars_per_page: int = 350) -> dict[int, str]:
    """Generate deterministic 1-indexed non-empty solicitation pages."""
    out: dict[int, str] = {}
    for i in range(1, n + 1):
        base = (
            f"{prefix} {i} of {n}. CLIN 0001 Industrial Valve Assembly Qty 10 EA "
            f"FOB Destination Freight Paid by Contractor Lowest Price Technically Acceptable. "
        )
        if len(base) < chars_per_page:
            base = base + ("Requirement specification details. " * ((chars_per_page - len(base)) // 33 + 1))
        out[i] = base[:chars_per_page]
    return out


def _make_prep(
    pages: dict[int, str],
    *,
    docs_spec: list[dict[str, Any]] | None = None,
    truncated: bool = False,
    documents_failed: int = 0,
    docs_omitted: int = 0,
    documents_identified: int | None = None,
    documents_downloaded: int | None = None,
) -> dict[str, Any]:
    """Build a realistic package_prep metadata dict matching _load_package_pages output."""
    joined_text = "".join(pages[k] for k in sorted(pages))
    if docs_spec is None:
        docs_spec = [
            {
                "document_id": "doc-1",
                "filename": "RFP_Main.pdf",
                "content_hash": hashlib.sha256(joined_text.encode("utf-8")).hexdigest(),
                "is_amendment": False,
                "pages_total": len(pages),
                "pages_extracted": len(pages),
                "package_page_start": 1,
                "package_page_end": len(pages),
                "truncated": truncated,
                "extraction_version": docs_mod.EXTRACTION_VERSION,
                "extraction_quality": "high",
            }
        ]
    page_manifest: dict[int, dict[str, Any]] = {}
    for doc in docs_spec:
        start = int(doc.get("package_page_start") or 1)
        end = int(doc.get("package_page_end") or start)
        for offset, pkg_p in enumerate(range(start, end + 1), start=1):
            page_manifest[pkg_p] = {
                "package_page": pkg_p,
                "doc_page": offset,
                "document_id": doc["document_id"],
                "document_name": doc["filename"],
                "filename": doc["filename"],
                "is_amendment": bool(doc.get("is_amendment")),
                "content_hash": doc.get("content_hash", ""),
            }
    doc_count = len(docs_spec)
    return {
        "documents_identified": doc_count if documents_identified is None else documents_identified,
        "documents_downloaded": doc_count if documents_downloaded is None else documents_downloaded,
        "documents_extracted": doc_count - documents_failed,
        "documents_failed": documents_failed,
        "docs_omitted": docs_omitted,
        "pages_total": len(pages),
        "pages_extracted": len(pages),
        "pages_truncated": truncated,
        "truncated": truncated,
        "char_count": sum(len(v) for v in pages.values()),
        "package_content_hash": hashlib.sha256(joined_text.encode("utf-8")).hexdigest(),
        "extraction_version": docs_mod.EXTRACTION_VERSION,
        "document_rows": docs_spec,
        "docs": docs_spec,
        "page_manifest": page_manifest,
    }


def _mock_openai_dual_pass(
    monkeypatch: pytest.MonkeyPatch,
    *,
    budget_calls_allowed: int | None = None,
    fail_on_call_index: int | None = None,
    per_segment_payload: Any = None,
) -> dict[str, Any]:
    """Mock OpenAI paid calls & budget checks deterministically without network I/O."""
    state: dict[str, Any] = {
        "calls": 0,
        "budget_remaining_calls": budget_calls_allowed,
        "called_prompts": [],
    }

    def _fake_preflight(*, pages: int = 1, dual: bool = True, db: Any = None, user_id: Any = None, **kwargs):
        rem = state["budget_remaining_calls"]
        if rem is not None and rem <= 0:
            return {
                "ok": False,
                "allowed": False,
                "reason": "daily_openai_ceiling_reached",
                "today_remaining_usd": 0.0,
                "daily_limit_usd": 1.50,
            }
        return {
            "ok": True,
            "allowed": True,
            "reason": "ok",
            "today_remaining_usd": 1.50,
            "daily_limit_usd": 1.50,
            "estimated_usd": 0.01,
        }

    def _fake_call(
        *,
        system: str,
        user: str,
        model: str | None = None,
        db: Any = None,
        user_id: Any = None,
        objective: str = "dual_pass_analysis",
        job_spent_usd: float = 0.0,
        content_hash: str | None = None,
        identity_key: str | None = None,
        use_cache: bool = True,
    ):
        state["calls"] += 1
        idx = state["calls"]
        purpose = "dual_pass_2" if "pass2" in str(objective).lower() else "dual_pass_1"
        state["called_prompts"].append({"idx": idx, "purpose": purpose, "chars": len(user)})

        if state["budget_remaining_calls"] is not None:
            if state["budget_remaining_calls"] <= 0:
                return {"ok": False, "budget_denied": True, "error": "budget_exhausted", "cost_usd": 0.0, "usage": {}}
            state["budget_remaining_calls"] -= 1

        if fail_on_call_index is not None and idx == fail_on_call_index:
            return {"ok": False, "error": "openai_http_503_transient", "cost_usd": 0.0, "usage": {}}

        if callable(per_segment_payload):
            payload = per_segment_payload(idx, purpose, user)
        elif purpose == "dual_pass_1":
            payload = {
                "scope_summary": "Supply industrial valves per schedule",
                "line_items": [
                    {
                        "line_ref": "CLIN 0001",
                        "description": "Industrial Valve Assembly",
                        "quantity": "10",
                        "unit": "EA",
                        "part_number": "VLV-100",
                    }
                ],
                "quantities": ["10 EA"],
                "award_basis": {"type": "LPTA", "evidence": "Lowest Price Technically Acceptable"},
                "shipping_delivery": {
                    "fob": "destination",
                    "freight_paid_by": "contractor",
                    "delivery_location": "San Diego, CA",
                },
                "requirements": ["Buy American Act compliant"],
                "risks": [],
                "unknowns": [],
                "conflicts": [],
            }
        else:
            payload = {
                "missed_requirements": [],
                "discrepancies": [],
                "line_items_complete": True,
                "confirmed_unknowns": [],
                "recommended_clarifications": [],
                "confidence": "high",
            }
        return {
            "ok": True,
            "data": payload,
            "cost_usd": 0.002,
            "usage": {"input_tokens": 900, "output_tokens": 250},
            "model": model or "gpt-4o-mini",
        }

    monkeypatch.setattr("m3.research.dual_pass_analysis.preflight_budget", _fake_preflight)
    monkeypatch.setattr("m3.research.dual_pass_analysis._call_openai_json", _fake_call)
    return state


# ---------------------------------------------------------------------------
# 1. Small packages (<40 pages)
# ---------------------------------------------------------------------------


def test_small_package_under_40_pages_completes_cleanly(isolated_data_root, monkeypatch):
    pages = _make_pages(18)
    prep = _make_prep(pages)
    tracker = _mock_openai_dual_pass(monkeypatch)

    res = dpa.run_dual_pass_on_text_pages(
        identity_key="small-18p",
        solicitation_number="W912-SMALL-001",
        document_name="Small Solicitation",
        pages_text=pages,
        db=None,
        user_id=None,
        package_prep=prep,
    )

    assert res["ok"] is True
    assert res["in_progress"] is False
    assert res["reconciliation_complete"] is True
    assert res["coverage"]["complete_document_review"] is True
    assert res["coverage"]["pages_total"] == 18
    assert res["coverage"]["pages_analyzed"] == 18
    assert res["coverage"]["segments_analyzed"] == res["coverage"]["segments_total"]
    assert res["coverage"]["bid_readiness_document_gate"] == "PASS"
    assert res["cost_estimate"]["estimated_total_usd"] > 0
    assert tracker["calls"] == res["segments_total"] + int(res.get("pass2_segments_run") or 0)

    # Duplicate-call prevention: re-running same unchanged package spends 0 paid calls.
    calls_before = tracker["calls"]
    res_again = dpa.run_dual_pass_on_text_pages(
        identity_key="small-18p",
        solicitation_number="W912-SMALL-001",
        document_name="Small Solicitation",
        pages_text=pages,
        db=None,
        user_id=None,
        package_prep=prep,
    )
    assert tracker["calls"] == calls_before
    assert res_again["paid_calls"] == 0
    assert res_again["coverage"]["complete_document_review"] is True


# ---------------------------------------------------------------------------
# 2 & 3. Large packages (>40, >100, >500, and >1,000 pages)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("page_count", [55, 130, 520, 1050])
def test_large_packages_40_100_500_1000_plus_resumable_complete(
    page_count: int, isolated_data_root, monkeypatch
):
    # Use ~2,600 chars/page so segments split realistically across large docs
    pages = _make_pages(page_count, chars_per_page=2600)
    prep = _make_prep(pages)
    tracker = _mock_openai_dual_pass(monkeypatch)

    est = dpa.estimate_package_analysis_cost(pages_text=pages)
    assert est["pages_total"] == page_count
    assert est["segments_total"] >= 2
    assert est["estimated_total_usd"] > 0

    runs = 0
    last_res: dict[str, Any] = {}
    batch_size = 6
    while runs < 100:
        runs += 1
        last_res = dpa.run_dual_pass_on_text_pages(
            identity_key=f"large-{page_count}p",
            solicitation_number=f"SOL-{page_count}",
            document_name=f"Large {page_count}p Solicitation",
            pages_text=pages,
            db=None,
            user_id=None,
            max_segments_per_run=batch_size,
            package_prep=prep,
        )
        assert last_res["ok"] is True
        if last_res["in_progress"]:
            # MUST NEVER declare complete while segments remain
            assert last_res["coverage"]["complete_document_review"] is False
            assert last_res["coverage"]["bid_readiness_document_gate"] == "BLOCKED"
            assert last_res["reconciliation_complete"] is False
            assert last_res["segments_remaining"] > 0
            assert last_res["coverage"]["segments_analyzed"] < last_res["coverage"]["segments_total"]
        else:
            break

    assert runs >= 1
    assert last_res["in_progress"] is False
    assert last_res["segments_remaining"] == 0
    assert last_res["reconciliation_complete"] is True
    assert last_res["coverage"]["pages_total"] == page_count
    assert last_res["coverage"]["pages_analyzed"] == page_count
    assert last_res["coverage"]["complete_document_review"] is True
    assert last_res["coverage"]["bid_readiness_document_gate"] == "PASS"
    assert last_res["coverage"]["segments_analyzed"] == last_res["coverage"]["segments_total"]
    # Zero duplicate calls across all resumable runs
    assert tracker["calls"] == last_res["segments_total"] * 2


def test_oversized_single_page_is_subsplit_never_truncated():
    # Single 45,000-char page exceeds default 18,000-char segment budget;
    # MUST split into multiple sub-segments with zero characters dropped.
    huge_page = ("A" * 17900) + "MARKER_MID_" + ("B" * 17900) + "MARKER_END_" + ("C" * 9000)
    segs = dc.segment_pages(
        solicitation_id="SOL-OVERSIZED",
        document_id="DOC-1",
        document_version="v1",
        total_pages=1,
        pages_text={1: huge_page},
        max_chars=18000,
    )
    assert len(segs) >= 3
    joined = "\n".join(s["text"] for s in segs)
    assert "MARKER_MID_" in joined
    assert "MARKER_END_" in joined
    assert all(s["page_start"] == 1 and s["page_end"] == 1 for s in segs)


# ---------------------------------------------------------------------------
# 4. Scanned documents requiring OCR (multi-page preservation & hybrid PDFs)
# ---------------------------------------------------------------------------


def test_ocr_preserves_multipage_boundaries_and_avoids_false_truncation(monkeypatch):
    # Simulate a 7-page scanned PDF (no embedded text) whose OCR produces >25,000 chars total.
    # Previously ocr_pdf_bytes collapsed \f and sliced [:20000], falsely causing truncated_pages=True.
    page_texts = {i: f"Scanned Page {i} " + ("SPECIFICATION TEXT " * 220) for i in range(1, 8)}

    def _fake_ocr(
        data: bytes,
        *,
        max_pages: int | None = 5,
        max_chars: int | None = 20000,
        page_numbers: list[int] | None = None,
        preserve_pages: bool = False,
    ) -> dict[str, Any]:
        targets = page_numbers if page_numbers is not None else list(range(1, 8))
        if max_pages is not None:
            targets = targets[:max_pages]
        pages_map = {p: page_texts[p] for p in targets}
        combined = "\f".join(pages_map[p] for p in targets)
        if max_chars is not None and len(combined) > max_chars:
            combined = combined[:max_chars]
        return {
            "ok": True,
            "engine": "pypdfium2+tesseract",
            "text": combined,
            "pages": pages_map if preserve_pages else {},
            "page_count": 7,
            "pages_ocrd": len(targets),
            "pages_failed": [],
            "truncated": False,
        }

    # Stub pypdf/pdfminer so PDF reports 7 blank pages -> triggers full OCR path
    class _FakeBlankPage:
        def extract_text(self) -> str:
            return ""

    class _FakeReader:
        def __init__(self, *args, **kwargs):
            self.pages = [_FakeBlankPage() for _ in range(7)]

    monkeypatch.setitem(sys.modules, "pypdf", SimpleNamespace(PdfReader=_FakeReader))
    monkeypatch.setattr("m3.research.extract_fields.ocr_pdf_bytes", _fake_ocr)

    out = docs_mod.extract_pdf_pages_for_analysis(b"%PDF-1.4 fake-scanned-7p", allow_ocr=True)
    assert out["ok"] is True
    assert out["page_count"] == 7
    assert out["pages_extracted"] == 7
    assert out["truncated_pages"] is False
    assert out["char_count"] > 25000
    assert out["extraction_version"] == docs_mod.EXTRACTION_VERSION
    assert out["pages_ocr_count"] == 7
    assert "Scanned Page 7" in out["pages"][7]


def test_hybrid_pdf_ocrs_only_blank_scanned_pages(monkeypatch):
    # Pages 1 & 3 have native text; page 2 is a scanned image with blank native text.
    class _FakePage:
        def __init__(self, txt: str):
            self._txt = txt

        def extract_text(self) -> str:
            return self._txt

    class _FakeReader:
        def __init__(self, *args, **kwargs):
            self.pages = [
                _FakePage("Native Page 1 Solicitation Cover Sheet " * 4),
                _FakePage(""),  # scanned diagram/table page
                _FakePage("Native Page 3 Pricing Schedule CLIN 0001 " * 4),
            ]

    ocr_requested: list[list[int] | None] = []

    def _fake_ocr(data, *, max_pages=None, max_chars=None, page_numbers=None, preserve_pages=False):
        ocr_requested.append(page_numbers)
        return {
            "ok": True,
            "engine": "pypdfium2+tesseract",
            "text": "OCR Scanned Page 2 Technical Spec Sheet",
            "pages": {2: "OCR Scanned Page 2 Technical Spec Sheet"},
            "page_count": 3,
            "pages_ocrd": 1,
            "pages_failed": [],
            "truncated": False,
        }

    monkeypatch.setitem(sys.modules, "pypdf", SimpleNamespace(PdfReader=_FakeReader))
    monkeypatch.setattr("m3.research.extract_fields.ocr_pdf_bytes", _fake_ocr)

    out = docs_mod.extract_pdf_pages_for_analysis(b"%PDF-1.4 hybrid", allow_ocr=True)
    assert out["ok"] is True
    assert ocr_requested == [[2]]
    assert out["page_count"] == 3
    assert out["pages_extracted"] == 3
    assert out["truncated_pages"] is False
    assert "Native Page 1" in out["pages"][1]
    assert "OCR Scanned Page 2" in out["pages"][2]
    assert "Native Page 3" in out["pages"][3]


# ---------------------------------------------------------------------------
# 5 & 7. Multiple attachments & amendments + Conflicting requirements across segments
# ---------------------------------------------------------------------------


def test_multiple_attachments_amendments_and_cross_segment_conflicts(isolated_data_root, monkeypatch):
    # Attachment 1 (Base RFP, pages 1-6) vs Attachment 2 (Amendment 0001, pages 7-10)
    # Use ~3,500 chars/page so Base RFP and Amendment 0001 span distinct segments.
    all_pages: dict[int, str] = {}
    for i in range(1, 7):
        all_pages[i] = f"Base RFP page {i}: CLIN 0001 Pump Kit Quantity 10 EA. Award Basis: LPTA. FOB Origin. " + ("Spec detail " * 300)
    for j in range(1, 5):
        all_pages[6 + j] = f"Amendment 0001 page {j}: CLIN 0001 Pump Kit revised Quantity 25 EA. Award Basis: Best Value Tradeoff. FOB Destination. " + ("Amend detail " * 300)
    docs_spec = [
        {
            "document_id": "doc-base",
            "filename": "W912_Base_RFP.pdf",
            "content_hash": "hash-base-1",
            "is_amendment": False,
            "pages_total": 6,
            "pages_extracted": 6,
            "package_page_start": 1,
            "package_page_end": 6,
            "truncated": False,
        },
        {
            "document_id": "doc-amd1",
            "filename": "W912_Amendment_0001.pdf",
            "content_hash": "hash-amd-1",
            "is_amendment": True,
            "pages_total": 4,
            "pages_extracted": 4,
            "package_page_start": 7,
            "package_page_end": 10,
            "truncated": False,
        },
    ]
    prep = _make_prep(all_pages, docs_spec=docs_spec)

    # Return distinct findings per segment so reconciliation detects all 3 conflicts
    def _seg_payload(call_idx: int, purpose: str, prompt: str) -> dict[str, Any]:
        is_amend = "W912_Amendment_0001.pdf" in prompt
        if purpose == "dual_pass_1":
            if not is_amend:
                return {
                    "line_items": [{"line_ref": "CLIN 0001", "description": "Pump Kit", "quantity": "10", "unit": "EA"}],
                    "award_basis": {"type": "LPTA", "evidence": "Base RFP Sec M"},
                    "shipping_delivery": {"fob": "origin", "freight_paid_by": "government"},
                    "unknowns": [],
                }
            return {
                "line_items": [{"line_ref": "CLIN 0001", "description": "Pump Kit", "quantity": "25", "unit": "EA"}],
                "award_basis": {"type": "best_value", "evidence": "Amendment 0001 Sec M"},
                "shipping_delivery": {"fob": "destination", "freight_paid_by": "contractor"},
                "unknowns": [],
            }
        return {"discrepancies": [], "line_items_complete": True, "confirmed_unknowns": []}

    _mock_openai_dual_pass(monkeypatch, per_segment_payload=_seg_payload)

    res = dpa.run_dual_pass_on_text_pages(
        identity_key="multi-doc-amend",
        solicitation_number="W912-AMEND-01",
        document_name="Multi-Doc Package",
        pages_text=all_pages,
        db=None,
        user_id=None,
        package_prep=prep,
    )

    assert res["ok"] is True
    assert res["reconciliation_complete"] is True
    # Verify per-document coverage includes both base RFP and Amendment 0001
    doc_cov = res["coverage"]["package_documents_coverage"]
    assert len(doc_cov) == 2
    assert {d["name"] for d in doc_cov} == {"W912_Base_RFP.pdf", "W912_Amendment_0001.pdf"}
    assert all(int(d["pages_ai_analyzed"]) == int(d["pages_total"]) for d in doc_cov)
    # Verify cross-segment conflicts were detected and preserved with amendment flag
    assert res["segments_total"] >= 2
    disc_text = " || ".join(
        str(d.get("issue") or d.get("detail") or d) if isinstance(d, dict) else str(d)
        for d in res["discrepancies"]
    ).lower()
    assert "lpta" in disc_text and "best_value" in disc_text
    assert "fob" in disc_text and "origin" in disc_text and "destination" in disc_text
    assert "quantity" in disc_text and "10" in disc_text and "25" in disc_text
    assert any(bool(d.get("amendment_conflict")) for d in res["discrepancies"] if isinstance(d, dict))


# ---------------------------------------------------------------------------
# 6. Missing or incomplete documents (hard-blocked; never false-complete)
# ---------------------------------------------------------------------------


def test_missing_or_incomplete_documents_never_declare_complete(isolated_data_root, monkeypatch):
    pages = _make_pages(8)
    # Case A: 2 documents identified on SAM, only 1 downloaded (1 missing)
    prep_missing = _make_prep(
        pages,
        documents_identified=2,
        documents_downloaded=1,
        documents_failed=1,
        docs_omitted=1,
        truncated=True,
    )
    _mock_openai_dual_pass(monkeypatch)

    res = dpa.run_dual_pass_on_text_pages(
        identity_key="incomplete-pkg-1",
        solicitation_number="W912-INCOMPLETE",
        document_name="Incomplete Package",
        pages_text=pages,
        db=None,
        user_id=None,
        package_prep=prep_missing,
    )
    assert res["coverage"]["complete_document_review"] is False
    assert res["coverage"]["bid_readiness_document_gate"] == "BLOCKED"
    assert res["coverage"]["inventory_complete"] is False


# ---------------------------------------------------------------------------
# 8. Cache hit & cache invalidation following document changes / version bump
# ---------------------------------------------------------------------------


def test_extracted_text_cache_hit_and_invalidation_on_change(isolated_data_root, tmp_path: Path, monkeypatch):
    extract_calls = {"n": 0}
    v1_bytes = b"%PDF-1.4 version-1-bytes"
    v2_bytes = b"%PDF-1.4 version-2-amended-bytes"

    def _fake_pdf_extract(data: bytes, *, allow_ocr: bool = True, ocr_max_pages: int | None = None, timeout_sec: float = 90.0):
        extract_calls["n"] += 1
        tag = "V1" if b"version-1" in data else "V2_AMENDED"
        return {
            "ok": True,
            "method": "pypdf",
            "pages": {1: f"Extracted {tag} page 1", 2: f"Extracted {tag} page 2"},
            "page_count": 2,
            "pages_extracted": 2,
            "truncated_pages": False,
            "char_count": 48,
            "extraction_version": docs_mod.EXTRACTION_VERSION,
            "extraction_quality": "high",
        }

    monkeypatch.setattr("m3.research.documents.extract_pdf_pages_for_analysis", _fake_pdf_extract)

    # First extraction: cache miss -> calls extractor & writes disk cache
    r1 = docs_mod.extract_document_pages_cached(v1_bytes, filename="rfp.pdf")
    assert r1["ok"] is True
    assert r1["cache_hit"] is False
    assert extract_calls["n"] == 1
    assert "Extracted V1 page 1" in r1["pages"][1]
    h1 = r1["content_hash"]

    # Second extraction of identical bytes: cache HIT -> zero extractor calls
    r2 = docs_mod.extract_document_pages_cached(v1_bytes, filename="rfp.pdf")
    assert r2["ok"] is True
    assert r2["cache_hit"] is True
    assert extract_calls["n"] == 1
    assert r2["content_hash"] == h1

    # Document content changes (e.g. amendment replaces file bytes): cache INVALIDATED
    r3 = docs_mod.extract_document_pages_cached(v2_bytes, filename="rfp.pdf")
    assert r3["ok"] is True
    assert r3["cache_hit"] is False
    assert extract_calls["n"] == 2
    assert r3["content_hash"] != h1
    assert "Extracted V2_AMENDED page 1" in r3["pages"][1]

    # Extraction version bump invalidates cache even for identical bytes
    monkeypatch.setattr(docs_mod, "EXTRACTION_VERSION", "doc_extract_v99_test")
    r4 = docs_mod.extract_document_pages_cached(v2_bytes, filename="rfp.pdf")
    assert r4["cache_hit"] is False
    assert extract_calls["n"] == 3


# ---------------------------------------------------------------------------
# 9. Interrupted analysis, API error guard, and restart recovery (zero data loss)
# ---------------------------------------------------------------------------


def test_interrupted_analysis_api_error_and_restart_recovery_no_data_loss(isolated_data_root, monkeypatch):
    pages = _make_pages(36, chars_per_page=2600)
    prep = _make_prep(pages)

    # First run: segment 1 succeeds with CLIN 0001 + LPTA + FOB dest;
    # segment 2 fails on pass 1 with transient OpenAI HTTP 503 (call index 3).
    def _seg_payload(call_idx: int, purpose: str, prompt: str) -> dict[str, Any]:
        if purpose == "dual_pass_1":
            return {
                "line_items": [
                    {"line_ref": f"CLIN 000{call_idx}", "description": f"Item {call_idx}", "quantity": "5", "unit": "EA"}
                ],
                "award_basis": {"type": "LPTA"},
                "shipping_delivery": {"fob": "destination", "freight_paid_by": "contractor"},
                "unknowns": [],
            }
        return {"discrepancies": [], "line_items_complete": True, "confirmed_unknowns": []}

    tracker1 = _mock_openai_dual_pass(
        monkeypatch, fail_on_call_index=3, per_segment_payload=_seg_payload
    )

    r_interrupted = dpa.run_dual_pass_on_text_pages(
        identity_key="restart-recovery-1",
        solicitation_number="W912-RESTART",
        document_name="Restart Test",
        pages_text=pages,
        db=None,
        user_id=None,
        package_prep=prep,
    )

    # API error MUST NOT stamp failed segment as analyzed or complete
    assert r_interrupted["in_progress"] is True
    assert r_interrupted["coverage"]["complete_document_review"] is False
    assert r_interrupted["segments_processed"] == 1
    assert r_interrupted["segments_remaining"] == r_interrupted["segments_total"] - 1
    assert tracker1["calls"] == 3  # seg1 p1, seg1 p2, seg2 p1 (failed)

    # Simulate worker restart: fresh mock with zero failures.
    # MUST skip seg1 (already verified) and retain seg1's CLIN 0001 findings!
    tracker2 = _mock_openai_dual_pass(monkeypatch, per_segment_payload=_seg_payload)
    r_resumed = dpa.run_dual_pass_on_text_pages(
        identity_key="restart-recovery-1",
        solicitation_number="W912-RESTART",
        document_name="Restart Test",
        pages_text=pages,
        db=None,
        user_id=None,
        package_prep=prep,
    )

    assert r_resumed["ok"] is True
    assert r_resumed["in_progress"] is False
    assert r_resumed["reconciliation_complete"] is True
    assert r_resumed["coverage"]["complete_document_review"] is True
    assert r_resumed["segments_reused"] == 1
    # Only remaining segments were paid for after restart
    assert tracker2["calls"] == (r_resumed["segments_total"] - 1) * 2
    # Segment 1's findings were preserved across restart (zero data loss!)
    line_refs = {it["line_ref"] for it in r_resumed["line_items"]}
    assert "CLIN 0001" in line_refs


# ---------------------------------------------------------------------------
# 10. Daily budget exhaustion ($1.50/$2.00/$60) and next-day resumption
# ---------------------------------------------------------------------------


def test_daily_budget_exhaustion_and_next_day_resumption(isolated_data_root, monkeypatch):
    pages = _make_pages(60, chars_per_page=2600)
    prep = _make_prep(pages)

    # Day 1: budget allows only 4 API calls (= 2 full segments of 2 passes each)
    tracker_day1 = _mock_openai_dual_pass(monkeypatch, budget_calls_allowed=4)
    r_day1 = dpa.run_dual_pass_on_text_pages(
        identity_key="budget-resume-1",
        solicitation_number="W912-BUDGET",
        document_name="Budget Resume Pkg",
        pages_text=pages,
        db=None,
        user_id=None,
        package_prep=prep,
    )

    assert r_day1["paused"] is True
    assert r_day1["budget_exhausted"] is True
    assert r_day1["in_progress"] is True
    assert r_day1["coverage"]["complete_document_review"] is False
    assert r_day1["segments_processed"] == 2
    assert tracker_day1["calls"] == 4

    # Day 2: fresh daily budget — resumes strictly from segment 3 onward
    tracker_day2 = _mock_openai_dual_pass(monkeypatch, budget_calls_allowed=100)
    r_day2 = dpa.run_dual_pass_on_text_pages(
        identity_key="budget-resume-1",
        solicitation_number="W912-BUDGET",
        document_name="Budget Resume Pkg",
        pages_text=pages,
        db=None,
        user_id=None,
        package_prep=prep,
    )

    assert r_day2["ok"] is True
    assert r_day2["paused"] is False
    assert r_day2["in_progress"] is False
    assert r_day2["segments_reused"] == 2
    assert r_day2["coverage"]["complete_document_review"] is True
    assert tracker_day2["calls"] == (r_day2["segments_total"] - 2) * 2


# ---------------------------------------------------------------------------
# 11. Concurrent worker claims (cross-process atomic lease & stale recovery)
# ---------------------------------------------------------------------------


def test_concurrent_worker_claims_prevent_overlap_and_recover_stale(isolated_data_root):
    opp_a = str(uuid4())
    opp_b = str(uuid4())

    # First worker claims opp_a; second concurrent worker is rejected
    assert ap.claim_opportunity_work(opp_a, lane="doc_extract", ttl_sec=120.0) is True
    assert ap.claim_opportunity_work(opp_a, lane="openai_dual", ttl_sec=120.0) is False
    # Distinct opportunity opp_b can be claimed concurrently
    assert ap.claim_opportunity_work(opp_b, lane="openai_dual", ttl_sec=120.0) is True

    # Release opp_a -> now claimable again
    ap.release_opportunity_work(opp_a)
    assert ap.claim_opportunity_work(opp_a, lane="openai_dual", ttl_sec=120.0) is True
    ap.release_opportunity_work(opp_a)
    ap.release_opportunity_work(opp_b)

    # Stale lease recovery: simulate orphaned lock file left by a crashed process
    # (clear in-process set and backdate mtime past TTL) -> new worker reclaims cleanly
    assert ap.claim_opportunity_work(opp_a, lane="doc_extract", ttl_sec=5.0) is True
    lock_file = ap._work_claim_path(opp_a)
    assert lock_file.is_file()
    ap._DOC_OPP_INFLIGHT.discard(opp_a)
    old_ts = time.time() - 30.0
    os.utime(lock_file, (old_ts, old_ts))
    assert ap.claim_opportunity_work(opp_a, lane="openai_dual", ttl_sec=5.0) is True
    ap.release_opportunity_work(opp_a)


# ---------------------------------------------------------------------------
# 12. Fair scheduling, deadline filtering, and timeout separation
# ---------------------------------------------------------------------------


def _fake_opp(
    sol: str,
    pages: int,
    *,
    days_until_close: float = 14.0,
    pages_analyzed: int = 0,
    in_progress: bool = False,
) -> SimpleNamespace:
    dl = datetime.now(timezone.utc) + timedelta(days=days_until_close)
    return SimpleNamespace(
        id=uuid4(),
        solicitation_number=sol,
        deadline_at=dl,
        raw_evidence={
            "dual_pass": {
                "in_progress": in_progress,
                "package_prep": {"pages_total": pages},
                "coverage": {"pages_analyzed": pages_analyzed},
            }
        },
    )


def test_fair_scheduling_prevents_large_starving_small_and_skips_expired():
    expired = _fake_opp("SOL-EXPIRED", 10, days_until_close=-2.0)
    closing_soon = _fake_opp("SOL-CLOSING-6H", 12, days_until_close=0.25)  # 6h < 24h
    small_list = [_fake_opp(f"SOL-S{i}", 15 + i, days_until_close=5 + i) for i in range(1, 5)]
    med_list = [_fake_opp(f"SOL-M{i}", 80 + i, days_until_close=5 + i) for i in range(1, 3)]
    large_list = [_fake_opp(f"SOL-L{i}", 300 + i, days_until_close=5 + i) for i in range(1, 3)]
    resuming = _fake_opp("SOL-RESUME", 220, days_until_close=10.0, pages_analyzed=60, in_progress=True)

    ordered = ap.select_fair_openai_dual_queue(
        [expired, closing_soon, *large_list, *med_list, *small_list, resuming],
        priority_fn=lambda o: (o.solicitation_number,),
    )
    sols = [o.solicitation_number for o in ordered]

    # Expired & closing-soon (<24h) excluded
    assert "SOL-EXPIRED" not in sols
    assert "SOL-CLOSING-6H" not in sols
    # Fair 3 small : 1 medium : 1 large interleave prevents large packages from
    # starving smaller eligible packages, while prioritizing in-progress within tier
    assert sols[:3] == ["SOL-S1", "SOL-S2", "SOL-S3"]
    assert sols[3] == "SOL-M1"
    assert sols[4] == "SOL-RESUME"  # in-progress large prioritized ahead of fresh large packages
    assert sols.index("SOL-RESUME") < sols.index("SOL-L1")
    # Every eligible small, medium, and large package is present (zero indefinite deferral)
    assert set(sols) == {"SOL-RESUME", "SOL-S1", "SOL-S2", "SOL-S3", "SOL-S4", "SOL-M1", "SOL-M2", "SOL-L1", "SOL-L2"}


def test_separated_timeouts_and_free_lane_never_extracts_under_20s(monkeypatch):
    # Separate timeouts verified
    assert dw.STEP_TIMEOUT_FREE_SEC == 20.0
    assert dw.STEP_TIMEOUT_OPENAI_SEC == 120.0
    assert dw.STEP_TIMEOUT_EXTRACT_SEC == 180.0
    assert dw.STEP_TIMEOUT_EXTRACT_SEC > dw.STEP_TIMEOUT_FREE_SEC

    # Free-lane _step_dual_pass yields immediately when extraction cache is missing
    opp = SimpleNamespace(
        id=uuid4(),
        external_key="ext-1",
        solicitation_number="W912-FREE-YIELD",
        title="Free Yield Test",
        quantity=None,
        raw_evidence={},
    )
    monkeypatch.setattr("m3.research.auto_pipeline._bridge_package_quantity", lambda db, o: False)
    monkeypatch.setattr("m3.research.auto_pipeline._package_needs_extraction", lambda db, o: True)
    extract_called = {"v": False}

    def _fail_if_called(*args, **kwargs):
        extract_called["v"] = True
        raise AssertionError("Free lane must not run uncached extraction under 20s timeout")

    monkeypatch.setattr("m3.research.auto_pipeline._load_package_pages", _fail_if_called)

    out = ap._step_dual_pass(object(), opp, allow_openai=False)
    assert out["ok"] is True
    assert out["skipped"] == "awaiting_document_extraction"
    assert extract_called["v"] is False


# ---------------------------------------------------------------------------
# 13. Pre-deployment checks: waiver tracking, material-conflict gate,
#     lease renewal / dead-PID recovery, and ambiguous API quarantine
# ---------------------------------------------------------------------------


def test_selective_waiver_separated_from_genuine_full_dual_pass(isolated_data_root, monkeypatch):
    pages = _make_pages(10)
    prep = _make_prep(pages)
    _mock_openai_dual_pass(monkeypatch)

    # Selective mode (default): clean 1-segment package waives pass2 -> NOT genuine full dual pass
    r_sel = dpa.run_dual_pass_on_text_pages(
        identity_key="waiver-sep-1",
        solicitation_number="W912-WAIVER",
        document_name="Waived Small",
        pages_text=pages,
        db=None,
        user_id=None,
        package_prep=prep,
    )
    assert r_sel["pass2_segments_waived"] == 1
    assert r_sel["genuine_full_dual_pass"] is False

    # Always mode (genuine full dual pass): zero waivers, pass2 runs on every segment
    monkeypatch.setenv("M3_OPENAI_PASS2_MODE", "always")
    r_full = dpa.run_dual_pass_on_text_pages(
        identity_key="waiver-sep-2",
        solicitation_number="W912-FULL",
        document_name="Full Dual Small",
        pages_text=pages,
        db=None,
        user_id=None,
        package_prep=prep,
    )
    assert r_full["pass2_segments_waived"] == 0
    assert r_full["pass2_segments_run"] == r_full["segments_total"]
    assert r_full["genuine_full_dual_pass"] is True


def test_unresolved_material_conflicts_prevent_premature_commercial_qualification(monkeypatch):
    opp = SimpleNamespace(
        id=uuid4(),
        solicitation_number="W912-CONFLICT-GATE",
        title="Industrial Pump Kit",
        quantity=10,
        raw_evidence={
            "value_research": {"amount": 50000, "class": "verified_current_committed", "source": "buyer_published"},
            "dual_pass": {
                "discrepancies": [
                    {
                        "issue": "conflicting line_item quantity for 'pump kit': 10 vs 25",
                        "page_ref": "p7-10",
                        "severity": "high",
                        "amendment_conflict": True,
                    }
                ]
            },
        },
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline.evaluate_worth_reviewing",
        lambda o: {
            "worth_reviewing": True,
            "promising": True,
            "value_amount": 50000,
            "value_class": "verified_current_committed",
            "reasons": ["above_floor"],
            "blockers": [],
            "documents_read": True,
            "research_complete": True,
        },
    )
    monkeypatch.setattr(
        "m3.research.auto_pipeline.evaluate_commercial_promise",
        lambda o: {"promising": True, "reasons": [], "blockers": []},
    )
    monkeypatch.setattr("m3.research.auto_pipeline._standalone_biddable_blocker", lambda o: None)
    monkeypatch.setattr("m3.research.auto_pipeline._idiq_blocker", lambda o: None)

    out = ap.apply_worth_reviewing_flag(opp)
    assert out["worth_reviewing"] is False
    assert "unresolved_material_document_conflicts" in out["blockers"]
    assert opp.raw_evidence["worth_reviewing_commercial"] is False
    assert len(opp.raw_evidence["unresolved_material_conflicts"]) == 1


def test_lease_renewal_protects_long_run_and_dead_pid_reclaims_on_restart(isolated_data_root, monkeypatch):
    opp_id = str(uuid4())
    assert ap.claim_opportunity_work(opp_id, lane="openai_dual", ttl_sec=60.0) is True
    assert ap.renew_opportunity_work(opp_id, lane="openai_dual", ttl_sec=180.0) is True
    lock_file = ap._work_claim_path(opp_id)
    meta = json.loads(lock_file.read_text(encoding="utf-8"))
    assert meta["expires_epoch"] > time.time() + 120.0

    # Simulate another process holding a live lease -> must NOT be stolen
    ap._DOC_OPP_INFLIGHT.discard(opp_id)
    meta["pid"] = 999999
    meta["expires_epoch"] = time.time() + 120.0
    lock_file.write_text(json.dumps(meta), encoding="utf-8")
    monkeypatch.setattr("m3.research.auto_pipeline._pid_is_alive", lambda pid: True)
    assert ap.claim_opportunity_work(opp_id, lane="doc_extract", ttl_sec=60.0) is False

    # Simulate that remote worker terminating/crashing -> reclaimed immediately on restart
    monkeypatch.setattr("m3.research.auto_pipeline._pid_is_alive", lambda pid: False)
    assert ap.claim_opportunity_work(opp_id, lane="doc_extract", ttl_sec=60.0) is True
    ap.release_opportunity_work(opp_id)


def test_ambiguous_api_timeout_quarantines_and_prevents_duplicate_spend(isolated_data_root, monkeypatch):
    pages = _make_pages(30, chars_per_page=2600)
    prep = _make_prep(pages)
    calls = {"n": 0}

    def _fake_preflight(**kwargs):
        return {"ok": True, "allowed": True, "today_remaining_usd": 1.50, "daily_limit_usd": 1.50}

    def _ambiguous_call(**kwargs):
        calls["n"] += 1
        return {
            "ok": False,
            "error": "APITimeoutError:read timed out",
            "ambiguous_outcome": True,
            "cost_usd": 0.004,
            "usage": {},
        }

    monkeypatch.setattr("m3.research.dual_pass_analysis.preflight_budget", _fake_preflight)
    monkeypatch.setattr("m3.research.dual_pass_analysis._call_openai_json", _ambiguous_call)

    r1 = dpa.run_dual_pass_on_text_pages(
        identity_key="ambiguous-timeout-1",
        solicitation_number="W912-AMBIG",
        document_name="Ambiguous Timeout Test",
        pages_text=pages,
        db=None,
        user_id=None,
        package_prep=prep,
    )
    assert calls["n"] == 1
    assert r1["ambiguous_api_quarantine"] is True
    assert r1["coverage"]["complete_document_review"] is False
    assert r1["segments_processed"] == 0

    # Immediate re-invocation MUST NOT send a duplicate paid request!
    r2 = dpa.run_dual_pass_on_text_pages(
        identity_key="ambiguous-timeout-1",
        solicitation_number="W912-AMBIG",
        document_name="Ambiguous Timeout Test",
        pages_text=pages,
        db=None,
        user_id=None,
        package_prep=prep,
    )
    assert calls["n"] == 1  # Zero duplicate spend!
    assert r2["ambiguous_api_quarantine"] is True
    assert r2["coverage"]["complete_document_review"] is False
    assert ap._dual_openai_focus_eligible({"dual_pass": {"ambiguous_api_quarantine": True}}) is False

