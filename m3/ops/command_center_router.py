"""Owner AI command center routes — conversational M3 tool use."""

from __future__ import annotations

import uuid
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from m3 import BUILD_ID
from m3.db import get_db
from m3.models import User
from m3.research import command_center as cc
from m3.security import has_perm, is_primary_owner
from m3.web.deps import current_user

BASE_DIR = Path(__file__).resolve().parents[2]
TEMPLATES = Jinja2Templates(directory=str(BASE_DIR / "m3" / "web" / "templates"))
router = APIRouter(prefix="/ops", tags=["command-center"])


def _login() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _redir(path: str, message: str | None = None, kind: str = "ok") -> RedirectResponse:
    if message:
        sep = "&" if "?" in path else "?"
        path = f"{path}{sep}flash={quote(message)}&flash_kind={kind}"
    return RedirectResponse(path, status_code=303)


def _can_command_center(user: User | None) -> bool:
    if not user:
        return False
    if is_primary_owner(user) or user.role == "owner":
        return True
    return has_perm(user.role, user.extra_permissions, "ops.workspace")


def _flash(request: Request):
    msg = (request.query_params.get("flash") or "").strip()
    if not msg:
        return None
    return {"message": msg, "kind": (request.query_params.get("flash_kind") or "ok")}


@router.get("/command-center", response_class=HTMLResponse)
def command_center_home(
    request: Request,
    session_id: str | None = None,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user:
        return _login()
    if not _can_command_center(user):
        return RedirectResponse("/", status_code=303)

    sessions = cc.list_sessions(db, owner_id=user.id)
    active = None
    if session_id:
        try:
            active = cc.get_session(db, uuid.UUID(session_id), owner_id=user.id)
        except Exception:
            active = None
    if active is None and sessions:
        active = sessions[0]

    return TEMPLATES.TemplateResponse(
        "ops/command_center.html",
        {
            "request": request,
            "user": user,
            "nav": "ops",
            "ops_nav": "command_center",
            "flash": _flash(request),
            "build": BUILD_ID,
            "sessions": sessions,
            "active": active,
            "allow_live_default": False,
        },
    )


@router.post("/command-center/sessions")
def command_center_new_session(
    title: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not _can_command_center(user):
        return _login() if not user else _redir("/ops", "Permission denied.", "err")
    row = cc.create_session(db, owner=user, title=title or None)
    return _redir(f"/ops/command-center?session_id={row.id}", "New command-center session started.")


@router.post("/command-center/sessions/{session_id}/message")
def command_center_message(
    session_id: uuid.UUID,
    message: str = Form(...),
    allow_live_openai: str = Form(""),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if not user or not _can_command_center(user):
        return _login() if not user else _redir("/ops", "Permission denied.", "err")
    session = cc.get_session(db, session_id, owner_id=user.id)
    if not session:
        return _redir("/ops/command-center", "Session not found.", "err")
    live = (allow_live_openai or "").strip().lower() in {"1", "true", "yes", "on"}
    # Live still requires owner/primary owner explicitly
    if live and not (is_primary_owner(user) or user.role == "owner"):
        live = False
    result = cc.run_turn(
        db,
        session=session,
        user=user,
        message=message,
        allow_live_openai=live,
    )
    if result.get("refused"):
        return _redir(
            f"/ops/command-center?session_id={session_id}",
            result.get("reply") or "Request refused.",
            "err",
        )
    return _redir(f"/ops/command-center?session_id={session_id}")


@router.post("/command-center/sessions/{session_id}/message.json")
async def command_center_message_json(
    session_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """JSON API for progressive UI updates."""
    if not user or not _can_command_center(user):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    session = cc.get_session(db, session_id, owner_id=user.id)
    if not session:
        return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
    body = await request.json()
    message = str(body.get("message") or "").strip()
    live = bool(body.get("allow_live_openai")) and (
        is_primary_owner(user) or user.role == "owner"
    )
    result = cc.run_turn(
        db, session=session, user=user, message=message, allow_live_openai=live
    )
    return JSONResponse(result)
