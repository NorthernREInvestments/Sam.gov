"""Stage C — deep package path to GO (advanced-queue only).

Owner rules (P4):
- Attachments: solnum → hex noticeId → free list_resources → budgeted download; hash reuse.
- OpenAI / dual-pass only for advanced-queue admissions (finish in-flight first).
- HOLD / stop_spend blocks further metered work.
- GO docs (Suppliers / Finance Word) only after completion_audit passes.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from m3.models import Opportunity

STAGE_C_KEY = "stage_c"


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _raw(opp: Opportunity) -> dict[str, Any]:
    return dict(opp.raw_evidence) if isinstance(opp.raw_evidence, dict) else {}


def stage_c_state(opp: Opportunity) -> dict[str, Any]:
    raw = _raw(opp)
    st = raw.get(STAGE_C_KEY)
    return dict(st) if isinstance(st, dict) else {}


def _set_state(opp: Opportunity, patch: dict[str, Any]) -> dict[str, Any]:
    raw = _raw(opp)
    st = dict(raw.get(STAGE_C_KEY) or {}) if isinstance(raw.get(STAGE_C_KEY), dict) else {}
    st.update(patch)
    st["updated_at"] = _utc()
    raw[STAGE_C_KEY] = st
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return st


def can_enter_stage_c(opp: Opportunity) -> dict[str, Any]:
    from m3.research.eligibility_rank import should_stop_spend

    if should_stop_spend(opp):
        return {"ok": False, "blocked": "hold_stop_spend"}
    status = str(opp.status or "").lower()
    if status in {"archived", "not_interested"}:
        return {"ok": False, "blocked": f"status:{status}"}
    return {"ok": True}


def admit_stage_c(db: Session, opp: Opportunity, *, reason: str = "stage_c_deep_go") -> dict[str, Any]:
    """Admit to advanced queue and mark Stage C started."""
    gate = can_enter_stage_c(opp)
    if not gate.get("ok"):
        return gate
    from m3.research.advanced_queue import admit_opportunity, is_in_flight

    if not is_in_flight(opp):
        adm = admit_opportunity(db, opp, reason=reason)
        if not adm.get("ok"):
            return {"ok": False, "blocked": adm.get("skipped") or "admit_failed", "admit": adm}
    st = _set_state(
        opp,
        {
            "status": "admitted",
            "admitted_at": _utc(),
            "reason": str(reason)[:120],
            "steps": list(stage_c_state(opp).get("steps") or []),
        },
    )
    return {"ok": True, "stage_c": st}


def resolve_attachments_ids(opp: Opportunity, *, allow_network: bool = True) -> dict[str, Any]:
    """Step: resolve hex notice id (solnum → hex)."""
    from m3.research.notice_resolve import resolve_for_opportunity

    gate = can_enter_stage_c(opp)
    if not gate.get("ok"):
        return gate
    result = resolve_for_opportunity(opp, allow_network=allow_network)
    steps = list(stage_c_state(opp).get("steps") or [])
    steps.append({"step": "resolve_hex", "at": _utc(), "result": result.get("ok"), "detail": result.get("source") or result.get("error")})
    _set_state(
        opp,
        {
            "status": "hex_resolved" if result.get("ok") else "hex_pending",
            "hex_notice_id": result.get("hex_notice_id"),
            "resolve": result,
            "steps": steps[-40:],
        },
    )
    return result


def list_package_resources(opp: Opportunity, *, allow_network: bool = True) -> dict[str, Any]:
    """Step: free list_resources for hex notice (no PDF credit)."""
    from m3.research.notice_resolve import extract_hex_from_opportunity, resolve_for_opportunity
    from m3.research.sam_documents import classify_notice_inventory

    gate = can_enter_stage_c(opp)
    if not gate.get("ok"):
        return gate

    hx = extract_hex_from_opportunity(opp)
    if not hx:
        resolved = resolve_for_opportunity(opp, allow_network=allow_network)
        hx = resolved.get("hex_notice_id")
        if not hx:
            out = {"ok": False, "pending": True, "error": resolved.get("error") or "hex_unresolved"}
            _set_state(opp, {"status": "list_blocked", "list": out})
            return out

    inv = classify_notice_inventory(hx, allow_network=allow_network)
    steps = list(stage_c_state(opp).get("steps") or [])
    steps.append(
        {
            "step": "list_resources",
            "at": _utc(),
            "ok": bool(inv.get("ok")),
            "from_cache": inv.get("from_cache"),
            "file_count": len(inv.get("files") or inv.get("pending_files") or [])
            if isinstance(inv, dict)
            else 0,
        }
    )
    _set_state(
        opp,
        {
            "status": "listed" if inv.get("ok") else "list_failed",
            "hex_notice_id": hx,
            "resource_inventory": {
                "ok": inv.get("ok"),
                "from_cache": inv.get("from_cache"),
                "error": inv.get("error"),
                "file_count": steps[-1]["file_count"],
            },
            "steps": steps[-40:],
        },
    )
    return inv


def download_package_if_budgeted(
    opp: Opportunity,
    *,
    allow_network: bool = True,
    max_files: int = 20,
) -> dict[str, Any]:
    """Step: budgeted attachment download with hash reuse (existing sam_documents path)."""
    from m3.research.eligibility_rank import should_stop_spend
    from m3.research.notice_resolve import extract_hex_from_opportunity

    if should_stop_spend(opp):
        return {"ok": False, "blocked": "hold_stop_spend"}

    hx = extract_hex_from_opportunity(opp)
    if not hx:
        return {"ok": False, "pending": True, "error": "hex_unresolved"}

    if not allow_network:
        return {"ok": False, "pending": True, "error": "network_disabled"}

    # Build a minimal item for ensure/download path
    raw = _raw(opp)
    item = {
        "notice_id": hx,
        "external_key": getattr(opp, "external_key", None) or hx,
        "solicitation_number": opp.solicitation_number,
        "title": opp.title,
        "document_urls": raw.get("document_urls") or [],
    }

    try:
        from m3.research.sam_documents import download_docs_for_pipeline_item

        result = download_docs_for_pipeline_item(item)
    except Exception as exc:
        result = {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200]}

    if not isinstance(result, dict):
        result = {"ok": False, "error": "bad_download_result"}
    # Soft cap recorded for Stage C budgeting visibility (download path has its own limits).
    saved = list(result.get("saved_documents") or result.get("saved") or [])[: max(1, int(max_files))]
    failed = list(result.get("failed_documents") or result.get("failed") or [])
    steps = list(stage_c_state(opp).get("steps") or [])
    steps.append(
        {
            "step": "download",
            "at": _utc(),
            "ok": bool(result.get("ok") or saved),
            "saved": len(saved),
            "failed": len(failed),
            "skipped": result.get("skipped"),
        }
    )
    # Mirror into package_retrieval for checklist sync
    raw = _raw(opp)
    raw["package_retrieval"] = {
        **(raw.get("package_retrieval") if isinstance(raw.get("package_retrieval"), dict) else {}),
        "ok": bool(result.get("ok") or saved or result.get("no_attachments")),
        "downloaded_count": len(saved),
        "failed_count": len(failed),
        "at": _utc(),
        "stage_c": True,
        "notice_id": hx,
        "no_attachments": bool(result.get("no_attachments")),
        "keep_dir": result.get("keep_dir"),
    }
    opp.raw_evidence = raw
    try:
        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    _set_state(
        opp,
        {
            "status": "docs_downloaded" if saved or result.get("no_attachments") else "download_pending",
            "download": {
                "saved": len(saved),
                "failed": len(failed),
                "ok": bool(result.get("ok") or saved),
                "error": result.get("error") or result.get("skipped"),
            },
            "steps": steps[-40:],
        },
    )
    return result if isinstance(result, dict) else {"ok": False, "error": "bad_result"}


def sync_go_checklist(opp: Opportunity) -> dict[str, Any]:
    """Sync research checklist from evidence + run completion audit."""
    from m3.research.research_checklist import completion_audit, sync_checklist_from_evidence

    sync_checklist_from_evidence(opp)
    audit = completion_audit(opp, persist=True)
    go_ok = bool(audit.get("ok") or audit.get("research_complete_for_go"))
    nested = audit.get("audit") if isinstance(audit.get("audit"), dict) else {}
    if nested.get("go_ready"):
        go_ok = True
    _set_state(
        opp,
        {
            "status": "go_ready" if go_ok else "research_incomplete",
            "completion_audit": {
                "ok": go_ok,
                "percent": audit.get("percent")
                or (nested.get("percent") if nested else None),
                "at": _utc(),
            },
        },
    )
    if go_ok:
        try:
            from m3.research.quote_ready import mark_quote_ready

            mark_quote_ready(opp, reason="stage_c_completion_audit")
        except Exception:
            raw = _raw(opp)
            raw["quote_ready"] = True
            raw["go_supplier_ready"] = True
            opp.raw_evidence = raw
            try:
                flag_modified(opp, "raw_evidence")
            except Exception:
                pass
    return audit


def run_stage_c_pipeline(
    db: Session,
    opp: Opportunity,
    *,
    allow_network: bool = False,
    download: bool = False,
    max_files: int = 20,
) -> dict[str, Any]:
    """Orchestrate Stage C steps. Default offline: resolve cache + list cache only.

    OpenAI dual-pass is not invoked here — existing lanes run after admit + docs.
    Word docs generate only when completion_audit passes.
    """
    from m3.research.eligibility_rank import should_stop_spend

    if should_stop_spend(opp):
        return {"ok": False, "blocked": "hold_stop_spend"}

    admit = admit_stage_c(db, opp)
    if not admit.get("ok"):
        return admit

    resolve = resolve_attachments_ids(opp, allow_network=allow_network)
    listed = list_package_resources(opp, allow_network=allow_network)
    dl: dict[str, Any] | None = None
    if download and allow_network and resolve.get("ok"):
        dl = download_package_if_budgeted(opp, allow_network=True, max_files=max_files)

    audit = sync_go_checklist(opp)
    go_ok = bool(audit.get("ok") or audit.get("go_ready") or audit.get("research_complete_for_go"))
    return {
        "ok": True,
        "admit": admit,
        "resolve": resolve,
        "list": {
            "ok": listed.get("ok"),
            "from_cache": listed.get("from_cache"),
            "error": listed.get("error"),
        },
        "download": dl,
        "completion_audit": {
            "ok": go_ok,
            "percent": (audit.get("stats") or {}).get("percent")
            if isinstance(audit.get("stats"), dict)
            else audit.get("percent"),
        },
        "quote_ready": go_ok,
        "quote_ready_href": f"/ops/quote-ready/{opp.id}" if go_ok else None,
        "stage_c": stage_c_state(opp),
        "note": (
            "OpenAI dual-pass runs via existing advanced-queue lanes after docs. "
            "Supplier quotes are captured in Quote Ready Contracts (in-app), not Word."
        ),
    }
