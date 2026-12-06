"""Find, Understand, Research, Decide.

One orchestrator. It calls the existing screen, document, historical, supplier,
valuation, and Worth functions. It does not open a second opportunity store.
The flag ``four_phase_research_enabled`` defaults off. While a four-phase step
is in progress the legacy ladder will not also advance that row.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Callable

from m3.config import get_settings
from m3.policy.qualification import classify_value_lane
from m3.research.document_cost import explain_document_cost
from m3.research.extract_fields import bind_model_lines_to_source, parse_purchasing_schedule
from m3.research.external_packages import retrieve_public_external_packages

# Production baseline solicitation numbers. Answers stay in the documents.
CALIBRATION_SOLICITATIONS = (
    "W912CH27RA053",
    "89503227QWA000760",
    "89503227QWA000759",
    "89503427QWA001352",
    "FA486127Q0003",
    "36C24W27Q0015",
    "47QMCA27Q0006",
    "W912NW27QA006",
    "89503427QWA001354",
    "W912CH27QA005",
)

# Product-sourcing relationships. Financing leads and generic "lead" rows are
# not the four established supplier relationships.
_ESTABLISHED_RELATIONSHIPS = frozenset(
    {"active", "established", "approved", "preferred", "authorized"}
)
_FINANCING_NAME_MARKERS = (
    "finance",
    "financial",
    "capital",
    "factoring",
    "funding",
    "fund",
    "lender",
    "tradecap",
    "riviera",
    "southstar",
    "compass",
    "factor",
    "govbanc",
    "dll",
)
_BUSY_TTL_SECONDS = 30 * 60


def four_phase_enabled() -> bool:
    return bool(get_settings().four_phase_research_enabled)


def _raw(opp: Any) -> dict[str, Any]:
    raw = getattr(opp, "raw_evidence", None)
    if not isinstance(raw, dict):
        raw = {}
        opp.raw_evidence = raw
    return raw


def _case(opp: Any) -> dict[str, Any]:
    raw = _raw(opp)
    case = raw.get("case")
    if not isinstance(case, dict):
        case = {}
        raw["case"] = case
    return case


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _busy_stale(case: dict[str, Any]) -> bool:
    stamp = str(case.get("busy_at") or "")
    if not stamp:
        # Undated busy after a crash/redeploy must not block forever.
        return True
    try:
        started = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return True
    age = (datetime.now(timezone.utc) - started).total_seconds()
    return age > _BUSY_TTL_SECONDS


def _clear_busy(case: dict[str, Any]) -> None:
    case["busy"] = None
    case.pop("busy_at", None)


def _set_busy(case: dict[str, Any], owner: str) -> None:
    case["busy"] = owner
    case["busy_at"] = _utc_iso()


def _source_text(opp: Any) -> str:
    raw = _raw(opp)
    case = _case(opp)
    chunks = [
        str(case.get("source_text") or ""),
        str(raw.get("package_text") or ""),
        str((raw.get("doc_capture") or {}).get("text") if isinstance(raw.get("doc_capture"), dict) else ""),
    ]
    return "\n".join(c for c in chunks if c).strip()


def _product_sourcing_suppliers(rows: list[Any]) -> list[Any]:
    """Keep established / catalog / API product sources; drop financing leads.

    A bare website on a financing lead is not a product catalog. Established
    relationships, API keys, and saved catalog URLs are the sourcing channels.
    """
    kept: list[Any] = []
    for s in rows or []:
        name = str(getattr(s, "name", "") or "").lower()
        if any(m in name for m in _FINANCING_NAME_MARKERS):
            continue
        rel = str(getattr(s, "relationship_status", "") or "").lower()
        catalog_url = str(getattr(s, "catalog_url", "") or "").strip()
        website = str(getattr(s, "website", "") or "").strip()
        has_product_channel = bool(
            getattr(s, "api_enabled", False) or catalog_url or website
        )
        if rel in _ESTABLISHED_RELATIONSHIPS or has_product_channel:
            kept.append(s)
    return kept


def _fold_site_prices_into_supplier(raw: dict[str, Any], site: dict[str, Any]) -> dict[str, Any]:
    """Make site/API/catalog hits visible to valuation before Decide."""
    supplier = raw.get("supplier_research") if isinstance(raw.get("supplier_research"), dict) else {}
    supplier = dict(supplier)
    hits = [h for h in (site.get("hits") or []) if isinstance(h, dict)]
    supplier["site_search"] = {k: v for k, v in site.items()}
    supplier["prices_found"] = int(site.get("prices_found") or 0)
    supplier["attempted_count"] = int(site.get("attempted_count") or 0)
    catalog = list(supplier.get("catalog_matches") or [])
    api_hits = list(supplier.get("api_price_lookups") or [])
    for hit in hits:
        price = hit.get("unit_price")
        if price in (None, ""):
            continue
        source = str(hit.get("source") or "")
        tier = str(hit.get("pricing_tier") or "")
        match_class = str(hit.get("match_class") or "")
        # Pricing tiers are not interchangeable:
        # imported_catalog / published_distributor, account API, and exact-MPN
        # public list prices may enter preliminary valuation. Description-window
        # retail noise stays evidence-only. None of these are firm quotes.
        if source == "imported_catalog":
            catalog.append(
                {
                    "mpn": hit.get("query"),
                    "published_price": price,
                    "supplier": hit.get("supplier"),
                    "price_basis": "published_distributor_catalog",
                    "pricing_tier": tier or "published_distributor",
                    "availability": hit.get("stock"),
                    "firm_quote": False,
                }
            )
        elif source in {"public_search", "public_page"} and match_class == "exact_mpn_window":
            catalog.append(
                {
                    "mpn": hit.get("query"),
                    "published_price": price,
                    "supplier": hit.get("supplier"),
                    "price_basis": "preliminary_public_list",
                    "pricing_tier": tier or "public_list_or_retail",
                    "availability": hit.get("stock"),
                    "firm_quote": False,
                    "url": hit.get("url"),
                }
            )
        if source in {"supplier_api", "td_synnex"} or source.startswith("api"):
            api_hits.append(
                {
                    "ok": True,
                    "unit_price": price,
                    "name": hit.get("supplier"),
                    "mpn": hit.get("query"),
                    "source": source,
                    "pricing_tier": "account_supplier_api",
                    "availability": hit.get("stock"),
                    "lead_time": hit.get("lead_time"),
                    "firm_quote": False,
                }
            )
    supplier["catalog_matches"] = catalog
    supplier["api_price_lookups"] = api_hits
    raw["supplier_research"] = supplier
    return supplier


def _next_phase(case: dict[str, Any]) -> str:
    if case.get("closed"):
        # Incomplete OpenAI coverage must not stay idle behind a soft not_worth
        # close — funnel dual seats were starving spend this way (2026-12-06).
        if case.get("openai_coverage_pending"):
            return "research"
        return "idle"
    if not case.get("find_done"):
        return "find"
    if not case.get("understand_done"):
        return "understand"
    # Owner absolute (2026-12-05): OpenAI package analysis is required before
    # research-complete / Worth. Keep returning to Research until dual-pass
    # coverage finishes (or the package is genuinely empty).
    if case.get("openai_coverage_pending"):
        return "research"
    if not case.get("research_done"):
        return "research"
    if not case.get("decide_done"):
        return "decide"
    return "idle"


def _package_has_analyzable_docs(opp: Any) -> bool:
    raw = _raw(opp)
    pr = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    prep = dual.get("package_prep") if isinstance(dual.get("package_prep"), dict) else {}
    if int(pr.get("downloaded_count") or 0) > 0:
        return True
    if int(prep.get("pages_total") or prep.get("documents_extracted") or 0) > 0:
        return True
    if dual.get("verified_local_schedule") and dual.get("line_items"):
        return True
    return bool(_source_text(opp))


def _find(opp: Any) -> dict[str, Any]:
    from m3.research.auto_pipeline import doc_research_base_criteria

    base = doc_research_base_criteria(opp)
    case = _case(opp)
    case["find"] = {
        "eligible": bool(base.get("eligible")),
        "blockers": list(base.get("blockers") or []),
        "unknown_value_rejected": False,
    }
    case["find_done"] = True
    if not base.get("eligible"):
        case["closed"] = "rejected"
        case["rejection_reasons"] = list(base.get("blockers") or [])
        case["understand_done"] = True
        case["research_done"] = True
        case["decide_done"] = True
        return {"phase": "find", "advanced": True, "closed": "rejected", "blockers": case["rejection_reasons"]}
    return {"phase": "find", "advanced": True, "phase_now": "understand"}


def _apply_schedule(opp: Any, text: str, schedule: dict[str, Any]) -> None:
    raw = _raw(opp)
    dual = raw.get("dual_pass") if isinstance(raw.get("dual_pass"), dict) else {}
    dual = dict(dual)
    lines = list(schedule.get("line_items") or [])
    dual["line_items"] = lines
    dual["incomplete_rows"] = list(schedule.get("incomplete_rows") or [])
    award = schedule.get("award_basis") or {}
    ship = schedule.get("shipping_delivery") or {}
    if award.get("type") and award.get("type") != "unknown":
        dual["award_basis"] = award
    if ship.get("fob") and ship.get("fob") != "unknown":
        dual["shipping_delivery"] = ship
    dual["verified_local_schedule"] = bool(lines) and not schedule.get("incomplete_rows")
    dual["line_items_complete"] = bool(dual["verified_local_schedule"])
    raw["dual_pass"] = dual
    opp.raw_evidence = raw


def _understand(
    db: Any,
    opp: Any,
    *,
    allow_openai: bool,
    fetch_text: Callable[..., Any] | None = None,
    fetch_bytes: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    case = _case(opp)
    raw = _raw(opp)
    text = _source_text(opp)
    package_docs: list[dict[str, Any]] = []
    # Four-phase owns orchestration, but package bytes still come from the
    # existing doc_capture / package helpers (same SAM budget + durable store).
    # Without this, Active rows stay parked on auto_pipeline doc_capture forever
    # while advance_one only runs four-phase phases.
    if db is not None and len(text) < 400:
        pr0 = raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}
        if int(pr0.get("downloaded_count") or 0) <= 0 and not pr0.get("no_attachments"):
            try:
                from m3.research.auto_pipeline import _step_doc_capture, _step_package

                _step_doc_capture(db, opp)
                _step_package(db, opp)
                raw = _raw(opp)
                text = _source_text(opp)
                case["package_retrieved_via"] = "four_phase_understand"
            except Exception as exc:  # noqa: BLE001 — understand must still grade what we have
                case["package_retrieve_error"] = f"{type(exc).__name__}:{exc}"[:160]
    if db is not None and len(text) < 400:
        from m3.research.auto_pipeline import _extract_package_text

        extracted = _extract_package_text(db, opp)
        package_docs = list(extracted.get("docs") or [])
        piece = str(extracted.get("text") or "")
        if piece:
            text = (text + "\n" + piece).strip() if text else piece
            raw["package_text"] = piece[:200000]
            # Keep package_retrieval honest when durable files are already on disk
            # even if a later SAM list-resources call failed on budget.
            pr = dict(raw.get("package_retrieval") or {})
            local_n = max(
                int(extracted.get("downloaded_count") or 0),
                len(package_docs),
                1,
            )
            if int(pr.get("downloaded_count") or 0) < local_n:
                pr["ok"] = True
                pr["downloaded_count"] = local_n
                pr["identified_count"] = max(int(pr.get("identified_count") or 0), local_n)
                pr["durable_local_repair"] = True
                if pr.get("error"):
                    pr["prior_error"] = pr.get("error")
                    pr.pop("error", None)
                raw["package_retrieval"] = pr
            opp.raw_evidence = raw

    links = list(raw.get("external_attachment_links") or [])
    if links and fetch_text is not None:
        external = retrieve_public_external_packages(
            links,
            fetch_text=fetch_text,
            fetch_bytes=fetch_bytes,
            prior=list(case.get("external_attempts") or []),
        )
        for payload in external.get("payloads") or []:
            data = payload.get("data") or b""
            if data.startswith((b"%PDF", b"PK")):
                from m3.research.package import extract_document_bytes

                fmt = "pdf" if data.startswith(b"%PDF") else "xlsx"
                extracted = extract_document_bytes(data, fmt)
                piece = str((extracted or {}).get("text") or "")
                if piece:
                    text = (text + "\n" + piece).strip()
        case["external_attempts"] = [
            {k: v for k, v in row.items() if k != "data"}
            for row in (external.get("attempts") or [])
            if isinstance(row, dict)
        ]
        case["external_blockers"] = external.get("blocked") or []
        case.pop("_fetch_text", None)
        case.pop("_fetch_bytes", None)

    digest = hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""
    amended = bool(raw.get("material_change_detected"))
    if digest and digest == case.get("corpus_hash") and case.get("schedule_verified") and not amended:
        case["understand_done"] = True
        case["document_cost"] = {
            **(case.get("document_cost") or {}),
            "actual_usd": 0,
            "actual_basis": "corpus_hash_cache_no_model_call",
        }
        return {"phase": "understand", "advanced": True, "cached": True, "phase_now": "research"}

    schedule = parse_purchasing_schedule(text) if text else {
        "line_items": [],
        "incomplete_rows": [],
        "award_basis": {"type": "unknown"},
        "shipping_delivery": {"fob": "unknown", "freight_paid_by": "unknown"},
        "complete": False,
    }
    model_cost = None
    model_attempted = bool(case.get("model_extract"))
    if text and not schedule.get("complete") and allow_openai and db is not None and not model_attempted:
        from m3.research.openai_client import analyze_quantity_text

        model = analyze_quantity_text(
            db,
            user_id=None,
            title=str(getattr(opp, "title", "") or ""),
            text=text,
            record_key=str(getattr(opp, "solicitation_number", "") or getattr(opp, "id", "")),
        )
        parsed = model.get("parsed") if isinstance(model.get("parsed"), dict) else {}
        bound = bind_model_lines_to_source(text, list(parsed.get("line_items") or []))
        if bound["line_items"]:
            schedule = {
                **schedule,
                "line_items": list(schedule.get("line_items") or []) + bound["line_items"],
                "incomplete_rows": [
                    row
                    for row in (schedule.get("incomplete_rows") or [])
                    if not any(
                        str(row.get("description") or "").lower() in str(item.get("description") or "").lower()
                        for item in bound["line_items"]
                    )
                ],
            }
            schedule["complete"] = bool(schedule["line_items"]) and not schedule["incomplete_rows"]
        model_cost = model.get("estimated_cost_usd")
        case["model_extract"] = {
            "cached": bool(model.get("cached")),
            "paid": bool(model.get("paid")),
            "input_tokens": model.get("input_tokens"),
            "output_tokens": model.get("output_tokens"),
            "estimated_cost_usd": model_cost,
            "dropped_unbound_lines": len(bound["dropped"]),
            "web_search_calls": 0,
        }
        model_attempted = True

    if text:
        _apply_schedule(opp, text, schedule)
    pages = max(1, text.count("\f") + 1) if text else 0
    cost = explain_document_cost(pages=pages or 1, text_chars=len(text))
    if model_cost is not None:
        cost["actual_usd"] = model_cost
        cost["actual_basis"] = "response_usage_committed_by_analyze_quantity_text"
    elif schedule.get("complete"):
        cost["actual_usd"] = 0
        cost["actual_basis"] = "deterministic_schedule_no_model_call"
    elif not allow_openai:
        cost["actual_usd"] = 0
        cost["actual_basis"] = "openai_disallowed_deterministic_only"
    case["document_cost"] = cost
    case["corpus_hash"] = digest
    case["schedule_verified"] = bool(schedule.get("complete"))
    case["source_text"] = text[:200000]
    case["package_docs"] = package_docs[:40]

    # Understanding is complete only when the schedule is verified, or every
    # practical automated extract path has already been tried.
    exhausted = (
        bool(schedule.get("complete"))
        or model_attempted
        or not allow_openai
        or not text
        or db is None
    )
    if not text and (case.get("external_blockers") or links):
        case["understand_blocker"] = "external_package_not_public"
        case["manual_upload_required"] = True
        blockers_by_url = {
            str(b.get("url") or ""): b
            for b in (case.get("external_blockers") or [])
            if isinstance(b, dict) and b.get("url")
        }
        upload_rows = []
        for link in links[:8]:
            if not isinstance(link, dict):
                continue
            url = str(link.get("url") or "").strip()
            if not url:
                continue
            blocked = blockers_by_url.get(url) or {}
            upload_rows.append(
                {
                    "url": url,
                    "portal": str(blocked.get("portal") or link.get("portal") or ""),
                    "action": str(
                        blocked.get("action")
                        or (
                            "Download the solicitation package from this portal and "
                            "upload the files on this opportunity. Automated login is not attempted."
                        )
                    ),
                }
            )
        case["manual_upload_links"] = upload_rows
        # External portal pointers are not SAM file downloads — do not burn SAM credits.
        case["sam_link_fetch_suppressed"] = True
        exhausted = True
    elif not text and not links and not package_docs:
        case["understand_blocker"] = "documents_not_in_hand"
        case["manual_upload_required"] = True
        exhausted = True
    elif text and not schedule.get("complete"):
        case["understand_blocker"] = "incomplete_schedule_extraction"
    else:
        case.pop("understand_blocker", None)
        case.pop("manual_upload_required", None)

    if not exhausted:
        # Stay in Understand; do not open Research/valuation yet.
        return {
            "phase": "understand",
            "advanced": False,
            "waiting": "schedule_incomplete_openai_pending",
            "lines": len(schedule.get("line_items") or []),
            "incomplete_rows": len(schedule.get("incomplete_rows") or []),
            "phase_now": "understand",
        }

    case["understand_done"] = True
    return {
        "phase": "understand",
        "advanced": True,
        "lines": len(schedule.get("line_items") or []),
        "incomplete_rows": len(schedule.get("incomplete_rows") or []),
        "phase_now": "research",
    }


def _research(
    db: Any,
    opp: Any,
    *,
    runners: dict[str, Callable[..., Any]] | None,
    fetch_text: Callable[..., Any] | None,
    allow_openai: bool = True,
) -> dict[str, Any]:
    case = _case(opp)
    if case.get("understand_blocker") == "external_package_not_public" and not _source_text(opp):
        case["research_done"] = True
        case["research_blocker"] = "documents_not_in_hand"
        case.pop("openai_coverage_pending", None)
        return {"phase": "research", "advanced": True, "skipped": "waiting_on_documents", "phase_now": "decide"}

    dual_pass_result: dict[str, Any] | None = None
    # Production path only (runners is the offline test harness).
    if runners is None and _package_has_analyzable_docs(opp):
        from m3.research.auto_pipeline import _dual_review_complete, _step_dual_pass

        if db is not None and allow_openai:
            dual_pass_result = _step_dual_pass(db, opp, allow_openai=True)
        dual_now = _raw(opp).get("dual_pass") if isinstance(_raw(opp).get("dual_pass"), dict) else {}
        if _dual_review_complete(dual_now):
            case.pop("openai_coverage_pending", None)
            case["openai_coverage_at"] = _utc_iso()
        else:
            case["openai_coverage_pending"] = True
            case["openai_coverage_last"] = {
                "at": _utc_iso(),
                "paused": bool((dual_pass_result or {}).get("paused")),
                "complete": bool((dual_pass_result or {}).get("complete")),
                "pages_analyzed": (dual_pass_result or {}).get("pages_analyzed"),
                "pages_total": (dual_pass_result or {}).get("pages_total"),
                "allow_openai": allow_openai,
            }

    dual = _raw(opp).get("dual_pass") if isinstance(_raw(opp).get("dual_pass"), dict) else {}
    lines = list(dual.get("line_items") or [])
    if not lines:
        schedule = parse_purchasing_schedule(_source_text(opp))
        lines = list(schedule.get("line_items") or [])

    from m3.models import Supplier
    from m3.research.supplier_site_search import search_suppliers_for_lines

    suppliers: list[Any] = []
    catalog_lookup = None
    api_lookup = None
    site: dict[str, Any] = {
        "hits": [],
        "prices_found": 0,
        "attempted": [],
        "attempted_count": 0,
        "blockers": [],
    }

    if runners:
        # Test harness: keep declared order but still run site search before value.
        for name in ("historical", "competitive", "supplier"):
            fn = runners.get(name)
            if fn:
                fn(opp)
        site = search_suppliers_for_lines(
            lines=lines,
            suppliers=[],
            fetch_text=None,
            catalog_lookup=None,
            api_lookup=None,
        )
        raw = _raw(opp)
        _fold_site_prices_into_supplier(raw, site)
        opp.raw_evidence = raw
        for name in ("value", "financial"):
            fn = runners.get(name)
            if fn:
                fn(opp)
    elif db is not None:
        from m3.research.auto_pipeline import (
            ACTION_COMPETITIVE,
            ACTION_HISTORICAL,
            ACTION_PRELIM_FINANCIAL,
            ACTION_SUPPLIER,
            ACTION_VALUE,
            _mark_done,
            _step_competitive,
            _step_historical,
            _step_prelim_financial,
            _step_supplier,
            _step_value_research,
            pipeline_state,
            save_pipeline_state,
        )

        # History + competitive first (no commercial unit prices yet).
        _step_historical(opp)
        _step_competitive(opp)
        _step_supplier(db, opp)

        suppliers = _product_sourcing_suppliers(
            db.query(Supplier)
            .filter((Supplier.record_status.is_(None)) | (Supplier.record_status == "active"))
            .all()
        )

        def catalog_lookup(mpn: str):
            from m3.services import exact_mpn_matches

            return exact_mpn_matches(db, mpn)

        def api_lookup(supplier: Any, mpn: str) -> dict[str, Any]:
            from m3.research.supplier_api import (
                credentials_from_supplier,
                is_td_synnex_supplier,
                lookup_td_synnex_price,
            )

            if not is_td_synnex_supplier(getattr(supplier, "name", None), getattr(supplier, "api_base_url", None)):
                return {"ok": False, "error": "no_adapter"}
            check = dict(getattr(supplier, "api_last_check", None) or {})
            if not check.get("hardware_pa_ok"):
                return {"ok": False, "error": "adapter_not_ready"}
            creds = credentials_from_supplier(supplier)
            if not creds:
                return {"ok": False, "error": "credentials_missing"}
            return lookup_td_synnex_price(creds, mpn)

        site = search_suppliers_for_lines(
            lines=lines,
            suppliers=suppliers,
            fetch_text=fetch_text,
            catalog_lookup=catalog_lookup,
            api_lookup=api_lookup,
        )
        raw = _raw(opp)
        _fold_site_prices_into_supplier(raw, site)
        opp.raw_evidence = raw

        # Valuation and prelim financial AFTER supplier site prices are folded in.
        _step_value_research(opp)
        _step_prelim_financial(opp)
        state = pipeline_state(opp)
        for action in (
            ACTION_HISTORICAL,
            ACTION_COMPETITIVE,
            ACTION_SUPPLIER,
            ACTION_VALUE,
            ACTION_PRELIM_FINANCIAL,
        ):
            _mark_done(state, action)
        save_pipeline_state(opp, state)

    case["research_done"] = True
    case["suppliers_searched"] = [str(getattr(s, "name", "") or "") for s in suppliers][:20]
    phase_now = "research" if case.get("openai_coverage_pending") else "decide"
    return {
        "phase": "research",
        "advanced": True,
        "prices_found": site.get("prices_found") or 0,
        "attempted": site.get("attempted_count") or 0,
        "suppliers_searched": len(suppliers),
        "dual_pass": dual_pass_result,
        "openai_coverage_pending": bool(case.get("openai_coverage_pending")),
        "phase_now": phase_now,
    }


def _decide(opp: Any) -> dict[str, Any]:
    from m3.research.auto_pipeline import apply_worth_reviewing_flag, evaluate_worth_reviewing

    case = _case(opp)
    raw = _raw(opp)
    decision = evaluate_worth_reviewing(opp)
    # Do not close the case while OpenAI package coverage is still outstanding.
    if (
        case.get("openai_coverage_pending")
        and not decision.get("documents_read")
        and _package_has_analyzable_docs(opp)
    ):
        case["decide_done"] = False
        case.pop("closed", None)
        case["decide_waiting"] = "documents_not_openai_reviewed"
        return {
            "phase": "decide",
            "advanced": False,
            "waiting": "openai_document_coverage",
            "documents_read": False,
            "phase_now": "research",
        }
    value = raw.get("value_research") if isinstance(raw.get("value_research"), dict) else {}
    # Partial line coverage under the retention floor is "not established yet",
    # not a confirmed below-threshold reject. If the partial ballpark is already
    # ≥ $10k, keep the lane — missing lines can only raise value.
    from m3.policy.qualification import INITIAL_MIN_COMMITTED_AWARD_USD

    partial_value = bool(
        value.get("estimate_partial")
        or value.get("below_threshold_unconfirmed")
        or (
            isinstance(raw.get("dual_pass"), dict)
            and raw["dual_pass"].get("incomplete_rows")
        )
    )
    value_class = str(value.get("class") or "")
    amount = value.get("amount")
    amount_f = float(amount) if amount is not None else None
    if (
        partial_value
        and value_class != "confirmed_below_threshold"
        and (amount_f is None or amount_f < float(INITIAL_MIN_COMMITTED_AWARD_USD))
    ):
        lane = classify_value_lane(None, value_class="value_unknown")
    else:
        lane = classify_value_lane(amount, value_class=value_class)
    worth = bool(decision.get("worth_reviewing")) and lane["lane"] in {"retention", "primary"}
    blockers = list(decision.get("blockers") or [])
    if lane["lane"] == "unestablished":
        worth = False
        if "value_not_yet_established" not in blockers:
            blockers.append("value_not_yet_established")
        if partial_value and "value_estimate_partial_coverage" not in blockers:
            blockers.append("value_estimate_partial_coverage")
    if lane["lane"] == "below_retention":
        worth = False
        if "confirmed_below_retention_threshold" not in blockers:
            blockers.append("confirmed_below_retention_threshold")
    site = {}
    supplier = raw.get("supplier_research") if isinstance(raw.get("supplier_research"), dict) else {}
    if isinstance(supplier.get("site_search"), dict):
        site = supplier["site_search"]
    if int(site.get("attempted_count") or 0) and int(site.get("prices_found") or 0) == 0:
        if "supplier_search_attempted_without_price" not in blockers:
            blockers.append("supplier_search_attempted_without_price")
    case["decide"] = {
        "worth_reviewing": worth,
        "lane": lane,
        "research_complete": bool(decision.get("research_complete")),
        "documents_read": bool(decision.get("documents_read")),
        "blockers": blockers,
        "prices_found": int(site.get("prices_found") or 0),
        "attempted": int(site.get("attempted_count") or 0),
    }
    case["decide_done"] = True
    case["closed"] = "worth_reviewing" if worth else "not_worth"
    if worth:
        apply_worth_reviewing_flag(opp)
    raw = _raw(opp)
    raw["value_lane"] = lane
    raw["worth_reviewing_blockers"] = blockers
    if not worth:
        raw["worth_reviewing_commercial"] = False
        raw.pop("worth_reviewing_at", None)
    opp.raw_evidence = raw
    return {"phase": "decide", "advanced": True, "worth_reviewing": worth, "lane": lane["lane"], "phase_now": "idle"}


def advance_four_phase(
    db: Any,
    opp: Any,
    *,
    allow_openai: bool = True,
    runners: dict[str, Callable[..., Any]] | None = None,
    fetch_text: Callable[..., Any] | None = None,
    fetch_bytes: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    case = _case(opp)
    busy = case.get("busy")
    if busy == "legacy" and not _busy_stale(case):
        return {
            "ok": True,
            "opportunity_id": str(getattr(opp, "id", "")),
            "action": "idle",
            "advanced": False,
            "skipped": "legacy_in_progress",
        }
    if busy == "four_phase" and not _busy_stale(case):
        return {
            "ok": True,
            "opportunity_id": str(getattr(opp, "id", "")),
            "action": "idle",
            "advanced": False,
            "skipped": "four_phase_in_progress",
        }
    # Re-open rows that closed only because OpenAI coverage was missing so the
    # dual-pass path can run under the owner absolute (2026-12-05).
    if case.get("closed") == "not_worth":
        decide = case.get("decide") if isinstance(case.get("decide"), dict) else {}
        blockers = list(decide.get("blockers") or []) + list(
            (_raw(opp).get("worth_reviewing_blockers") or [])
        )
        if (
            "documents_not_openai_reviewed" in blockers
            or case.get("openai_coverage_pending")
            or case.get("decide_waiting") == "documents_not_openai_reviewed"
        ) and _package_has_analyzable_docs(opp):
            case.pop("closed", None)
            case["decide_done"] = False
            case["research_done"] = False
            case["openai_coverage_pending"] = True

    _set_busy(case, "four_phase")
    case["workflow"] = "four_phase"
    opp.raw_evidence = _raw(opp)
    try:
        phase = _next_phase(case)
        if phase == "find":
            result = _find(opp)
        elif phase == "understand":
            if fetch_text is None and runners is None:
                from m3.research.http_util import fetch_bytes as live_bytes
                from m3.research.http_util import fetch_text as live_text

                fetch_text = live_text
                fetch_bytes = fetch_bytes or live_bytes
            result = _understand(
                db,
                opp,
                allow_openai=allow_openai,
                fetch_text=fetch_text,
                fetch_bytes=fetch_bytes,
            )
        elif phase == "research":
            if fetch_text is None and runners is None:
                from m3.research.http_util import fetch_text as live_text

                fetch_text = live_text
            result = _research(
                db,
                opp,
                runners=runners,
                fetch_text=fetch_text,
                allow_openai=allow_openai,
            )
        elif phase == "decide":
            result = _decide(opp)
        else:
            result = {"phase": "idle", "advanced": False, "phase_now": "idle"}
        _clear_busy(case)
        case["last_phase"] = result.get("phase")
        # JSONB in-place mutation is invisible to SQLAlchemy unless reassigned
        # or flag_modified; always publish a new top-level mapping.
        opp.raw_evidence = dict(_raw(opp))
        try:
            from sqlalchemy.orm.attributes import flag_modified

            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        return {
            "ok": True,
            "opportunity_id": str(getattr(opp, "id", "")),
            "action": result.get("phase"),
            "workflow": "four_phase",
            **result,
        }
    except Exception:
        _clear_busy(case)
        opp.raw_evidence = dict(_raw(opp))
        try:
            from sqlalchemy.orm.attributes import flag_modified

            flag_modified(opp, "raw_evidence")
        except Exception:
            pass
        raise
