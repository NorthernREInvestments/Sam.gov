"""FedSift read-only intake via MCP (personal access token / bearer).

Owner unlock: ``FEDSIFT_ENABLED=true`` + ``FEDSIFT_API_TOKEN`` on Railway.
Uses Streamable HTTP MCP at ``FEDSIFT_MCP_URL`` (default api.fedsift.app/api/mcp).

Roles (supplemental only):
  - Additional federal solicitation discovery
  - Historical award / prior-winner / competition / pricing intelligence
  - Gap-find vs daily SAM uploads and NextBid

FedSift is NOT a qualification authority. NAICS profiles, opportunity scores,
and automated assessments must never gate M3 screening or research-complete.
Do not auto-run FedSift compliance assessments or FedSift AI research — M3
evaluates the official solicitation independently.

Read-only discovery/research only — never propose_change / pipeline writes.
NextBid stays separately locked.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from m3.config import get_settings
from m3.policy.owner_settings import load_owner_settings

SOURCE_KEY = "fedsift"
DEFAULT_MCP_URL = "https://api.fedsift.app/api/mcp"

# Soft local counters (FedSift also enforces 60/min · 1000/day server-side).
_rate_lock = threading.Lock()
_day_key: str | None = None
_day_count: int = 0
_minute_key: str | None = None
_minute_count: int = 0


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _token() -> str:
    return (get_settings().fedsift_api_token or "").strip()


def _mcp_url() -> str:
    return (get_settings().fedsift_mcp_url or DEFAULT_MCP_URL).strip() or DEFAULT_MCP_URL


def fedsift_enabled() -> bool:
    """Live when Railway flag + personal access token are both set."""
    settings = get_settings()
    if not bool(getattr(settings, "fedsift_enabled", False)):
        return False
    return bool(_token())


def fedsift_status() -> dict[str, Any]:
    settings = get_settings()
    prefs = (load_owner_settings().get("source_preferences") or {})
    enabled = fedsift_enabled()
    return {
        "enabled": enabled,
        "config_flag": bool(getattr(settings, "fedsift_enabled", False)),
        "token_configured": bool(_token()),
        "mcp_url": _mcp_url(),
        "owner_preference": bool(prefs.get("fedsift")),
        "read_only": True,
        "production_authorized": enabled,
        "federal_only": bool(getattr(settings, "federal_only_mode", True)),
        "rate_limits": {
            "per_minute": int(getattr(settings, "fedsift_per_minute_limit", 60) or 60),
            "per_day": int(getattr(settings, "fedsift_daily_call_limit", 1000) or 1000),
            "day_used": _day_count if _day_key == date.today().isoformat() else 0,
        },
        "note": (
            "FedSift live (bearer MCP). Read-only supplemental discovery/research "
            "into the canonical pipeline. Not a qualification authority."
            if enabled
            else "Set FEDSIFT_ENABLED=true and FEDSIFT_API_TOKEN to unlock."
        ),
        "not_qualification_authority": True,
        "auto_compliance_forbidden": True,
        "auto_ai_research_forbidden": True,
        "metered_calls_forbidden": not enabled,
        "nextbid_still_locked": True,
    }


def cache_dir() -> Path:
    p = get_settings().data_root() / "fedsift_cache"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _rate_allow() -> tuple[bool, str | None]:
    global _day_key, _day_count, _minute_key, _minute_count
    settings = get_settings()
    day_lim = int(getattr(settings, "fedsift_daily_call_limit", 1000) or 1000)
    min_lim = int(getattr(settings, "fedsift_per_minute_limit", 60) or 60)
    now = datetime.now(timezone.utc)
    day = now.date().isoformat()
    minute = now.strftime("%Y-%m-%dT%H:%M")
    with _rate_lock:
        if _day_key != day:
            _day_key = day
            _day_count = 0
        if _minute_key != minute:
            _minute_key = minute
            _minute_count = 0
        if _day_count >= day_lim:
            return False, "fedsift_daily_limit"
        if _minute_count >= min_lim:
            return False, "fedsift_per_minute_limit"
        _day_count += 1
        _minute_count += 1
        return True, None


def mcp_call(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = 45.0,
) -> dict[str, Any]:
    """JSON-RPC style MCP request with bearer token (Streamable HTTP)."""
    if not fedsift_enabled():
        return {"ok": False, "error": "fedsift_disabled"}
    ok_rate, why = _rate_allow()
    if not ok_rate:
        return {"ok": False, "error": why or "fedsift_rate_limited"}

    payload = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": method,
        "params": params or {},
    }
    headers = {
        "Authorization": f"Bearer {_token()}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            resp = client.post(_mcp_url(), json=payload, headers=headers)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200]}

    body_text = resp.text or ""
    parsed: Any = None
    # Streamable HTTP may return SSE lines; take last JSON object if needed.
    if body_text.strip().startswith("{"):
        try:
            parsed = json.loads(body_text)
        except Exception:
            parsed = None
    if parsed is None and "data:" in body_text:
        for line in reversed(body_text.splitlines()):
            line = line.strip()
            if line.startswith("data:"):
                chunk = line[5:].strip()
                if chunk and chunk != "[DONE]":
                    try:
                        parsed = json.loads(chunk)
                        break
                    except Exception:
                        continue

    store = cache_dir() / f"mcp_{method.replace('/', '_')}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    try:
        store.write_text(
            json.dumps(
                {
                    "at": _utc(),
                    "method": method,
                    "status_code": resp.status_code,
                    "body": parsed if parsed is not None else body_text[:8000],
                },
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass

    if resp.status_code >= 400:
        return {
            "ok": False,
            "error": f"http_{resp.status_code}",
            "body": (body_text or "")[:400],
            "store": str(store),
        }
    if isinstance(parsed, dict) and parsed.get("error"):
        err = parsed.get("error")
        return {
            "ok": False,
            "error": str((err or {}).get("message") or err)[:200],
            "rpc": parsed,
            "store": str(store),
        }
    return {
        "ok": True,
        "result": (parsed or {}).get("result") if isinstance(parsed, dict) else parsed,
        "raw": parsed,
        "store": str(store),
        "status_code": resp.status_code,
    }


def call_tool(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Invoke an MCP tool (read-only discovery/research tools only from M3)."""
    n = str(name or "").strip()
    n_l = n.lower()
    blocked = {
        "propose_change",
        "apply_change",
        "delete",
        "overwrite",
        "run_compliance",
        "compliance_assessment",
        "ai_research",
        "generate_assessment",
        "auto_qualify",
    }
    if (
        n in blocked
        or n.startswith("propose_")
        or "compliance" in n_l
        or n_l.endswith("_assess")
        or "ai_research" in n_l
        or "auto_qual" in n_l
    ):
        return {"ok": False, "error": "write_or_auto_assess_tool_forbidden_read_only"}
    return mcp_call("tools/call", {"name": n, "arguments": arguments or {}})


def normalize_fedsift_notice(raw: dict[str, Any]) -> dict[str, Any]:
    """Map a FedSift-shaped notice into M3 opportunity-ish fields (no network).

    Scores / NAICS profiles / FedSift assessments are kept as advisory evidence
    only and must never drive M3 qualification gates.
    """
    notice_id = str(raw.get("notice_id") or raw.get("noticeId") or raw.get("id") or "").strip()
    sol = str(raw.get("solicitation_number") or raw.get("solicitationNumber") or notice_id).strip()
    title = str(raw.get("title") or raw.get("name") or "Untitled").strip()
    advisory = {
        "score": raw.get("score") or raw.get("opportunity_score") or raw.get("match_score"),
        "naics_profile": raw.get("naics_profile") or raw.get("naicsProfile") or raw.get("naics"),
        "assessment": raw.get("assessment") or raw.get("compliance") or raw.get("ai_summary"),
        "not_qualification_authority": True,
    }
    return {
        "external_key": f"fedsift:{notice_id or sol}",
        "source_key": SOURCE_KEY,
        "source_name": "FedSift",
        "solicitation_number": sol or None,
        "notice_id": notice_id or None,
        "title": title,
        "deadline_at": raw.get("deadline_at")
        or raw.get("responseDeadline")
        or raw.get("response_deadline")
        or raw.get("due_date"),
        "buyer_name": raw.get("agency") or raw.get("buyer_name") or raw.get("department"),
        "set_aside": raw.get("set_aside") or raw.get("setAside"),
        "official_url": raw.get("url") or raw.get("sam_url") or raw.get("link"),
        "jurisdiction": "federal",
        "fedsift_advisory": advisory,
        "not_qualification_authority": True,
        "source_refs": [
            {
                "source": SOURCE_KEY,
                "notice_id": notice_id or None,
                "solicitation_number": sol or None,
                "fetched_at": _utc(),
                "read_only": True,
                "not_qualification_authority": True,
            }
        ],
        "raw_fedsift": {k: raw.get(k) for k in list(raw)[:40]},
    }


def _extract_items_from_tool_result(result: Any) -> list[dict[str, Any]]:
    """Best-effort unwrap of MCP tool payloads into notice dicts."""
    if result is None:
        return []
    if isinstance(result, list):
        return [r for r in result if isinstance(r, dict)]
    if not isinstance(result, dict):
        return []
    for key in ("items", "opportunities", "results", "notices", "matches", "data"):
        val = result.get(key)
        if isinstance(val, list):
            return [r for r in val if isinstance(r, dict)]
    # MCP content blocks: [{type:text, text:"...json..."}]
    content = result.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            text = block.get("text")
            if isinstance(text, str) and text.strip().startswith(("{", "[")):
                try:
                    parsed = json.loads(text)
                except Exception:
                    continue
                return _extract_items_from_tool_result(parsed)
            if isinstance(block.get("data"), (dict, list)):
                return _extract_items_from_tool_result(block.get("data"))
    if any(k in result for k in ("title", "solicitation_number", "solicitationNumber", "notice_id")):
        return [result]
    return []


def discover_federal_matches(
    *,
    query: str | None = None,
    limit: int = 25,
    allow_network: bool = False,
) -> dict[str, Any]:
    """Discovery via FedSift ``search_opportunities`` (read-only)."""
    status = fedsift_status()
    if not status["enabled"]:
        return {
            "ok": False,
            "skipped": "fedsift_disabled",
            "status": status,
            "items": [],
        }
    if not allow_network:
        return {
            "ok": False,
            "skipped": "network_disabled_offline_build",
            "status": status,
            "items": [],
            "note": "Pass allow_network=True for live MCP search.",
        }

    lim = max(1, min(int(limit or 25), 50))
    q = (query or "").strip() or "product procurement commodities"
    # Broad open window; client still drops < min_lead_days on admit.
    # Do not put "due next N days" in the query — that biases near-term closings.
    tool = call_tool(
        "search_opportunities",
        {
            "query": q,
            "limit": lim,
            "open_only": True,
            "deadline_within_days": 60,
        },
    )
    if not tool.get("ok"):
        return {
            "ok": False,
            "error": tool.get("error") or "search_failed",
            "status": status,
            "items": [],
            "tool": tool,
        }

    raw_items = _extract_items_from_tool_result(tool.get("result"))
    items = [normalize_fedsift_notice(r) for r in raw_items[:lim]]
    path = cache_dir() / f"discover_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(
        json.dumps({"at": _utc(), "query": q, "count": len(items), "items": items}, indent=2, default=str),
        encoding="utf-8",
    )
    return {
        "ok": True,
        "query": q,
        "count": len(items),
        "items": items,
        "cache_path": str(path),
        "status": status,
        "tool_store": tool.get("store"),
    }


def get_opportunity_detail(notice_id: str) -> dict[str, Any]:
    """Fetch one notice via FedSift ``get_opportunity``."""
    if not fedsift_enabled():
        return {"ok": False, "error": "fedsift_disabled"}
    nid = str(notice_id or "").strip()
    if not nid:
        return {"ok": False, "error": "missing_notice_id"}
    tool = call_tool("get_opportunity", {"id": nid, "notice_id": nid, "opportunity_id": nid})
    if not tool.get("ok"):
        return {"ok": False, "error": tool.get("error"), "tool": tool}
    items = _extract_items_from_tool_result(tool.get("result"))
    notice = items[0] if items else (tool.get("result") if isinstance(tool.get("result"), dict) else {})
    if not isinstance(notice, dict):
        notice = {}
    return {
        "ok": True,
        "notice": normalize_fedsift_notice(notice),
        "tool_store": tool.get("store"),
    }


def import_normalized_batch(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Offline/fixture merge helper: normalize rows for save_opportunity later."""
    if not fedsift_enabled() and not rows:
        return {"ok": False, "skipped": "fedsift_disabled", "items": []}
    # Allow fixture import when disabled only if explicitly empty-check — keep gated.
    if not fedsift_enabled():
        return {"ok": False, "skipped": "fedsift_disabled", "items": []}
    items = [normalize_fedsift_notice(r) for r in rows if isinstance(r, dict)]
    path = cache_dir() / f"import_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps({"at": _utc(), "count": len(items), "items": items}, indent=2, default=str), encoding="utf-8")
    return {"ok": True, "count": len(items), "items": items, "cache_path": str(path)}


def merge_fedsift_ref_onto_opportunity(opp: Any, notice: dict[str, Any]) -> dict[str, Any]:
    """Attach FedSift provenance onto an existing opportunity without wiping other sources."""
    notice = notice if isinstance(notice, dict) else {}
    raw = dict(opp.raw_evidence) if isinstance(getattr(opp, "raw_evidence", None), dict) else {}
    raw["fedsift"] = {
        "last_seen_at": _utc(),
        "notice_id": notice.get("notice_id"),
        "title": notice.get("title"),
        "advisory_only": True,
        "not_qualification_authority": True,
        "advisory": notice.get("fedsift_advisory")
        if isinstance(notice.get("fedsift_advisory"), dict)
        else {},
    }
    opp.raw_evidence = raw
    try:
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(opp, "raw_evidence")
    except Exception:
        pass

    from m3.research.federal_intake import stamp_canonical_pipeline

    stamped = stamp_canonical_pipeline(
        opp,
        source_key=SOURCE_KEY,
        notice=notice,
        actor="fedsift_merge",
    )
    refs = (
        list((opp.raw_evidence or {}).get("source_refs") or [])
        if isinstance(getattr(opp, "raw_evidence", None), dict)
        else []
    )
    return {
        "ok": True,
        "source_refs": len(refs),
        "pipeline": stamped,
        "downstream": stamped.get("downstream"),
        "not_qualification_authority": True,
    }


def admit_discovered_notices(
    db: Any,
    notices: list[dict[str, Any]],
    *,
    owner: Any,
    enqueue: bool = True,
) -> dict[str, Any]:
    """Admit FedSift notices with cross-source dedupe (merge into SAM/NextBid rows)."""
    from m3.research.federal_intake import admit_or_merge_federal_notice

    created = merged = enqueued = rejected = 0
    errors: list[str] = []
    reject_reasons: list[str] = []
    for notice in notices:
        if not isinstance(notice, dict):
            continue
        try:
            out = admit_or_merge_federal_notice(
                db,
                notice,
                owner=owner,
                source_key=SOURCE_KEY,
                enqueue=enqueue,
                actor="fedsift_admit",
            )
            if out.get("action") == "rejected" or not out.get("ok", True):
                rejected += 1
                why = str(out.get("reason") or "rejected")[:120]
                if why and why not in reject_reasons and len(reject_reasons) < 12:
                    reject_reasons.append(why)
                continue
            if out.get("created"):
                created += 1
                if out.get("enqueued"):
                    enqueued += 1
            else:
                merged += 1
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            errors.append(f"{type(exc).__name__}:{exc}"[:160])
            if len(errors) >= 20:
                break
    return {
        "ok": True,
        "created": created,
        "merged": merged,
        "rejected": rejected,
        "reject_reasons": reject_reasons,
        "created_or_updated": created + merged,
        "enqueued": enqueued,
        "errors": errors,
        "dedupe_before_create": True,
        "not_qualification_authority": True,
    }
