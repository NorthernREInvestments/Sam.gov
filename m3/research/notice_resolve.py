"""Resolve sol-style Notice IDs → SAM 32-hex noticeId for attachment listing.

Contract_Notice_Details exports often use solicitation-style IDs (e.g. SPE4AK27Q0002).
Attachment list/download needs the hex noticeId. Paid search responses are reused
from sam_keep (paid=kept); never re-buy the same fingerprint.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings

_HEX32 = re.compile(r"^[0-9a-fA-F]{32}$")
_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_hex_notice_id(value: Any) -> bool:
    s = str(value or "").strip()
    if _HEX32.match(s):
        return True
    if _UUID.match(s):
        return True
    return False


def normalize_hex_notice_id(value: Any) -> str | None:
    s = str(value or "").strip()
    if _HEX32.match(s):
        return s.lower()
    if _UUID.match(s):
        return s.replace("-", "").lower()
    return None


def resolve_cache_dir() -> Path:
    p = get_settings().data_root() / "sam_sheet" / "notice_resolve"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _cache_path(solnum: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", solnum.strip())[:120]
    return resolve_cache_dir() / f"{safe}.json"


def load_cached_resolve(solnum: str) -> dict[str, Any] | None:
    path = _cache_path(solnum)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_cached_resolve(solnum: str, payload: dict[str, Any]) -> Path:
    path = _cache_path(solnum)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return path


def extract_hex_from_opportunity(opp: Any) -> str | None:
    """Best hex notice id already on the opportunity (no network)."""
    raw = opp.raw_evidence if isinstance(getattr(opp, "raw_evidence", None), dict) else {}
    for key in (
        "sam_hex_notice_id",
        "hex_notice_id",
        "notice_id_hex",
    ):
        hx = normalize_hex_notice_id(raw.get(key))
        if hx:
            return hx
    for key in ("notice_id", "NoticeId"):
        hx = normalize_hex_notice_id(raw.get(key))
        if hx:
            return hx
    hx = normalize_hex_notice_id(getattr(opp, "notice_id", None))
    if hx:
        return hx
    # external_key sometimes is the hex
    hx = normalize_hex_notice_id(getattr(opp, "external_key", None))
    if hx:
        return hx
    return None


def sol_style_id(opp: Any) -> str | None:
    raw = opp.raw_evidence if isinstance(getattr(opp, "raw_evidence", None), dict) else {}
    for key in ("solicitation_number", "notice_id", "Notice ID"):
        val = str(raw.get(key) or "").strip()
        if val and not is_hex_notice_id(val):
            return val
    sol = str(getattr(opp, "solicitation_number", None) or "").strip()
    if sol and not is_hex_notice_id(sol):
        return sol
    return None


def resolve_hex_notice_id(
    *,
    solnum: str | None = None,
    existing_hex: str | None = None,
    allow_network: bool = True,
    days_back: int = 364,
) -> dict[str, Any]:
    """Resolve solicitation / sol-style notice → 32-hex noticeId.

    Offline-safe: when SAM is locked or allow_network=False, returns pending
    without inventing an ID. ``days_back`` defaults to 364 — SAM rejects
    posted windows more than ~1 year apart (365 previously burned keyed calls).
    """
    hx = normalize_hex_notice_id(existing_hex)
    if hx:
        return {
            "ok": True,
            "hex_notice_id": hx,
            "source": "provided",
            "solnum": solnum,
            "network": False,
        }

    sol = str(solnum or "").strip()
    if not sol:
        return {"ok": False, "error": "missing_solnum_and_hex", "hex_notice_id": None}

    if is_hex_notice_id(sol):
        hx = normalize_hex_notice_id(sol)
        return {
            "ok": True,
            "hex_notice_id": hx,
            "source": "solnum_was_hex",
            "solnum": sol,
            "network": False,
        }

    cached = load_cached_resolve(sol)
    if cached and normalize_hex_notice_id(cached.get("hex_notice_id")):
        return {
            "ok": True,
            "hex_notice_id": normalize_hex_notice_id(cached.get("hex_notice_id")),
            "source": str(cached.get("source") or "local_cache"),
            "solnum": sol,
            "network": False,
            "cached_at": cached.get("at"),
        }

    if not allow_network:
        return {
            "ok": False,
            "pending": True,
            "error": "network_disabled",
            "hex_notice_id": None,
            "solnum": sol,
        }

    # Prefer free public daily extract over burning a search credit per sol#.
    # Single-sol stream of the whole file is too heavy — use batch helper instead.
    # If a prior batch already cached this sol, load_cached_resolve above hits.

    try:
        from m3.research import sam_budget as budget
        from m3.research.sam_client import (
            SamBudgetExhausted,
            SamUnauthorized,
            SamConfigError,
            search_opportunities,
        )
    except Exception as exc:
        return {
            "ok": False,
            "error": f"import:{type(exc).__name__}:{exc}"[:160],
            "hex_notice_id": None,
            "solnum": sol,
        }

    if not budget.sam_live_authorized():
        return {
            "ok": False,
            "pending": True,
            "error": "sam_not_authorized",
            "hex_notice_id": None,
            "solnum": sol,
            "note": "Set SAM_FEDERAL_DISCOVERY_ENABLED + SAM_GOV_API_KEY; until then hex resolve waits.",
        }

    today = datetime.now(timezone.utc).date()
    # Cap at 364 so callers passing 365+ never trigger SAM date-range 400s.
    window = min(364, max(30, int(days_back)))
    posted_from = today - timedelta(days=window)
    try:
        res = search_opportunities(
            posted_from=posted_from,
            posted_to=today,
            limit=10,
            solnum=sol,
            active="yes",
        )
    except (SamBudgetExhausted, SamUnauthorized, SamConfigError) as exc:
        return {
            "ok": False,
            "pending": True,
            "error": f"{type(exc).__name__}:{exc}"[:200],
            "hex_notice_id": None,
            "solnum": sol,
            "reused": False,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": f"{type(exc).__name__}:{exc}"[:200],
            "hex_notice_id": None,
            "solnum": sol,
        }

    items = res.get("items") or []
    hex_id = None
    notice = None
    for item in items:
        if not isinstance(item, dict):
            continue
        cand = normalize_hex_notice_id(item.get("notice_id") or item.get("external_key"))
        if cand:
            hex_id = cand
            notice = item
            break

    payload = {
        "at": _utc(),
        "solnum": sol,
        "hex_notice_id": hex_id,
        "found": bool(hex_id),
        "reused_search": bool(res.get("reused")),
        "store_path": res.get("store_path"),
        "title": (notice or {}).get("title"),
    }
    if hex_id:
        save_cached_resolve(sol, payload)
        return {
            "ok": True,
            "hex_notice_id": hex_id,
            "source": "sam_search_solnum",
            "solnum": sol,
            "network": True,
            "reused": bool(res.get("reused")),
            "title": payload.get("title"),
        }

    return {
        "ok": False,
        "pending": True,
        "error": "solnum_not_found_in_window",
        "hex_notice_id": None,
        "solnum": sol,
        "reused": bool(res.get("reused")),
    }


def persist_hex_on_opportunity(opp: Any, hex_notice_id: str, *, source: str = "") -> dict[str, Any]:
    raw = dict(opp.raw_evidence) if isinstance(getattr(opp, "raw_evidence", None), dict) else {}
    hx = normalize_hex_notice_id(hex_notice_id)
    if not hx:
        return {"ok": False, "error": "invalid_hex"}
    raw["sam_hex_notice_id"] = hx
    raw["hex_notice_resolved_at"] = _utc()
    if source:
        raw["hex_notice_resolve_source"] = str(source)[:80]
    # Keep notice_id as hex when it was sol-style so list_resources works
    prior = str(raw.get("notice_id") or "")
    if prior and not is_hex_notice_id(prior):
        raw["notice_id_sol_style"] = prior
        raw["notice_id"] = hx
    elif not prior:
        raw["notice_id"] = hx
    opp.raw_evidence = raw
    try:
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(opp, "raw_evidence")
    except Exception:
        pass
    return {"ok": True, "hex_notice_id": hx}


def resolve_for_opportunity(opp: Any, *, allow_network: bool = True) -> dict[str, Any]:
    existing = extract_hex_from_opportunity(opp)
    sol = sol_style_id(opp) or str(getattr(opp, "solicitation_number", None) or "")
    result = resolve_hex_notice_id(
        solnum=sol or None,
        existing_hex=existing,
        allow_network=allow_network,
    )
    if result.get("ok") and result.get("hex_notice_id"):
        persist_hex_on_opportunity(
            opp,
            str(result["hex_notice_id"]),
            source=str(result.get("source") or ""),
        )
    return result


def _norm_sol(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]+", "", str(value or "").upper())


def stream_public_daily_sol_to_hex(
    needed_sols: set[str],
    *,
    timeout: float = 600.0,
) -> dict[str, Any]:
    """Stream GSA's free daily Contract Opportunities CSV → sol# → hex map.

    Zero SAM API credits. Streams only; does not keep the full extract.
    ``needed_sols`` should be normalized (A-Z0-9 only) solicitation numbers.
    """
    import csv
    import io

    import httpx

    from m3.research.sam_archive_extract import SAM_DAILY_URL, UA

    need = {s for s in needed_sols if s}
    if not need:
        return {"ok": True, "mapped": {}, "matched": 0, "rows_scanned": 0, "network": False}

    mapped: dict[str, str] = {}
    rows_scanned = 0
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers={"User-Agent": UA}) as client:
            with client.stream("GET", SAM_DAILY_URL) as resp:
                resp.raise_for_status()
                # Mixed encoding in falextracts — decode line-by-line.
                text_lines = (
                    line.decode("utf-8", errors="replace")
                    if isinstance(line, (bytes, bytearray))
                    else str(line)
                    for line in resp.iter_lines()
                )
                reader = csv.DictReader(text_lines)
                for row in reader:
                    if not isinstance(row, dict):
                        continue
                    rows_scanned += 1
                    sol = _norm_sol(row.get("Sol#") or row.get("Sol") or row.get("solicitationNumber"))
                    if not sol or sol not in need or sol in mapped:
                        continue
                    hx = normalize_hex_notice_id(row.get("NoticeId") or row.get("noticeId"))
                    if not hx:
                        continue
                    mapped[sol] = hx
                    if len(mapped) >= len(need):
                        break
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"{type(exc).__name__}:{exc}"[:200],
            "mapped": mapped,
            "matched": len(mapped),
            "rows_scanned": rows_scanned,
            "network": True,
        }

    # Durable tiny cache of matched pairs only (not the extract).
    for sol, hx in mapped.items():
        save_cached_resolve(
            sol,
            {
                "at": _utc(),
                "solnum": sol,
                "hex_notice_id": hx,
                "found": True,
                "source": "public_daily_extract",
            },
        )

    return {
        "ok": True,
        "mapped": mapped,
        "matched": len(mapped),
        "needed": len(need),
        "rows_scanned": rows_scanned,
        "network": True,
        "api_credits": 0,
        "source": "public_daily_extract",
    }


def run_public_extract_hex_resolve_batch(*, limit: int = 2000) -> dict[str, Any]:
    """Stamp real hex notice IDs onto active SAM seats using the free daily extract.

    Prefer this over one search credit per solicitation.
    """
    from m3.db import SessionLocal
    from m3.models import Opportunity
    from m3.provenance import ACTIVE_OPP_STATUSES

    lim = max(1, min(int(limit or 2000), 5000))
    db = SessionLocal()
    try:
        rows = (
            db.query(Opportunity)
            .filter(
                Opportunity.source_key == "sam_gov",
                Opportunity.status.in_(list(ACTIVE_OPP_STATUSES)),
            )
            .order_by(Opportunity.deadline_at.asc().nulls_last())
            .limit(lim)
            .all()
        )
        need: dict[str, list[Any]] = {}
        for opp in rows:
            if extract_hex_from_opportunity(opp):
                continue
            sol = sol_style_id(opp) or str(getattr(opp, "solicitation_number", None) or "")
            key = _norm_sol(sol)
            if not key:
                continue
            need.setdefault(key, []).append(opp)

        if not need:
            return {"ok": True, "needed": 0, "matched": 0, "stamped": 0, "skipped": "none_needed"}

        streamed = stream_public_daily_sol_to_hex(set(need.keys()))
        if not streamed.get("ok"):
            return {**streamed, "stamped": 0}

        stamped = 0
        mapped = streamed.get("mapped") if isinstance(streamed.get("mapped"), dict) else {}
        for sol, hx in mapped.items():
            for opp in need.get(sol) or []:
                persist_hex_on_opportunity(opp, str(hx), source="public_daily_extract")
                db.add(opp)
                stamped += 1
        if stamped:
            db.commit()
        return {
            "ok": True,
            "needed": len(need),
            "matched": int(streamed.get("matched") or 0),
            "stamped": stamped,
            "rows_scanned": streamed.get("rows_scanned"),
            "api_credits": 0,
            "source": "public_daily_extract",
        }
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:200]}
    finally:
        db.close()
