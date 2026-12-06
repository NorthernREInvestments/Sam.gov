"""Owner-authorized SAM daily-limit discovery probe.

Protocol (owner 2026-12-05, refined):
1. Rebaseline today's PDF ledger to 0 (explicit owner probe only).
2. Download **file** attachments only — never call download for link/URL types.
3. Record HTTP failures by class separately:
   - 429 → rate/allowance limit (ONLY this drives the double-error hard stop)
   - 401 → authorization
   - 403 → access restricted
   - 404 → resource unavailable
   - 400 → invalid request / link-not-downloadable
   - 5xx → SAM server
4. On **429** → STOP → try exactly one more file download.
   - If that also 429s → HARD STOP + timestamp (retry after Denver midnight).
   - If it succeeds → continue.
5. Soft-cap 900 / 100 reserve applies only when soft-cap is enforced.
   Owner may set SAM_PDF_IGNORE_SOFT_CAP=1 so discovery runs until SAM 429.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings
from m3.research import sam_budget as budget
from m3.research import sam_download_policy as policy
from m3.research.sam_documents import download_resource_file, list_resources


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _probe_state_path() -> Path:
    p = get_settings().data_root() / "sam_ledger" / "limit_probe_state.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def load_probe_state() -> dict[str, Any]:
    path = _probe_state_path()
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_probe_state(state: dict[str, Any]) -> None:
    path = _probe_state_path()
    path.write_text(json.dumps(state, indent=2, default=str), encoding="utf-8")


def owner_rebaseline_pdf_ledger_for_limit_probe(*, reason: str) -> dict[str, Any]:
    """Set today's PDF used=0 so the probe can talk to SAM. Owner-authorized only."""
    day = budget.budget_day_key()
    with budget._LOCK:  # noqa: SLF001
        data = budget._load(budget.KIND_PDF)  # noqa: SLF001
        days = data.setdefault("days", {})
        prior = dict(days.get(day) or {})
        prior_used = int(prior.get("used") or 0)
        days[day] = {
            "used": 0,
            "entries": [
                {
                    "at": _utc(),
                    "units": 0,
                    "meta": {
                        "owner_limit_probe_rebaseline": True,
                        "reason": str(reason)[:240],
                        "prior_used": prior_used,
                    },
                }
            ],
            "rebaseline": {
                "at": _utc(),
                "prior_used": prior_used,
                "reason": str(reason)[:240],
            },
        }
        budget._save(budget.KIND_PDF, data)  # noqa: SLF001
    try:
        policy.clear_circuit(owner=True)
    except Exception:
        pass
    state = {
        "day": day,
        "rebaselined_at": _utc(),
        "prior_used": prior_used,
        "reason": reason,
        "consecutive_rate_limits": 0,
        "hard_stop": False,
        "hard_stop_at": None,
        "hard_stop_reason": None,
        "successes": 0,
        "attempts": 0,
        "errors_by_class": {},
        "soft_cap": 900,
        "reserve": 100,
        "total_pool": 1000,
    }
    save_probe_state(state)
    return {"ok": True, "day": day, "prior_used": prior_used, "used_now": 0}


def _error_class(result: dict[str, Any]) -> str | None:
    """Map a download result to a stable error class. None if success/skip."""
    if result.get("ok"):
        return None
    if result.get("skipped"):
        skipped = str(result.get("skipped") or "")
        if "link" in skipped.lower() or skipped in {
            "type_link",
            "external_link",
            "link_not_downloadable",
        }:
            return "skipped_link"
        if "access" in skipped.lower() or "auth" in skipped.lower():
            return "skipped_access_restricted"
        return f"skipped_{skipped}"[:64]
    status = int(result.get("status_code") or 0)
    if result.get("http_class"):
        return str(result.get("http_class"))
    if result.get("counts_as_api_limit") or status == 429:
        return "rate_limit"
    cls = policy.classify_http_failure(
        status_code=status,
        body=str(result.get("message") or "")[:500],
    )
    return str(cls.get("http_class") or cls.get("reason") or f"http_{status}")


def _is_rate_limit(result: dict[str, Any]) -> bool:
    if result.get("ok") or result.get("skipped"):
        return False
    if result.get("counts_as_api_limit"):
        return True
    if int(result.get("status_code") or 0) == 429:
        return True
    return str(result.get("http_class") or result.get("reason") or "") in {
        "rate_limit",
        "rate_limited",
    }


def pending_file_targets_from_cache(*, limit: int = 50) -> list[dict[str, Any]]:
    """Notices with pending SAM *file* downloads already known from local cache.

    Link-only listings are never returned — no SAM call needed to skip them.
    """
    from m3.research.sam_documents import cached_resource_inventory

    root = get_settings().data_root() / "sam_keep" / "documents"
    if not root.exists():
        return []
    out: list[dict[str, Any]] = []
    for folder in sorted(root.iterdir()):
        if not folder.is_dir():
            continue
        notice_id = folder.name
        inv = cached_resource_inventory(notice_id)
        if not inv or not inv.get("ok"):
            continue
        if inv.get("link_only"):
            continue
        pending = inv.get("pending_files") or []
        if not pending:
            continue
        out.append(
            {
                "notice_id": notice_id,
                "solicitation_number": "",
                "_score": 100 + min(len(pending), 9),
                "_pending_files": len(pending),
                "_from_cache": True,
            }
        )
        if len(out) >= max(int(limit), 1):
            break
    out.sort(key=lambda t: -int(t.get("_score") or 0))
    return out


def _pick_downloadable(notice_id: str) -> list[tuple[str, str | None, dict[str, Any] | None]]:
    """File-type resources only — links never enter the download list.

    Prefer on-disk resources cache. Live list_resources only when we have no
    stored listing yet. Already-downloaded files are skipped.
    """
    from m3.research.sam_documents import cached_resource_inventory

    inv = cached_resource_inventory(notice_id)
    if inv is not None and inv.get("ok"):
        if inv.get("link_only") or not inv.get("has_pending_files"):
            # Stored listing says no pending files — do not call SAM again.
            for _ in inv.get("external_links") or []:
                policy.bump("skipped_link", reason="probe_cached_link_no_api", notice_id=notice_id)
            return []
        out: list[tuple[str, str | None, dict[str, Any] | None]] = []
        for f in inv.get("pending_files") or []:
            rid = str(f.get("resource_id") or "").strip()
            meta = f.get("meta") if isinstance(f.get("meta"), dict) else None
            if not rid or not meta:
                continue
            out.append((rid, str(f.get("name") or "") or None, meta))
        return out

    # No cache — one live list to discover whether files exist.
    listed = list_resources(notice_id)
    out = []
    for res in listed.get("resources") or []:
        if not isinstance(res, dict):
            continue
        cls = policy.classify_attachment(res)
        if cls.get("class") == "external_link":
            policy.bump("skipped_link", reason="probe_prefilter_link", notice_id=notice_id)
            continue
        if not cls.get("downloadable"):
            continue
        rid = str(cls.get("resource_id") or "").strip()
        if not rid:
            continue
        from m3.research.sam_documents import _existing_download_for_resource

        if _existing_download_for_resource(notice_id, rid):
            continue
        out.append((rid, str(cls.get("name") or "") or None, res))
    return out


def _bump_error_class(state: dict[str, Any], err_class: str) -> None:
    by = dict(state.get("errors_by_class") or {})
    by[err_class] = int(by.get(err_class) or 0) + 1
    state["errors_by_class"] = by


def run_sam_limit_probe(
    *,
    targets: list[dict[str, Any]],
    soft_cap: int = 900,
    owner_authorized: bool = False,
    rebaseline: bool = True,
) -> dict[str, Any]:
    """Sequential SAM **file** downloads; hard-stop only on two consecutive 429s."""
    if not owner_authorized:
        return {"ok": False, "error": "owner_authorized_required"}

    ignore_soft = budget.pdf_soft_cap_ignored()
    # Tonight / discovery: do not stop on our 900 bookkeeping — only on 429.
    effective_soft_cap = 100000 if ignore_soft else int(soft_cap)

    if rebaseline:
        owner_rebaseline_pdf_ledger_for_limit_probe(
            reason="owner_sam_limit_probe_429_only_ignore_soft_cap"
            if ignore_soft
            else "owner_sam_limit_probe_429_only_double_stop_no_link_burns"
        )

    state = load_probe_state()
    state.update(
        {
            "day": budget.budget_day_key(),
            "started_at": state.get("started_at") or _utc(),
            "soft_cap": effective_soft_cap,
            "soft_cap_ignored": ignore_soft,
            "reserve": 100,
            "total_pool": 1000,
            "hard_stop": False,
            "consecutive_rate_limits": 0,
            "errors_by_class": dict(state.get("errors_by_class") or {}),
        }
    )
    save_probe_state(state)

    log: list[dict[str, Any]] = []
    successes = int(state.get("successes") or 0)
    attempts = int(state.get("attempts") or 0)
    consecutive_429 = 0

    def _hard_stop(reason: str, detail: dict[str, Any]) -> dict[str, Any]:
        at = _utc()
        state.update(
            {
                "hard_stop": True,
                "hard_stop_at": at,
                "hard_stop_reason": reason,
                "hard_stop_detail": detail,
                "consecutive_rate_limits": consecutive_429,
                "successes": successes,
                "attempts": attempts,
                "pdf_snapshot": budget.pdf_snapshot(),
            }
        )
        save_probe_state(state)
        return {
            "ok": False,
            "hard_stop": True,
            "hard_stop_at": at,
            "reason": reason,
            "successes": successes,
            "attempts": attempts,
            "errors_by_class": state.get("errors_by_class"),
            "log": log[-20:],
            "pdf": budget.pdf_snapshot(),
            "denver_day": budget.budget_day_key(),
            "note": "Hard stop is 429-only. Other HTTP classes are recorded separately.",
        }

    def _handle_result(
        *,
        sol: str,
        notice_id: str,
        rid: str,
        result: dict[str, Any],
    ) -> str:
        """Return 'success' | 'continue' | 'hard_stop'."""
        nonlocal successes, attempts, consecutive_429

        if result.get("ok"):
            # Local reuse is not a live SAM call — do not count toward soft-cap.
            if result.get("reused_paid_download"):
                log.append(
                    {
                        "sol": sol,
                        "notice_id": notice_id,
                        "resource_id": rid,
                        "event": "reused_local_no_api_call",
                    }
                )
                save_probe_state(state)
                return "continue"
            consecutive_429 = 0
            successes += 1
            log.append(
                {
                    "sol": sol,
                    "notice_id": notice_id,
                    "resource_id": rid,
                    "event": "live_success",
                    "path": result.get("path"),
                    "successes": successes,
                }
            )
            state.update(
                {
                    "consecutive_rate_limits": 0,
                    "successes": successes,
                    "attempts": attempts,
                    "last_success_at": _utc(),
                }
            )
            save_probe_state(state)
            return "success"

        err_class = _error_class(result) or "unknown"
        _bump_error_class(state, err_class)

        # Links / prefilter skips — never count toward API-limit stop.
        if result.get("skipped") or err_class.startswith("skipped_"):
            log.append(
                {
                    "sol": sol,
                    "notice_id": notice_id,
                    "resource_id": rid,
                    "event": "skipped_not_limit",
                    "class": err_class,
                    "status": result.get("status_code"),
                }
            )
            save_probe_state(state)
            return "continue"

        if _is_rate_limit(result):
            consecutive_429 += 1
            log.append(
                {
                    "sol": sol,
                    "notice_id": notice_id,
                    "resource_id": rid,
                    "event": "rate_limit_429",
                    "consecutive_429": consecutive_429,
                    "status": result.get("status_code"),
                    "message": str(result.get("message") or "")[:160],
                }
            )
            state.update(
                {
                    "consecutive_rate_limits": consecutive_429,
                    "attempts": attempts,
                    "last_rate_limit_at": _utc(),
                    "last_rate_limit": log[-1],
                }
            )
            save_probe_state(state)
            if consecutive_429 >= 2:
                return "hard_stop"
            return "rate_limit_retry"

        # Non-429 live failure — record and keep going (not the allowance wall).
        consecutive_429 = 0
        log.append(
            {
                "sol": sol,
                "notice_id": notice_id,
                "resource_id": rid,
                "event": "non_limit_error",
                "class": err_class,
                "status": result.get("status_code"),
                "reason": result.get("reason"),
                "message": str(result.get("message") or "")[:160],
            }
        )
        state.update(
            {
                "consecutive_rate_limits": 0,
                "attempts": attempts,
                "last_non_limit_error_at": _utc(),
                "last_non_limit_error": log[-1],
            }
        )
        save_probe_state(state)
        return "continue"

    for target in targets:
        if successes >= effective_soft_cap:
            state.update(
                {
                    "soft_cap_reached": True,
                    "successes": successes,
                    "attempts": attempts,
                    "stopped_at": _utc(),
                    "note": (
                        "Reached soft-cap successes — reserve held."
                        if not ignore_soft
                        else "Discovery soft-cap (elevated) reached."
                    ),
                }
            )
            save_probe_state(state)
            break

        notice_id = str(target.get("notice_id") or "").strip()
        sol = str(target.get("solicitation_number") or "")
        if not notice_id:
            continue

        try:
            downloadable = _pick_downloadable(notice_id)
        except Exception as exc:  # noqa: BLE001
            log.append(
                {
                    "sol": sol,
                    "notice_id": notice_id,
                    "event": "list_failed",
                    "error": f"{type(exc).__name__}:{exc}"[:160],
                }
            )
            continue

        if not downloadable:
            log.append(
                {
                    "sol": sol,
                    "notice_id": notice_id,
                    "event": "no_downloadable_files",
                }
            )
            continue

        rid, name, meta = downloadable[0]
        # Defense in depth: refuse download if meta classifies as link.
        if meta:
            cls = policy.classify_attachment(meta)
            if cls.get("class") == "external_link" or not cls.get("downloadable"):
                policy.bump("skipped_link", reason="probe_guard_link", notice_id=notice_id)
                _bump_error_class(state, "skipped_link")
                log.append(
                    {
                        "sol": sol,
                        "notice_id": notice_id,
                        "resource_id": rid,
                        "event": "skipped_link_no_api_call",
                    }
                )
                continue

        attempts += 1
        try:
            result = download_resource_file(
                notice_id=notice_id,
                resource_id=rid,
                filename=name,
                attachment_meta=meta,
            )
        except Exception as exc:  # noqa: BLE001
            result = {
                "ok": False,
                "status_code": 0,
                "error": f"{type(exc).__name__}:{exc}"[:160],
                "http_class": "exception",
            }

        outcome = _handle_result(sol=sol, notice_id=notice_id, rid=rid, result=result)
        if outcome == "hard_stop":
            return _hard_stop(
                "two_consecutive_429_rate_limits",
                {"last_two": log[-2:], "denver_day": budget.budget_day_key()},
            )
        if outcome != "rate_limit_retry":
            continue

        # First 429: try exactly one more downloadable file (same notice or next).
        retry_slot: tuple[str, str, str, str | None, dict[str, Any] | None] | None = None
        if len(downloadable) > 1:
            r2, n2, m2 = downloadable[1]
            retry_slot = (sol, notice_id, r2, n2, m2)
        else:
            for nxt in targets:
                nid2 = str(nxt.get("notice_id") or "").strip()
                if not nid2 or nid2 == notice_id:
                    continue
                try:
                    more = _pick_downloadable(nid2)
                except Exception:
                    continue
                if not more:
                    continue
                r2, n2, m2 = more[0]
                retry_slot = (
                    str(nxt.get("solicitation_number") or ""),
                    nid2,
                    r2,
                    n2,
                    m2,
                )
                break

        if retry_slot is None:
            # No second file available yet — keep consecutive_429=1 and continue loop;
            # next live download attempt is the "one more".
            continue

        sol2, nid2, rid2, name2, meta2 = retry_slot
        if meta2:
            cls2 = policy.classify_attachment(meta2)
            if cls2.get("class") == "external_link" or not cls2.get("downloadable"):
                continue
        attempts += 1
        try:
            retry = download_resource_file(
                notice_id=nid2,
                resource_id=rid2,
                filename=name2,
                attachment_meta=meta2,
            )
        except Exception as exc:  # noqa: BLE001
            retry = {
                "ok": False,
                "status_code": 0,
                "error": f"{type(exc).__name__}:{exc}"[:160],
                "http_class": "exception",
            }
        outcome2 = _handle_result(sol=sol2, notice_id=nid2, rid=rid2, result=retry)
        if outcome2 == "hard_stop":
            return _hard_stop(
                "two_consecutive_429_rate_limits",
                {"last_two": log[-2:], "denver_day": budget.budget_day_key()},
            )
        # success or non-limit → loop continues with streak cleared or unchanged

    state.update(
        {
            "finished_at": _utc(),
            "successes": successes,
            "attempts": attempts,
            "consecutive_rate_limits": consecutive_429,
            "pdf_snapshot": budget.pdf_snapshot(),
            "hard_stop": bool(state.get("hard_stop")),
        }
    )
    save_probe_state(state)
    return {
        "ok": not state.get("hard_stop"),
        "hard_stop": bool(state.get("hard_stop")),
        "hard_stop_at": state.get("hard_stop_at"),
        "reason": state.get("hard_stop_reason"),
        "successes": successes,
        "attempts": attempts,
        "errors_by_class": state.get("errors_by_class"),
        "soft_cap": effective_soft_cap,
        "soft_cap_ignored": ignore_soft,
        "log": log[-40:],
        "pdf": budget.pdf_snapshot(),
        "denver_day": budget.budget_day_key(),
        "state_path": str(_probe_state_path()),
        "note": (
            "Only HTTP 429 counts toward limit hard-stop. Links never call download."
            + (" Soft-cap ignored tonight." if ignore_soft else "")
        ),
    }
