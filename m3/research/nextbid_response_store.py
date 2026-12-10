"""Durable NextBid paid-response store (Build 002Q permanent repair).

Every metered response is persisted BEFORE parsing/classification.
Processing failures must never destroy originals.
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings

_inflight_lock = threading.RLock()
_inflight: set[str] = set()


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def store_root() -> Path:
    p = get_settings().data_root() / "nextbid_paid_responses"
    p.mkdir(parents=True, exist_ok=True)
    (p / "by_request").mkdir(parents=True, exist_ok=True)
    (p / "by_nb_id").mkdir(parents=True, exist_ok=True)
    (p / "index").mkdir(parents=True, exist_ok=True)
    return p


def request_identity(
    method: str,
    path: str,
    params: dict[str, Any] | None = None,
    *,
    nb_id: str | None = None,
) -> str:
    payload = {
        "method": (method or "GET").upper(),
        "path": (path or "").rstrip("/"),
        "params": params or {},
        "nb_id": nb_id or "",
    }
    raw = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def content_hash(body: Any) -> str:
    raw = json.dumps(body, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def _req_path(req_id: str) -> Path:
    return store_root() / "by_request" / f"{req_id}.json"


def load_by_request_id(req_id: str) -> dict[str, Any] | None:
    path = _req_path(req_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def lookup_cached_response(
    method: str,
    path: str,
    params: dict[str, Any] | None = None,
    *,
    nb_id: str | None = None,
) -> dict[str, Any] | None:
    """Return stored body if this exact metered request was already paid for."""
    rid = request_identity(method, path, params, nb_id=nb_id)
    row = load_by_request_id(rid)
    if not row:
        return None
    if row.get("status_code") and int(row["status_code"]) >= 400:
        return None
    body = row.get("body")
    if isinstance(body, dict):
        out = dict(body)
        out["_durable_store_hit"] = True
        out["_request_id"] = rid
        return out
    return None


def try_begin_inflight(req_id: str) -> bool:
    """Prevent concurrent duplicate metered calls for the same request identity."""
    with _inflight_lock:
        if req_id in _inflight:
            return False
        _inflight.add(req_id)
        return True


def end_inflight(req_id: str) -> None:
    with _inflight_lock:
        _inflight.discard(req_id)


def _atomic_write_json(path: Path, payload: Any) -> Path:
    """Atomic JSON write with OneDrive/PermissionError fallback (never lose body)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, default=str)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_text(raw, encoding="utf-8")
        try:
            tmp.replace(path)
        except PermissionError:
            # OneDrive lock: write beside target then best-effort replace
            alt = path.with_suffix(path.suffix + ".pending")
            alt.write_text(raw, encoding="utf-8")
            try:
                path.write_text(raw, encoding="utf-8")
                alt.unlink(missing_ok=True)
            except PermissionError:
                # Keep .pending as committed durability proof
                return alt
        return path
    except Exception:
        # Last resort: local non-OneDrive staging under %LOCALAPPDATA%
        import os

        staging = Path(os.environ.get("LOCALAPPDATA") or ".") / "M3Supply" / "nextbid_paid_responses"
        staging.mkdir(parents=True, exist_ok=True)
        fallback = staging / path.name
        fallback.write_text(raw, encoding="utf-8")
        return fallback


def persist_paid_response(
    *,
    method: str,
    path: str,
    params: dict[str, Any] | None,
    endpoint: str,
    nb_id: str | None,
    status_code: int,
    body: Any,
    job_id: str | None = None,
    raw_text: str | None = None,
) -> dict[str, Any]:
    """Write durable record BEFORE callers parse/classify. Never raises away the body.

    Persistence failure is fatal to acquisition callers — they must stop rather than
    continue without a retained original. This function itself never drops the body
    from the returned handle; it raises only after a local fallback write also fails.
    """
    rid = request_identity(method, path, params, nb_id=nb_id)
    ch = content_hash(body)
    # Never truncate the stored body — raw_text_preview is display-only.
    row = {
        "request_id": rid,
        "method": (method or "GET").upper(),
        "path": path,
        "params": params or {},
        "endpoint": endpoint,
        "nb_id": nb_id,
        "job_id": job_id,
        "status_code": status_code,
        "retrieved_at": _utc(),
        "content_hash": ch,
        "processing_status": "stored_unprocessed",
        "body": body,
        "raw_text_chars": len(raw_text or "") if raw_text else None,
        "raw_text_preview": (raw_text or "")[:2000] if raw_text else None,
        "canonical_opportunity": nb_id,
        "historical_versions": [],  # prior versions appended on change; never overwrite body away
    }
    # If a prior record exists with different hash, retain prior body pointer
    path_out = _req_path(rid)
    if path_out.exists():
        try:
            prior = json.loads(path_out.read_text(encoding="utf-8"))
            if prior.get("content_hash") and prior.get("content_hash") != ch:
                versions = list(prior.get("historical_versions") or [])
                versions.append(
                    {
                        "content_hash": prior.get("content_hash"),
                        "retrieved_at": prior.get("retrieved_at"),
                        "superseded_at": _utc(),
                        "body_retained": True,
                    }
                )
                # Keep thicker body via merge — never shrink evidence
                row["body"] = merge_thicker(prior.get("body"), body)
                row["historical_versions"] = versions[-20:]
                row["content_hash"] = content_hash(row["body"])
                ch = row["content_hash"]
        except Exception:
            pass

    written = _atomic_write_json(path_out, row)
    if not written.exists():
        raise RuntimeError(f"persistence_failed:{path_out}")

    if nb_id:
        idx = store_root() / "by_nb_id" / f"{nb_id}.jsonl"
        try:
            with idx.open("a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "request_id": rid,
                            "endpoint": endpoint,
                            "path": path,
                            "status_code": status_code,
                            "content_hash": ch,
                            "retrieved_at": row["retrieved_at"],
                        },
                        default=str,
                    )
                    + "\n"
                )
        except PermissionError:
            pass
    try:
        with (store_root() / "index" / "responses.jsonl").open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "request_id": rid,
                        "endpoint": endpoint,
                        "nb_id": nb_id,
                        "path": path,
                        "status_code": status_code,
                        "content_hash": ch,
                        "retrieved_at": row["retrieved_at"],
                    },
                    default=str,
                )
                + "\n"
            )
    except PermissionError:
        pass
    return {
        "request_id": rid,
        "content_hash": ch,
        "path": str(written),
        "persistence_ok": True,
    }


def _opportunity_from_paid_body(body: Any) -> dict[str, Any] | None:
    if not isinstance(body, dict):
        return None
    opp = body.get("opportunity") if isinstance(body.get("opportunity"), dict) else body
    return opp if isinstance(opp, dict) else None


def load_paid_rows_for_nb_id(nb_id: str) -> list[dict[str, Any]]:
    """Load all durable paid rows indexed under an nb_id (free disk read)."""
    if not nb_id:
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    idx = store_root() / "by_nb_id" / f"{nb_id}.jsonl"
    request_ids: list[str] = []
    if idx.exists():
        for line in idx.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                meta = json.loads(line)
            except Exception:
                continue
            rid = str(meta.get("request_id") or "").strip()
            if rid:
                request_ids.append(rid)
    for rid in request_ids:
        if rid in seen:
            continue
        seen.add(rid)
        row = load_by_request_id(rid)
        if row:
            out.append(row)
    # Fallback when by_nb_id is thin: the in-memory solicitation index carries nb_id.
    if not out:
        for entries in (_solicitation_index() or {}).values():
            for entry in entries:
                if str(entry.get("nb_id") or "") != str(nb_id):
                    continue
                rid = str(entry.get("request_id") or "")
                if rid and rid not in seen:
                    seen.add(rid)
                    row = load_by_request_id(rid)
                    if row:
                        out.append(row)
    return out


def iter_paid_get_opportunity() -> list[dict[str, Any]]:
    """All stored get_opportunity bodies (already paid — never re-buy)."""
    out: list[dict[str, Any]] = []
    root = store_root() / "by_request"
    if not root.exists():
        return out
    for path in root.glob("*.json"):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if str(row.get("endpoint") or "") != "get_opportunity":
            continue
        if row.get("status_code") and int(row["status_code"]) >= 400:
            continue
        opp = _opportunity_from_paid_body(row.get("body"))
        if not opp:
            continue
        out.append(
            {
                "request_id": row.get("request_id"),
                "nb_id": row.get("nb_id") or opp.get("nb_id"),
                "endpoint": "get_opportunity",
                "retrieved_at": row.get("retrieved_at"),
                "opportunity": opp,
                "body": row.get("body"),
            }
        )
    return out


def lookup_paid_get_opportunity(
    *,
    nb_id: str | None = None,
    solicitation_number: str | None = None,
) -> dict[str, Any] | None:
    """Find a paid get_opportunity body by nb_id or solicitation_number."""
    sol_norm = " ".join(str(solicitation_number or "").split()).strip().lower()
    nb_norm = str(nb_id or "").strip()
    if nb_norm:
        for row in load_paid_rows_for_nb_id(nb_norm):
            if str(row.get("endpoint") or "") != "get_opportunity":
                continue
            opp = _opportunity_from_paid_body(row.get("body"))
            if opp:
                return {
                    "nb_id": row.get("nb_id") or opp.get("nb_id") or nb_norm,
                    "opportunity": opp,
                    "request_id": row.get("request_id"),
                    "retrieved_at": row.get("retrieved_at"),
                }
    if not sol_norm:
        return None
    index = _solicitation_index()
    if index is None:
        for hit in iter_paid_get_opportunity():
            opp = hit.get("opportunity") or {}
            cand = " ".join(str(opp.get("solicitation_number") or "").split()).strip().lower()
            if cand and cand == sol_norm:
                return hit
        return None
    for entry in index.get(sol_norm) or []:
        row = load_by_request_id(str(entry.get("request_id") or ""))
        if not row or str(row.get("endpoint") or "") != "get_opportunity":
            continue
        opp = _opportunity_from_paid_body(row.get("body"))
        if opp:
            return {
                "request_id": row.get("request_id"),
                "nb_id": row.get("nb_id") or opp.get("nb_id") or entry.get("nb_id"),
                "endpoint": "get_opportunity",
                "retrieved_at": row.get("retrieved_at"),
                "opportunity": opp,
                "body": row.get("body"),
            }
    return None


_sol_index_cache: dict[str, Any] = {"mtime": None, "map": None}
_sol_index_lock = threading.Lock()


def _solicitation_index() -> dict[str, list[dict[str, str]]] | None:
    """Cached by_solicitation index; a full by_request scan per research step pinned the CPU."""
    path = store_root() / "index" / "by_solicitation.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    with _sol_index_lock:
        if _sol_index_cache["mtime"] != mtime:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return None
            _sol_index_cache["map"] = data.get("by_solicitation") or {}
            _sol_index_cache["mtime"] = mtime
        return _sol_index_cache["map"]


def rebuild_solicitation_index() -> dict[str, Any]:
    """Write solicitation_number → nb_id index for free cross-walk lookups."""
    index: dict[str, list[dict[str, str]]] = {}
    for hit in iter_paid_get_opportunity():
        opp = hit.get("opportunity") or {}
        sol = str(opp.get("solicitation_number") or "").strip()
        nb = str(hit.get("nb_id") or "").strip()
        if not sol or not nb:
            continue
        key = " ".join(sol.split()).lower()
        index.setdefault(key, []).append(
            {
                "solicitation_number": sol,
                "nb_id": nb,
                "source": str(opp.get("source") or ""),
                "request_id": str(hit.get("request_id") or ""),
            }
        )
    path = store_root() / "index" / "by_solicitation.json"
    _atomic_write_json(path, {"at": _utc(), "count": len(index), "by_solicitation": index})
    return {"ok": True, "solicitation_keys": len(index), "path": str(path)}


def merge_thicker(existing: Any, incoming: Any) -> Any:
    """Never overwrite complete information with a short summary."""
    if existing is None:
        return incoming
    if incoming is None:
        return existing
    if isinstance(existing, str) and isinstance(incoming, str):
        return incoming if len(incoming) > len(existing) else existing
    if isinstance(existing, dict) and isinstance(incoming, dict):
        out = dict(existing)
        for k, v in incoming.items():
            if k not in out or out[k] in (None, "", [], {}):
                out[k] = v
            else:
                out[k] = merge_thicker(out[k], v)
        return out
    if isinstance(existing, list) and isinstance(incoming, list):
        return incoming if len(incoming) > len(existing) else existing
    return incoming
