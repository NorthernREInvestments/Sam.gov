"""Deterministic solicitation document coverage ledger.

Budget exhaustion / context limits MUST pause work — never mark coverage complete
or pass requirements because analysis stopped early.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings


UNKNOWN_STATUSES = (
    "not_yet_reviewed",
    "extraction_failed",
    "information_not_located",
    "verified_unresolved_requirement",
    "not_applicable",
    "confirmed_noncompliance",
)


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def ledger_root(identity_key: str) -> Path:
    safe = hashlib.sha256(identity_key.encode("utf-8")).hexdigest()[:24]
    p = get_settings().data_root() / "document_coverage" / safe
    p.mkdir(parents=True, exist_ok=True)
    return p


def empty_document_row(*, name: str, url: str | None = None, doc_type: str = "unknown") -> dict[str, Any]:
    return {
        "document_id": hashlib.sha256(f"{name}|{url or ''}".encode()).hexdigest()[:16],
        "name": name,
        "authoritative_url": url,
        "document_type": doc_type,
        "version": None,
        "publication_date": None,
        "page_count": None,
        "structural_unit_count": None,
        "download_status": "pending",
        "extraction_status": "pending",
        "review_status": "not_yet_reviewed",
        "content_hash": None,
        "relationship": "primary",
        "supersedes": None,
        "pages_total": None,
        "pages_extracted": 0,
        "pages_ocr_required": 0,
        "pages_visually_analyzed": 0,
        "pages_submitted_to_ai": 0,
        "pages_ai_analyzed": 0,
        "pages_independently_checked": 0,
        "pages_need_additional_review": 0,
        "pages_failed_or_unreadable": 0,
        "pages_genuinely_blank": 0,
        "segments": [],
        "pass1_complete": False,
        "pass2_complete": False,
        "budget_paused": False,
        "pause_reason": None,
    }


def empty_package_ledger(*, identity_key: str, solicitation_number: str | None = None) -> dict[str, Any]:
    return {
        "identity_key": identity_key,
        "solicitation_number": solicitation_number,
        "inventory_complete": False,
        "inventory_complete_unknown": True,
        "documents": [],
        "requirements": [],
        "clarifications": [],
        "pass1": {"status": "not_started", "coverage_pct": 0.0},
        "pass2": {"status": "not_started", "coverage_pct": 0.0},
        "budget_paused": False,
        "pause_reason": None,
        "estimated_remaining_cost_usd": None,
        "created_at": _utc(),
        "updated_at": _utc(),
    }


def load_ledger(identity_key: str) -> dict[str, Any]:
    path = ledger_root(identity_key) / "ledger.json"
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return empty_package_ledger(identity_key=identity_key)


def save_ledger(ledger: dict[str, Any]) -> Path:
    identity = str(ledger.get("identity_key") or "unknown")
    ledger["updated_at"] = _utc()
    path = ledger_root(identity) / "ledger.json"
    path.write_text(json.dumps(ledger, indent=2, default=str), encoding="utf-8")
    return path


def coverage_summary(ledger: dict[str, Any]) -> dict[str, Any]:
    docs = list(ledger.get("documents") or [])
    pages_total = sum(int(d.get("pages_total") or 0) for d in docs)
    pages_ai = sum(int(d.get("pages_ai_analyzed") or 0) for d in docs)
    pages_p2 = sum(int(d.get("pages_independently_checked") or 0) for d in docs)
    reqs = list(ledger.get("requirements") or [])
    unresolved = [
        r
        for r in reqs
        if str(r.get("verification_status") or "")
        in {
            "not_yet_reviewed",
            "extraction_failed",
            "information_not_located",
            "verified_unresolved_requirement",
            "confirmed_noncompliance",
        }
        or r.get("verification_status") in {None, ""}
    ]
    all_segs = [
        s
        for d in docs
        if isinstance(d, dict)
        for s in (d.get("segments") or [])
        if isinstance(s, dict)
    ]
    segs_total = len(all_segs)
    segs_done = sum(
        1 for s in all_segs if s.get("analyzed") and s.get("independent_checked")
    )
    all_segs_complete = (segs_total == 0) or (segs_done >= segs_total)
    reconciliation_pending = bool(ledger.get("reconciliation_pending")) or bool(
        ledger.get("resumable_in_progress")
    )
    reconciliation_ok = (
        not reconciliation_pending
        and (ledger.get("reconciliation_complete", True) is not False)
    )
    inventory_ok = bool(ledger.get("inventory_complete")) and not ledger.get(
        "inventory_complete_unknown"
    )
    full_ai = (
        pages_total > 0
        and pages_ai >= pages_total
        and all_segs_complete
        and not any(d.get("budget_paused") for d in docs)
    )
    full_p2 = pages_total > 0 and pages_p2 >= pages_total and all_segs_complete
    pkg_docs_cov = list(ledger.get("package_documents_coverage") or [])
    all_pkg_docs_covered = True
    if pkg_docs_cov:
        for pd in pkg_docs_cov:
            if not isinstance(pd, dict):
                continue
            pt = int(pd.get("pages_total") or 0)
            pa = int(pd.get("pages_ai_analyzed") or 0)
            if pd.get("failed") or pd.get("truncated_pages") or (pt > 0 and pa < pt):
                all_pkg_docs_covered = False
                break
    complete_review = bool(
        inventory_ok
        and full_ai
        and full_p2
        and all_pkg_docs_covered
        and reconciliation_ok
        and not ledger.get("budget_paused")
        and not ledger.get("prep_truncated")
        and not unresolved
    )
    docs_retrieved_count = (
        sum(1 for pd in pkg_docs_cov if isinstance(pd, dict) and pd.get("download_status") == "downloaded")
        if pkg_docs_cov
        else sum(1 for d in docs if d.get("download_status") == "downloaded")
    )
    docs_total_count = len(pkg_docs_cov) if pkg_docs_cov else len(docs)
    return {
        "documents_retrieved": docs_retrieved_count,
        "documents_total": docs_total_count,
        "pages_analyzed": pages_ai,
        "pages_total": pages_total,
        "pages_independent_review": pages_p2,
        "segments_total": segs_total,
        "segments_analyzed": segs_done,
        "reconciliation_complete": bool(reconciliation_ok and all_segs_complete),
        "resumable_in_progress": bool(ledger.get("resumable_in_progress")),
        "requirements_identified": len(reqs),
        "requirements_verified": len(reqs) - len(unresolved),
        "requirements_unresolved": len(unresolved),
        "inventory_complete": inventory_ok,
        "pass1_complete": bool((ledger.get("pass1") or {}).get("status") == "complete"),
        "pass2_complete": bool((ledger.get("pass2") or {}).get("status") == "complete"),
        "budget_paused": bool(ledger.get("budget_paused")),
        "complete_document_review": complete_review,
        "bid_readiness_document_gate": "PASS" if complete_review else "BLOCKED",
        **(
            {"package_documents_coverage": pkg_docs_cov}
            if pkg_docs_cov
            else {}
        ),
    }


def mark_budget_paused(ledger: dict[str, Any], *, reason: str, estimated_remaining_usd: float | None) -> dict[str, Any]:
    ledger["budget_paused"] = True
    ledger["pause_reason"] = reason
    ledger["estimated_remaining_cost_usd"] = estimated_remaining_usd
    # Never mark passes complete on pause
    if (ledger.get("pass1") or {}).get("status") == "running":
        ledger["pass1"]["status"] = "paused_budget"
    if (ledger.get("pass2") or {}).get("status") == "running":
        ledger["pass2"]["status"] = "paused_budget"
    for d in ledger.get("documents") or []:
        if d.get("review_status") in {"in_progress", "not_yet_reviewed"}:
            d["budget_paused"] = True
            d["pause_reason"] = reason
    return ledger


def add_requirement(
    ledger: dict[str, Any],
    *,
    source_wording: str,
    document_id: str | None,
    page_ref: str | None,
    category: str,
    mandatory: bool = True,
    verification_status: str = "not_yet_reviewed",
) -> dict[str, Any]:
    req_id = hashlib.sha256(
        f"{document_id}|{page_ref}|{source_wording[:200]}".encode()
    ).hexdigest()[:12]
    row = {
        "requirement_id": req_id,
        "source_wording": source_wording,
        "document_id": document_id,
        "page_or_section": page_ref,
        "category": category,
        "amendment": None,
        "mandatory": mandatory,
        "applicability": "unknown",
        "verification_status": verification_status,
        "supporting_evidence": [],
        "responsible_party": None,
        "required_action": None,
        "financial_impact": None,
        "compliance_impact": None,
        "outstanding_clarification_id": None,
        "review_history": [{"at": _utc(), "event": "created"}],
    }
    reqs = list(ledger.get("requirements") or [])
    if not any(r.get("requirement_id") == req_id for r in reqs):
        reqs.append(row)
        ledger["requirements"] = reqs
    return row


_CRITICAL_REQ_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("samples", re.compile(r"(?i)\b(?:product|control|physical|bid|pre-?production|production)?\s*samples?\b")),
    ("first_article", re.compile(r"(?i)\bfirst[\s-]+article\b|\bFAT\b")),
    (
        "production_approval",
        re.compile(r"(?i)(?:approval|approve)[^.]{0,60}\b(?:before|prior\s+to)[^.]{0,30}\bproduction\b|pre-?production\s+approval"),
    ),
    ("testing_inspection", re.compile(r"(?i)\b(?:lab(?:oratory)?\s+test|testing\s+(?:is\s+)?required|independent\s+test|certificate\s+of\s+(?:analysis|conformance))\b")),
    ("insurance", re.compile(r"(?i)\binsurance\b|\bcertificate\s+of\s+insurance\b")),
    ("bonding", re.compile(r"(?i)\b(?:bid|performance|payment)\s+bonds?\b|\bsurety\b")),
    ("set_aside", re.compile(r"(?i)\bset[\s-]?aside\b|\b8\(a\)|\bHUBZone\b|\bSDVOSB\b|service-disabled|women-owned|\bWOSB\b")),
    ("registration_certification", re.compile(r"(?i)\bITAR\b|\bJCP\b|DD\s*2345|facility\s+clearance|\bAS9100\b|\bISO\s*9001\b|\bNIST\s*800-171\b|\bCMMC\b")),
)


def critical_requirements(ledger: dict[str, Any], *, limit_per_category: int = 6) -> dict[str, list[dict[str, Any]]]:
    """Owner-visible requirements that decide whether Sam can bid (samples, approvals, bonds, ...).

    Read from the OpenAI coverage ledger; extraction != evaluation, so these are
    surfaced verbatim with their page reference for the gate and the owner.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    for r in ledger.get("requirements") or []:
        if not isinstance(r, dict):
            continue
        text = str(r.get("source_wording") or "").strip()
        if not text:
            continue
        for cat, rx in _CRITICAL_REQ_PATTERNS:
            if rx.search(text):
                bucket = out.setdefault(cat, [])
                if len(bucket) < limit_per_category and not any(b["text"] == text[:400] for b in bucket):
                    bucket.append({"text": text[:400], "page": r.get("page_or_section"), "mandatory": bool(r.get("mandatory", True))})
    return out


def build_clarification_question(
    *,
    what_is_unknown: str,
    why_it_matters: str,
    provision: str | None,
    document: str | None,
    page_ref: str | None,
    pass1_finding: str | None,
    pass2_finding: str | None,
    conflicting_language: str | None = None,
    documents_examined: list[str] | None = None,
    financial_impact: str | None = None,
    contact: str | None = None,
    submission_method: str | None = None,
    question_deadline: str | None = None,
    affects_bid_eligibility: bool = True,
) -> dict[str, Any]:
    """Generate a specific professional CO question — never auto-send."""
    parts = []
    if provision:
        parts.append(provision.strip())
    if conflicting_language:
        parts.append(f"Conflicting language: {conflicting_language.strip()}")
    if document and page_ref:
        location = f"{document}, {page_ref}"
    elif document:
        location = document
    else:
        location = page_ref or "the solicitation package"
    question = (
        f"{what_is_unknown.strip()} "
        f"Source: {location}. "
        + (" ".join(parts) + " " if parts else "")
        + "Please confirm the governing requirement for this solicitation."
    ).strip()
    return {
        "what_is_unknown": what_is_unknown,
        "why_it_matters": why_it_matters,
        "provision": provision,
        "document": document,
        "page_ref": page_ref,
        "pass1_finding": pass1_finding,
        "pass2_finding": pass2_finding,
        "conflicting_language": conflicting_language,
        "documents_examined": documents_examined or [],
        "why_cannot_determine": "Exhaustive review did not resolve the requirement from available package evidence.",
        "financial_or_contractual_impact": financial_impact,
        "recommended_question": question,
        "authorized_contact": contact,
        "submission_method": submission_method,
        "question_deadline": question_deadline,
        "affects_bid_eligibility": affects_bid_eligibility,
        "auto_send_prohibited": True,
        "status": "draft_for_owner",
        "created_at": _utc(),
    }


def _format_page_block(
    page: int,
    text: str,
    page_manifest: dict[int, dict[str, Any]] | None = None,
) -> str:
    info = (page_manifest or {}).get(page) if isinstance(page_manifest, dict) else None
    if isinstance(info, dict) and info.get("document_name"):
        tag = " [AMENDMENT]" if info.get("is_amendment") else ""
        doc_p = info.get("doc_page") or page
        return f"[Doc: {info['document_name']}{tag} | DocPage {doc_p} | Page {page}]\n{text}"
    return f"[Page {page}]\n{text}"


def segment_pages(
    *,
    solicitation_id: str,
    document_id: str,
    document_version: str | None,
    total_pages: int,
    pages_text: dict[int, str],
    max_chars: int = 12000,
    overlap_pages: int = 1,
    page_manifest: dict[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Split large docs into traceable segments — never silently drop pages or chars.

    - Supports arbitrarily large packages (500–1,000+ pages) in O(N) time.
    - If a single page exceeds ``max_chars`` (e.g. a dense pricing schedule),
      it is split into contiguous sub-segments with ``part_index``/``part_total``
      so zero characters are silently truncated.
    - Preserves per-document and amendment provenance when ``page_manifest`` is provided.
    """
    segments: list[dict[str, Any]] = []
    if total_pages <= 0:
        return segments
    max_c = max(1000, int(max_chars or 12000))
    buf: list[tuple[int, str]] = []
    chars = 0
    start = 1

    def _doc_refs_for(page_nums: list[int]) -> list[dict[str, Any]]:
        if not isinstance(page_manifest, dict) or not page_manifest:
            return []
        seen: dict[str, dict[str, Any]] = {}
        for pno in page_nums:
            info = page_manifest.get(pno)
            if not isinstance(info, dict):
                continue
            did = str(info.get("document_id") or info.get("document_name") or "")
            if not did:
                continue
            entry = seen.get(did)
            if entry is None:
                seen[did] = {
                    "document_id": info.get("document_id"),
                    "document_name": info.get("document_name"),
                    "is_amendment": bool(info.get("is_amendment")),
                    "doc_page_start": int(info.get("doc_page") or pno),
                    "doc_page_end": int(info.get("doc_page") or pno),
                    "pkg_page_start": pno,
                    "pkg_page_end": pno,
                }
            else:
                dp = int(info.get("doc_page") or pno)
                entry["doc_page_start"] = min(entry["doc_page_start"], dp)
                entry["doc_page_end"] = max(entry["doc_page_end"], dp)
                entry["pkg_page_start"] = min(entry["pkg_page_start"], pno)
                entry["pkg_page_end"] = max(entry["pkg_page_end"], pno)
        return list(seen.values())

    def flush(end_page: int, *, keep_overlap: bool = True) -> None:
        nonlocal buf, chars, start
        if not buf:
            return
        text = "\n\n".join(_format_page_block(p, t, page_manifest) for p, t in buf)
        seg_idx = len(segments) + 1
        page_nums = [p for p, _ in buf]
        segments.append(
            {
                "segment_id": f"seg_{seg_idx:04d}_p{start}-{end_page}",
                "solicitation_id": solicitation_id,
                "document_id": document_id,
                "document_version": document_version,
                "page_start": start,
                "page_end": end_page,
                "part_index": 1,
                "part_total": 1,
                "document_refs": _doc_refs_for(page_nums),
                "char_count": len(text),
                "text": text,
                "analyzed": False,
                "independent_checked": False,
            }
        )
        # overlap (skip carrying an oversized single page into the next segment)
        if keep_overlap and overlap_pages > 0 and buf:
            keep = buf[-overlap_pages:]
            if sum(len(t) for _, t in keep) < max_c:
                buf = list(keep)
                chars = sum(len(t) for _, t in buf)
                start = buf[0][0]
                return
        buf = []
        chars = 0
        start = end_page + 1

    for page in range(1, total_pages + 1):
        text = pages_text.get(page)
        if text is None:
            # Unextracted page still occupies a slot — mark empty string for accounting
            text = ""
        if len(text) > max_c:
            # Flush pending pages first, then split this oversized page cleanly
            # into contiguous sub-segments so zero characters are dropped.
            if buf:
                flush(page - 1, keep_overlap=False)
            chunks = [text[i : i + max_c] for i in range(0, len(text), max_c)]
            total_parts = len(chunks)
            for part_i, chunk in enumerate(chunks, start=1):
                header_block = _format_page_block(page, chunk, page_manifest)
                seg_text = f"[Part {part_i}/{total_parts}]\n{header_block}"
                seg_idx = len(segments) + 1
                segments.append(
                    {
                        "segment_id": f"seg_{seg_idx:04d}_p{page}-{page}_part{part_i}",
                        "solicitation_id": solicitation_id,
                        "document_id": document_id,
                        "document_version": document_version,
                        "page_start": page,
                        "page_end": page,
                        "part_index": part_i,
                        "part_total": total_parts,
                        "document_refs": _doc_refs_for([page]),
                        "char_count": len(seg_text),
                        "text": seg_text,
                        "analyzed": False,
                        "independent_checked": False,
                    }
                )
            start = page + 1
            continue
        if chars + len(text) > max_c and buf:
            flush(page - 1)
        if not buf:
            start = page
        buf.append((page, text))
        chars += len(text)
    if buf:
        flush(total_pages, keep_overlap=False)
    return segments


def assert_no_false_complete(ledger: dict[str, Any]) -> dict[str, Any]:
    """Hard rule: paused/incomplete/unreconciled coverage cannot report complete review.

    Exception: when pages_analyzed, independent review, all segments, and
    reconciliation already cover the full package, a leftover budget_paused
    stamp must not erase that work.
    """
    summary = coverage_summary(ledger)
    pages_total = int(summary.get("pages_total") or 0)
    pages_done = int(summary.get("pages_analyzed") or 0)
    pages_indep = int(summary.get("pages_independent_review") or 0)
    segs_total = int(summary.get("segments_total") or 0)
    segs_done = int(summary.get("segments_analyzed") or 0)
    all_segs_done = (segs_total == 0) or (segs_done >= segs_total)
    reconciled = bool(summary.get("reconciliation_complete")) and not ledger.get("resumable_in_progress")
    fully_covered = (
        pages_total > 0
        and pages_done >= pages_total
        and pages_indep >= pages_total
        and all_segs_done
        and reconciled
        and not ledger.get("prep_truncated")
    )
    if fully_covered:
        ledger.pop("budget_paused", None)
        ledger.pop("pause_reason", None)
        for d in ledger.get("documents") or []:
            if isinstance(d, dict):
                d.pop("budget_paused", None)
                d.pop("pause_reason", None)
        summary = coverage_summary(ledger)
        return summary
    if (
        ledger.get("budget_paused")
        or ledger.get("resumable_in_progress")
        or not reconciled
        or any(d.get("budget_paused") for d in (ledger.get("documents") or []))
    ):
        summary["complete_document_review"] = False
        summary["bid_readiness_document_gate"] = "BLOCKED"
        summary["false_complete_prevented"] = True
    return summary
