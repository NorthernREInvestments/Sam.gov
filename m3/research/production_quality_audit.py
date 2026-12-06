"""Hourly production quality audit — catch and fix local evidence bugs.

Free-only (no NextBid / OpenAI / web_search):
1. Re-extract downloaded package docs stuck as unsupported/failed (.bin OOXML, etc.)
2. Scrub stale unavailable_reasons and backfill geo_city from shipping_delivery

Wired into the existing research schedule daemon; also runnable via
``python -m m3.research.jobs production-quality-audit``.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.orm.attributes import flag_modified

from m3.config import get_settings
from m3.db import SessionLocal
from m3.models import Opportunity, SolicitationPackage
from m3.research.enrich import enrich_opportunity_fields
from m3.research.package import reattempt_package_extractions
from m3.research.product_category import guess_product_category
from m3.research.valuation import parse_shipping_place


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _status_path() -> Path:
    p = get_settings().data_root() / "nextbid_checkpoints" / "production_quality_audit_status.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def write_audit_status(payload: dict[str, Any]) -> None:
    _status_path().write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def audit_status() -> dict[str, Any]:
    path = _status_path()
    if not path.exists():
        return {"started": False, "last_result": None}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"started": False, "last_result": None, "error": "status_unreadable"}


def _opp_needs_field_scrub(o: Opportunity) -> bool:
    """True when evidence claims a field is missing but we already have it."""
    ev = o.raw_evidence if isinstance(o.raw_evidence, dict) else {}
    reasons = ev.get("unavailable_reasons") if isinstance(ev.get("unavailable_reasons"), dict) else {}
    fs = ev.get("field_status") if isinstance(ev.get("field_status"), dict) else {}
    dual = ev.get("dual_pass") if isinstance(ev.get("dual_pass"), dict) else {}
    ship = dual.get("shipping_delivery") if isinstance(dual.get("shipping_delivery"), dict) else {}
    dest = str(ship.get("destination") or ship.get("evidence") or "").strip()
    title_blob = " ".join(
        str(x or "") for x in (o.title, o.display_title, ev.get("what_they_want"), ev.get("official_title"))
    )

    if o.deadline_at and ("deadline_at" in reasons or fs.get("deadline_at") == "not_published"):
        return True
    if o.quantity not in (None, "", "unknown") and "quantity" in reasons:
        return True
    if (ev.get("geo_city") or "").strip() and "geo_city" in reasons:
        return True
    if dest and not (ev.get("geo_city") or "").strip():
        return True
    # Stale reason for a field enrich would mark verified from listing columns
    if o.geo_state and "geo_state" in reasons:
        return True
    if o.solicitation_number and "solicitation_number" in reasons:
        return True
    # Kitchen "microwave" mistag on test gear (FieldFox / VNA / spectrum analyzer).
    cat = (o.product_category or "").strip().lower()
    if cat == "appliances" and re.search(
        r"(?i)fieldfox|keysight|spectrum\s+analyzer|vector\s+network|microwave\s+analyzer|\bvna\b",
        title_blob,
    ):
        return True
    return False


def _scrub_opportunity_fields(db: Session, o: Opportunity) -> dict[str, Any] | None:
    ev = dict(o.raw_evidence or {}) if isinstance(o.raw_evidence, dict) else {}
    before_reasons = dict(ev.get("unavailable_reasons") or {})
    before_city = ev.get("geo_city")
    item = {
        "title": o.title,
        "deadline_at": o.deadline_at.isoformat() if o.deadline_at else None,
        "deadline_timezone": ev.get("deadline_timezone"),
        "geo_state": o.geo_state,
        "geo_city": ev.get("geo_city"),
        "quantity": o.quantity,
        "set_aside": o.set_aside,
        "set_aside_verified": o.set_aside_verified,
        "solicitation_number": o.solicitation_number,
        "buyer_name": o.buyer_name,
        "product_category": o.product_category,
        "official_url": o.official_url,
        "documents_available": o.documents_available,
        "estimated_value_min": o.estimated_value_min,
        "estimated_value_max": o.estimated_value_max,
        "estimated_value_unknown": o.estimated_value_unknown,
        "manufacturer": ev.get("manufacturer"),
        "evidence": ev,
    }
    out = enrich_opportunity_fields(item)
    new_ev = dict(out.get("evidence") or ev)
    new_ev["field_status"] = out.get("field_status") or {}
    new_ev["unavailable_reasons"] = out.get("unavailable_reasons") or {}
    if out.get("geo_city"):
        new_ev["geo_city"] = out["geo_city"]
    if out.get("geo_state") and not o.geo_state:
        o.geo_state = out["geo_state"]

    dual = new_ev.get("dual_pass") if isinstance(new_ev.get("dual_pass"), dict) else {}
    ship = dual.get("shipping_delivery") if isinstance(dual.get("shipping_delivery"), dict) else {}
    place = parse_shipping_place(ship)
    if place.get("delivery_city") and not (new_ev.get("geo_city") or "").strip():
        new_ev["geo_city"] = place["delivery_city"]
        fs = dict(new_ev.get("field_status") or {})
        fs["geo_city"] = "verified"
        new_ev["field_status"] = fs
        reasons = dict(new_ev.get("unavailable_reasons") or {})
        reasons.pop("geo_city", None)
        new_ev["unavailable_reasons"] = reasons
    if place.get("delivery_state") and not o.geo_state:
        o.geo_state = place["delivery_state"]
    if place.get("delivery_city") and not ship.get("destination"):
        ship = dict(ship)
        ship["destination"] = ", ".join(
            p
            for p in (
                place.get("delivery_city"),
                place.get("delivery_state"),
                place.get("delivery_zip"),
            )
            if p
        )
        dual = dict(dual)
        dual["shipping_delivery"] = ship
        new_ev["dual_pass"] = dual

    before_cat = (o.product_category or "").strip().lower()
    guessed = guess_product_category(
        o.title, o.display_title, new_ev.get("what_they_want"), new_ev.get("official_title")
    )
    cat_changed = False
    if guessed and guessed != before_cat and (
        not before_cat or (before_cat == "appliances" and guessed == "test_measurement")
    ):
        o.product_category = guessed
        new_ev["product_category"] = guessed
        cat_changed = True

    after_reasons = dict(new_ev.get("unavailable_reasons") or {})
    after_city = new_ev.get("geo_city")
    if (
        after_reasons == before_reasons
        and after_city == before_city
        and o.geo_state == item.get("geo_state")
        and not cat_changed
    ):
        return None

    o.raw_evidence = new_ev
    try:
        flag_modified(o, "raw_evidence")
    except Exception:
        pass
    db.add(o)
    return {
        "opportunity_id": str(o.id),
        "removed_reasons": sorted(set(before_reasons) - set(after_reasons)),
        "geo_city": after_city,
        "geo_city_was": before_city,
        "product_category": o.product_category if cat_changed else None,
    }


def repair_unsupported_extractions(
    db: Session,
    *,
    max_packages: int = 40,
) -> dict[str, Any]:
    rows = db.execute(
        text(
            """
            select package_id::text, count(*) as n
            from package_documents
            where download_status = 'downloaded'
              and extraction_status in ('unsupported', 'failed')
            group by package_id
            order by n desc
            limit :lim
            """
        ),
        {"lim": max(1, int(max_packages))},
    ).fetchall()
    considered = 0
    recovered_docs = 0
    packages_touched = 0
    samples: list[dict[str, Any]] = []
    for pkg_id, _n in rows:
        pkg = (
            db.query(SolicitationPackage)
            .options(joinedload(SolicitationPackage.documents))
            .filter_by(id=pkg_id)
            .one_or_none()
        )
        if not pkg:
            continue
        considered += 1
        result = reattempt_package_extractions(db, pkg)
        got = int(result.get("recovered") or 0)
        if got:
            packages_touched += 1
            recovered_docs += got
            if len(samples) < 12:
                samples.append(result)
    return {
        "packages_scanned": considered,
        "packages_repaired": packages_touched,
        "docs_recovered": recovered_docs,
        "samples": samples,
    }


def repair_stale_field_reasons(
    db: Session,
    *,
    max_opps: int = 80,
) -> dict[str, Any]:
    # Wider than ACTIVE_OPP_STATUSES — UI bugs show up on researching/saved rows too.
    statuses = (
        "saved",
        "pursuing",
        "researching",
        "active",
        "worth_reviewing",
        "discovered",
        "triaged",
    )
    # Prefer recently touched rows; scan a multiple then filter to those that need scrub.
    candidates = (
        db.query(Opportunity)
        .filter(Opportunity.status.in_(list(statuses)))
        .order_by(Opportunity.updated_at.desc())
        .limit(max(80, int(max_opps) * 5))
        .all()
    )
    scanned = 0
    repaired = 0
    samples: list[dict[str, Any]] = []
    for o in candidates:
        if not _opp_needs_field_scrub(o):
            continue
        scanned += 1
        if scanned > int(max_opps):
            break
        fix = _scrub_opportunity_fields(db, o)
        if fix:
            repaired += 1
            if len(samples) < 12:
                samples.append(fix)
    return {
        "candidates_seen": len(candidates),
        "opps_needing_scrub": scanned,
        "opps_repaired": repaired,
        "samples": samples,
    }


def run_production_quality_audit(
    *,
    max_packages: int = 40,
    max_opps: int = 80,
    db: Session | None = None,
) -> dict[str, Any]:
    """Catch-and-fix pass. Safe to run hourly. No metered spend."""
    own_session = db is None
    session = db or SessionLocal()
    started = _utc()
    out: dict[str, Any] = {
        "ok": True,
        "job": "production-quality-audit",
        "started_at": started,
        "metered": False,
    }
    try:
        extract = repair_unsupported_extractions(session, max_packages=max_packages)
        fields = repair_stale_field_reasons(session, max_opps=max_opps)
        session.commit()
        out["extract_repair"] = extract
        out["field_scrub"] = fields
        out["finished_at"] = _utc()
        out["fixed_anything"] = bool(
            extract.get("docs_recovered") or fields.get("opps_repaired")
        )
    except Exception as exc:
        session.rollback()
        out["ok"] = False
        out["error"] = f"{type(exc).__name__}:{exc}"[:400]
        out["finished_at"] = _utc()
    finally:
        if own_session:
            session.close()
    write_audit_status(
        {
            "at": _utc(),
            "last_result": out,
            "last_ok": bool(out.get("ok")),
        }
    )
    return out
