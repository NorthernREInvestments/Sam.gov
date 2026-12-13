"""Persistent research-completion checklist — highest-priority redesign gate.

Owner rule (2026-12-12): M3 never stops researching because it has enough for a
preliminary recommendation. Full research requires every checklist item to reach
a terminal status with evidence. Application logic enforces completeness — an
AI claim that research is done is never enough.

Statuses (exact owner vocabulary):
  Not Started | In Progress | Verified | Not Applicable | Pending External Confirmation
  | Information Unavailable | Disqualifying Requirement Found

GO (supplier-quote-ready) requires every *mandatory* item Verified or
Not Applicable (with explanation). Information Unavailable is allowed only for
non-blocking items (e.g. historical pricing) when potential profitability can
otherwise be established. Budget/time exhaustion never implies GO.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm.attributes import flag_modified

from m3.models import Opportunity

STATUS_NOT_STARTED = "Not Started"
STATUS_IN_PROGRESS = "In Progress"
STATUS_VERIFIED = "Verified"
STATUS_NA = "Not Applicable"
STATUS_PENDING_EXT = "Pending External Confirmation"
STATUS_UNAVAILABLE = "Information Unavailable"
STATUS_DISQUALIFYING = "Disqualifying Requirement Found"

TERMINAL_OK = frozenset({STATUS_VERIFIED, STATUS_NA})
# Historical pricing alone may be unavailable without blocking GO.
NON_BLOCKING_IF_UNAVAILABLE = frozenset(
    {
        "historical_award_pricing",
        "previous_winning_contractor",
        "commercial_pricing_research",
    }
)

# (key, label, mandatory_for_go)
CHECKLIST_SPEC: list[tuple[str, str, bool]] = [
    ("solicitation_and_attachments", "Complete solicitation and all attachments", True),
    ("amendments_and_qa", "All amendments and government Q&A", True),
    ("openai_every_page", "OpenAI evaluation of every page of every applicable document", True),
    ("sb_reseller_eligibility", "Small-business and reseller eligibility", True),
    ("nonmanufacturer_rule", "Nonmanufacturer Rule applicability", True),
    ("licensing", "Licensing requirements", True),
    ("insurance_bonding", "Insurance and bonding requirements", True),
    ("inspection_testing_install", "Inspection, testing and installation requirements", True),
    ("country_of_origin", "Country-of-origin and compliance requirements", True),
    ("product_specs_models", "Exact product specifications and model numbers", True),
    ("quantities_accessories", "Quantities and required accessories", True),
    ("shipping_destinations", "Exact shipping addresses and quantities per destination", True),
    ("delivery_deadlines", "Delivery deadlines and lead-time requirements", True),
    ("packaging_freight", "Packaging, freight and unloading requirements", True),
    ("acceptance_payment", "Government acceptance and payment terms", True),
    ("submission_and_co", "Submission instructions and contracting officer information", True),
    ("historical_award_pricing", "Historical award pricing and competition research", True),
    ("previous_winning_contractor", "Previous winning contractor identification", True),
    ("commercial_pricing_research", "Commercial pricing research", True),
    ("verified_suppliers", "Verified supplier identification and contact information", True),
    ("potential_profitability", "Potential profitability", True),
    ("prelim_financing_feasibility", "Preliminary financing feasibility", True),
]

_KEY = "research_checklist"


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _raw(opp: Opportunity) -> dict[str, Any]:
    return opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}


def _blank_item(key: str, label: str, mandatory: bool) -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "mandatory_for_go": mandatory,
        "status": STATUS_NOT_STARTED,
        "explanation": "",
        "evidence": [],
        "sources": [],
        "search_attempts": [],
        "updated_at": None,
    }


def ensure_checklist_skeleton(opp: Opportunity) -> dict[str, Any]:
    """Create durable checklist structure without wiping prior item evidence."""
    raw = _raw(opp)
    prior = raw.get(_KEY) if isinstance(raw.get(_KEY), dict) else {}
    items_in = prior.get("items") if isinstance(prior.get("items"), dict) else {}
    items: dict[str, dict[str, Any]] = {}
    for key, label, mandatory in CHECKLIST_SPEC:
        base = _blank_item(key, label, mandatory)
        old = items_in.get(key) if isinstance(items_in.get(key), dict) else {}
        if old:
            base.update({k: old[k] for k in old if k not in {"key", "label", "mandatory_for_go"}})
            base["key"] = key
            base["label"] = label
            base["mandatory_for_go"] = mandatory
        items[key] = base
    out = {
        "version": 1,
        "updated_at": prior.get("updated_at"),
        "paused_reason": prior.get("paused_reason"),
        "resume_cursor": prior.get("resume_cursor"),
        "items": items,
        "last_audit": prior.get("last_audit"),
    }
    return out


def set_item(
    checklist: dict[str, Any],
    key: str,
    *,
    status: str,
    explanation: str = "",
    evidence: list[Any] | None = None,
    sources: list[Any] | None = None,
    search_attempts: list[Any] | None = None,
) -> None:
    items = checklist.setdefault("items", {})
    row = items.get(key) if isinstance(items.get(key), dict) else None
    if row is None:
        for k, label, mandatory in CHECKLIST_SPEC:
            if k == key:
                row = _blank_item(k, label, mandatory)
                break
        if row is None:
            row = _blank_item(key, key, True)
    row["status"] = status
    if explanation:
        row["explanation"] = str(explanation)[:2000]
    if evidence is not None:
        row["evidence"] = list(evidence)[:40]
    if sources is not None:
        row["sources"] = list(sources)[:40]
    if search_attempts is not None:
        row["search_attempts"] = list(search_attempts)[:40]
    row["updated_at"] = _utc()
    items[key] = row
    checklist["updated_at"] = _utc()


def _map_legacy_status(legacy: str, *, detail: str = "") -> str:
    s = str(legacy or "").strip().lower()
    if s in {"pass", "verified", "ok"}:
        return STATUS_VERIFIED
    if s in {"not_applicable", "na", "n/a"}:
        return STATUS_NA
    if s in {"exhausted", "unavailable", "information_unavailable"}:
        return STATUS_UNAVAILABLE
    if s in {"incomplete", "in_progress", "running"}:
        return STATUS_IN_PROGRESS
    if s in {"blocked", "disqualifying"}:
        return STATUS_DISQUALIFYING
    if s in {"pending", "pending_external"}:
        return STATUS_PENDING_EXT
    if s in {"missing", "not_started", ""}:
        return STATUS_NOT_STARTED
    if detail and "disqualif" in detail.lower():
        return STATUS_DISQUALIFYING
    return STATUS_IN_PROGRESS


def _extract_poc_from_durable_docs(opp: Opportunity) -> dict[str, Any]:
    """Best-effort free POC pull from durable PDFs (no OpenAI)."""
    import re
    from pathlib import Path

    out: dict[str, Any] = {}
    try:
        from m3.research.document_integrity import opportunity_has_durable_document_bytes

        durable = opportunity_has_durable_document_bytes(opp)
    except Exception:
        return out
    if not durable.get("ok"):
        return out
    paths = [Path(p) for p in (durable.get("sample_paths") or []) if p]
    # Also scan package folder when sample_paths thin.
    try:
        raw = _raw(opp)
        pkg = raw.get("sam_documents") if isinstance(raw.get("sam_documents"), dict) else {}
        root = pkg.get("storage_dir") or pkg.get("package_dir")
        if root:
            root_p = Path(str(root))
            if root_p.is_dir():
                paths.extend(sorted(root_p.glob("*.pdf"))[:6])
    except Exception:
        pass
    seen: set[str] = set()
    text_bits: list[str] = []
    for path in paths[:6]:
        key = str(path)
        if key in seen or not path.is_file() or path.suffix.lower() != ".pdf":
            continue
        seen.add(key)
        try:
            from pypdf import PdfReader

            reader = PdfReader(str(path))
            chunk = "\n".join((pg.extract_text() or "") for pg in reader.pages[:10])
            if chunk.strip():
                text_bits.append(chunk)
        except Exception:
            continue
    blob = "\n".join(text_bits)
    if not blob.strip():
        return out
    emails = re.findall(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", blob)
    # Prefer .mil / .gov buying-office contacts over vendor emails.
    ranked = sorted(
        dict.fromkeys(emails),
        key=lambda e: (0 if e.lower().endswith((".mil", ".gov")) else 1, e.lower()),
    )
    if ranked:
        out["email"] = ranked[0][:180]
    poc = re.search(
        r"(?is)(?:point of contact|poc|contracting officer)\s*[:\-]\s*([A-Z][a-zA-Z.\-']+(?:\s+[A-Z][a-zA-Z.\-']+){0,4})",
        blob,
    )
    if poc:
        out["name"] = re.sub(r"\s+", " ", poc.group(1)).strip()[:120]
        out["contracting_officer"] = out["name"]
    phone = re.search(
        r"(?i)(?:phone|tel|telephone)\s*[:\-]?\s*(\(?\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4})",
        blob,
    )
    if phone:
        out["phone"] = phone.group(1)[:40]
    return out


def sync_checklist_from_evidence(opp: Opportunity) -> dict[str, Any]:
    """Derive checklist statuses from existing raw_evidence + research_complete checks.

    Preserves manual overrides marked ``owner_locked`` on an item.
    Does not invent findings — only maps what is already stored.
    """
    from m3.research.research_complete import evaluate_research_completion

    checklist = ensure_checklist_skeleton(opp)
    raw = _raw(opp)
    completion = evaluate_research_completion(opp)
    checks = completion.get("checks") if isinstance(completion.get("checks"), dict) else {}

    def _set(key: str, legacy_check: dict[str, Any] | None, *, na_ok: bool = False) -> None:
        item = checklist["items"].get(key) or {}
        if item.get("owner_locked"):
            return
        lc = legacy_check if isinstance(legacy_check, dict) else {}
        status = _map_legacy_status(str(lc.get("status") or ""), detail=str(lc.get("detail") or ""))
        if na_ok and status == STATUS_UNAVAILABLE and lc.get("not_applicable"):
            status = STATUS_NA
        explanation = str(lc.get("detail") or lc.get("note") or lc.get("reason") or item.get("explanation") or "")
        evidence: list[Any] = []
        # Prefer already-shaped evidence blobs; do not wrap them under {"evidence": ...}
        # (that broke completion_audit's real-evidence check).
        raw_ev = lc.get("evidence")
        if isinstance(raw_ev, list):
            evidence.extend([x for x in raw_ev if isinstance(x, dict)])
        elif isinstance(raw_ev, dict) and raw_ev:
            evidence.append(raw_ev)
        for k in ("pages_analyzed", "documents_downloaded", "amount", "usable_unit_prices", "line_count"):
            if lc.get(k) not in (None, "", [], {}):
                evidence.append({k: lc.get(k)})
        sources = list(lc.get("sources_checked") or lc.get("sources") or [])
        attempts = list(lc.get("errors") or lc.get("search_attempts") or [])
        set_item(
            checklist,
            key,
            status=status,
            explanation=explanation,
            evidence=evidence or None,
            sources=sources or None,
            search_attempts=attempts or None,
        )

    # Package / docs / OpenAI pages — attachments require durable bytes (not docs-read alone).
    docs_dl = checks.get("documents_downloaded") if isinstance(checks.get("documents_downloaded"), dict) else {}
    if docs_dl.get("status") == "pass" and int(docs_dl.get("durable_files") or docs_dl.get("downloaded_count") or 0) > 0:
        _set(
            "solicitation_and_attachments",
            {
                **docs_dl,
                "detail": "durable_document_bytes_on_volume",
                "evidence": [
                    {
                        "durable_files": docs_dl.get("durable_files"),
                        "downloaded_count": docs_dl.get("downloaded_count"),
                        "package_id": docs_dl.get("package_id"),
                    }
                ],
            },
        )
    else:
        _set(
            "solicitation_and_attachments",
            {
                "status": docs_dl.get("status") or "missing",
                "detail": docs_dl.get("detail") or "durable_document_bytes_required",
                "downloaded_count": docs_dl.get("downloaded_count") or 0,
            },
        )
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    # Coverage ledger — needed for openai_every_page, amendments, and N/A gates.
    _cov_early = dual.get("coverage") if isinstance(dual.get("coverage"), dict) else {}
    if not _cov_early and isinstance(dual.get("summary"), dict):
        _cov_early = (
            dual.get("summary").get("coverage")
            if isinstance(dual.get("summary").get("coverage"), dict)
            else {}
        )
    _pt_early = int(_cov_early.get("pages_total") or 0)
    _pa_early = int(_cov_early.get("pages_analyzed") or 0)
    _p2_early = int(_cov_early.get("pages_independent_review") or 0)
    _coverage_complete_early = bool(
        _pt_early > 0
        and _pa_early >= _pt_early
        and _p2_early >= _pt_early
        and _cov_early.get("pass1_complete")
        and _cov_early.get("pass2_complete")
        and not _cov_early.get("budget_paused")
        and not (isinstance(dual.get("package_prep"), dict) and dual["package_prep"].get("truncated"))
    )
    amends = dual.get("amendments") or raw.get("amendment_alert") or {}
    if isinstance(amends, dict) and amends and (
        amends.get("items") or amends.get("count") or amends.get("summary") or amends.get("checked")
    ):
        _set(
            "amendments_and_qa",
            {
                "status": "pass",
                "detail": "amendments_tracked",
                "evidence": [{"amendments": True, "keys": list(amends.keys())[:12]}],
            },
        )
    elif _coverage_complete_early:
        _set(
            "amendments_and_qa",
            {
                "status": "pass",
                "detail": "no_amendments_or_qa_found_after_full_document_review",
                "evidence": [
                    {
                        "complete_document_review": True,
                        "pages_analyzed": _pa_early,
                        "pages_total": _pt_early,
                        "pages_independent_review": _p2_early,
                    }
                ],
            },
        )
    elif checks.get("package_coverage", {}).get("status") == "pass":
        _set(
            "amendments_and_qa",
            {
                "status": "incomplete",
                "detail": "amendments_not_confirmed_separately",
            },
        )
    else:
        _set("amendments_and_qa", {"status": "missing", "detail": "amendments_not_checked"})
    docs_read = checks.get("documents_read") if isinstance(checks.get("documents_read"), dict) else {}
    _pt = int(_cov_early.get("pages_total") or 0)
    _pa = int(_cov_early.get("pages_analyzed") or 0)
    _p2 = int(_cov_early.get("pages_independent_review") or 0)
    openai_ev = [
        {
            "pages_analyzed": _pa,
            "pages_total": _pt,
            "pages_independent_review": _p2,
            "pass1_complete": _cov_early.get("pass1_complete"),
            "pass2_complete": _cov_early.get("pass2_complete"),
            "complete_document_review": _cov_early.get("complete_document_review"),
            "method": dual.get("document_understanding_method"),
            "documents_total": _cov_early.get("documents_total"),
            "documents_retrieved": _cov_early.get("documents_retrieved"),
        }
    ]
    if docs_read.get("status") == "pass" and _pt > 0 and _pa >= _pt and _p2 >= _pt:
        _set(
            "openai_every_page",
            {
                "status": "pass",
                "detail": "openai_all_pages_both_passes",
                "evidence": openai_ev,
                "pages_analyzed": _pa,
            },
        )
    elif _pa > 0:
        _set(
            "openai_every_page",
            {
                "status": "incomplete",
                "detail": "openai_page_coverage_incomplete",
                "evidence": openai_ev,
            },
        )
    else:
        _set(
            "openai_every_page",
            {
                "status": "missing",
                "detail": "openai_every_page_not_started",
                "evidence": openai_ev,
            },
        )

    # Eligibility: resolve selected set-aside from package text; never FAR menus.
    from m3.research.extract_fields import extract_set_aside_decision
    from m3.research.research_complete import set_aside_eligibility as _set_aside_eligibility

    _dual_summary = dual.get("summary") if isinstance(dual.get("summary"), dict) else {}
    package_blob = " ".join(
        [
            str(raw.get("package_text") or "")[:40000],
            str((raw.get("doc_capture") or {}).get("extracted_text") or "")[:40000]
            if isinstance(raw.get("doc_capture"), dict)
            else "",
        ]
    )
    sa_decision = extract_set_aside_decision(package_blob) if package_blob.strip() else {}
    set_aside_val = (
        sa_decision.get("set_aside")
        or getattr(opp, "set_aside", None)
        or raw.get("set_aside")
        or dual.get("set_aside")
        or _dual_summary.get("set_aside")
    )
    # Persist corrected extraction onto the opportunity when evidence is clear.
    if sa_decision.get("set_aside") and sa_decision.get("source") in {
        "sf18_or_checkbox_not_set_aside",
        "sf1449_acquisition_unrestricted",
        "sf18_is_set_aside",
        "checked_program_mark",
    }:
        try:
            if str(getattr(opp, "set_aside", "") or "") != str(sa_decision["set_aside"]):
                opp.set_aside = str(sa_decision["set_aside"])[:80]
                opp.set_aside_verified = True
        except Exception:
            pass
    elig_sa = _set_aside_eligibility(set_aside_val)
    if elig_sa.get("status") != "pass":
        _set(
            "sb_reseller_eligibility",
            {
                "status": "disqualifying",
                "detail": str(elig_sa.get("detail") or f"set_aside_ineligible:{elig_sa.get('required_program')}"),
                "evidence": [
                    {
                        "set_aside": str(set_aside_val or "")[:120],
                        "required_program": elig_sa.get("required_program"),
                        "source": sa_decision.get("source"),
                        "evidence": sa_decision.get("evidence"),
                    }
                ],
            },
        )
    elif set_aside_val:
        _set(
            "sb_reseller_eligibility",
            {
                "status": "pass",
                "detail": f"set_aside:{set_aside_val}",
                "evidence": [
                    {
                        "set_aside": str(set_aside_val)[:120],
                        "required_program": elig_sa.get("required_program"),
                        "source": sa_decision.get("source"),
                        "evidence": sa_decision.get("evidence"),
                    }
                ],
            },
        )
    else:
        _set(
            "sb_reseller_eligibility",
            {
                "status": "incomplete",
                "detail": "set_aside_unknown_need_selected_checkbox_evidence",
                "evidence": [{"note": "missing_evidence_not_pass"}],
            },
        )

    reqs = dual.get("critical_requirements") if isinstance(dual.get("critical_requirements"), dict) else {}
    ledger = dual.get("coverage_ledger") if isinstance(dual.get("coverage_ledger"), dict) else {}
    cov = dual.get("coverage") if isinstance(dual.get("coverage"), dict) else {}
    if not cov and isinstance(dual.get("summary"), dict):
        cov = dual.get("summary").get("coverage") if isinstance(dual.get("summary").get("coverage"), dict) else {}
    # Full dual-pass document review — N/A for absent topics only when every
    # page of every document was actually analyzed (never missing→pass).
    pages_total = int(cov.get("pages_total") or 0)
    pages_ai = int(cov.get("pages_analyzed") or 0)
    pages_p2 = int(cov.get("pages_independent_review") or 0)
    coverage_complete = bool(
        pages_total > 0
        and pages_ai >= pages_total
        and pages_p2 >= pages_total
        and cov.get("pass1_complete")
        and cov.get("pass2_complete")
        and not cov.get("budget_paused")
        and not (isinstance(dual.get("package_prep"), dict) and dual["package_prep"].get("truncated"))
    )
    full_doc_review = bool(
        coverage_complete
        and (
            dual.get("review_complete")
            or dual.get("complete")
            or cov.get("complete_document_review")
            or int(cov.get("requirements_unresolved") or 0) == 0
        )
    )
    _REQ_ALIASES = {
        "inspection_testing": (
            "inspection_testing",
            "testing_inspection",
            "inspection_testing_install",
            "first_article",
        ),
        "nonmanufacturer_rule": ("nonmanufacturer_rule", "nmr", "non_manufacturer_rule"),
        "licensing": ("licensing", "licenses", "registration_certification"),
        "insurance_bonding": ("insurance_bonding", "bonding", "insurance"),
        "country_of_origin": ("country_of_origin", "coo", "buy_american", "taa"),
    }

    def _req_blob(name: str) -> Any:
        for alias in _REQ_ALIASES.get(name, (name,)):
            if alias in reqs:
                return reqs.get(alias)
            if alias in ledger:
                return ledger.get(alias)
        return None

    def _req_status(name: str) -> dict[str, Any]:
        blob = _req_blob(name)
        if isinstance(blob, list):
            if not blob:
                # Empty findings ≠ N/A unless every page of every doc was reviewed.
                if full_doc_review and coverage_complete:
                    return {
                        "status": "not_applicable",
                        "detail": f"{name}_none_found_after_full_review",
                        "not_applicable": True,
                        "evidence": [
                            {
                                "empty_list": True,
                                "pages_analyzed": pages_ai,
                                "pages_total": pages_total,
                                "pages_independent_review": pages_p2,
                            }
                        ],
                    }
                return {
                    "status": "incomplete",
                    "detail": f"{name}_empty_list_missing_coverage_not_na",
                    "evidence": [
                        {
                            "empty_list": True,
                            "pages_analyzed": pages_ai,
                            "pages_total": pages_total,
                            "coverage_complete": coverage_complete,
                        }
                    ],
                }
            blob_txt = " ".join(str(x) for x in blob[:12]).lower()
            if any(
                tok in blob_txt
                for tok in ("first article", "dd 2345", "dd2345", "export controlled", " jcp ")
            ):
                return {
                    "status": "pending_external",
                    "detail": f"{name}_specialized_or_restricted_data",
                    "evidence": [{"findings": blob[:8], "count": len(blob)}],
                }
            return {
                "status": "pass",
                "detail": f"{name}_findings",
                "evidence": [{"findings": blob[:8], "count": len(blob)}],
            }
        if not isinstance(blob, dict) or not blob:
            if full_doc_review and coverage_complete:
                return {
                    "status": "not_applicable",
                    "detail": f"{name}_not_stated_after_full_document_review",
                    "not_applicable": True,
                    "evidence": [
                        {
                            "pages_analyzed": pages_ai,
                            "pages_total": pages_total,
                            "pages_independent_review": pages_p2,
                            "complete_document_review": True,
                        }
                    ],
                }
            return {
                "status": "incomplete",
                "detail": f"{name}_not_extracted_missing_evidence_not_na",
                "evidence": [
                    {
                        "pages_analyzed": pages_ai,
                        "pages_total": pages_total,
                        "coverage_complete": coverage_complete,
                    }
                ],
            }
        if blob.get("disqualifying") or blob.get("status") == "fail":
            return {
                "status": "disqualifying",
                "detail": str(blob.get("detail") or blob.get("evidence") or name)[:500],
                "evidence": [blob],
            }
        if blob.get("not_applicable") or blob.get("status") in {"na", "not_applicable"}:
            return {"status": "not_applicable", "detail": str(blob.get("detail") or "not_applicable")[:500], "not_applicable": True}
        if blob.get("status") in {"pass", "clear", "ok"} or blob.get("evidence"):
            return {"status": "pass", "detail": str(blob.get("detail") or "")[:500], "evidence": [blob]}
        if blob.get("unknown") or blob.get("status") == "unknown":
            return {"status": "incomplete", "detail": str(blob.get("detail") or "unknown")[:500]}
        if full_doc_review:
            return {
                "status": "not_applicable",
                "detail": f"{name}_not_stated_after_full_document_review",
                "not_applicable": True,
                "evidence": [blob],
            }
        return {"status": "missing", "detail": f"{name}_not_extracted"}

    for key, req_name in (
        ("nonmanufacturer_rule", "nonmanufacturer_rule"),
        ("licensing", "licensing"),
        ("insurance_bonding", "insurance_bonding"),
        ("inspection_testing_install", "inspection_testing"),
        ("country_of_origin", "country_of_origin"),
    ):
        _set(key, _req_status(req_name), na_ok=True)

    # Product / logistics from dual-pass line items / shipping
    lines = dual.get("line_items") if isinstance(dual.get("line_items"), list) else []
    if lines:
        set_item(
            checklist,
            "product_specs_models",
            status=STATUS_VERIFIED if any(isinstance(x, dict) and (x.get("description") or x.get("mpn")) for x in lines) else STATUS_IN_PROGRESS,
            explanation="from dual_pass.line_items",
            evidence=[{"line_count": len(lines)}],
            sources=["dual_pass"],
        )
        qty_ok = any(isinstance(x, dict) and x.get("quantity") not in (None, "", "unknown") for x in lines)
        set_item(
            checklist,
            "quantities_accessories",
            status=STATUS_VERIFIED if qty_ok else STATUS_IN_PROGRESS,
            explanation="quantities from line items" if qty_ok else "quantities incomplete",
            evidence=[{"line_count": len(lines)}],
            sources=["dual_pass"],
        )
    else:
        _set("product_specs_models", {"status": "missing", "detail": "line_items_missing"})
        _set("quantities_accessories", {"status": "missing", "detail": "line_items_missing"})

    ship = dual.get("shipping_delivery") if isinstance(dual.get("shipping_delivery"), dict) else {}
    ship_check = checks.get("shipping_delivery") or {
        "status": "pass" if ship else "missing",
        "detail": "shipping_from_dual_pass" if ship else "shipping_missing",
        "evidence": [ship] if ship else [],
    }
    if ship and (ship.get("destination") or ship.get("fob")):
        ship_check = {
            "status": "pass",
            "detail": "shipping_from_dual_pass",
            "evidence": [ship],
        }
    _set("shipping_destinations", ship_check, na_ok=True)
    if ship.get("delivery_days") or ship.get("delivery_date"):
        _set("delivery_deadlines", {"status": "pass", "detail": "delivery_deadline_from_dual_pass", "evidence": [ship]}, na_ok=True)
    elif full_doc_review and ship:
        _set(
            "delivery_deadlines",
            {
                "status": "not_applicable",
                "detail": "delivery_deadline_not_stated_after_full_document_review",
                "not_applicable": True,
                "evidence": [ship],
            },
            na_ok=True,
        )
    else:
        _set("delivery_deadlines", {"status": "incomplete", "detail": "delivery_deadline_unknown"}, na_ok=True)
    _set("packaging_freight", ship_check, na_ok=True)

    award = dual.get("award_basis") if isinstance(dual.get("award_basis"), dict) else {}
    _set(
        "acceptance_payment",
        {
            "status": "pass" if (dual.get("payment_terms") or award) else "missing",
            "detail": "payment_or_award_basis" if (dual.get("payment_terms") or award) else "acceptance_payment_missing",
            "evidence": [{"award_basis": award}] if award else [],
        },
    )
    # Opportunity has no contact_email column — pull from listing/raw/dual-pass,
    # then free-extract POC emails from durable PDFs when dual-pass finished
    # without stamping a contracting officer (common SAM gap).
    buyer = raw.get("buyer") if isinstance(raw.get("buyer"), dict) else {}
    listing_contacts = (
        raw.get("listing_contacts") if isinstance(raw.get("listing_contacts"), dict) else {}
    )
    contact_email = (
        getattr(opp, "contact_email", None)
        or raw.get("contact_email")
        or raw.get("buyer_email")
        or raw.get("poc_email")
        or buyer.get("email")
        or listing_contacts.get("email")
    )
    co_name = (
        dual.get("contracting_officer")
        or listing_contacts.get("name")
        or listing_contacts.get("contracting_officer")
    )
    if not contact_email and not co_name and full_doc_review:
        try:
            extracted = _extract_poc_from_durable_docs(opp)
            if extracted.get("email") or extracted.get("name"):
                listing_contacts = {**listing_contacts, **extracted, "source": "durable_pdf_poc"}
                raw["listing_contacts"] = listing_contacts
                try:
                    opp.raw_evidence = raw
                    flag_modified(opp, "raw_evidence")
                except Exception:
                    pass
                contact_email = extracted.get("email") or contact_email
                co_name = extracted.get("name") or co_name
        except Exception:
            pass
    _set(
        "submission_and_co",
        {
            "status": "pass"
            if (contact_email or co_name or dual.get("submission_instructions"))
            else "incomplete",
            "detail": "co_or_submission",
            "evidence": [
                {
                    "contact_email": contact_email,
                    "contracting_officer": co_name,
                    "buyer_name": getattr(opp, "buyer_name", None),
                }
            ],
        },
    )

    # Historical / competitive intel (winners are intel only — never supplier contacts).
    hist_research = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
    hist_pricing = raw.get("historical_pricing") if isinstance(raw.get("historical_pricing"), dict) else {}
    competitive = raw.get("competitive_intel") if isinstance(raw.get("competitive_intel"), dict) else {}
    hist_awards = list(hist_research.get("awards") or hist_pricing.get("awards") or [])
    hist_prices = int(
        hist_research.get("usable_unit_prices")
        or hist_pricing.get("usable_unit_prices")
        or 0
    )
    if hist_prices > 0 or any(
        isinstance(a, dict) and (a.get("unit_price") not in (None, "") or a.get("amount") not in (None, ""))
        for a in hist_awards[:12]
    ):
        _set(
            "historical_award_pricing",
            {
                "status": "pass",
                "detail": "historical_awards_with_pricing",
                "evidence": [{"usable_unit_prices": hist_prices, "award_count": len(hist_awards)}],
            },
        )
    elif hist_research.get("research_outcome") or hist_research.get("at") or checks.get("historical"):
        _set(
            "historical_award_pricing",
            checks.get("historical")
            or {
                "status": "unavailable",
                "detail": "historical_searched_no_usable_unit_prices",
                "evidence": [{"searched": True, "award_count": len(hist_awards)}],
            },
        )
    else:
        _set("historical_award_pricing", checks.get("historical"))

    prior_winners = list(
        competitive.get("prior_winners")
        or hist_research.get("prior_winners")
        or []
    )
    if prior_winners or competitive.get("awards") or hist_awards:
        _set(
            "previous_winning_contractor",
            {
                "status": "pass",
                "detail": "prior_winners_identified_for_competitive_intel_only",
                "evidence": [
                    {
                        "prior_winners": prior_winners[:8],
                        "note": "never_use_as_supplier_contacts",
                    }
                ],
            },
        )
    else:
        _set("previous_winning_contractor", checks.get("competitive"))

    value = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
    commercial_hits = []
    if isinstance(dual.get("commercial_prices"), list):
        commercial_hits.extend([x for x in dual.get("commercial_prices") if isinstance(x, dict)])
    cmp_ = raw.get("commercial_market_pricing") if isinstance(raw.get("commercial_market_pricing"), dict) else {}
    if isinstance(cmp_.get("hits"), list):
        commercial_hits.extend([x for x in cmp_.get("hits") if isinstance(x, dict)])
    if commercial_hits:
        _set(
            "commercial_pricing_research",
            {
                "status": "pass",
                "detail": "commercial_benchmark_hits",
                "evidence": [{"hit": commercial_hits[0], "count": len(commercial_hits)}],
            },
        )
    elif value.get("class") or checks.get("value") or checks.get("supplier"):
        # Searched path without firm commercial unit prices — unavailable is OK when profit exists.
        _set(
            "commercial_pricing_research",
            checks.get("supplier")
            or checks.get("value")
            or {
                "status": "unavailable",
                "detail": "commercial_pricing_searched_no_firm_unit_price",
                "evidence": [{"value_class": value.get("class")}],
            },
        )
    else:
        _set("commercial_pricing_research", checks.get("supplier") or checks.get("value"))
    # Supplier identification leads (name + contact/catalog) count as verified ID;
    # firm quotes are Sam's Quote Ready step, not this gate.
    # Prior award winners are never treated as prospective supplier contacts.
    supplier_research = raw.get("supplier_research") if isinstance(raw.get("supplier_research"), dict) else {}
    matches = supplier_research.get("matches") if isinstance(supplier_research.get("matches"), list) else []
    try:
        from m3.research.historical_comparison_policy import (
            collect_prior_award_winners,
            filter_suppliers_excluding_prior_winners,
        )

        hist = raw.get("historical_research") if isinstance(raw.get("historical_research"), dict) else {}
        competitive = (
            raw.get("competitive_intel") if isinstance(raw.get("competitive_intel"), dict) else {}
        )
        winners = collect_prior_award_winners(
            hist,
            competitive,
            raw.get("historical_pricing") if isinstance(raw.get("historical_pricing"), dict) else {},
        )
        matches = list(
            filter_suppliers_excluding_prior_winners(matches, winners).get("suppliers") or []
        )
    except Exception:
        pass
    usable_suppliers = [
        m
        for m in matches
        if isinstance(m, dict)
        and (m.get("name") or m.get("supplier_id"))
        and (m.get("catalog_url") or m.get("email") or m.get("phone") or m.get("website"))
    ]
    if usable_suppliers:
        _set(
            "verified_suppliers",
            {
                "status": "pass",
                "detail": "supplier_leads_identified",
                "evidence": [{"supplier": usable_suppliers[0], "count": len(usable_suppliers)}],
            },
        )
    else:
        _set("verified_suppliers", checks.get("supplier"))

    if value.get("amount") not in (None, "") or value.get("class") in {
        "supported_preliminary_estimate",
        "supported_estimate",
        "value_known",
    }:
        _set(
            "potential_profitability",
            {
                "status": "pass",
                "detail": "value_research_estimate",
                "evidence": [
                    {
                        "amount": value.get("amount"),
                        "class": value.get("class"),
                        "source": value.get("source"),
                    }
                ],
            },
        )
        _set(
            "prelim_financing_feasibility",
            {
                "status": "pass",
                "detail": "prelim_value_present_for_financing_screen",
                "evidence": [{"amount": value.get("amount"), "class": value.get("class")}],
            },
        )
    else:
        _set("potential_profitability", checks.get("prelim_financial") or checks.get("value"))
        _set("prelim_financing_feasibility", checks.get("prelim_financial"))

    # Pause / resume metadata from advanced queue + package budget
    paused = None
    adv = raw.get("advanced_research") if isinstance(raw.get("advanced_research"), dict) else {}
    pkg = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
    if pkg.get("error") or pkg.get("budget_paused"):
        paused = str(pkg.get("error") or "sam_pdf_budget_or_package_pause")[:240]
    elif completion.get("blockers"):
        # Do not treat ordinary incomplete research as "paused"
        pass
    if adv.get("paused_reason"):
        paused = str(adv.get("paused_reason"))[:240]
    checklist["paused_reason"] = paused
    if adv.get("stage"):
        checklist["resume_cursor"] = {
            "stage": adv.get("stage"),
            "admitted_at": adv.get("admitted_at"),
            "updated_at": _utc(),
        }

    return checklist


def persist_checklist(opp: Opportunity, checklist: dict[str, Any] | None = None) -> dict[str, Any]:
    cl = checklist or sync_checklist_from_evidence(opp)
    raw = _raw(opp)
    raw[_KEY] = cl
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return cl


def completion_stats(checklist: dict[str, Any]) -> dict[str, Any]:
    items = checklist.get("items") if isinstance(checklist.get("items"), dict) else {}
    total = len(CHECKLIST_SPEC)
    verified = 0
    na = 0
    unresolved_mandatory = []
    outstanding = []
    blockers = []
    disqualifying = []
    for key, label, mandatory in CHECKLIST_SPEC:
        row = items.get(key) if isinstance(items.get(key), dict) else {}
        status = str(row.get("status") or STATUS_NOT_STARTED)
        if status == STATUS_VERIFIED:
            verified += 1
        elif status == STATUS_NA:
            na += 1
        else:
            outstanding.append({"key": key, "label": label, "status": status})
        if status == STATUS_DISQUALIFYING:
            disqualifying.append({"key": key, "label": label, "explanation": row.get("explanation")})
            blockers.append(f"disqualifying:{key}")
        if mandatory and status not in TERMINAL_OK:
            if status == STATUS_UNAVAILABLE and key in NON_BLOCKING_IF_UNAVAILABLE:
                # Allowed for GO only if potential profitability otherwise established —
                # completion_audit decides; still counts against 100% display.
                pass
            else:
                unresolved_mandatory.append({"key": key, "label": label, "status": status})
                if status not in {STATUS_UNAVAILABLE} or key not in NON_BLOCKING_IF_UNAVAILABLE:
                    blockers.append(f"incomplete:{key}")

    done_like = verified + na
    # Never report 100% while mandatory unresolved (including unavailable on
    # non-exempt items, or unavailable historical when profit also missing).
    pct = int(round(100.0 * done_like / total)) if total else 0
    if unresolved_mandatory:
        pct = min(pct, 99)
    if disqualifying:
        pct = min(pct, 99)

    return {
        "total": total,
        "verified": verified,
        "not_applicable": na,
        "percent": pct,
        "outstanding": outstanding,
        "unresolved_mandatory": unresolved_mandatory,
        "disqualifying": disqualifying,
        "blockers": blockers,
        "paused_reason": checklist.get("paused_reason"),
    }


def completion_audit(opp: Opportunity, *, persist: bool = True) -> dict[str, Any]:
    """Mandatory pre-GO audit: every requirement vs evidence. Application-enforced."""
    checklist = sync_checklist_from_evidence(opp)
    stats = completion_stats(checklist)
    conflicts: list[str] = []
    unsupported: list[str] = []
    missing_docs: list[str] = []

    items = checklist.get("items") or {}
    for key, _label, mandatory in CHECKLIST_SPEC:
        row = items.get(key) if isinstance(items.get(key), dict) else {}
        status = str(row.get("status") or STATUS_NOT_STARTED)
        # Verified requires real evidence blobs — sources[] alone is not enough.
        ev = row.get("evidence")
        _EVIDENCE_KEYS = (
            "durable_files",
            "downloaded_count",
            "path",
            "storage_path",
            "sha256",
            "unit_price",
            "amount",
            "quote",
            "line_items",
            "line_count",
            "mpn",
            "pages_analyzed",
            "usable_unit_prices",
            "amendments",
            "supplier",
            "award_id",
            "chars",
            "contact_email",
            "contracting_officer",
            "prior_winners",
            "findings",
            "complete_document_review",
            "value_class",
            "class",
            "source",
            "hit",
            "count",
            "award_count",
            "buyer_name",
            "note",
            "searched",
            "detail",
            "award_basis",
            "payment_terms",
            "set_aside",
            "type",
            "page_ref",
            "keys",
        )

        def _blob_has_signal(blob: Any) -> bool:
            if not isinstance(blob, dict):
                return False
            # Unwrap accidental {"evidence": [...]} nesting from older syncs.
            nested = blob.get("evidence")
            if isinstance(nested, list) and any(_blob_has_signal(x) for x in nested):
                return True
            if isinstance(nested, dict) and _blob_has_signal(nested):
                return True
            return any(
                k in blob and blob.get(k) not in (None, "", [], {}, 0)
                for k in _EVIDENCE_KEYS
            )

        has_real_evidence = isinstance(ev, list) and any(_blob_has_signal(x) for x in ev)
        if status == STATUS_VERIFIED and not has_real_evidence:
            unsupported.append(key)
        if key in {"solicitation_and_attachments", "openai_every_page"} and status not in TERMINAL_OK:
            missing_docs.append(key)

        if mandatory and status == STATUS_NOT_STARTED:
            conflicts.append(f"never_started:{key}")

    # Historical unavailable is OK only with potential profitability Verified/NA
    hist = items.get("historical_award_pricing") or {}
    profit = items.get("potential_profitability") or {}
    hist_status = str(hist.get("status") or "")
    profit_ok = str(profit.get("status") or "") in TERMINAL_OK
    if hist_status == STATUS_UNAVAILABLE and not profit_ok:
        stats["unresolved_mandatory"].append(
            {
                "key": "historical_award_pricing",
                "label": "Historical award pricing",
                "status": hist_status,
                "note": "unavailable_without_potential_profitability",
            }
        )
        stats["blockers"].append("historical_unavailable_without_profit_signal")
        stats["percent"] = min(int(stats["percent"]), 99)

    go_ready = (
        not stats["disqualifying"]
        and not unsupported
        and not missing_docs
        and not any(
            u["key"] not in NON_BLOCKING_IF_UNAVAILABLE
            or (
                u["key"] in NON_BLOCKING_IF_UNAVAILABLE
                and not profit_ok
            )
            for u in stats["unresolved_mandatory"]
            if str(u.get("status")) != STATUS_UNAVAILABLE
            or u["key"] not in NON_BLOCKING_IF_UNAVAILABLE
            or not profit_ok
        )
    )
    # Stricter: every mandatory must be Verified/NA, except NON_BLOCKING unavailable with profit_ok
    for key, _label, mandatory in CHECKLIST_SPEC:
        if not mandatory:
            continue
        row = items.get(key) or {}
        status = str(row.get("status") or STATUS_NOT_STARTED)
        if status in TERMINAL_OK:
            continue
        if status == STATUS_UNAVAILABLE and key in NON_BLOCKING_IF_UNAVAILABLE and profit_ok:
            continue
        go_ready = False
        break

    # Qualification (IDIQ, construction, repair, chemicals, JCP/FAT, set-aside)
    # is independent of "every cell is Verified".
    qual = None
    try:
        from m3.research.quote_ready_qualification import (
            apply_qualification_stage,
            evaluate_quote_ready_qualification,
        )

        qual = evaluate_quote_ready_qualification(opp)
        if not qual.get("ok"):
            go_ready = False
            stats["blockers"] = list(stats.get("blockers") or []) + [
                f"qualification:{x.get('code')}"
                for x in list(qual.get("nogo") or []) + list(qual.get("holds") or [])
            ]
            if persist:
                apply_qualification_stage(opp, qual)
    except Exception:
        qual = None

    audit = {
        "at": _utc(),
        "go_ready": bool(go_ready),
        "percent": stats["percent"],
        "stats": stats,
        "conflicts": conflicts,
        "unsupported_assumptions": unsupported,
        "incomplete_document_coverage": missing_docs,
        "qualification": {
            "ok": bool(qual.get("ok")) if isinstance(qual, dict) else None,
            "nogo": (qual or {}).get("nogo") if isinstance(qual, dict) else [],
            "holds": (qual or {}).get("holds") if isinstance(qual, dict) else [],
        },
        "note": "Application-enforced audit — not an AI completeness claim.",
    }
    checklist["last_audit"] = audit
    if persist:
        persist_checklist(opp, checklist)
    return {
        "ok": bool(go_ready),
        "checklist": checklist,
        "audit": audit,
        **stats,
        "research_complete_for_go": bool(go_ready),
    }


def ui_payload(opp: Opportunity, *, refresh: bool = True) -> dict[str, Any]:
    """Shape for opportunity detail: percent, items, blockers, costs, pause."""
    checklist = sync_checklist_from_evidence(opp) if refresh else ensure_checklist_skeleton(opp)
    stats = completion_stats(checklist)
    cost = None
    try:
        from m3.research.budget import opportunity_cost_rollup

        # Rollup needs a session — caller may attach later; best-effort skip.
        cost = None
    except Exception:
        cost = None
    items_out = []
    items = checklist.get("items") or {}
    for key, label, mandatory in CHECKLIST_SPEC:
        row = items.get(key) if isinstance(items.get(key), dict) else _blank_item(key, label, mandatory)
        items_out.append(
            {
                "key": key,
                "label": label,
                "mandatory_for_go": mandatory,
                "status": row.get("status") or STATUS_NOT_STARTED,
                "explanation": row.get("explanation") or "",
                "evidence": row.get("evidence") or [],
                "sources": row.get("sources") or [],
                "search_attempts": row.get("search_attempts") or [],
            }
        )
    return {
        "percent": stats["percent"],
        "total": stats["total"],
        "verified": stats["verified"],
        "items": items_out,
        "outstanding": stats["outstanding"],
        "blockers": stats["blockers"],
        "disqualifying": stats["disqualifying"],
        "paused_reason": checklist.get("paused_reason"),
        "resume_cursor": checklist.get("resume_cursor"),
        "last_audit": checklist.get("last_audit"),
        "cost": cost,
        "never_100_with_gaps": True,
    }
