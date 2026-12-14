"""Row-level disposition log for SAM CSV screening audits.

Every original CSV row gets a durable record: duplicate, amendment, reject,
retain, hold, or pending verification — with reasons. Cheap deterministic
rejects only for clear disqualifiers; unknown ≠ reject.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator  # Any used by opp screen helpers

from m3.config import get_settings

RESULT_DUPLICATE = "duplicate"
RESULT_AMENDMENT = "amendment"
RESULT_REJECT = "reject"
RESULT_RETAIN = "retain"
RESULT_HOLD = "hold"
RESULT_PENDING = "pending_verification"

# Metered / network-heavy work only after cheap title/sheet screen.
# hold = stop_spend; reject/unscreened must never burn SAM/NextBid/OpenAI.
TITLE_SCREEN_PAID_OK = frozenset({RESULT_RETAIN, RESULT_PENDING})


def title_screen_allows_paid(raw: Any) -> bool:
    """True only when cheap title/sheet screen cleared the seat for paid work."""
    blob = raw if isinstance(raw, dict) else {}
    ts = blob.get("title_screen") if isinstance(blob.get("title_screen"), dict) else {}
    return str(ts.get("result") or "") in TITLE_SCREEN_PAID_OK


def title_screen_paid_sql_clause(alias: str = "") -> str:
    """SQL fragment: require title_screen retain/pending before paid/API work."""
    prefix = f"{alias}." if alias else ""
    return (
        f"coalesce({prefix}raw_evidence->'title_screen'->>'result','') "
        f"in ('{RESULT_RETAIN}','{RESULT_PENDING}')"
    )

_SERVICES_RE = re.compile(
    r"(?i)\b(services?|construction|renovation|remodel(?:ing)?|restroom|"
    r"roof(?:ing)?|install(?:ation)?|"
    r"maintenance|training|consulting|rental|overhaul(?!\s+parts))\b"
)
_NON_ACTIONABLE = re.compile(
    r"(?i)^(sources\s+sought|presolicitation|special\s+notice|award\s+notice|justification)$"
)


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def disposition_dir() -> Path:
    p = get_settings().data_root() / "sam_sheet" / "dispositions"
    p.mkdir(parents=True, exist_ok=True)
    return p


def new_disposition_path(import_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(import_id or "import"))[:80]
    return disposition_dir() / f"{safe}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.jsonl"


def append_disposition(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


def cheap_screen_item(item: dict[str, Any], *, min_lead_days: int = 5) -> dict[str, Any]:
    """Deterministic preliminary disposition. Ambiguous → pending_verification."""
    title = str(item.get("title") or "")
    ntype = str(item.get("procurement_type") or item.get("notice_type") or "").strip()
    sol = str(item.get("solicitation_number") or item.get("notice_id") or "").strip()
    base = {
        "at": _utc(),
        "solicitation_number": sol or None,
        "notice_id": item.get("notice_id"),
        "external_key": item.get("external_key"),
        "title": title[:160],
    }
    if _NON_ACTIONABLE.match(ntype) or _NON_ACTIONABLE.search(ntype):
        return {
            **base,
            "result": RESULT_REJECT,
            "reason": f"non_actionable_notice_type:{ntype or 'unknown'}",
        }
    # Clear service/construction title — only when unambiguous
    if _SERVICES_RE.search(title) and not re.search(r"(?i)\b(parts?\s*kit|nsn|supply|equipment)\b", title):
        if re.search(
            r"(?i)\b(construction|renovation|remodel(?:ing)?|restroom|roofing|"
            r"rental\s+services?|uniform\s+rental|install(?:ation)?\s+of)\b",
            title,
        ) or re.search(r"(?i)^construction\b", title):
            return {**base, "result": RESULT_REJECT, "reason": "title_services_or_construction"}
        return {**base, "result": RESULT_PENDING, "reason": "title_may_be_services_needs_review"}

    # Deadline lead — calendar days at discovery (not timedelta hours).
    from datetime import datetime

    from m3.research.free_source_step_pipeline import (
        calendar_days_remaining,
        owner_short_deadline_override,
    )

    dl_raw = item.get("deadline_at")
    if dl_raw:
        try:
            dl = datetime.fromisoformat(str(dl_raw).replace("Z", "+00:00"))
            if dl.tzinfo is None:
                dl = dl.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            if dl < now:
                return {
                    **base,
                    "result": RESULT_REJECT,
                    "reason": f"past_deadline:{dl.date().isoformat()}",
                }
            if not owner_short_deadline_override(item):
                days = calendar_days_remaining(dl, now=now)
                if days < int(min_lead_days):
                    return {
                        **base,
                        "result": RESULT_REJECT,
                        "reason": f"closes_within_{min_lead_days}_days",
                        "calendar_days_remaining": days,
                    }
        except Exception:
            return {**base, "result": RESULT_PENDING, "reason": "deadline_unparseable"}

    set_aside = str(item.get("set_aside") or "").lower()
    if set_aside and "unrestricted" in set_aside:
        return {**base, "result": RESULT_REJECT, "reason": "unrestricted_competition"}
    if set_aside and "small business" not in set_aside and "sb" not in set_aside:
        # Ambiguous set-aside text — do not hard reject
        if set_aside not in {"", "none", "n/a"}:
            return {**base, "result": RESULT_PENDING, "reason": "set_aside_needs_review"}

    # Specialized inspection/testing → HOLD (not reject). Ordinary acceptance ≠ HOLD.
    try:
        from m3.research.eligibility_rank import detect_specialized_inspection

        insp = detect_specialized_inspection(
            title,
            item.get("description_text") or item.get("body_text") or "",
        )
        if insp.get("hold"):
            return {
                **base,
                "result": RESULT_HOLD,
                "reason": str(insp.get("reason") or "specialized_inspection_or_testing"),
                "matched": insp.get("matched"),
                "stop_spend": True,
            }
    except Exception:
        pass

    # Overseas / OCONUS-only ship-to — need a domestic US delivery point.
    try:
        from m3.research.product_discovery_config import overseas_shipping_reject_reason

        ship_blob = " ".join(
            str(item.get(k) or "")
            for k in (
                "title",
                "description_text",
                "body_text",
                "geo_location",
                "geo_state",
                "pop_street",
                "pop_zip",
                "place_of_performance",
            )
        )
        overseas = overseas_shipping_reject_reason(ship_blob)
        if overseas:
            return {**base, "result": RESULT_REJECT, "reason": overseas}
    except Exception:
        pass

    return {**base, "result": RESULT_RETAIN, "reason": "passed_cheap_screen"}


def summarize_disposition_file(path: Path) -> dict[str, Any]:
    counts: dict[str, int] = {}
    total = 0
    if not path.is_file():
        return {"total": 0, "counts": {}, "path": str(path)}
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            total += 1
            r = str(row.get("result") or "unknown")
            counts[r] = counts.get(r, 0) + 1
    return {"total": total, "counts": counts, "path": str(path)}


def iter_dispositions(path: Path) -> Iterator[dict[str, Any]]:
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:
                continue


def _opp_screen_item(opp: Any) -> dict[str, Any]:
    raw = opp.raw_evidence if isinstance(getattr(opp, "raw_evidence", None), dict) else {}
    return {
        "title": getattr(opp, "title", None) or getattr(opp, "display_title", None) or "",
        "deadline_at": (
            opp.deadline_at.isoformat()
            if getattr(opp, "deadline_at", None) is not None
            else None
        ),
        "solicitation_number": getattr(opp, "solicitation_number", None),
        "notice_id": raw.get("notice_id") or getattr(opp, "notice_id", None),
        "external_key": getattr(opp, "external_key", None),
        "notice_type": raw.get("notice_type") or getattr(opp, "procurement_type", None),
        "procurement_type": getattr(opp, "procurement_type", None),
        "set_aside": getattr(opp, "set_aside", None) or raw.get("set_aside"),
        "description_text": raw.get("description_text") or raw.get("body_text") or "",
        "geo_state": raw.get("geo_state") or getattr(opp, "geo_state", None),
        "geo_location": raw.get("geo_location") or raw.get("place_of_performance"),
        "pop_street": raw.get("pop_street"),
        "pop_zip": raw.get("pop_zip"),
    }


def run_title_wheelhouse_screen_batch(*, limit: int = 250) -> dict[str, Any]:
    """Archive clear out-of-wheelhouse titles using sheet fields only (no attachments).

    Owner rule: title/notice type/deadline/set-aside/PoP are enough to reject
    services, construction, sources-sought, fuel/chem, hard-to-source parts
    (mil-spec / aircraft-platform / source-controlled), overseas-only ship-to,
    and short-lead seats before burning doc-capture credits. Commercially
    available commodity parts (e.g. general O-rings) stay in.
    Ambiguous → stamp pending, leave active.
    """
    from sqlalchemy.orm.attributes import flag_modified

    from m3.audit import record_audit
    from m3.db import SessionLocal
    from m3.models import Opportunity
    from m3.research.commercial_criteria import listing_title_hard_reject
    from m3.research.free_source_step_pipeline import min_lead_days, past_deadline_scrap_reason

    # Include researching — ACTIVE_OPP_STATUSES is saved/pursuing only, which
    # previously let researching seats skip the free title screen entirely.
    _SCREEN_STATUSES = ("saved", "pursuing", "researching")

    lim = max(1, min(int(limit or 250), 800))
    db = SessionLocal()
    screened = archived = retained = pending = held = 0
    reasons: dict[str, int] = {}
    try:
        from sqlalchemy import text as _sql_text

        # Unscreened first; also re-check retain seats that look mil-spec /
        # aircraft / overseas so prior retains don't keep burning paid work.
        id_rows = db.execute(
            _sql_text(
                """
                select id
                from opportunities
                where coalesce(status, '') = any(:active)
                  and deadline_at is not null
                  and (
                    coalesce(raw_evidence->'title_screen'->>'at', '') = ''
                    or (
                      coalesce(raw_evidence->'title_screen'->>'result', '')
                        in ('retain', 'pending_verification', '')
                      and (
                        coalesce(title, '') ~* :mil_air
                        or coalesce(title, '') ~* :overseas
                        or coalesce(raw_evidence->>'geo_location', '') ~* :overseas
                        or coalesce(raw_evidence->>'description_text', '') ~* :overseas
                      )
                    )
                  )
                order by
                  case when coalesce(raw_evidence->'title_screen'->>'at', '') = ''
                       then 0 else 1 end,
                  deadline_at asc nulls last
                limit :lim
                """
            ),
            {
                "active": list(_SCREEN_STATUSES),
                "lim": lim,
                "mil_air": (
                    r"(C-?130|C-?17|F-?15|F-?16|F-?35|airframe|aircraft\s+parts?|"
                    r"mil[\s-]?spec|mil[\s-]?std|QPL\b|helicopter\s+parts?|"
                    r"source[\s-]?controlled|no\s+commercial\s+equivalent)"
                ),
                "overseas": (
                    r"(OCONUS|overseas|Ramstein|Kadena|Yokota|APO\s+AE|FPO\s+AP|"
                    r"\bGermany\b|\bJapan\b|\bKorea\b|\bGuam\b|\bOkinawa\b)"
                ),
            },
        ).fetchall()
        ids = [r[0] for r in id_rows if r and r[0]]
        rows = (
            db.query(Opportunity).filter(Opportunity.id.in_(ids)).all() if ids else []
        )
        # Preserve deadline order
        by_id = {o.id: o for o in rows}
        ordered = [by_id[i] for i in ids if i in by_id]
        for opp in ordered:
            raw = dict(opp.raw_evidence) if isinstance(opp.raw_evidence, dict) else {}

            item = _opp_screen_item(opp)
            # Retained seats: never reject solely for shrinking lead — urgent only.
            item["raw_evidence"] = dict(opp.raw_evidence or {})
            title = str(item.get("title") or "")
            summary = str(item.get("description_text") or "")
            hard = listing_title_hard_reject(title, summary)
            past = past_deadline_scrap_reason(item, enforce_min_lead=False)
            disp = cheap_screen_item(item, min_lead_days=min_lead_days())

            reject_reason = hard or past
            # Skip short-lead cheap_screen rejects on already-active rows.
            if (
                not reject_reason
                and disp.get("result") == RESULT_REJECT
                and not str(disp.get("reason") or "").startswith("closes_within_")
            ):
                reject_reason = str(disp.get("reason") or "cheap_screen_reject")
            if (
                not reject_reason
                and str(disp.get("reason") or "").startswith("closes_within_")
            ):
                from m3.research.free_source_step_pipeline import (
                    calendar_days_remaining,
                    mark_deadline_urgent,
                )
                from m3.research.opportunity_ui_ready import parse_deadline_value

                due = parse_deadline_value(item.get("deadline_at"))
                if due is not None:
                    days_left = calendar_days_remaining(due)
                    raw = dict(opp.raw_evidence or {})
                    opp.raw_evidence = mark_deadline_urgent(raw, due=due, days_left=days_left)
                    flag_modified(opp, "raw_evidence")
                    db.add(opp)

            stamp = {
                "at": _utc(),
                "result": RESULT_RETAIN,
                "reason": "passed_title_wheelhouse_screen",
                "source": "title_sheet_fields",
                "attachments_required": False,
            }

            if reject_reason:
                stamp["result"] = RESULT_REJECT
                stamp["reason"] = reject_reason
                screened += 1
                reasons[str(reject_reason).split(":")[0][:80]] = (
                    reasons.get(str(reject_reason).split(":")[0][:80], 0) + 1
                )
                # Never auto-archive owner pursuing — stamp only.
                if str(opp.status or "") == "pursuing":
                    raw["title_screen"] = stamp
                    raw["disposition"] = {**disp, **stamp, "result": RESULT_REJECT}
                    opp.raw_evidence = raw
                    try:
                        flag_modified(opp, "raw_evidence")
                    except Exception:
                        pass
                    db.add(opp)
                    pending += 1
                    continue
                prev = opp.status
                opp.status = "archived"
                hist = list(raw.get("status_history") or [])
                hist.append(
                    {
                        "at": _utc(),
                        "from": prev,
                        "to": "archived",
                        "reason": f"title_screen:{reject_reason}"[:160],
                    }
                )
                raw["status_history"] = hist[-30:]
                raw["archived_reason"] = f"title_screen:{reject_reason}"[:160]
                raw["title_screen"] = stamp
                raw["disposition"] = {**disp, **stamp}
                # Account the row so classify backlog does not keep counting it.
                cap = dict(raw.get("doc_capture") if isinstance(raw.get("doc_capture"), dict) else {})
                if not cap.get("classified_at"):
                    cap.update(
                        {
                            "classified_at": _utc(),
                            "resource_class": "empty",
                            "link_only": False,
                            "has_pending_files": False,
                            "title_screen_reject": True,
                        }
                    )
                    raw["doc_capture"] = cap
                opp.raw_evidence = raw
                try:
                    flag_modified(opp, "raw_evidence")
                except Exception:
                    pass
                if not getattr(opp, "requirement_class", None):
                    if "service" in str(reject_reason).lower() or "construction" in str(
                        reject_reason
                    ).lower():
                        opp.requirement_class = "services"
                db.add(opp)
                record_audit(
                    db,
                    action="opportunity.title_wheelhouse_reject",
                    entity_type="opportunity",
                    entity_id=str(opp.id),
                    actor_label="system:title_screen",
                    before={"status": prev, "title": title[:120]},
                    after={"status": "archived", "reason": reject_reason},
                )
                archived += 1
                continue

            if disp.get("result") == RESULT_HOLD:
                stamp["result"] = RESULT_HOLD
                stamp["reason"] = str(disp.get("reason") or "hold")
                stamp["stop_spend"] = True
                held += 1
            elif disp.get("result") == RESULT_PENDING:
                stamp["result"] = RESULT_PENDING
                stamp["reason"] = str(disp.get("reason") or "pending")
                pending += 1
            else:
                stamp["result"] = RESULT_RETAIN
                stamp["reason"] = str(disp.get("reason") or "passed_cheap_screen")
                retained += 1
                # Clear product signal from title alone — mark for downstream.
                if re.search(
                    r"(?i)\b(suppl(?:y|ies)|equipment|furniture|appliance|generator|"
                    r"pump|trailer|materials?|commodit|vehicle|truck|parts?\b|tools?\b)\b",
                    title,
                ):
                    stamp["product_title_signal"] = True
                    if not getattr(opp, "requirement_class", None):
                        opp.requirement_class = "product"

            screened += 1
            reasons[str(stamp["reason"]).split(":")[0][:80]] = (
                reasons.get(str(stamp["reason"]).split(":")[0][:80], 0) + 1
            )
            raw["title_screen"] = stamp
            raw["disposition"] = {**disp, **stamp}
            opp.raw_evidence = raw
            try:
                flag_modified(opp, "raw_evidence")
            except Exception:
                pass
            db.add(opp)

        if screened:
            db.commit()
        return {
            "ok": True,
            "screened": screened,
            "archived": archived,
            "retained": retained,
            "pending": pending,
            "held": held,
            "reasons": reasons,
        }
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200]}
    finally:
        db.close()
