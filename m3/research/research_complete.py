"""Canonical research-complete evaluation — Documents Read ≠ Research Complete.

Owner strategy (2026-12-04): reading solicitation pages is only one component.
Research-complete means every practical automated research channel has been
exhausted. Exhausted does not mean every fact was obtained — missing items
must be recorded with sources checked and material impact. Unknown mandatory
requirements fail the gate. Never invent facts.

Worth Reviewing requires research-complete AND commercial viability.
Bid-ready remains a separate readiness stage (firm quote + prelim financing + docs).
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any

from m3.models import Opportunity

# Pipeline completion tokens (auto_pipeline.completed) for each research channel.
_CHANNEL_TOKENS = {
    "value": "value_research",
    "historical": "historical_pricing",
    "competitive": "competitive_intel",
    "supplier": "supplier_research",
    "prelim_financial": "prelim_financial",
    "package": "package_retrieval",
    "dual_pass": "dual_pass_review",
}


def _raw(opp: Opportunity) -> dict[str, Any]:
    return opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def normalize_award_type(raw: str | None) -> str:
    """Map model/free-text award labels onto the research-complete vocabulary.

    Dual-pass often returns valid award language that the gate rejected as
    ``award_basis_extraction_failed`` (e.g. ``low_price_technically_acceptable``
    vs ``lowest_…``, ``multiple_award``, IDIQ prose). That produced fake
    "incomplete buying profile" blockers when the profile was already filled.
    """
    text = str(raw or "").strip()
    if not text:
        return "unknown"
    key = (
        text.lower()
        .replace("-", "_")
        .replace("/", " ")
        .replace(".", " ")
    )
    key = "_".join(key.split())
    aliases = {
        "unknown": "unknown",
        "all_or_none": "all_or_none",
        "per_line_item": "per_line_item",
        "single_total_price": "single_total_price",
        "lot_or_group": "lot_or_group",
        "brand_name_only": "brand_name_only",
        "lowest_price_technically_acceptable": "lowest_price_technically_acceptable",
        "low_price_technically_acceptable": "lowest_price_technically_acceptable",
        "lpta": "lowest_price_technically_acceptable",
        "single_award": "single_award",
        "multiple_award": "multiple_award",
        "multi_award": "multiple_award",
        "basis_for_award_stated": "basis_for_award_stated",
        "comparative_best_value": "comparative_best_value",
        "comparative_evaluation": "comparative_best_value",
        "best_value": "comparative_best_value",
        "indefinite_delivery": "indefinite_delivery",
        "indefinite_delivery_indefinite_quantity": "indefinite_delivery",
        "idiq": "indefinite_delivery",
    }
    if key in aliases:
        return aliases[key]
    if "all_or_none" in key or "allornone" in key:
        return "all_or_none"
    if "per_line" in key or "line_item" in key or "item_by_item" in key:
        return "per_line_item"
    if "lpta" in key or "lowest_price" in key or "low_price_technically" in key:
        return "lowest_price_technically_acceptable"
    if "comparative" in key or "best_value" in key:
        return "comparative_best_value"
    if "single_award" in key or "make_a_single_award" in key:
        return "single_award"
    if "idiq" in key or "indefinite_delivery" in key:
        return "indefinite_delivery"
    if "multiple_award" in key or "multi_award" in key:
        return "multiple_award"
    if "lot" in key and "group" in key:
        return "lot_or_group"
    if "lump" in key or "single_total" in key:
        return "single_total_price"
    # Free-text but clearly stated — do not treat as extraction failure.
    if len(text) >= 12 and text.lower() not in {"unknown", "n/a", "na", "none"}:
        return "basis_for_award_stated"
    return "unknown"


def shipping_terms_ok(ship: dict[str, Any]) -> tuple[bool, str, str]:
    """Return (ok, fob, freight). FOB destination implies contractor freight."""
    fob = str(ship.get("fob") or "unknown").strip().lower() or "unknown"
    freight = str(ship.get("freight_paid_by") or "unknown").strip().lower() or "unknown"
    status = str(ship.get("status") or "").strip().lower()
    destination = str(ship.get("destination") or "").strip()
    delivery_days = str(ship.get("delivery_days") or "").strip()
    evidence = str(ship.get("evidence") or "").strip().lower()
    if status in {"not_applicable", "na"} or freight == "not_applicable":
        return True, fob, freight
    # Dual often leaves fob=unknown while capturing a delivery place (e.g. AFB).
    if fob in {"", "unknown", "none", "n/a", "na"}:
        if destination and destination.lower() not in {"unknown", "n/a", "na", "none"}:
            fob = "destination"
        elif "fob destination" in evidence or "f.o.b. destination" in evidence:
            fob = "destination"
        elif "fob origin" in evidence or "f.o.b. origin" in evidence:
            fob = "origin"
        elif delivery_days and destination:
            fob = "destination"
    if fob in {"destination", "fob_destination", "dest"}:
        fob = "destination"
        if freight in {"", "unknown", "none", "n/a", "na"}:
            freight = "contractor_prices_include_delivery"
    if fob in {"origin", "fob_origin"}:
        fob = "origin"
    if freight in {"contractor", "seller", "vendor", "buyer_includes_freight"}:
        freight = "contractor_prices_include_delivery"
    if freight in {"buyer", "government_pays", "gov"}:
        freight = "government"
    ok = fob not in {"", "unknown"} and freight not in {"", "unknown"}
    return ok, fob, freight


def _step_ran(completed: list[Any], token: str, payload: dict[str, Any]) -> bool:
    if token in completed:
        return True
    if payload.get("at"):
        return True
    return False


def _deadline_open(opp: Opportunity) -> bool:
    dl = getattr(opp, "deadline_at", None)
    if dl is None:
        return False
    if dl.tzinfo is None:
        dl = dl.replace(tzinfo=timezone.utc)
    return dl >= datetime.now(timezone.utc)


def _documents_read(dual: dict[str, Any]) -> bool:
    """True when OpenAI dual-pass coverage finished (not research-complete).

    Owner rule 2026-12-05: deterministic / local schedule extraction is assist
    only. Documents are "read" only after comprehensive OpenAI analysis of the
    solicitation package with verifiable page coverage.
    """
    if not isinstance(dual, dict) or not dual:
        return False
    if dual.get("document_understanding_method") == "deterministic":
        return False
    if dual.get("openai_skipped_reason"):
        return False
    prep = dual.get("package_prep") if isinstance(dual.get("package_prep"), dict) else {}
    if prep.get("truncated") or prep.get("docs_omitted"):
        return False
    cov = dual.get("coverage") if isinstance(dual.get("coverage"), dict) else {}
    if not cov:
        summary = dual.get("summary") if isinstance(dual.get("summary"), dict) else {}
        cov = summary.get("coverage") if isinstance(summary.get("coverage"), dict) else {}
    method = str(dual.get("document_understanding_method") or "").lower()
    openai_method = method in {"openai_dual_pass", "openai", "openai_four_phase"}
    cov_openai_shaped = bool(
        isinstance(cov, dict)
        and cov
        and int(cov.get("pages_analyzed") or 0) > 0
        and cov.get("pass1_complete")
        and cov.get("pass2_complete")
    )
    openai_proof = openai_method or cov_openai_shaped or bool(
        dual.get("paid_calls") or dual.get("analyzed_at") or dual.get("actual_cost_usd")
    )
    if isinstance(cov, dict) and cov:
        pages_total = int(cov.get("pages_total") or 0)
        return bool(
            openai_proof
            and pages_total > 0
            and cov.get("pass1_complete")
            and cov.get("pass2_complete")
            and cov.get("inventory_complete")
            and not cov.get("budget_paused")
            and int(cov.get("pages_analyzed") or 0) >= pages_total
            and int(cov.get("pages_independent_review") or 0) >= pages_total
            and dual.get("document_understanding_method") != "deterministic"
        )
    # Legacy OpenAI stamp without coverage ledger — require explicit review_complete
    # from the OpenAI path (never bare complete=True / deterministic leftovers).
    if dual.get("review_complete") is True:
        return openai_method
    return False


def _usable_line_items(dual: dict[str, Any]) -> list[dict[str, Any]]:
    items = dual.get("line_items")
    if not isinstance(items, list):
        return []
    from m3.research.auto_pipeline import line_description_is_debris

    usable: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if line_description_is_debris(it.get("description")):
            continue
        if not str(it.get("quantity") or "").strip():
            continue
        usable.append(it)
    return usable


def _profile_attempted(dual: dict[str, Any]) -> bool:
    if dual.get("line_item_profile_attempted_at"):
        return True
    # Presence of award/shipping objects means the profile pass ran (even if empty/unknown).
    if dual.get("award_basis") is not None or dual.get("shipping_delivery") is not None:
        return True
    return isinstance(dual.get("line_items"), list)


def _line_items_status(dual: dict[str, Any]) -> dict[str, Any]:
    """Line-item extraction — empty after attempt is AI failure, not a Sam phone list.

    Owner correction (2026-12-04): missing line items / shipping / award basis after
    dual-pass almost certainly means the info is in the documents and extraction
    failed. That is incomplete research that must be retried — never treated as
    an honest exhausted gap that dumps outreach on Sam.
    ``line_items_complete=True`` with zero usable lines is a lie, never success.
    """
    usable = _usable_line_items(dual)
    attempted = _profile_attempted(dual)
    if usable:
        return {
            "status": "pass",
            "count": len(usable),
            "marked_complete": bool(dual.get("line_items_complete")),
        }
    if not attempted:
        return {
            "status": "incomplete",
            "detail": "line_item_profile_not_attempted",
            "count": 0,
            "needs_retry": True,
        }
    return {
        "status": "incomplete",
        "detail": "line_item_extraction_failed",
        "count": 0,
        "needs_retry": True,
        "marked_complete_lie": bool(dual.get("line_items_complete")),
        "note": "Likely present in solicitation documents — dual-pass failed to extract.",
    }


def _amendment_unresolved(raw: dict[str, Any]) -> bool:
    listing = _as_dict(raw.get("listing_change_watch"))
    reasons = list(listing.get("last_change_reasons") or [])
    try:
        from m3.research.change_watch import listing_change_reasons_are_material
    except Exception:  # noqa: BLE001
        listing_change_reasons_are_material = None  # type: ignore[assignment]

    # Deadline-only listing diffs must not sticky-block research-complete.
    if reasons and listing_change_reasons_are_material is not None:
        if not listing_change_reasons_are_material(reasons):
            return False

    if raw.get("material_change_detected") or raw.get("needs_owner_review"):
        return True
    if listing.get("change_unresolved"):
        return True
    return False


_SET_ASIDE_PROGRAMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("edwosb", re.compile(r"(?i)\bEDWOSB\b|economically\s+disadvantaged\s+wom")),
    ("wosb", re.compile(r"(?i)\bWOSB\b|women[\s-]owned")),
    ("sdvosb", re.compile(r"(?i)\bSDVOSB\b|service[\s-]disabled")),
    ("vosb", re.compile(r"(?i)\bVOSB\b|veteran[\s-]owned")),
    ("hubzone", re.compile(r"(?i)hub\s*zone")),
    ("8a", re.compile(r"(?i)\b8\s*\(\s*a\s*\)|\b8a\b")),
    ("small_business", re.compile(r"(?i)small\s+business|\bSBA\b|\bSBP\b|\bSB\b")),
)


def set_aside_eligibility(set_aside: Any) -> dict[str, Any]:
    """Required program from the *selected* set-aside vs Sam's configured eligibility.

    Owner Stage A policy: unrestricted / no set-aside / full-and-open is not
    pursued. Missing/unknown set-aside stays blocked until evidence resolves it —
    never treat silence as a pass.
    """
    text = str(set_aside or "").strip()
    if not text:
        return {
            "status": "blocked",
            "required_program": "unknown",
            "set_aside": None,
            "detail": "set_aside_unknown_not_pass",
        }
    if re.search(r"(?i)^(?:none|n/?a|no\s+set[\s-]?aside|full\s+and\s+open|unrestricted)", text):
        return {
            "status": "blocked",
            "required_program": None,
            "set_aside": text,
            "detail": "unrestricted_competition_not_pursued",
        }
    required = next((name for name, rx in _SET_ASIDE_PROGRAMS if rx.search(text)), "unrecognized")
    from m3.config import get_settings

    held = {p.strip().lower() for p in str(get_settings().m3_set_aside_eligibility or "").split(",") if p.strip()}
    if required in held:
        return {"status": "pass", "required_program": required, "set_aside": text}
    return {
        "status": "blocked",
        "required_program": required,
        "set_aside": text,
        "detail": "set_aside_eligibility_not_confirmed",
    }


def evaluate_research_completion(opp: Opportunity) -> dict[str, Any]:
    """Return the canonical research-complete result for an opportunity.

    Statuses per check: pass | exhausted | incomplete | missing | blocked.
    ``ok`` is True only when every practical automated channel is pass/exhausted
    and no mandatory unknowns remain.
    """
    raw = _raw(opp)
    state = _as_dict(raw.get("auto_pipeline"))
    completed = list(state.get("completed") or [])

    value = _as_dict(raw.get("value_research"))
    hist = _as_dict(raw.get("historical_research"))
    competitive = _as_dict(raw.get("competitive_intel"))
    supplier = _as_dict(raw.get("supplier_research"))
    prelim = _as_dict(raw.get("prelim_financial"))
    pkg = _as_dict(raw.get("package_retrieval"))
    dual = _as_dict(raw.get("dual_pass"))
    award = _as_dict(dual.get("award_basis"))
    ship = _as_dict(dual.get("shipping_delivery"))

    checks: dict[str, dict[str, Any]] = {}
    blockers: list[str] = []
    unknowns: list[str] = []
    missing: list[str] = []
    exhausted_incomplete: list[str] = []

    # --- Value ---
    if not value:
        checks["value"] = {"status": "missing", "detail": "value_research_not_run"}
        missing.append("value_research")
        blockers.append("value_research_missing")
    elif not (
        _step_ran(completed, _CHANNEL_TOKENS["value"], value)
        or value.get("class")
        or value.get("amount") is not None
    ):
        checks["value"] = {"status": "incomplete", "detail": "value_research_incomplete"}
        missing.append("value_research")
        blockers.append("value_research_incomplete")
    elif value.get("class") == "value_unknown" and not value.get("sources_exhausted"):
        checks["value"] = {
            "status": "incomplete",
            "detail": "pricing_sources_not_exhausted",
            "sources_checked": value.get("sources_checked") or [],
        }
        missing.append("value_pricing_sources")
        blockers.append("value_sources_incomplete")
    else:
        status = "exhausted" if value.get("class") == "value_unknown" else "pass"
        checks["value"] = {
            "status": status,
            "class": value.get("class"),
            "amount": value.get("amount"),
            "sources_exhausted": bool(value.get("sources_exhausted")),
        }
        if status == "exhausted":
            exhausted_incomplete.append("contract_value_unknown_after_source_exhaustion")

    # --- Historical awards / pricing ---
    # Empty stub blobs (usable_unit_prices=0, awards=[]) are NOT a completed search.
    hist_ran = _step_ran(completed, _CHANNEL_TOKENS["historical"], hist) or bool(
        hist.get("research_outcome")
        or hist.get("searched")
        or hist.get("research_plan")
        or int(hist.get("usable_unit_prices") or 0) > 0
        or (
            isinstance(hist.get("awards"), list)
            and len(hist.get("awards") or []) > 0
        )
    )
    if not hist:
        checks["historical"] = {"status": "missing", "detail": "historical_research_not_run"}
        missing.append("historical_award_research")
        blockers.append("historical_pricing_not_searched")
    elif not hist_ran:
        checks["historical"] = {"status": "incomplete", "detail": "historical_research_incomplete"}
        missing.append("historical_award_research")
        blockers.append("historical_pricing_incomplete")
    else:
        awards = hist.get("awards") if isinstance(hist.get("awards"), list) else []
        usable = int(hist.get("usable_unit_prices") or 0)
        outcome = str(hist.get("research_outcome") or "")
        if usable > 0 or outcome == "usable_evidence":
            status = "pass"
        elif outcome == "temporary_technical_failure":
            status = "incomplete"
            missing.append("historical_award_research")
            blockers.append("historical_pricing_technical_failure")
        elif outcome == "partial":
            # Exact product hits without verified quantity — searched, not priced.
            status = "exhausted"
            exhausted_incomplete.append("exact_historical_match_without_verified_unit_price")
        elif awards or outcome == "search_complete_no_relevant_results":
            status = "exhausted"
            exhausted_incomplete.append("no_comparable_historical_unit_prices_found")
        else:
            status = "exhausted"
            exhausted_incomplete.append("no_comparable_historical_awards_found")
        checks["historical"] = {
            "status": status,
            "usable_unit_prices": usable,
            "award_count": len(awards),
            "research_outcome": outcome or None,
            "errors": hist.get("errors") or [],
            # Owner policy: research is mandatory; exact award is not.
            "exact_match_required": False,
            "exact_historical_match_not_required": True,
            "do_not_auto_reject_when_unavailable": True,
        }

    # --- Competitive intel ---
    competitive_ran = _step_ran(completed, _CHANNEL_TOKENS["competitive"], competitive) or bool(
        competitive.get("research_outcome")
        or competitive.get("prior_winners")
        or competitive.get("winner_classifications")
        or competitive.get("awards")
    )
    if not competitive or not competitive_ran:
        checks["competitive"] = {"status": "missing", "detail": "competitive_intel_not_run"}
        missing.append("competitive_bidding_information")
        blockers.append("competitive_intel_missing")
    else:
        winners = competitive.get("prior_winners") if isinstance(competitive.get("prior_winners"), list) else []
        independent = bool(competitive.get("independent_reseller_signal"))
        checks["competitive"] = {
            "status": "pass" if independent or winners else "exhausted",
            "prior_winners": winners,
            "independent_reseller_signal": independent,
            "exact_or_verified_award_count": competitive.get("exact_or_verified_award_count"),
            "research_outcome": competitive.get("research_outcome"),
            "note": competitive.get("note"),
        }
        if not winners:
            exhausted_incomplete.append("no_prior_winners_identified")
        elif not independent:
            exhausted_incomplete.append("prior_winners_without_independent_reseller_evidence")

    # --- Supplier / catalog ---
    if not supplier and _CHANNEL_TOKENS["supplier"] not in completed:
        checks["supplier"] = {"status": "missing", "detail": "supplier_research_not_run"}
        missing.append("supplier_identification")
        blockers.append("supplier_research_missing")
    else:
        match_count = int(supplier.get("match_count") or 0)
        catalog = supplier.get("catalog_matches") or []
        api_ok = int(supplier.get("api_price_ok_count") or 0)
        public_prices = int(supplier.get("public_prices_obtained") or 0)
        priced = api_ok > 0 or public_prices > 0 or bool(supplier.get("research_usable"))
        outcome = str(supplier.get("research_outcome") or "")
        if priced or outcome == "usable_evidence":
            status = "pass"
        elif outcome == "temporary_technical_failure":
            status = "incomplete"
            missing.append("supplier_pricing_research")
            blockers.append("supplier_pricing_technical_failure")
        elif match_count or catalog or outcome == "partial":
            # Identified suppliers / URLs without retrieved prices.
            status = "exhausted"
            exhausted_incomplete.append("supplier_identified_without_retrieved_price")
        else:
            status = "exhausted"
            exhausted_incomplete.append("no_supplier_or_catalog_match_yet")
        checks["supplier"] = {
            "status": status,
            "match_count": match_count,
            "catalog_match_count": len(catalog) if isinstance(catalog, list) else 0,
            "api_price_ok_count": api_ok,
            "public_prices_obtained": public_prices,
            "research_outcome": outcome or None,
            "note": supplier.get("note"),
        }

    # --- Preliminary financial ---
    if not prelim and _CHANNEL_TOKENS["prelim_financial"] not in completed:
        checks["prelim_financial"] = {
            "status": "missing",
            "detail": "prelim_financial_not_run",
        }
        missing.append("preliminary_profitability_and_financing")
        blockers.append("prelim_financial_missing")
    else:
        checks["prelim_financial"] = {
            "status": "pass" if prelim.get("ok") else "exhausted",
            "ok": bool(prelim.get("ok")),
            "reason": prelim.get("reason"),
            "hypothetical_target_costs": bool(prelim.get("hypothetical_target_costs")),
            "verified_supplier_quote": bool(prelim.get("verified_supplier_quote")),
        }
        if not prelim.get("ok"):
            exhausted_incomplete.append(
                prelim.get("reason") or "prelim_financial_no_supported_revenue"
            )

    # --- Package / documents downloaded ---
    # Owner bar: missing documents prevent research completion. Status flags /
    # text excerpts alone are not enough — need resolvable non-empty bytes.
    downloaded = int(pkg.get("downloaded_count") or 0)
    case = raw.get("case") if isinstance(raw.get("case"), dict) else {}
    package_docs = case.get("package_docs") if isinstance(case.get("package_docs"), list) else []
    try:
        from m3.research.document_integrity import opportunity_has_durable_document_bytes

        integrity = opportunity_has_durable_document_bytes(opp)
    except Exception as exc:
        integrity = {
            "ok": False,
            "durable_files": 0,
            "reason": f"{type(exc).__name__}:{exc}"[:120],
        }
    durable_files = int(integrity.get("durable_files") or 0)
    # Soft legacy signal only for diagnostics — does not grant a pass.
    local_meta_docs = sum(
        1
        for row in package_docs
        if isinstance(row, dict)
        and (
            str(row.get("download_status") or "") == "downloaded"
            or str(row.get("extraction") or "").startswith("ok")
            or int(row.get("chars") or 0) > 0
        )
    )
    if integrity.get("ok") and durable_files > 0:
        checks["documents_downloaded"] = {
            "status": "pass",
            "downloaded_count": max(downloaded, durable_files),
            "identified_count": pkg.get("identified_count"),
            "package_id": pkg.get("package_id"),
            "durable_files": durable_files,
            "integrity": integrity,
        }
    else:
        checks["documents_downloaded"] = {
            "status": "missing" if not pkg else "incomplete",
            "ok": bool(pkg.get("ok")),
            "downloaded_count": downloaded,
            "durable_files": durable_files,
            "meta_docs_without_bytes": local_meta_docs,
            "phantom_claimed": bool(integrity.get("phantom_claimed")),
            "integrity": integrity,
            "detail": "durable_document_bytes_required",
        }
        missing.append("solicitation_documents")
        blockers.append("documents_not_downloaded")
        if integrity.get("phantom_claimed"):
            blockers.append("phantom_package_no_bytes")

    # --- Documents read (OpenAI dual-pass coverage) ---
    docs_read = _documents_read(dual)
    prep = dual.get("package_prep") if isinstance(dual.get("package_prep"), dict) else {}
    cov = dual.get("coverage") if isinstance(dual.get("coverage"), dict) else {}
    checks["documents_read"] = {
        "status": "pass" if docs_read else ("incomplete" if dual else "missing"),
        "review_complete": bool(dual.get("review_complete")),
        "dual_complete_flag": bool(dual.get("complete")),
        "document_understanding_method": dual.get("document_understanding_method"),
        "pages_total": cov.get("pages_total"),
        "pages_analyzed": cov.get("pages_analyzed"),
        "pages_independent_review": cov.get("pages_independent_review"),
        "actual_cost_usd": dual.get("actual_cost_usd"),
        "model": dual.get("model"),
        "note": "OpenAI package analysis required — deterministic assist is not documents-read",
    }
    checks["package_coverage"] = {
        "status": (
            "pass"
            if docs_read
            else (
                "incomplete"
                if prep or cov
                else "missing"
            )
        ),
        "documents_identified": prep.get("documents_identified"),
        "documents_downloaded": prep.get("documents_downloaded"),
        "documents_extracted": prep.get("documents_extracted"),
        "documents_failed": prep.get("documents_failed"),
        "pages_prepared": prep.get("pages_total"),
        "pages_extracted": prep.get("pages_extracted"),
        "pages_failed": prep.get("pages_failed"),
        "pages_submitted_analyzed": cov.get("pages_analyzed"),
        "truncated_prep": bool(prep.get("truncated")),
        "budget_paused": bool(cov.get("budget_paused")),
        "package_content_hash": dual.get("package_content_hash") or prep.get("package_content_hash"),
        "analyzed_at": dual.get("analyzed_at") or dual.get("at"),
    }
    if not docs_read:
        missing.append("full_solicitation_analysis")
        blockers.append("documents_not_openai_reviewed")
        if prep.get("truncated"):
            blockers.append("package_prep_truncated")
        if cov.get("budget_paused"):
            blockers.append("openai_coverage_budget_paused")

    # --- Line items / award / shipping (buying profile) ---
    # Owner correction: blanks here after dual-pass are extraction failures.
    # The answers are probably in the documents. Do NOT invent Sam outreach.
    # Research stays incomplete until extraction is retried successfully.
    extraction_failures: list[str] = []
    line_status = _line_items_status(dual)
    checks["line_items"] = line_status
    if line_status.get("status") != "pass":
        missing.append("line_item_extraction")
        blockers.append(str(line_status.get("detail") or "line_item_extraction_failed"))
        if line_status.get("needs_retry"):
            extraction_failures.append("line_items")

    award_type = normalize_award_type(award.get("type") if award else None)
    _KNOWN_AWARD = {
        "all_or_none",
        "per_line_item",
        "single_total_price",
        "lot_or_group",
        "brand_name_only",
        "lowest_price_technically_acceptable",
        "single_award",
        "multiple_award",
        "indefinite_delivery",
        "basis_for_award_stated",
        "comparative_best_value",
    }
    # Dual often leaves type=unknown while evidence/package already states LPTA /
    # comparative best-value (Kubota dump trucks). Heal from evidence + package text.
    if award_type not in _KNOWN_AWARD:
        evidence_blob = " ".join(
            str(x)
            for x in (
                (award or {}).get("evidence"),
                (award or {}).get("type"),
                (award or {}).get("notes"),
            )
            if x
        )
        healed = normalize_award_type(evidence_blob) if evidence_blob else "unknown"
        try:
            from m3.research.buying_profile_extract import extract_award_basis

            if healed == "unknown" and evidence_blob:
                det = extract_award_basis(evidence_blob)
                if det:
                    healed = normalize_award_type(det.get("type"))
            if healed == "unknown":
                # Package excerpt beats stale "no terminology" dual evidence.
                try:
                    from m3.research.auto_pipeline import _package_excerpt_blob

                    pkg_blob = _package_excerpt_blob(opp) or ""
                except Exception:
                    pkg_blob = ""
                if pkg_blob.strip():
                    det = extract_award_basis(pkg_blob)
                    if det:
                        healed = normalize_award_type(det.get("type"))
                        if healed in _KNOWN_AWARD and isinstance(dual, dict):
                            dual["award_basis"] = {
                                **dict(award or {}),
                                **det,
                                "type": healed,
                                "healed_from": "package_excerpt",
                            }
        except Exception:
            pass
        if healed in _KNOWN_AWARD:
            award_type = healed
    if award_type in _KNOWN_AWARD:
        checks["award_basis"] = {"status": "pass", "type": award_type}
    else:
        checks["award_basis"] = {
            "status": "incomplete",
            "type": "unknown",
            "detail": "award_basis_extraction_failed",
            "needs_retry": True,
            "note": (
                "Award basis = how the buyer awards (per line item, all-or-none, "
                "lot/group, or single total). Unknown after dual-pass is extraction "
                "failure — usually stated in the solicitation."
            ),
        }
        missing.append("award_basis_extraction")
        blockers.append("award_basis_extraction_failed")
        extraction_failures.append("award_basis")

    ship_ok, fob, freight = shipping_terms_ok(ship if ship else {})
    ship_status = str(ship.get("status") or "") if ship else ""
    ship_na = ship_status in {"not_applicable", "na"} or freight == "not_applicable"
    if ship_ok:
        checks["shipping"] = {
            "status": "pass",
            "fob": fob,
            "freight_paid_by": freight,
            "destination": ship.get("destination") if ship else None,
            "delivery_days": ship.get("delivery_days") if ship else None,
        }
    elif ship_na:
        checks["shipping"] = {
            "status": "pass",
            "fob": fob,
            "freight_paid_by": freight,
            "detail": "shipping_not_applicable",
            "note": "Solicitation states shipping terms are not applicable or N/A.",
        }
    else:
        checks["shipping"] = {
            "status": "incomplete",
            "fob": fob,
            "freight_paid_by": freight,
            "destination": ship.get("destination") if ship else None,
            "delivery_days": ship.get("delivery_days") if ship else None,
            "detail": "shipping_extraction_failed",
            "needs_retry": True,
            "note": (
                "Shipping/FOB is usually in the solicitation. Dual-pass failed to "
                "extract it — not an automatic Sam outreach task."
            ),
        }
        missing.append("shipping_extraction")
        blockers.append("shipping_extraction_failed")
        extraction_failures.append("shipping")

    # Requirement ledger: a legacy bug stored every extracted requirement as
    # not_yet_reviewed, so unresolved==identified on almost every completed
    # read. That is NOT 65 Sam outreach tasks. Only buying-profile extraction
    # failures (above) hard-stop research-complete.
    cov = dual.get("coverage") if isinstance(dual.get("coverage"), dict) else {}
    if not cov:
        summary = dual.get("summary") if isinstance(dual.get("summary"), dict) else {}
        cov = summary.get("coverage") if isinstance(summary.get("coverage"), dict) else {}
    try:
        req_unresolved = int((cov or {}).get("requirements_unresolved") or 0)
        req_identified = int((cov or {}).get("requirements_identified") or 0)
    except Exception:
        req_unresolved, req_identified = 0, 0
    clarifications = [c for c in (dual.get("clarifications") or []) if isinstance(c, dict)]
    ledger_artifact = bool(
        req_unresolved and req_identified and req_unresolved >= req_identified
    )
    critical = dual.get("critical_requirements") if isinstance(dual.get("critical_requirements"), dict) else {}
    hard_req = False
    if isinstance(critical, dict):
        if critical.get("first_article"):
            hard_req = True
        for row in critical.get("registration_certification") or []:
            if re.search(r"(?i)DD\s*2345|\bJCP\b|export\s+controlled", str(row)):
                hard_req = True
                break
    checks["mandatory_requirements"] = {
        "status": "incomplete" if hard_req else "pass",
        "critical_requirements": critical,
        "requirements_identified": req_identified,
        "requirements_unresolved_ledger": req_unresolved,
        "clarifications": len(clarifications),
        "legacy_unresolved_equals_identified": ledger_artifact,
        "note": (
            "Specialized inspection / export-controlled TDP remain incomplete — "
            "not auto-cleared by dual-pass ledger."
            if hard_req
            else (
                "Ledger unresolved==identified is a dual-pass status artifact on older "
                "rows (requirements never marked identified_in_source). Not owner "
                "outreach. Buying-profile blanks are handled as extraction_failures."
            )
        ),
    }
    if hard_req:
        blockers.append("mandatory_specialized_or_restricted_requirement")
        unknowns.append("specialized_inspection_or_jcp")
    if ledger_artifact:
        exhausted_incomplete.append(
            "legacy_dual_pass_requirement_ledger_unresolved_equals_identified"
        )

    if _amendment_unresolved(raw):
        checks["amendments"] = {"status": "blocked", "detail": "unresolved_government_change"}
        blockers.append("unresolved_amendment_or_material_change")
        unknowns.append("solicitation_amendment")
    else:
        checks["amendments"] = {"status": "pass"}

    elig = set_aside_eligibility(getattr(opp, "set_aside", None))
    checks["eligibility"] = elig
    if elig["status"] != "pass":
        blockers.append(f"set_aside_eligibility_not_confirmed:{elig['required_program']}")
        unknowns.append("set_aside_eligibility")

    if raw.get("known_disqualifying_obligation"):
        checks["disqualifying"] = {"status": "blocked"}
        blockers.append("known_disqualifying_obligation")
    else:
        checks["disqualifying"] = {"status": "pass"}

    ok_statuses = {"pass", "exhausted"}
    research_complete = all(c.get("status") in ok_statuses for c in checks.values())

    documents_read = bool(checks.get("documents_read", {}).get("status") == "pass")

    return {
        "ok": research_complete,
        "research_complete": research_complete,
        "documents_read": documents_read,
        "deadline_open": _deadline_open(opp),
        "checks": checks,
        "blockers": sorted(set(blockers)),
        "unknowns": sorted(set(unknowns)),
        "missing": sorted(set(missing)),
        "exhausted_incomplete": sorted(set(exhausted_incomplete)),
        "extraction_failures": sorted(set(extraction_failures)),
        "needs_profile_retry": bool(extraction_failures),
        "note": (
            "Research-complete means practical automated research succeeded. "
            "Documents read is only page coverage. Blank line items / shipping / "
            "award basis after dual-pass means extraction failed — retry, do not "
            "hand Sam a fake clarification list."
        ),
    }


def build_research_package(opp: Opportunity) -> dict[str, Any]:
    """Consolidated Worth Reviewing / Hunt package — evidence Sam can act on."""
    raw = _raw(opp)
    completion = evaluate_research_completion(opp)
    value = _as_dict(raw.get("value_research"))
    hist = _as_dict(raw.get("historical_research"))
    competitive = _as_dict(raw.get("competitive_intel"))
    supplier = _as_dict(raw.get("supplier_research"))
    prelim = _as_dict(raw.get("prelim_financial"))
    dual = _as_dict(raw.get("dual_pass"))
    economics = _as_dict(prelim.get("economics"))

    awards = hist.get("awards") if isinstance(hist.get("awards"), list) else []
    winners: list[str] = []
    for a in awards:
        if isinstance(a, dict):
            name = a.get("awardee") or a.get("recipient_name") or a.get("winner")
            if name:
                winners.append(str(name))
    if not winners and isinstance(competitive.get("prior_winners"), list):
        winners = [str(w) for w in competitive["prior_winners"] if w]

    clarifications = [
        c for c in (dual.get("clarifications") or []) if isinstance(c, dict)
    ]
    manual_actions: list[str] = []
    if completion.get("needs_profile_retry") or completion.get("extraction_failures"):
        fails = ", ".join(completion.get("extraction_failures") or []) or "buying profile"
        manual_actions.append(
            f"SOFTWARE RETRY REQUIRED — dual-pass extraction failed ({fails}). "
            "Answers are likely in the solicitation documents; do not treat blanks "
            "as buyer/supplier outreach yet."
        )
    if int(supplier.get("match_count") or 0) == 0:
        manual_actions.append("Identify and contact suppliers for firm quotes on exact line items.")
    else:
        manual_actions.append("Obtain firm supplier quotes for matched suppliers (pricing, stock, lead time, credit).")
    if prelim.get("hypothetical_target_costs") or not prelim.get("verified_supplier_quote"):
        manual_actions.append("Replace hypothetical landed-cost targets with confirmed supplier pricing.")
    # Only surface clarifications that are not the generic award/shipping extraction noise.
    real_clarifications = [
        c
        for c in clarifications
        if "award basis" not in str(c.get("what_is_unknown") or "").lower()
        and "shipping" not in str(c.get("what_is_unknown") or "").lower()
    ]
    if real_clarifications and not completion.get("needs_profile_retry"):
        manual_actions.append("Resolve outstanding solicitation clarifications before bidding.")
    for item in completion.get("exhausted_incomplete") or []:
        if "extraction_failed" in item or "unresolved_extraction" in item:
            continue
        manual_actions.append(f"Review exhausted gap: {item}")
    if not completion.get("needs_profile_retry"):
        manual_actions.append("Confirm financing pathway and requirements with lender/supplier credit.")
        manual_actions.append("Owner pricing decision and bid approval — no automatic submission.")

    line_items = [
        {
            "description": it.get("description"),
            "quantity": it.get("quantity"),
            "uom": it.get("uom"),
            "mpn": it.get("mpn"),
            "nsn": it.get("nsn"),
            "manufacturer": it.get("manufacturer"),
            "specs": it.get("specs"),
            "page_ref": it.get("page_ref"),
        }
        for it in (dual.get("line_items") or [])
        if isinstance(it, dict)
    ]

    return {
        "opportunity_summary": {
            "id": str(getattr(opp, "id", "") or ""),
            "solicitation_number": getattr(opp, "solicitation_number", None),
            "title": getattr(opp, "display_title", None) or getattr(opp, "title", None),
            "buyer": getattr(opp, "buyer_name", None),
            "source_key": getattr(opp, "source_key", None),
            "official_url": getattr(opp, "official_url", None),
            "deadline_at": (
                opp.deadline_at.isoformat()
                if getattr(opp, "deadline_at", None) is not None
                else None
            ),
            "set_aside": getattr(opp, "set_aside", None),
            "readiness_stage": getattr(opp, "readiness_stage", None),
            "estimated_value": value.get("amount"),
            "value_class": value.get("class"),
            "line_items": line_items,
        },
        "qualification_summary": {
            "research_complete": completion["research_complete"],
            "documents_read": completion["documents_read"],
            "deadline_open": completion["deadline_open"],
            "blockers": completion["blockers"],
            "missing": completion["missing"],
            "exhausted_incomplete": completion["exhausted_incomplete"],
            "award_basis": _as_dict(dual.get("award_basis")),
            "shipping": _as_dict(dual.get("shipping_delivery")),
        },
        "historical_research": {
            "usable_unit_prices": hist.get("usable_unit_prices"),
            "award_count": len(awards),
            "prior_winners": winners[:12],
            "independent_reseller_signal": bool(competitive.get("independent_reseller_signal")),
            "awards": awards[:8],
            "note": competitive.get("note"),
        },
        "supplier_and_product": {
            "match_count": int(supplier.get("match_count") or 0),
            "matches": (supplier.get("matches") or [])[:8],
            "catalog_matches": (supplier.get("catalog_matches") or [])[:8],
            "line_items": line_items,
            "public_or_catalog_pricing_note": (
                "Catalog/public matches only where present; firm quote still required for bid-ready."
            ),
        },
        "financial_research": {
            "estimated_selling_price": value.get("amount") or prelim.get("proposed_revenue"),
            "max_total_landed_cost": prelim.get("max_total_landed_cost"),
            "max_landed_per_unit": prelim.get("max_landed_per_unit"),
            "gross_margin": economics.get("gross_margin"),
            "financing_fees_estimated": economics.get("financing_fees"),
            "financing_assumption": economics.get("financing_assumption"),
            "projected_pre_tax_profit": economics.get("projected_pre_tax_profit"),
            "hypothetical_target_costs": bool(prelim.get("hypothetical_target_costs")),
            "verified_supplier_quote": bool(prelim.get("verified_supplier_quote")),
            "commercially_viable_modeled": economics.get("commercially_viable"),
            "note": (
                "Preliminary planning only until firm supplier quote and financing confirmation."
            ),
        },
        "remaining_manual_actions": manual_actions,
        "evidence_and_uncertainty": {
            "official_url": getattr(opp, "official_url", None),
            "value_sources_checked": value.get("sources_checked") or [],
            "value_sources_exhausted": bool(value.get("sources_exhausted")),
            "clarifications": clarifications[:12],
            "missing": completion["missing"],
            "unknowns": completion["unknowns"],
            "exhausted_incomplete": completion["exhausted_incomplete"],
            "checks": completion["checks"],
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def worth_reviewing_prerequisites_from_completion(
    completion: dict[str, Any],
) -> dict[str, bool]:
    """Back-compat boolean map used by older callers/tests."""
    checks = completion.get("checks") or {}
    return {
        "deadline_open": bool(completion.get("deadline_open")),
        "historical_pricing_searched": checks.get("historical", {}).get("status")
        in {"pass", "exhausted"},
        "documents_downloaded": checks.get("documents_downloaded", {}).get("status") == "pass",
        "documents_openai_reviewed": bool(completion.get("documents_read")),
        "line_items_accounted": checks.get("line_items", {}).get("status") == "pass",
        "award_basis_known": checks.get("award_basis", {}).get("status") == "pass",
        "shipping_terms_known": checks.get("shipping", {}).get("status") == "pass",
        "research_complete": bool(completion.get("research_complete")),
        "value_researched": checks.get("value", {}).get("status") in {"pass", "exhausted"},
        "competitive_researched": checks.get("competitive", {}).get("status")
        in {"pass", "exhausted"},
        "supplier_researched": checks.get("supplier", {}).get("status") in {"pass", "exhausted"},
        "prelim_financial_researched": checks.get("prelim_financial", {}).get("status")
        in {"pass", "exhausted"},
        "mandatory_requirements_clear": checks.get("mandatory_requirements", {}).get("status")
        == "pass",
        "amendments_clear": checks.get("amendments", {}).get("status") == "pass",
    }
