"""Promote already-kept NextBid packages into the shared Opportunity funnel.

Offline only: zero metered NextBid / OpenAI / SAM calls.
Mirrors SAM free-check promotion — free drain advances docs/value until Worth;
OpenAI runs later on the normal Worth / dual-pass lane.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session, joinedload

from m3.models import Opportunity, SolicitationPackage, User
from m3.research.nextbid_killswitch import emergency_stop_status
from m3.research.nextbid_recovery import collect_population, listing_prefilter
from m3.research.reprocess import collect_package_text, package_to_candidate, re_search_cancel
from m3.research.full_text_store import load_full_text


NB_SOURCE_KEYS = ("nextbid", "nextbid_state_local")
_SKIP_REQ = {
    "services",
    "construction",
    "not_applicable_non_solicitation",
    "software_saas",
}


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _assert_offline_safe() -> dict[str, Any]:
    """Offline promote is always allowed — it must never call metered_request.

    Cap/killswitch only pause *new* NextBid acquisition. Already-paid packages
    and durable paid-store bodies keep funneling under lock or unlock.
    """
    return emergency_stop_status()


def _nb_id_from_package(pkg: SolicitationPackage) -> str:
    detail = pkg.detail_fields or {}
    nb = str(detail.get("nb_id") or "").strip()
    if nb:
        return nb
    ek = str(pkg.external_key or "").strip()
    if ek.lower().startswith("nextbid:"):
        return ek.split(":", 1)[-1].strip()
    if ek.upper().startswith("NB"):
        return ek
    return ek


def _population_by_nb() -> dict[str, dict[str, Any]]:
    pop = collect_population()
    items = list(pop.get("items") or pop.get("by_id") or [])
    by_nb: dict[str, dict[str, Any]] = {}
    if isinstance(pop.get("by_id"), dict):
        for k, v in (pop.get("by_id") or {}).items():
            if isinstance(v, dict):
                by_nb[str(k)] = v
        return by_nb
    # collect_population returns unique rows under various shapes
    for row in items if isinstance(items, list) else []:
        if not isinstance(row, dict):
            continue
        nb = str(row.get("nb_id") or "").strip()
        if nb:
            by_nb[nb] = row
    # Also accept `records` / merged listing containers
    for key in ("records", "listings", "enriched"):
        for row in pop.get(key) or []:
            if not isinstance(row, dict):
                continue
            nb = str(row.get("nb_id") or "").strip()
            if nb and nb not in by_nb:
                by_nb[nb] = row
    return by_nb


def _merge_listing(pkg: SolicitationPackage, listing: dict[str, Any] | None) -> dict[str, Any]:
    cand = package_to_candidate(pkg)
    listing = listing or {}
    # Prefer package external_key so package retrieval reuses ek:{external_key}.
    ek = str(pkg.external_key or cand.get("external_key") or "").strip()
    nb = _nb_id_from_package(pkg)
    title = str(listing.get("title") or cand.get("title") or pkg.title or "").strip()
    deadline = (
        listing.get("deadline_at")
        or listing.get("response_deadline")
        or cand.get("deadline_at")
        or (pkg.detail_fields or {}).get("response_deadline")
    )
    url = (
        listing.get("official_url")
        or listing.get("source_url")
        or listing.get("source_url_original")
        or cand.get("official_url")
        or pkg.authoritative_url
    )
    buyer = (
        listing.get("buyer_name")
        or listing.get("agency")
        or cand.get("buyer_name")
        or pkg.buyer
    )
    qty = listing.get("quantity") or cand.get("quantity")
    what = listing.get("what_they_want") or listing.get("summary") or listing.get("description")
    doc_text = ""
    ft = load_full_text(nb) if nb else None
    if ft and ft.get("full_text"):
        doc_text = str(ft.get("full_text") or "")
    pkg_text = collect_package_text(pkg, max_chars=120_000)
    if len(pkg_text) > len(doc_text):
        doc_text = pkg_text
    if not doc_text:
        doc_text = str(listing.get("document_text") or listing.get("description") or "")

    src = str(pkg.source_key or "nextbid")
    if src not in NB_SOURCE_KEYS:
        src = "nextbid"

    return {
        "external_key": ek,
        "nb_id": nb,
        "title": title,
        "solicitation_number": (
            listing.get("solicitation_number")
            or cand.get("solicitation_number")
            or pkg.solicitation_number
        ),
        "buyer_name": buyer,
        "deadline_at": deadline,
        "official_url": url,
        "source_key": src,
        "requirement_class": cand.get("requirement_class") or listing.get("requirement_class"),
        "quantity": qty,
        "what_they_want": what if isinstance(what, str) else None,
        "procurement_type": listing.get("procurement_type") or listing.get("notice_type"),
        "geo_state": (
            (listing.get("states") or [None])[0]
            if isinstance(listing.get("states"), list) and listing.get("states")
            else listing.get("geo_state")
        ),
        "posted_at": listing.get("posted_date") or listing.get("posted_at"),
        "documents_available": "yes" if (pkg.downloaded_count or 0) > 0 else "unknown",
        "package_status": pkg.package_status,
        "document_text": doc_text,
        "document_text_len": len(doc_text),
        "scheduled_no_openai": True,
        "triage": {
            "want_type": "PRODUCT"
            if str(cand.get("requirement_class") or "") == "product_supply"
            else None,
            "what_they_want": what if isinstance(what, str) else None,
            "quantity": qty,
            "deterministic_only": True,
            "needs_owner_openai": True,
            "match_reason": "nextbid_offline_package_promote",
            "close_date": deadline,
        },
        "record_type": (pkg.detail_fields or {}).get("record_type") or listing.get("record_type"),
        "verified_individual_solicitation": cand.get("verified_individual_solicitation"),
        "solicitation_status": cand.get("solicitation_status")
        or listing.get("solicitation_status"),
    }


def _should_skip(item: dict[str, Any]) -> str | None:
    title = str(item.get("title") or "")
    if re_search_cancel(title):
        return "cancelled_or_non_solicitation_title"
    from m3.research.product_discovery_config import excluded_scope_reason

    scope = excluded_scope_reason(title, item.get("description"), item.get("buyer_name"))
    if scope:
        return scope
    if listing_prefilter(item) == "exclude":
        return "listing_prefilter_exclude"
    req = str(item.get("requirement_class") or "").strip().lower()
    if req in _SKIP_REQ:
        return f"requirement_class:{req}"
    if not str(item.get("external_key") or "").strip():
        return "missing_external_key"
    return None


def promote_kept_nextbid_packages(
    db: Session,
    *,
    limit: int | None = None,
    only_unlinked: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Upsert Opportunities from local NextBid packages and enqueue free auto-pipeline."""
    kill = _assert_offline_safe()
    from m3.research.auto_pipeline import enqueue_auto_pipeline
    from m3.research.free_source_step_pipeline import past_deadline_scrap_reason
    from m3.research.opportunity_ui_ready import (
        enrich_deadline_from_evidence,
        opportunity_ui_ready,
    )
    from m3.services import save_opportunity

    owner = (
        db.query(User)
        .filter(User.is_primary_owner.is_(True), User.is_active.is_(True))
        .order_by(User.created_at.asc())
        .first()
    )
    if owner is None:
        owner = db.query(User).filter(User.is_active.is_(True)).order_by(User.created_at.asc()).first()
    if owner is None:
        return {"ok": False, "error": "no_active_user", "killswitch": kill}

    by_nb = _population_by_nb()
    q = (
        db.query(SolicitationPackage)
        .options(joinedload(SolicitationPackage.documents))
        .filter(SolicitationPackage.source_key.in_(list(NB_SOURCE_KEYS)))
        .order_by(SolicitationPackage.updated_at.desc())
    )
    if only_unlinked:
        q = q.filter(SolicitationPackage.opportunity_id.is_(None))
    pkgs = q.limit(int(limit) if limit else 5000).all()

    stats: dict[str, Any] = {
        "ok": True,
        "mode": "dry_run" if dry_run else "promote",
        "killswitch_engaged": True,
        "metered_calls_allowed": False,
        "packages_seen": len(pkgs),
        "population_nb_ids": len(by_nb),
        "created": 0,
        "updated": 0,
        "linked": 0,
        "enqueued": 0,
        "skipped": 0,
        "skip_reasons": [],
        "errors": [],
        "at": _utc(),
    }

    for pkg in pkgs:
        try:
            nb = _nb_id_from_package(pkg)
            listing = by_nb.get(nb) if nb else None
            # Also try raw external key as nb_id alias
            if listing is None and pkg.external_key:
                listing = by_nb.get(str(pkg.external_key))
            item = _merge_listing(pkg, listing)
            skip = _should_skip(item)
            if skip:
                stats["skipped"] += 1
                if len(stats["skip_reasons"]) < 40:
                    stats["skip_reasons"].append(f"{item.get('external_key')}:{skip}")
                continue

            enriched = enrich_deadline_from_evidence(item)
            if not enriched.get("deadline_at"):
                stats["skipped"] += 1
                if len(stats["skip_reasons"]) < 40:
                    stats["skip_reasons"].append(f"{item.get('external_key')}:deadline_missing")
                continue
            past = past_deadline_scrap_reason(enriched)
            if past:
                stats["skipped"] += 1
                if len(stats["skip_reasons"]) < 40:
                    stats["skip_reasons"].append(f"{item.get('external_key')}:{past}")
                continue

            ok, reasons = opportunity_ui_ready(
                {
                    **enriched,
                    "display_title": enriched.get("title"),
                    "estimated_value_unknown": True,
                    "requirement_class": enriched.get("requirement_class") or "product_supply",
                }
            )
            evidence = {
                "free_source_keep": True,
                "nextbid_offline_promote": True,
                "scheduled_acquisition_no_openai": True,
                "needs_owner_openai": True,
                "research_queue": not ok,
                "ui_ready_fail": reasons if not ok else [],
                "package_status": pkg.package_status,
                "nb_id": item.get("nb_id"),
                "document_text_len": item.get("document_text_len") or 0,
                "source_name": item.get("source_key"),
                "match_reason": "nextbid_offline_package_promote",
            }
            if item.get("what_they_want"):
                evidence["what_they_want"] = item.get("what_they_want")
            # Seed enough local text for free dual / doc criteria without re-buying.
            if item.get("document_text"):
                evidence["package_text_preview"] = str(item["document_text"])[:4000]

            qty = item.get("quantity")
            if qty is not None and str(qty).strip() == "":
                qty = None
            save_item = {
                "external_key": item["external_key"],
                "title": item.get("title"),
                "solicitation_number": item.get("solicitation_number"),
                "buyer_name": item.get("buyer_name"),
                "geo_state": item.get("geo_state"),
                "deadline_at": enriched.get("deadline_at"),
                "official_url": item.get("official_url"),
                "source_key": item.get("source_key"),
                "requirement_class": item.get("requirement_class") or "unknown_mixed",
                "quantity": qty,
                "procurement_type": item.get("procurement_type"),
                "documents_available": item.get("documents_available") or "unknown",
                "estimated_value_unknown": True,
                "evidence": evidence,
            }
            if dry_run:
                stats["created"] += 1
                continue

            existed = (
                db.query(Opportunity)
                .filter(Opportunity.external_key == item["external_key"])
                .one_or_none()
            )
            opp = save_opportunity(db, save_item, owner, data_origin="operator")
            ev = dict(opp.raw_evidence or {}) if isinstance(opp.raw_evidence, dict) else {}
            ev.update(evidence)
            opp.raw_evidence = ev
            # Match SAM free-check incomplete path: researching until fields/docs catch up.
            if not ok:
                if (opp.status or "").lower() in {"", "open", "active", "saved", "researching"}:
                    opp.status = "researching"
            elif (opp.status or "").lower() in {"", "researching", "open", "active"}:
                opp.status = "saved"

            from m3.research.federal_intake import stamp_canonical_pipeline

            stamp_canonical_pipeline(
                opp,
                source_key="nextbid",
                notice={
                    "nb_id": getattr(pkg, "nb_id", None) or item.get("nb_id"),
                    "solicitation_number": item.get("solicitation_number")
                    or getattr(opp, "solicitation_number", None),
                    "notice_id": item.get("notice_id"),
                },
                actor="nextbid_offline_package_promote",
            )

            pkg.opportunity_id = opp.id
            db.add(pkg)
            db.add(opp)
            enqueue_auto_pipeline(opp, reason="nextbid_offline_package_promote")
            db.commit()

            if existed is None:
                stats["created"] += 1
            else:
                stats["updated"] += 1
            stats["linked"] += 1
            stats["enqueued"] += 1
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            stats["errors"].append(
                f"{getattr(pkg, 'external_key', '?')}:{type(exc).__name__}:{str(exc)[:160]}"
            )
            if len(stats["errors"]) >= 25:
                break

    stats["promoted"] = stats["created"] + stats["updated"]
    return stats


def hydrate_opportunity_from_paid_store(opp: Opportunity) -> dict[str, Any]:
    """Merge already-paid NextBid get_opportunity evidence into a live Opportunity.

    Free disk read only — never calls NextBid. Safe under emergency lock.
    """
    from sqlalchemy.orm.attributes import flag_modified

    from m3.research.nextbid_response_store import lookup_paid_get_opportunity

    raw = dict(opp.raw_evidence or {}) if isinstance(opp.raw_evidence, dict) else {}
    nb = str(
        raw.get("nb_id")
        or (raw.get("evidence") or {}).get("nb_id")
        or (raw.get("evidence") or {}).get("nextbid_nb_id")
        or ""
    ).strip()
    # external_key forms: nextbid:NB… / NB…
    ek = str(opp.external_key or "")
    if not nb and ek.lower().startswith("nextbid:"):
        nb = ek.split(":", 1)[-1].strip()
    if not nb and ek.upper().startswith("NB"):
        nb = ek.strip()
    hit = lookup_paid_get_opportunity(
        nb_id=nb or None,
        solicitation_number=opp.solicitation_number,
    )
    if not hit:
        return {"ok": False, "reason": "no_paid_get_opportunity"}
    detail = hit.get("opportunity") or {}
    if not isinstance(detail, dict):
        return {"ok": False, "reason": "empty_opportunity_body"}

    nb_id = str(hit.get("nb_id") or detail.get("nb_id") or nb or "").strip()
    desc = str(
        detail.get("description")
        or detail.get("summary")
        or detail.get("ai_summary")
        or ""
    ).strip()
    changed = False
    if nb_id and not raw.get("nb_id"):
        raw["nb_id"] = nb_id
        changed = True
    if desc and len(desc) > len(str(raw.get("package_text_preview") or "")):
        raw["package_text_preview"] = desc[:8000]
        changed = True
    if desc and not raw.get("notice_description"):
        raw["notice_description"] = {
            "at": _utc(),
            "source": "paid_nextbid_get_opportunity",
            "nb_id": nb_id,
            "text_chars": len(desc),
            "text_preview": desc[:2000],
        }
        changed = True
    # Seed free-source keep marker so funnel treats this like other free seats.
    if not raw.get("free_source_keep"):
        raw["free_source_keep"] = True
        changed = True
    paid_meta = dict(raw.get("paid_nextbid_reuse") or {})
    paid_meta.update(
        {
            "at": _utc(),
            "nb_id": nb_id,
            "request_id": hit.get("request_id"),
            "retrieved_at": hit.get("retrieved_at"),
            "source": detail.get("source"),
            "document_count": detail.get("document_count") or detail.get("attachment_count"),
            "hydrated_from": "nextbid_paid_responses",
        }
    )
    raw["paid_nextbid_reuse"] = paid_meta
    # Qty / MPN hints when present on paid body
    if opp.quantity in (None, "", 0) and detail.get("quantity") not in (None, ""):
        try:
            opp.quantity = float(detail.get("quantity"))
            changed = True
        except (TypeError, ValueError):
            pass
    if not opp.official_url and (detail.get("source_url") or detail.get("url")):
        opp.official_url = str(detail.get("source_url") or detail.get("url"))[:2048]
        changed = True
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return {
        "ok": True,
        "changed": True,
        "nb_id": nb_id,
        "text_chars": len(desc),
        "source": detail.get("source"),
    }


def _already_promoted(opp: Opportunity, hit: dict[str, Any]) -> bool:
    """This paid body is already on the row — re-saving it only clobbers live lanes."""
    raw = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
    reuse = raw.get("paid_nextbid_reuse") or {}
    rid = hit.get("request_id")
    return bool(rid) and reuse.get("request_id") == rid


def promote_paid_nextbid_into_free_funnel(
    db: Session,
    *,
    package_limit: int | None = 2000,
    paid_detail_limit: int | None = 500,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Promote kept packages + open paid get_opportunity rows into the free funnel.

    1) Unlinked NextBid SolicitationPackage rows → Opportunities + enqueue
    2) Open paid get_opportunity bodies not yet in DB → Opportunities + enqueue
    3) Hydrate any matching existing SAM/free seats from paid store by sol/nb_id
    Never unlocks NextBid; never makes metered calls.
    """
    kill = _assert_offline_safe()
    from m3.research.auto_pipeline import enqueue_auto_pipeline
    from m3.research.free_source_step_pipeline import past_deadline_scrap_reason
    from m3.research.nextbid_response_store import (
        iter_paid_get_opportunity,
        rebuild_solicitation_index,
    )
    from m3.research.opportunity_ui_ready import (
        enrich_deadline_from_evidence,
        opportunity_ui_ready,
    )
    from m3.services import save_opportunity

    pkg_stats = promote_kept_nextbid_packages(
        db,
        limit=package_limit,
        only_unlinked=True,
        dry_run=dry_run,
    )
    index_stats = rebuild_solicitation_index()

    owner = (
        db.query(User)
        .filter(User.is_primary_owner.is_(True), User.is_active.is_(True))
        .order_by(User.created_at.asc())
        .first()
    )
    if owner is None:
        owner = db.query(User).filter(User.is_active.is_(True)).order_by(User.created_at.asc()).first()

    paid_stats: dict[str, Any] = {
        "seen": 0,
        "created": 0,
        "updated": 0,
        "enqueued": 0,
        "skipped": 0,
        "hydrated_existing": 0,
        "skip_reasons": [],
        "errors": [],
    }
    if owner is None:
        return {
            "ok": False,
            "error": "no_active_user",
            "killswitch": kill,
            "packages": pkg_stats,
            "paid_details": paid_stats,
            "index": index_stats,
        }

    hits = iter_paid_get_opportunity()
    paid_stats["seen"] = len(hits)
    promoted = 0
    for hit in hits:
        if paid_detail_limit is not None and promoted >= int(paid_detail_limit):
            break
        detail = hit.get("opportunity") or {}
        if not isinstance(detail, dict):
            continue
        nb = str(hit.get("nb_id") or detail.get("nb_id") or "").strip()
        if not nb:
            paid_stats["skipped"] += 1
            continue
        title = str(detail.get("title") or "").strip()
        if re_search_cancel(title):
            paid_stats["skipped"] += 1
            if len(paid_stats["skip_reasons"]) < 30:
                paid_stats["skip_reasons"].append(f"{nb}:cancelled_title")
            continue
        # Skip pure construction/roofing titles unless they look like product buys.
        blob = f"{title} {detail.get('summary') or ''}"
        if any(
            tok in blob.lower()
            for tok in (
                "roof replacement",
                "janitorial",
                "custodial",
                "construction of",
                "park improvements",
                "pump station",
            )
        ) and not any(
            tok in blob.lower()
            for tok in ("furnish", "purchase", "delivery of", "supply")
        ):
            paid_stats["skipped"] += 1
            if len(paid_stats["skip_reasons"]) < 30:
                paid_stats["skip_reasons"].append(f"{nb}:non_product_title")
            continue

        ek = f"nextbid:{nb}"
        deadline = detail.get("response_deadline") or detail.get("due_date")
        item = {
            "external_key": ek,
            "title": title,
            "solicitation_number": detail.get("solicitation_number"),
            "buyer_name": detail.get("agency") or detail.get("agency_department"),
            "deadline_at": deadline,
            "official_url": detail.get("source_url") or detail.get("url"),
            "source_key": "nextbid",
            "requirement_class": "product_supply",
            "quantity": detail.get("quantity"),
            "documents_available": (
                "yes" if int(detail.get("document_count") or detail.get("attachment_count") or 0) > 0 else "unknown"
            ),
            "estimated_value_unknown": True,
            "nb_id": nb,
            "what_they_want": detail.get("summary") or detail.get("description"),
            "geo_state": (detail.get("states") or [None])[0]
            if isinstance(detail.get("states"), list)
            else detail.get("state"),
        }
        enriched = enrich_deadline_from_evidence(item)
        # Hard rule: never create a NextBid opportunity without a usable deadline,
        # and never admit past-due / short-lead seats (min_lead_days).
        if not enriched.get("deadline_at"):
            paid_stats["skipped"] += 1
            if len(paid_stats["skip_reasons"]) < 30:
                paid_stats["skip_reasons"].append(f"{nb}:deadline_missing")
            continue
        past = past_deadline_scrap_reason(enriched)
        if past:
            # Still hydrate any existing SAM/free seat that shares the sol #.
            sol = str(item.get("solicitation_number") or "").strip()
            if sol and not dry_run:
                existing_sam = (
                    db.query(Opportunity)
                    .filter(Opportunity.solicitation_number == sol)
                    .order_by(Opportunity.updated_at.desc())
                    .first()
                )
                if existing_sam is not None and not _already_promoted(existing_sam, hit):
                    hyd = hydrate_opportunity_from_paid_store(existing_sam)
                    if hyd.get("ok"):
                        db.add(existing_sam)
                        db.commit()
                        paid_stats["hydrated_existing"] += 1
            paid_stats["skipped"] += 1
            if len(paid_stats["skip_reasons"]) < 30:
                paid_stats["skip_reasons"].append(f"{nb}:{past}")
            continue

        ok, reasons = opportunity_ui_ready(
            {
                **enriched,
                "display_title": enriched.get("title"),
                "estimated_value_unknown": True,
                "requirement_class": "product_supply",
            }
        )
        desc = str(detail.get("description") or detail.get("summary") or "")
        evidence = {
            "free_source_keep": True,
            "nextbid_offline_promote": True,
            "paid_nextbid_reuse": {
                "at": _utc(),
                "nb_id": nb,
                "request_id": hit.get("request_id"),
                "hydrated_from": "nextbid_paid_responses",
                "source": detail.get("source"),
            },
            "nb_id": nb,
            "scheduled_acquisition_no_openai": True,
            "needs_owner_openai": True,
            "research_queue": not ok,
            "ui_ready_fail": reasons if not ok else [],
            "match_reason": "paid_nextbid_get_opportunity_promote",
            "package_text_preview": desc[:4000] if desc else None,
            "source_name": detail.get("source") or "nextbid",
        }
        if dry_run:
            paid_stats["created"] += 1
            promoted += 1
            continue
        try:
            from m3.research.federal_intake import find_canonical_federal_opportunity

            existed, _match = find_canonical_federal_opportunity(
                db,
                {
                    "external_key": ek,
                    "solicitation_number": item.get("solicitation_number"),
                    "notice_id": item.get("notice_id"),
                    "nb_id": nb,
                    "buyer_name": item.get("buyer_name"),
                },
            )
            if existed is not None and _already_promoted(existed, hit):
                paid_stats["skipped"] += 1
                continue
            save_item = {
                "external_key": ek if existed is None else (existed.external_key or ek),
                "title": item.get("title"),
                "solicitation_number": item.get("solicitation_number"),
                "buyer_name": item.get("buyer_name"),
                "geo_state": item.get("geo_state"),
                "deadline_at": enriched.get("deadline_at"),
                "official_url": item.get("official_url"),
                "source_key": (
                    existed.source_key if existed is not None else "nextbid"
                ),
                "requirement_class": "product_supply",
                "quantity": item.get("quantity"),
                "documents_available": item.get("documents_available"),
                "estimated_value_unknown": True,
                "evidence": evidence,
            }
            opp = save_opportunity(db, save_item, owner, data_origin="operator")
            ev = dict(opp.raw_evidence or {}) if isinstance(opp.raw_evidence, dict) else {}
            ev.update({k: v for k, v in evidence.items() if v is not None})
            opp.raw_evidence = ev
            hydrate_opportunity_from_paid_store(opp)
            if not ok and (opp.status or "").lower() in {
                "",
                "open",
                "active",
                "saved",
                "researching",
            }:
                opp.status = "researching"
            elif (opp.status or "").lower() in {"", "researching", "open", "active"}:
                opp.status = "saved"

            from m3.research.federal_intake import stamp_canonical_pipeline

            stamp_canonical_pipeline(
                opp,
                source_key="nextbid",
                notice={
                    "nb_id": hit.get("nb_id") if isinstance(hit, dict) else None,
                    "solicitation_number": item.get("solicitation_number")
                    or getattr(opp, "solicitation_number", None),
                    "notice_id": item.get("notice_id"),
                },
                actor="paid_nextbid_into_free_funnel",
            )

            db.add(opp)
            enqueue_auto_pipeline(opp, reason="paid_nextbid_into_free_funnel")
            db.commit()
            if existed is None:
                paid_stats["created"] += 1
            else:
                paid_stats["updated"] += 1
                paid_stats["hydrated_existing"] += 1
            paid_stats["enqueued"] += 1
            promoted += 1
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            paid_stats["errors"].append(f"{nb}:{type(exc).__name__}:{str(exc)[:140]}")
            if len(paid_stats["errors"]) >= 25:
                break

    return {
        "ok": True,
        "mode": "dry_run" if dry_run else "promote",
        "killswitch": kill,
        "metered_calls_allowed": False,
        "packages": pkg_stats,
        "paid_details": paid_stats,
        "index": index_stats,
        "at": _utc(),
    }


def promote_verified_fits_to_funnel(
    db: Session,
    fits: list[dict[str, Any]],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Write STAGE_C acquisition fits into Opportunities + enqueue auto-pipeline.

    Safe while NextBid is unlocked (no metered calls). Used right after a
    budgeted acquire so quality-gated product buys enter the shared funnel.
    """
    from m3.research.auto_pipeline import enqueue_auto_pipeline
    from m3.research.free_source_step_pipeline import past_deadline_scrap_reason
    from m3.research.opportunity_ui_ready import (
        enrich_deadline_from_evidence,
        opportunity_ui_ready,
    )
    from m3.services import save_opportunity

    owner = (
        db.query(User)
        .filter(User.is_primary_owner.is_(True), User.is_active.is_(True))
        .order_by(User.created_at.asc())
        .first()
    )
    if owner is None:
        owner = db.query(User).filter(User.is_active.is_(True)).order_by(User.created_at.asc()).first()
    if owner is None:
        return {"ok": False, "error": "no_active_user", "seen": 0}

    stats: dict[str, Any] = {
        "ok": True,
        "seen": len(fits or []),
        "created": 0,
        "updated": 0,
        "enqueued": 0,
        "skipped": 0,
        "skip_reasons": [],
        "errors": [],
        "samples": [],
        "at": _utc(),
    }
    for fit in fits or []:
        if not isinstance(fit, dict):
            stats["skipped"] += 1
            continue
        nb = str(fit.get("nb_id") or "").strip()
        title = str(fit.get("title") or "").strip()
        if not nb or not title:
            stats["skipped"] += 1
            if len(stats["skip_reasons"]) < 20:
                stats["skip_reasons"].append("missing_nb_or_title")
            continue
        if re_search_cancel(title):
            stats["skipped"] += 1
            if len(stats["skip_reasons"]) < 20:
                stats["skip_reasons"].append(f"{nb}:cancelled_title")
            continue

        ek = f"nextbid:{nb}"
        evidence_in = fit.get("evidence") if isinstance(fit.get("evidence"), dict) else {}
        item = {
            "external_key": ek,
            "title": title,
            "solicitation_number": fit.get("solicitation_number"),
            "buyer_name": fit.get("agency"),
            "deadline_at": fit.get("deadline_at"),
            "official_url": fit.get("official_url") or evidence_in.get("source_url"),
            "source_key": "nextbid",
            "requirement_class": fit.get("requirement_class") or "product_supply",
            "quantity": fit.get("quantity"),
            "documents_available": "yes" if evidence_in.get("gov_docs") else "unknown",
            "estimated_value_unknown": True,
            "nb_id": nb,
        }
        enriched = enrich_deadline_from_evidence(item)
        past = past_deadline_scrap_reason(enriched)
        if past:
            stats["skipped"] += 1
            if len(stats["skip_reasons"]) < 20:
                stats["skip_reasons"].append(f"{nb}:{past}")
            continue
        ok, reasons = opportunity_ui_ready(
            {
                **enriched,
                "display_title": enriched.get("title"),
                "estimated_value_unknown": True,
                "requirement_class": enriched.get("requirement_class") or "product_supply",
            }
        )
        evidence = {
            "nextbid_live_fit_promote": True,
            "nb_id": nb,
            "procurement_stage": fit.get("stage") or "VERIFIED_M3_PROCUREMENT_FIT",
            "quantity_evidence": fit.get("quantity_evidence") or evidence_in.get("quantity_evidence"),
            "pipeline_reasons": evidence_in.get("pipeline_reasons"),
            "record_type_evidence": evidence_in.get("record_type_evidence"),
            "gov_docs": evidence_in.get("gov_docs"),
            "source_name": fit.get("source") or "nextbid",
            "scheduled_acquisition_no_openai": True,
            "needs_owner_openai": True,
            "research_queue": not ok,
            "ui_ready_fail": reasons if not ok else [],
            "match_reason": "nextbid_stage_c_fit_promote",
            "quantity_unit": fit.get("quantity_unit"),
            "quantity_semantic": fit.get("quantity_semantic"),
        }
        if dry_run:
            stats["created"] += 1
            continue
        try:
            from m3.research.federal_intake import find_canonical_federal_opportunity

            existed, _match = find_canonical_federal_opportunity(
                db,
                {
                    "external_key": ek,
                    "solicitation_number": item.get("solicitation_number"),
                    "notice_id": item.get("notice_id"),
                    "nb_id": nb,
                    "buyer_name": item.get("buyer_name"),
                },
            )
            save_item = {
                "external_key": ek if existed is None else (existed.external_key or ek),
                "title": item.get("title"),
                "solicitation_number": item.get("solicitation_number"),
                "buyer_name": item.get("buyer_name"),
                "deadline_at": enriched.get("deadline_at"),
                "official_url": item.get("official_url"),
                "source_key": existed.source_key if existed is not None else "nextbid",
                "requirement_class": item.get("requirement_class") or "product_supply",
                "quantity": item.get("quantity"),
                "documents_available": item.get("documents_available"),
                "estimated_value_unknown": True,
                "evidence": evidence,
            }
            opp = save_opportunity(db, save_item, owner, data_origin="operator")
            ev = dict(opp.raw_evidence or {}) if isinstance(opp.raw_evidence, dict) else {}
            ev.update({k: v for k, v in evidence.items() if v is not None})
            try:
                hydrate_opportunity_from_paid_store(opp)
            except Exception:
                pass
            opp.raw_evidence = ev
            if not ok and (opp.status or "").lower() in {
                "",
                "open",
                "active",
                "saved",
                "researching",
            }:
                opp.status = "researching"
            elif (opp.status or "").lower() in {"", "researching", "open", "active"}:
                opp.status = "saved"

            from m3.research.federal_intake import stamp_canonical_pipeline

            stamp_canonical_pipeline(
                opp,
                source_key="nextbid",
                notice={
                    "nb_id": nb,
                    "solicitation_number": item.get("solicitation_number")
                    or getattr(opp, "solicitation_number", None),
                    "notice_id": item.get("notice_id"),
                },
                actor="nextbid_stage_c_fit_promote",
            )

            db.add(opp)
            enqueue_auto_pipeline(opp, reason="nextbid_stage_c_fit_promote")
            db.commit()
            if existed is None:
                stats["created"] += 1
            else:
                stats["updated"] += 1
            stats["enqueued"] += 1
            if len(stats["samples"]) < 8:
                stats["samples"].append(
                    {
                        "nb_id": nb,
                        "opp_id": str(opp.id),
                        "title": (opp.title or "")[:120],
                        "status": opp.status,
                    }
                )
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            stats["errors"].append(f"{nb}:{type(exc).__name__}:{str(exc)[:140]}")
            if len(stats["errors"]) >= 25:
                break
    return stats
