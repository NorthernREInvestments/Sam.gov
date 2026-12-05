"""Durable scheduler slot claims — prevent duplicate / overlapping acquisition runs.

Uses exclusive file create under data_root so restarts and multi-instance
hosts cannot re-run the same weekday slot once claimed.
"""

from __future__ import annotations

import json
import os
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m3.config import get_settings


def locks_root() -> Path:
    # Reuse existing nextbid_checkpoints tree — do not create a new top-level folder.
    p = get_settings().data_root() / "nextbid_checkpoints"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _claim_path(kind: str, slot: str) -> Path:
    # Windows forbids ':' in filenames — normalize to hyphens; original slot is in JSON.
    safe_kind = "".join(c if c.isalnum() or c in "-_" else "_" for c in (kind or "job"))
    safe_slot = (
        "".join(c if c.isalnum() or c in "-_T" else "-" for c in (slot or "unknown"))
        .replace(":", "-")
    )
    return locks_root() / f"sched_slot_{safe_kind}_{safe_slot}.json"


def claim_slot(
    kind: str,
    slot: str,
    *,
    meta: dict[str, Any] | None = None,
    unfinished_stale_seconds: int = 7200,
) -> dict[str, Any]:
    """Atomically claim a scheduled slot. Returns claimed=True only for the first winner.

    If a prior claim exists with no ``finished_at`` and is older than
    ``unfinished_stale_seconds``, reclaim it (crash mid-slot recovery).
    """
    path = _claim_path(kind, slot)
    payload = {
        "kind": kind,
        "slot": slot,
        "claimed_at": datetime.now(timezone.utc).isoformat(),
        "claimed_epoch": time.time(),
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "meta": meta or {},
    }
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        existing: dict[str, Any] = {}
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
        # Finished claims stay claimed for the day.
        if existing.get("finished_at"):
            return {
                "claimed": False,
                "already_claimed": True,
                "path": str(path),
                "existing": existing,
            }
        epoch = float(existing.get("claimed_epoch") or 0)
        if not epoch:
            try:
                claimed_at = str(existing.get("claimed_at") or "")
                if claimed_at:
                    epoch = datetime.fromisoformat(
                        claimed_at.replace("Z", "+00:00")
                    ).timestamp()
            except Exception:
                epoch = 0
        if epoch and (time.time() - epoch) > float(unfinished_stale_seconds):
            payload["reclaimed_from"] = existing
            path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
            return {
                "claimed": True,
                "path": str(path),
                "claim": payload,
                "stale_unfinished_reclaimed": True,
            }
        return {
            "claimed": False,
            "already_claimed": True,
            "path": str(path),
            "existing": existing,
        }
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2, default=str))
    except Exception:
        try:
            path.unlink(missing_ok=True)  # type: ignore[call-arg]
        except TypeError:
            if path.exists():
                path.unlink()
        except Exception:
            pass
        raise
    return {"claimed": True, "path": str(path), "claim": payload}


def slot_already_claimed(kind: str, slot: str) -> bool:
    return _claim_path(kind, slot).exists()


def load_claimed_slots(kind: str, *, day_prefix: str | None = None) -> set[str]:
    """Return slot keys already claimed for ``kind`` (optionally filtered by day ISO prefix)."""
    root = locks_root()
    prefix = f"sched_slot_{kind}_"
    out: set[str] = set()
    for path in root.glob(f"sched_slot_{kind}_*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            slot = str(data.get("slot") or "")
        except Exception:
            name = path.name
            if not name.startswith(prefix) or not name.endswith(".json"):
                continue
            slot = name[len(prefix) : -5]
        if not slot:
            continue
        if day_prefix and not slot.startswith(day_prefix):
            continue
        out.add(slot)
    return out


def mark_slot_finished(kind: str, slot: str, *, result: dict[str, Any] | None = None) -> None:
    path = _claim_path(kind, slot)
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = {"kind": kind, "slot": slot}
    data["finished_at"] = datetime.now(timezone.utc).isoformat()
    data["result_ok"] = bool((result or {}).get("ok", True))
    if result:
        data["result_summary"] = {
            k: result.get(k)
            for k in ("ok", "skipped", "kept_total", "calls_used", "error")
            if k in result
        }
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")


def try_acquire_run_lock(kind: str, *, stale_seconds: int = 7200) -> dict[str, Any]:
    """Exclusive overlap lock for an in-flight acquisition of ``kind``.

    Prevents two free (or SAM) pulls from overlapping. Stale locks older than
    ``stale_seconds`` may be stolen after a crash. Freshness uses
    ``heartbeat_epoch`` when present so a silent stall can be stolen faster
    than the full wall-clock even while ``acquired_epoch`` is recent.
    """
    path = locks_root() / f"sched_runlock_{kind}.json"
    now = time.time()
    payload = {
        "kind": kind,
        "acquired_at": datetime.now(timezone.utc).isoformat(),
        "acquired_epoch": now,
        "heartbeat_epoch": now,
        "heartbeat_at": datetime.now(timezone.utc).isoformat(),
        "host": socket.gethostname(),
        "pid": os.getpid(),
    }
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2))
        return {"acquired": True, "path": str(path)}
    except FileExistsError:
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            epoch = float(
                existing.get("heartbeat_epoch")
                or existing.get("acquired_epoch")
                or 0
            )
            if epoch and (now - epoch) > stale_seconds:
                # Crash / silent-stall recovery: replace stale lock
                path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
                return {
                    "acquired": True,
                    "path": str(path),
                    "stale_replaced": True,
                    "stale_age_sec": round(now - epoch, 2),
                }
            return {"acquired": False, "existing": existing, "path": str(path)}
        except Exception as exc:
            return {"acquired": False, "error": f"{type(exc).__name__}:{exc}"[:160]}


def touch_run_lock(
    kind: str, *, phase: str = "", detail: str = ""
) -> dict[str, Any]:
    """Refresh heartbeat on an owned run lock so productive long work is not stolen."""
    path = locks_root() / f"sched_runlock_{kind}.json"
    if not path.exists():
        return {"ok": False, "missing": True}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = {"kind": kind}
    # Only the owning process should refresh (best-effort; PID check).
    if data.get("pid") not in (None, os.getpid()):
        return {"ok": False, "not_owner": True, "pid": data.get("pid")}
    now = time.time()
    data["heartbeat_epoch"] = now
    data["heartbeat_at"] = datetime.now(timezone.utc).isoformat()
    if phase:
        data["phase"] = str(phase)[:80]
    if detail:
        data["detail"] = str(detail)[:160]
    try:
        path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        return {"ok": True, "heartbeat_epoch": now}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:120]}


def release_run_lock(kind: str) -> None:
    path = locks_root() / f"sched_runlock_{kind}.json"
    try:
        path.unlink(missing_ok=True)  # type: ignore[call-arg]
    except TypeError:
        if path.exists():
            path.unlink()
    except Exception:
        pass
