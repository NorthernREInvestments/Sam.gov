"""Canonical M3 operator job entrypoints (manual CLI; Railway runs the same logic in-app).

Usage:
  python -m m3.research.jobs auto-pipeline-pass
  python -m m3.research.jobs buying-profile-backfill
  python -m m3.research.jobs buying-profile-requeue
  python -m m3.research.jobs change-watch-scan
  python -m m3.research.jobs closed-retention-30d
  python -m m3.research.jobs delaware-open-bids-steps
  python -m m3.research.jobs free-source-daily
  python -m m3.research.jobs free-source-steps
  python -m m3.research.jobs free-source-wiring
  python -m m3.research.jobs funnel-backfill
  python -m m3.research.jobs hist-free-qty
  python -m m3.research.jobs hist-qty-gap-audit
  python -m m3.research.jobs hist-revalue
  python -m m3.research.jobs nebraska-spb-steps
  python -m m3.research.jobs nextbid-offline-promote
  python -m m3.research.jobs nj-purchase-steps
  python -m m3.research.jobs production-quality-audit
  python -m m3.research.jobs reopen-fake-dual-pass
  python -m m3.research.jobs reopen-false-research
  python -m m3.research.jobs reopen-portal-attachments
  python -m m3.research.jobs scrub-bool-qty
  python -m m3.research.jobs tn-cpo-steps
  python -m m3.research.jobs uw-procurement-steps

No build-specific runner scripts. NextBid remains fail-closed when locked.
"""

from __future__ import annotations

import argparse

import json




from typing import Any





from m3.db import SessionLocal

from m3.models import Opportunity













def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="m3.research.jobs")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_pqa = sub.add_parser(
        "production-quality-audit",
        help=(
            "Hourly catch+fix (free): re-extract unsupported .bin/OOXML package docs "
            "and scrub stale unavailable_reasons / backfill geo from shipping"
        ),
    )
    p_pqa.add_argument("--max-packages", type=int, default=50)
    p_pqa.add_argument("--max-opps", type=int, default=100)
    p_reopen = sub.add_parser(
        "reopen-false-research",
        help=(
            "Reopen falsely completed historical/supplier/competitive research; "
            "reclassify EXACT award match_class competitive signals (free)"
        ),
    )
    p_reopen.add_argument("--limit", type=int, default=500)
    p_portal_attach = sub.add_parser(
        "reopen-portal-attachments",
        help=(
            "Double-check every pre-change portal/HTML row for on-page "
            "attachments (Additional Documents / PDFs). Free — no SAM credits."
        ),
    )
    p_portal_attach.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Max rows to reopen (0 = all owing the attachments pass)",
    )
    p_fake_dual = sub.add_parser(
        "reopen-fake-dual-pass",
        help=(
            "Clear dual_pass review_complete stamps that lack OpenAI coverage; "
            "requeue for real dual-pass (free DB-only)"
        ),
    )
    p_fake_dual.add_argument("--limit", type=int, default=0)
    p_bool_qty = sub.add_parser(
        "scrub-bool-qty",
        help="Clear boolean True/False quantity pollution (free DB-only)",
    )
    p_bool_qty.add_argument("--limit", type=int, default=0)
    sub.add_parser(
        "hist-qty-gap-audit",
        help=(
            "Free local triage of EXACT award quantity gaps: stamp "
            "sam_eligible vs outside_api_window vs needs_detail; report "
            "not-researched vs alternate-doc vs exhausted (no SAM spend)"
        ),
    )
    p_reval = sub.add_parser(
        "hist-revalue",
        help=(
            "Rebuild historical pricing profiles from already-captured usable "
            "unit prices and re-run valuation (no SAM API / no network required "
            "for the sync itself). Fixes stale value_research after archive apply."
        ),
    )
    p_reval.add_argument(
        "--limit",
        type=int,
        default=0,
        help="If >0, only process this many opportunities",
    )
    p_free_hist = sub.add_parser(
        "hist-free-qty",
        help=(
            "Contract-driven free historical qty/unit $ for EXACT awards still "
            "missing prices: USAspending description + cached falextract + "
            "public notice HTML. Never spends SAM Opportunities API credits."
        ),
    )
    p_free_hist.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Max opportunities to process (default 50)",
    )
    p_ne_steps = sub.add_parser(
        "nebraska-spb-steps",
        help=(
            "Stepped free Nebraska SPB pipeline: LIST→REGEX→BODY OpenAI→DOCS only if PRODUCT→"
            "every-word DOC_READ→KEEP fits / TRASH rest (no NextBid credits)"
        ),
    )
    p_ne_steps.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Smoke-test cap only. Omit for full board (free — no pull limit).",
    )
    p_ne_steps.add_argument(
        "--skip-doc-read",
        action="store_true",
        help="Stop after KEEP_OR_TRASH without every-word OpenAI on kept docs",
    )
    p_nj_steps = sub.add_parser(
        "nj-purchase-steps",
        help=(
            "Stepped free NJ Purchase Bureau pipeline: LIST→REGEX→BODY OpenAI→DOCS only if PRODUCT→"
            "every-word DOC_READ→KEEP fits / TRASH rest (no NextBid credits)"
        ),
    )
    p_nj_steps.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Smoke-test cap only. Omit for full board (free — no pull limit).",
    )
    p_nj_steps.add_argument(
        "--skip-doc-read",
        action="store_true",
        help="Stop after KEEP_OR_TRASH without every-word OpenAI on kept docs",
    )
    p_tn_steps = sub.add_parser(
        "tn-cpo-steps",
        help=(
            "Stepped free Tennessee CPO pipeline: LIST→REGEX→BODY OpenAI→DOCS only if PRODUCT→"
            "every-word DOC_READ→KEEP fits / TRASH rest (no NextBid credits)"
        ),
    )
    p_tn_steps.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Smoke-test cap only. Omit for full board (free — no pull limit).",
    )
    p_tn_steps.add_argument(
        "--skip-doc-read",
        action="store_true",
        help="Stop after KEEP_OR_TRASH without every-word OpenAI on kept docs",
    )
    p_uw_steps = sub.add_parser(
        "uw-procurement-steps",
        help=(
            "Stepped free UW Procurement pipeline: LIST→REGEX→BODY OpenAI→DOCS only if PRODUCT→"
            "every-word DOC_READ→KEEP fits / TRASH rest (no NextBid credits)"
        ),
    )
    p_uw_steps.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Smoke-test cap only. Omit for full board (free — no pull limit).",
    )
    p_uw_steps.add_argument(
        "--skip-doc-read",
        action="store_true",
        help="Stop after KEEP_OR_TRASH without every-word OpenAI on kept docs",
    )
    p_de_steps = sub.add_parser(
        "delaware-open-bids-steps",
        help=(
            "Stepped free Delaware MMP pipeline: LIST→REGEX→BODY OpenAI→DOCS only if PRODUCT→"
            "every-word DOC_READ→KEEP fits / TRASH rest (no NextBid credits)"
        ),
    )
    p_de_steps.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Smoke-test cap only. Omit for full board (free — no pull limit).",
    )
    p_de_steps.add_argument(
        "--skip-doc-read",
        action="store_true",
        help="Stop after KEEP_OR_TRASH without every-word OpenAI on kept docs",
    )
    p_free_steps = sub.add_parser(
        "free-source-steps",
        help="Stepped free-source pipeline for any wired adapter (nebraska_spb, nj_purchase, tn_cpo, uw_procurement, delaware_open_bids, …)",
    )
    p_free_steps.add_argument(
        "--source",
        required=True,
        help="Source key with a free stepped adapter (e.g. nebraska_spb, nj_purchase)",
    )
    p_free_steps.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Smoke-test cap only. Omit for full board (free sites have no pull limit).",
    )
    p_free_steps.add_argument("--skip-doc-read", action="store_true")
    p_free_daily = sub.add_parser(
        "free-source-daily",
        help=(
            "Once-a-day FULL pull of every wired free portal (NE/NJ/TN/…): no listing cap, "
            "download all PRODUCT docs, every-word only for new/changed packages. "
            "Auto-retries portals that die; --resume-failed re-runs only prior failures."
        ),
    )
    p_free_daily.add_argument(
        "--skip-doc-read",
        action="store_true",
        help="List/triage/download only; skip OpenAI every-word",
    )
    p_free_daily.add_argument(
        "--resume-failed",
        action="store_true",
        help="Re-run only sources that failed in DAILY_FULL_BOARD_LAST.json",
    )
    p_free_daily.add_argument(
        "--sources",
        default="",
        help="Comma-separated source keys to run (default: all, or failed if --resume-failed)",
    )
    p_free_daily.add_argument(
        "--max-source-attempts",
        type=int,
        default=3,
        help="Auto-retry count per portal on crash (default 3)",
    )
    sub.add_parser(
        "free-source-wiring",
        help="Report free-portal wiring (adapters/allowlist/scheduler) with zero HTTP/OpenAI pulls",
    )
    p_change_watch = sub.add_parser(
        "change-watch-scan",
        help=(
            "Fingerprint saved solicitation packages for new amendments/change orders "
            "(no scheduler activation; optional --live-refresh later)"
        ),
    )
    p_change_watch.add_argument("--limit", type=int, default=200)
    p_auto = sub.add_parser(
        "auto-pipeline-pass",
        help="Advance queued Opportunities through automatic commercial research steps",
    )
    p_auto.add_argument("--limit", type=int, default=25)
    p_auto.add_argument("--steps", type=int, default=3)
    p_auto.add_argument("--no-openai", action="store_true")
    p_auto.add_argument(
        "--all-active",
        action="store_true",
        help="Include all Active/researching opportunities, not only prior OpenAI keeps",
    )
    p_backfill = sub.add_parser(
        "funnel-backfill",
        help="Enqueue all existing Active opportunities and advance them through the auto funnel",
    )
    p_backfill.add_argument("--rounds", type=int, default=6)
    p_backfill.add_argument("--limit", type=int, default=150)
    p_backfill.add_argument("--steps", type=int, default=4)
    p_backfill.add_argument("--no-openai", action="store_true")
    p_det_bf = sub.add_parser(
        "buying-profile-backfill",
        help=(
            "Free: re-read local solicitation text and fill blank shipping/award/line "
            "profiles with taught deterministic extractors (no OpenAI)."
        ),
    )
    p_det_bf.add_argument("--limit", type=int, default=500)
    p_det_rq = sub.add_parser(
        "buying-profile-requeue",
        help=(
            "DB-only: reset blank dual_pass buying profiles and enqueue all active "
            "rows so the live funnel drain re-runs dual_pass overnight."
        ),
    )
    p_det_rq.add_argument("--batch-size", type=int, default=200)
    p_det_rq.add_argument("--max-rows", type=int, default=0, help="0 = all active rows")
    p_retention30 = sub.add_parser(
        "closed-retention-30d",
        help=(
            "Soft-archive closed opportunities after close+30d with no unresolved change "
            "(skips bids; never deletes paid evidence). Default dry-run."
        ),
    )
    p_retention30.add_argument("--apply", action="store_true", help="Actually soft-archive (default dry-run)")
    p_retention30.add_argument("--limit", type=int, default=500)
    p_nb_off = sub.add_parser(
        "nextbid-offline-promote",
        help=(
            "Offline only: promote already-paid NextBid packages + get_opportunity "
            "bodies into the shared free funnel (SAM-style checks). Never unlocks "
            "NextBid; zero metered calls."
        ),
    )
    p_nb_off.add_argument("--dry-run", action="store_true")
    p_nb_off.add_argument("--limit", type=int, default=None, help="Package promote limit")
    p_nb_off.add_argument("--package-limit", type=int, default=None, help="Alias for --limit")
    p_nb_off.add_argument(
        "--include-linked",
        action="store_true",
        help="Also re-link packages that already have opportunity_id",
    )
    p_nb_off.add_argument(
        "--paid-detail-limit",
        type=int,
        default=500,
        help="Max open paid get_opportunity bodies to upsert into the free funnel",
    )
    args = parser.parse_args(argv)
    db = SessionLocal()
    try:
        if args.cmd == "reopen-false-research":
            from m3.research.auto_pipeline import bulk_reopen_false_research_completions

            out = bulk_reopen_false_research_completions(db, limit=int(args.limit or 500))
            print(json.dumps(out, indent=2, default=str))
        elif args.cmd == "reopen-portal-attachments":
            from m3.research.auto_pipeline import reopen_portal_attachment_debt

            lim = int(getattr(args, "limit", 0) or 0)
            out = reopen_portal_attachment_debt(
                db, limit=(lim if lim > 0 else None), commit=True
            )
            print(json.dumps(out, indent=2, default=str))
        elif args.cmd == "reopen-fake-dual-pass":
            from m3.research.auto_pipeline import reopen_fake_dual_pass_completions

            lim = int(getattr(args, "limit", 0) or 0)
            out = reopen_fake_dual_pass_completions(
                db, limit=(lim if lim > 0 else None), commit=True
            )
            print(json.dumps(out, indent=2, default=str))
        elif args.cmd == "scrub-bool-qty":
            from m3.research.auto_pipeline import scrub_boolean_quantities

            lim = int(getattr(args, "limit", 0) or 0)
            out = scrub_boolean_quantities(
                db, limit=(lim if lim > 0 else None), commit=True
            )
            print(json.dumps(out, indent=2, default=str))
        elif args.cmd == "hist-qty-gap-audit":
            from collections import Counter

            from sqlalchemy.orm.attributes import flag_modified

            from m3.provenance import ACTIVE_OPP_STATUSES
            from m3.research.auto_pipeline import _historical_quantity_gap_summary
            from m3.research.historical_quantity import triage_exact_award_quantity_gaps

            opps = (
                db.query(Opportunity)
                .filter(Opportunity.status.in_(list(ACTIVE_OPP_STATUSES)))
                .all()
            )
            triage_totals: Counter[str] = Counter()
            gap_totals: Counter[str] = Counter()
            status_totals: Counter[str] = Counter()
            touched = 0
            for opp in opps:
                raw = dict(opp.raw_evidence or {})
                hist = raw.get("historical_research")
                if not isinstance(hist, dict):
                    continue
                awards = [dict(a) for a in (hist.get("awards") or []) if isinstance(a, dict)]
                if not any(
                    str(a.get("match_class") or "").upper().startswith("EXACT")
                    for a in awards
                ):
                    continue
                stats = triage_exact_award_quantity_gaps(awards)
                gap = _historical_quantity_gap_summary(awards)
                hist = dict(hist)
                hist["awards"] = awards
                hist["quantity_gap_triage"] = stats
                hist["quantity_gap_summary"] = gap
                from datetime import datetime, timezone

                hist["quantity_triage_at"] = datetime.now(timezone.utc).isoformat()
                raw["historical_research"] = hist
                opp.raw_evidence = raw
                flag_modified(opp, "raw_evidence")
                db.add(opp)
                touched += 1
                for k, v in stats.items():
                    triage_totals[k] += int(v or 0)
                for k in (
                    "usable_unit_prices",
                    "not_sufficiently_researched",
                    "needs_alternate_document_channel",
                    "exhausted_public_channels",
                    "exact_or_verified_awards",
                ):
                    gap_totals[k] += int(gap.get(k) or 0)
                for sk, sv in (gap.get("by_status") or {}).items():
                    status_totals[str(sk)] += int(sv or 0)
            db.commit()
            out = {
                "ok": True,
                "opps_touched": touched,
                "triage": dict(triage_totals),
                "gap_rollups": dict(gap_totals),
                "by_status": dict(status_totals.most_common()),
                "note": (
                    "outside_api_window counts as needs_alternate_document_channel, "
                    "not final unavailability"
                ),
            }
            print(json.dumps(out, indent=2, default=str), flush=True)
        elif args.cmd == "hist-revalue":
            from sqlalchemy.orm.attributes import flag_modified

            from m3.provenance import ACTIVE_OPP_STATUSES
            from m3.research.auto_pipeline import sync_historical_pricing_into_opportunity

            lim = int(getattr(args, "limit", 0) or 0)
            opps = (
                db.query(Opportunity)
                .filter(Opportunity.status.in_(list(ACTIVE_OPP_STATUSES)))
                .all()
            )
            synced = 0
            newly_valued = 0
            samples: list[dict[str, Any]] = []
            for opp in opps:
                raw = opp.raw_evidence if isinstance(opp.raw_evidence, dict) else {}
                hist = raw.get("historical_research") if isinstance(raw, dict) else {}
                if not isinstance(hist, dict):
                    continue
                usable = int(hist.get("usable_unit_prices") or 0)
                if usable <= 0:
                    continue
                before = opp.estimated_value_min
                result = sync_historical_pricing_into_opportunity(
                    opp, reopen_downstream=True
                )
                flag_modified(opp, "raw_evidence")
                db.add(opp)
                synced += 1
                if before is None and opp.estimated_value_min is not None:
                    newly_valued += 1
                    if len(samples) < 12:
                        samples.append(
                            {
                                "sol": opp.solicitation_number,
                                "estimated_value_min": float(opp.estimated_value_min),
                                "source": result.get("value_source"),
                                "unit": result.get("representative_unit_price"),
                            }
                        )
                if lim and synced >= lim:
                    break
            db.commit()
            valued_now = (
                db.query(Opportunity)
                .filter(
                    Opportunity.status.in_(list(ACTIVE_OPP_STATUSES)),
                    Opportunity.estimated_value_min.isnot(None),
                )
                .count()
            )
            out = {
                "ok": True,
                "synced": synced,
                "newly_valued": newly_valued,
                "valued_active_now": valued_now,
                "samples": samples,
                "hist_sam_api_enabled": False,
                "note": "Local sync only — no SAM Opportunities API credits used.",
            }
            try:
                from m3.config import get_settings

                out["hist_sam_api_enabled"] = bool(
                    get_settings().hist_sam_api_enabled
                )
            except Exception:
                pass
            print(json.dumps(out, indent=2, default=str), flush=True)
        elif args.cmd == "hist-free-qty":
            from sqlalchemy.orm.attributes import flag_modified

            from m3.provenance import ACTIVE_OPP_STATUSES
            from m3.research.auto_pipeline import (
                _archive_only_quantity_lookups,
                _historical_quantity_gap_summary,
                sync_historical_pricing_into_opportunity,
            )
            from m3.research.historical_match import normalize_award_record
            from m3.research.historical_quantity import attach_verified_quantities
            from m3.research.historical_usaspending import (
                enrich_award_with_usaspending_detail,
            )

            lim = int(getattr(args, "limit", 50) or 50)
            opps = (
                db.query(Opportunity)
                .filter(Opportunity.status.in_(list(ACTIVE_OPP_STATUSES)))
                .all()
            )
            processed = 0
            gained_unit = 0
            newly_valued = 0
            enriched_n = 0
            evidence: list[dict[str, Any]] = []
            for opp in opps:
                raw = dict(opp.raw_evidence or {})
                hist = dict(raw.get("historical_research") or {})
                awards = [
                    dict(a) for a in (hist.get("awards") or []) if isinstance(a, dict)
                ]
                exact_gap = [
                    a
                    for a in awards
                    if str(a.get("match_class") or "").upper().startswith("EXACT")
                    and not (
                        a.get("unit_price") not in (None, "", "null")
                        and (
                            a.get("unit_price_derived")
                            or a.get("quantity_verified")
                            or a.get("quantity_source")
                        )
                    )
                ]
                if not exact_gap:
                    continue
                before_u = int(hist.get("usable_unit_prices") or 0)
                before_val = opp.estimated_value_min
                # Free USAspending detail first — recovers sol id + description qty.
                for a in exact_gap[:12]:
                    if a.get("solicitation_id") and a.get("quantity") not in (
                        None,
                        "",
                        "null",
                    ):
                        continue
                    if not (a.get("generated_internal_id") or a.get("award_id")):
                        continue
                    try:
                        enrich_award_with_usaspending_detail(a)
                        enriched_n += 1
                    except Exception:
                        continue
                attach_verified_quantities(
                    awards,
                    lookups=_archive_only_quantity_lookups(opp),
                    max_external_lookups=25,
                )
                usable = 0
                for a in awards:
                    a.update(
                        normalize_award_record(a, current_nsn=None, current_mpn=None)
                    )
                    if a.get("unit_price") not in (None, "", "null") and (
                        a.get("unit_price_derived")
                        or a.get("quantity_verified")
                        or a.get("quantity_source")
                    ):
                        usable += 1
                if usable > before_u:
                    gained_unit += usable - before_u
                hist["awards"] = awards
                hist["usable_unit_prices"] = usable
                hist["quantity_gap_summary"] = _historical_quantity_gap_summary(awards)
                # Local import: other branches in main() also bind `datetime`.
                from datetime import datetime as _dt
                from datetime import timezone as _tz

                hist["free_qty_at"] = _dt.now(_tz.utc).isoformat()
                raw["historical_research"] = hist
                opp.raw_evidence = raw
                if usable > 0:
                    sync_historical_pricing_into_opportunity(
                        opp, awards=awards, reopen_downstream=True
                    )
                if before_val is None and opp.estimated_value_min is not None:
                    newly_valued += 1
                if usable > before_u and len(evidence) < 15:
                    for a in awards:
                        src = str(a.get("quantity_source") or "")
                        if not src or a.get("unit_price") in (None, "", "null"):
                            continue
                        if src.startswith("sam_archive") or src.startswith(
                            "usaspending"
                        ):
                            evidence.append(
                                {
                                    "sol": opp.solicitation_number,
                                    "hist_sol": a.get("solicitation_id"),
                                    "unit_price": a.get("unit_price"),
                                    "quantity": a.get("quantity"),
                                    "source": src,
                                }
                            )
                            break
                flag_modified(opp, "raw_evidence")
                db.add(opp)
                processed += 1
                if processed % 10 == 0:
                    db.commit()
                    print(
                        f"hist_free_qty {processed} gained_unit={gained_unit}",
                        flush=True,
                    )
                if lim and processed >= lim:
                    break
            db.commit()
            out = {
                "ok": True,
                "processed": processed,
                "usaspending_detail_enrichments": enriched_n,
                "gained_unit_prices": gained_unit,
                "newly_valued": newly_valued,
                "evidence_samples": evidence,
                "note": (
                    "Free sources only (USAspending detail / description / "
                    "archive cache / public HTML). SAM Opportunities API not used."
                ),
            }
            print(json.dumps(out, indent=2, default=str), flush=True)
        elif args.cmd == "production-quality-audit":
            from m3.research.production_quality_audit import run_production_quality_audit

            result = run_production_quality_audit(
                max_packages=int(getattr(args, "max_packages", 50) or 50),
                max_opps=int(getattr(args, "max_opps", 100) or 100),
                db=db,
            )
            print(json.dumps(result, default=str), flush=True)
        elif args.cmd == "nextbid-offline-promote":
            from m3.research.nextbid_controller import acquisition_locked
            from m3.research.nextbid_killswitch import emergency_stop_status
            from m3.research.nextbid_offline_promote import (
                promote_paid_nextbid_into_free_funnel,
            )

            assert acquisition_locked(), "offline promote requires NextBid emergency lock"
            kill_before = emergency_stop_status()
            limit = getattr(args, "limit", None)
            if limit is None:
                limit = getattr(args, "package_limit", None)
            result = promote_paid_nextbid_into_free_funnel(
                db,
                package_limit=int(limit) if limit else 2000,
                paid_detail_limit=int(getattr(args, "paid_detail_limit", 500) or 500),
                dry_run=bool(getattr(args, "dry_run", False)),
            )
            # include-linked only affects package pass when explicitly requested
            if bool(getattr(args, "include_linked", False)) and not bool(
                getattr(args, "dry_run", False)
            ):
                from m3.research.nextbid_offline_promote import promote_kept_nextbid_packages

                result["linked_repass"] = promote_kept_nextbid_packages(
                    db,
                    limit=int(limit) if limit else None,
                    only_unlinked=False,
                    dry_run=False,
                )
            assert acquisition_locked(), "offline promote must not unlock acquisition"
            result["killswitch_before"] = kill_before
            result["killswitch_after"] = emergency_stop_status()
            result["metered_nextbid_this_job"] = 0
            print(
                json.dumps(
                    {"ok": bool(result.get("ok")), "nextbid_offline_promote": result},
                    indent=2,
                    default=str,
                ),
                flush=True,
            )
        elif args.cmd == "nebraska-spb-steps":
            from m3.research.free_source_step_pipeline import run_nebraska_spb_steps

            result = run_nebraska_spb_steps(
                limit=args.limit,
                read_docs=not bool(args.skip_doc_read),
            )
            print(json.dumps(result, default=str), flush=True)
        elif args.cmd == "nj-purchase-steps":
            from m3.research.free_source_step_pipeline import run_nj_purchase_steps

            result = run_nj_purchase_steps(
                limit=args.limit,
                read_docs=not bool(args.skip_doc_read),
            )
            print(json.dumps(result, default=str), flush=True)
        elif args.cmd == "tn-cpo-steps":
            from m3.research.free_source_step_pipeline import run_tn_cpo_steps

            result = run_tn_cpo_steps(
                limit=args.limit,
                read_docs=not bool(args.skip_doc_read),
            )
            print(json.dumps(result, default=str), flush=True)
        elif args.cmd == "uw-procurement-steps":
            from m3.research.free_source_step_pipeline import run_uw_procurement_steps

            result = run_uw_procurement_steps(
                limit=args.limit,
                read_docs=not bool(args.skip_doc_read),
            )
            print(json.dumps(result, default=str), flush=True)
        elif args.cmd == "delaware-open-bids-steps":
            from m3.research.free_source_step_pipeline import run_delaware_open_bids_steps

            result = run_delaware_open_bids_steps(
                limit=args.limit,
                read_docs=not bool(args.skip_doc_read),
            )
            print(json.dumps(result, default=str), flush=True)
        elif args.cmd == "free-source-steps":
            from m3.research.free_source_step_pipeline import run_free_source_steps

            result = run_free_source_steps(
                str(args.source),
                limit=args.limit,
                read_docs=not bool(args.skip_doc_read),
            )
            print(json.dumps(result, default=str), flush=True)
        elif args.cmd == "free-source-daily":
            from m3.research.free_source_step_pipeline import run_all_free_sources_daily

            src_raw = str(getattr(args, "sources", "") or "").strip()
            sources = [s.strip() for s in src_raw.split(",") if s.strip()] or None
            result = run_all_free_sources_daily(
                read_docs=not bool(args.skip_doc_read),
                sources=sources,
                max_source_attempts=int(getattr(args, "max_source_attempts", 3) or 3),
                resume_failed_only=bool(getattr(args, "resume_failed", False)),
            )
            print(json.dumps(result, default=str), flush=True)
        elif args.cmd == "free-source-wiring":
            from m3.research.free_source_step_pipeline import FREE_SOURCE_SPECS
            from m3.research.nextbid_schedule import free_source_scheduler_status
            from m3.research.source_allowlist import load_allowlist, owner_approved_entry
            from m3.models import SourceRegistry

            wired = []
            for key, spec in FREE_SOURCE_SPECS.items():
                row = db.query(SourceRegistry).filter_by(source_key=key).first()
                entry = owner_approved_entry(key) or {}
                wired.append(
                    {
                        "source_key": key,
                        "list_url": spec.get("list_url"),
                        "geo_state": spec.get("geo_state"),
                        "detail_mode": spec.get("detail_mode"),
                        "registry_present": bool(row),
                        "registry_adapter": (row.adapter if row else None),
                        "registry_enabled": (bool(row.is_enabled) if row else False),
                        "allowlist_approved": bool(entry.get("approved")),
                        "allowlist_live": bool(entry.get("live_acquisition")),
                        "step_job": {
                            "nebraska_spb": "nebraska-spb-steps",
                            "nj_purchase": "nj-purchase-steps",
                            "tn_cpo": "tn-cpo-steps",
                            "uw_procurement": "uw-procurement-steps",
                            "delaware_open_bids": "delaware-open-bids-steps",
                            "erie_ny": "free-source-steps --source erie_ny",
                            "worcester_ma": "free-source-steps --source worcester_ma",
                            "cleveland_oh": "free-source-steps --source cleveland_oh",
                            "jefferson_tx": "free-source-steps --source jefferson_tx",
                            "alaska_opn": "free-source-steps --source alaska_opn",
                            "tntech": "free-source-steps --source tntech",
                            "kent_state": "free-source-steps --source kent_state",
                            "tulsa_ok": "free-source-steps --source tulsa_ok",
                            "columbus_ga": "free-source-steps --source columbus_ga",
                        }.get(key)
                        or f"free-source-steps --source {key}",
                    }
                )
            al = load_allowlist()
            report = {
                "ok": True,
                "pulls_executed": False,
                "wired_stepped_sources": wired,
                "daily_job": "free-source-daily",
                "daily_mode": "full_board_twice_daily_slots",
                "scheduler": free_source_scheduler_status(),
                "scheduler_will_auto_pull": bool(
                    (free_source_scheduler_status().get("config") or {}).get("enabled")
                ),
                "allowlist_version": al.get("version"),
                "note": (
                    "Free: 08:00 + 15:00 local when SCHEDULER_ENABLED=true. "
                    "Paid NextBid: 08:00 with API call caps when unlocked. "
                    "SCHEDULER_ENABLED=false keeps auto-pull off."
                ),
            }
            out_path = get_settings().data_root() / "acceptance" / "free_source_wiring_last.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
            report["report"] = str(out_path)
            print(json.dumps(report, default=str), flush=True)
        elif args.cmd == "auto-pipeline-pass":
            from m3.research.auto_pipeline import run_auto_pipeline_pass

            report = run_auto_pipeline_pass(
                db,
                limit=int(args.limit or 25),
                max_steps_per_opp=int(args.steps or 3),
                allow_openai=not bool(args.no_openai),
                include_all_active=bool(getattr(args, "all_active", False)),
            )
            print(json.dumps(report, default=str), flush=True)
        elif args.cmd == "funnel-backfill":
            from m3.research.auto_pipeline import backfill_existing_through_funnel

            report = backfill_existing_through_funnel(
                db,
                rounds=int(args.rounds or 6),
                limit=int(args.limit or 150),
                max_steps_per_opp=int(args.steps or 4),
                allow_openai=not bool(args.no_openai),
            )
            print(json.dumps(report, default=str), flush=True)
        elif args.cmd == "buying-profile-backfill":
            from m3.research.auto_pipeline import backfill_deterministic_buying_profiles

            report = backfill_deterministic_buying_profiles(
                db, limit=int(getattr(args, "limit", 500) or 500)
            )
            print(json.dumps(report, default=str), flush=True)
        elif args.cmd == "buying-profile-requeue":
            from m3.research.auto_pipeline import requeue_blank_buying_profiles

            max_rows = int(getattr(args, "max_rows", 0) or 0) or None
            report = requeue_blank_buying_profiles(
                db,
                batch_size=int(getattr(args, "batch_size", 200) or 200),
                max_rows=max_rows,
            )
            print(json.dumps(report, default=str), flush=True)
        elif args.cmd == "change-watch-scan":
            from m3.models import SolicitationPackage
            from m3.research.change_watch import scan_package_for_changes

            pkgs = (
                db.query(SolicitationPackage)
                .order_by(SolicitationPackage.updated_at.desc())
                .limit(int(args.limit or 200))
                .all()
            )
            results = []
            changes = 0
            for pkg in pkgs:
                # Baseline / compare against stored docs (live portal re-discover is a later pass)
                r = scan_package_for_changes(db, pkg, live_docs=None)
                results.append(r)
                if r.get("changed"):
                    changes += 1
            db.commit()
            report = {
                "ok": True,
                "scanned": len(results),
                "changes_detected": changes,
                "mode": "stored_fingerprint_baseline_or_compare",
                "scheduler_activated": False,
                "sample": [r for r in results if r.get("changed")][:20]
                or results[:5],
                "note": (
                    "Records fingerprints and detects stored-doc deltas. "
                    "Live same-day portal re-check = next pass per source discover_docs."
                ),
            }
            out_path = get_settings().data_root() / "acceptance" / "change_watch_scan_last.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
            report["report"] = str(out_path)
            print(json.dumps(report, default=str), flush=True)
        elif args.cmd == "closed-retention-30d":
            from m3.research.change_watch import run_closed_retention_pass

            result = run_closed_retention_pass(
                db, dry_run=not bool(getattr(args, "apply", False)), limit=args.limit
            )
            out_path = get_settings().data_root() / "acceptance" / "closed_retention_30d_last.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
            result["report"] = str(out_path)
            print(json.dumps(result, default=str), flush=True)
        else:
            parser.error(f"unknown command {args.cmd}")
            return 2
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())

