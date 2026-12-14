"""Owner AI command center — conversational turns that execute M3 tools.

Uses the same OpenAI budget gates and tool registry as the rest of M3.
Offline mode plans tools heuristically and still executes them (not chat-only advice).
Live OpenAI planning is optional and owner-authorized.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from m3.models import CommandCenterSession, User
from m3.research.command_center_tools import (
    PROHIBITED_COMMAND_CENTER_ACTIONS,
    execute_tool,
    plan_tools_from_message,
    summarize_tool_results,
)
from m3.research.openai_tools import operating_instructions, tool_registry


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_session(db: Session, *, owner: User, title: str | None = None) -> CommandCenterSession:
    row = CommandCenterSession(
        owner_user_id=owner.id,
        title=(title or "M3 AI command center")[:255],
        session_criteria={},
        messages=[
            {
                "role": "system",
                "content": operating_instructions(),
                "at": _utc(),
            }
        ],
        status="active",
        last_progress={"status": "ready"},
        estimated_spend_usd=0.0,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def get_session(db: Session, session_id: uuid.UUID, *, owner_id: uuid.UUID) -> CommandCenterSession | None:
    row = db.query(CommandCenterSession).filter(CommandCenterSession.id == session_id).one_or_none()
    if not row or row.owner_user_id != owner_id:
        return None
    return row


def list_sessions(db: Session, *, owner_id: uuid.UUID, limit: int = 20) -> list[CommandCenterSession]:
    return (
        db.query(CommandCenterSession)
        .filter(CommandCenterSession.owner_user_id == owner_id)
        .order_by(CommandCenterSession.updated_at.desc())
        .limit(limit)
        .all()
    )


def _append_message(session: CommandCenterSession, role: str, content: str, **extra: Any) -> None:
    msgs = list(session.messages or [])
    msgs.append({"role": role, "content": content, "at": _utc(), **extra})
    # Bound history
    if len(msgs) > 200:
        msgs = msgs[:1] + msgs[-199:]
    session.messages = msgs


def _live_plan_tools(
    db: Session,
    *,
    user: User,
    session: CommandCenterSession,
    message: str,
    allow_live: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Optional live OpenAI planner. Defaults to offline heuristic planner."""
    meta: dict[str, Any] = {"planner": "offline_heuristic", "openai_spent_usd": 0.0}
    if not allow_live:
        return plan_tools_from_message(message, session_criteria=session.session_criteria or {}), meta

    from m3.research.openai_client import openai_ready
    from m3.research.budget import (
        BudgetDenied,
        ensure_budget_policy,
        spending_snapshot,
    )

    ready, reason = openai_ready()
    if not ready:
        meta["live_skip"] = reason
        return plan_tools_from_message(message, session_criteria=session.session_criteria or {}), meta

    policy = ensure_budget_policy(db)
    if not policy.paid_research_enabled:
        meta["live_skip"] = "paid_research_disabled"
        return plan_tools_from_message(message, session_criteria=session.session_criteria or {}), meta

    snap = spending_snapshot(db, user_id=user.id)
    if Decimal(str(snap.get("today_remaining_usd") or 0)) < Decimal("0.01"):
        meta["live_skip"] = "daily_budget_exhausted"
        return plan_tools_from_message(message, session_criteria=session.session_criteria or {}), meta

    # Live path reserved for owner-authorized runs — no paid web_search
    reservation = None
    try:
        from openai import OpenAI

        from m3.config import get_settings
        from m3.research.budget import (
            commit_spend,
            estimate_response_cost,
            release_reservation,
            reserve_budget,
        )
        from m3.research.openai_client import _extract_usage, _output_text, _parse_json_blob

        settings = get_settings()
        client = OpenAI(api_key=settings.openai_api_key, timeout=60.0, max_retries=1)
        catalog = tool_registry(include_instructions=False)
        prompt = (
            "Return JSON only: {\"tools\":[{\"tool\":\"name\",\"arguments\":{...}}]}. "
            "Choose only executable command-center tools "
            "(search_saved_opportunities, search_supplier_catalog, research_historical_awards, "
            "evaluate_profitability, review_solicitation, prepare_draft_bid_package, "
            "set_session_search_criteria, show_policy, list_command_tools, company_profile, "
            "financing_workflow). Never submit bids or modify company policy. "
            f"Registry names: {json.dumps([t.get('name') for t in (catalog.get('tools') or [])][:40])}. "
            f"Session criteria: {json.dumps(session.session_criteria or {})}. "
            f"User: {message}"
        )
        from m3.research.budget import conservative_reserve_usd, max_output_tokens_for

        model = policy.default_model or "gpt-4o-mini"
        max_out = max_output_tokens_for("command_center_plan")
        reserve_amt = conservative_reserve_usd(
            model=model,
            input_chars=len(prompt),
            max_output_tokens=max_out,
            objective="command_center_plan",
        )
        reservation = reserve_budget(
            db,
            user_id=user.id,
            objective="command_center_plan",
            model=model,
            estimated_usd=reserve_amt,
            meta={"max_output_tokens": max_out, "stage": "command_center_plan"},
        )
        resp = client.responses.create(
            model=model, input=prompt, max_output_tokens=max_out
        )
        usage = _extract_usage(resp)
        parsed = _parse_json_blob(_output_text(resp)) or {}
        cost = estimate_response_cost(
            model=model,
            input_tokens=usage.get("input_tokens") or 0,
            output_tokens=usage.get("output_tokens") or 0,
            web_search_calls=0,
        )
        commit_spend(
            db,
            reservation,
            actual_estimated_usd=cost,
            input_tokens=usage.get("input_tokens") or 0,
            output_tokens=usage.get("output_tokens") or 0,
            web_search_calls=0,
            response_id=getattr(resp, "id", None),
        )
        meta = {
            "planner": "openai_live",
            "openai_spent_usd": float(cost),
            "response_id": getattr(resp, "id", None),
        }
        tools = parsed.get("tools") if isinstance(parsed, dict) else None
        if isinstance(tools, list) and tools:
            return [t for t in tools if isinstance(t, dict) and t.get("tool")], meta
    except BudgetDenied as exc:
        meta["live_skip"] = str(exc)
        if reservation is not None:
            try:
                release_reservation(db, reservation, reason="budget_denied_after_reserve")
            except Exception:
                pass
    except Exception as exc:  # noqa: BLE001
        meta["live_error"] = f"{type(exc).__name__}:{exc}"[:200]
        if reservation is not None:
            try:
                release_reservation(db, reservation, reason="command_center_plan_failed")
            except Exception:
                pass

    return plan_tools_from_message(message, session_criteria=session.session_criteria or {}), meta


def run_turn(
    db: Session,
    *,
    session: CommandCenterSession,
    user: User,
    message: str,
    allow_live_openai: bool = False,
) -> dict[str, Any]:
    """Execute one conversational turn: plan → tools → summarize → persist."""
    text = (message or "").strip()
    if not text:
        return {"ok": False, "error": "empty_message"}

    # Hard reject prohibited phrases
    low = text.lower()
    for bad in PROHIBITED_COMMAND_CENTER_ACTIONS:
        if bad.replace("_", " ") in low or bad in low:
            _append_message(session, "user", text)
            reply = (
                f"Refused: `{bad}` is prohibited. "
                "The owner must personally sign and submit bids; "
                "the application will not create contractual commitments."
            )
            _append_message(session, "assistant", reply, refused=True)
            session.last_progress = {"status": "refused", "reason": bad}
            db.add(session)
            db.commit()
            return {"ok": False, "refused": True, "reason": bad, "reply": reply}

    # Keep system instructions current (competitive intelligence + policy) without
    # requiring a new session after instructional updates.
    msgs = list(session.messages or [])
    if msgs and msgs[0].get("role") == "system":
        msgs[0] = {
            **msgs[0],
            "content": operating_instructions(),
            "at": _utc(),
            "refreshed": True,
        }
        session.messages = msgs
    elif not msgs:
        _append_message(session, "system", operating_instructions())

    _append_message(session, "user", text)
    session.last_progress = {"status": "planning", "at": _utc()}
    db.add(session)
    db.commit()

    plans, plan_meta = _live_plan_tools(
        db, user=user, session=session, message=text, allow_live=allow_live_openai
    )
    session.estimated_spend_usd = float(session.estimated_spend_usd or 0) + float(
        plan_meta.get("openai_spent_usd") or 0
    )

    results: list[dict[str, Any]] = []
    progress: list[dict[str, Any]] = []
    for i, step in enumerate(plans):
        tool = str(step.get("tool") or "")
        args = step.get("arguments") if isinstance(step.get("arguments"), dict) else {}
        progress.append({"step": i + 1, "tool": tool, "status": "running"})
        session.last_progress = {"status": "running_tools", "steps": progress, "at": _utc()}
        db.add(session)
        db.commit()

        result = execute_tool(
            db,
            tool_name=tool,
            arguments=args,
            session_criteria=session.session_criteria or {},
            actor_id=user.id,
        )
        # Persist temporary criteria updates
        if tool == "set_session_search_criteria" and result.get("ok"):
            session.session_criteria = result.get("session_criteria") or {}
        results.append(result)
        progress[-1]["status"] = "done" if result.get("ok", True) else "error"
        progress[-1]["result_ok"] = result.get("ok", True)

    summary = summarize_tool_results(text, results)
    # Collect actionable links
    links: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    for r in results:
        if r.get("links"):
            links.append({"tool": r.get("tool"), "links": r["links"]})
        for c in r.get("citations") or []:
            citations.append(c)
        for item in r.get("items") or []:
            if item.get("links"):
                links.append({"id": item.get("id"), "title": item.get("title"), "links": item["links"]})

    assistant_payload = {
        "summary": summary,
        "tool_results": results,
        "links": links[:40],
        "citations": citations[:40],
        "session_criteria": session.session_criteria or {},
        "planner": plan_meta,
        "safeguards": {
            "auto_submit": False,
            "policy_modified": False,
            "guaranteed_funding": False,
            "paid_web_search": False,
        },
    }
    _append_message(
        session,
        "assistant",
        summary,
        tool_results=results,
        links=links[:40],
        citations=citations[:40],
        planner=plan_meta,
    )
    session.last_progress = {
        "status": "complete",
        "steps": progress,
        "at": _utc(),
        "tools_run": len(results),
    }
    db.add(session)
    db.commit()
    db.refresh(session)

    return {
        "ok": True,
        "session_id": str(session.id),
        "reply": summary,
        "assistant": assistant_payload,
        "progress": session.last_progress,
        "estimated_spend_usd": session.estimated_spend_usd,
        "messages": session.messages,
    }
