"""Authoritative OpenAI research budget manager.

Application-estimated costs are tracked for enforcement; they are not invoice totals.
Owner 2026-12-14 hard rules:
- Preferred daily operating allocation: $1.50
- Absolute daily application ceiling: $2.00 (includes $0.50 priority reserve)
- Absolute calendar-month ceiling: $60.00 (takes precedence)
- No automatic budget increases; fail closed when spend cannot be determined.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from m3.config import get_settings
from m3.models import ResearchSpendEvent, ResearchBudgetPolicy

# Conservative published rates (USD) — estimates only
WEB_SEARCH_CALL_USD = Decimal("0.01")  # $10 / 1k calls
# gpt-4o-mini fixed search-content block when using non-preview web_search
MINI_SEARCH_CONTENT_TOKENS = 8000
MODEL_RATES: dict[str, tuple[Decimal, Decimal]] = {
    # (input_per_1m, output_per_1m)
    "gpt-4o-mini": (Decimal("0.15"), Decimal("0.60")),
    "gpt-4.1-mini": (Decimal("0.40"), Decimal("1.60")),
    "gpt-5-mini": (Decimal("0.25"), Decimal("2.00")),
    "gpt-6-luna": (Decimal("0.15"), Decimal("0.60")),
    "gpt-6.1-terra": (Decimal("0.25"), Decimal("2.00")),
    "gpt-5-nano": (Decimal("0.05"), Decimal("0.40")),
    "gpt-4o": (Decimal("2.50"), Decimal("10.00")),
    "gpt-5": (Decimal("1.25"), Decimal("10.00")),
    "gpt-6.2-astra": (Decimal("8.00"), Decimal("40.00")),
}

# Hard application ceilings — never exceeded by policy UI or temp bumps.
ABSOLUTE_DAILY_USD = Decimal("2.00")
ABSOLUTE_MONTHLY_USD = Decimal("60.00")
PREFERRED_DAILY_USD = Decimal("1.50")
PRIORITY_RESERVE_USD = Decimal("0.50")

# Billing-spike mitigation: reserve at max_output_tokens cost + pad so actual
# OpenAI billing cannot silently exceed the ledger commitment for a call.
CHARS_PER_TOKEN_CONSERVATIVE = 3  # overestimate input tokens vs ~4 chars/token
RESERVE_SAFETY_MULT = Decimal("1.35")
DEFAULT_MAX_OUTPUT_TOKENS = 2048
MAX_OUTPUT_BY_OBJECTIVE: dict[str, int] = {
    "dual_pass": 2500,
    "dual_pass_pass1": 2500,
    "dual_pass_pass2": 2500,
    "every_word_doc_read": 4096,
    "checklist_triage": 2048,
    "quantity_extraction": 1024,
    "web_search": 2048,
    "solicitation_document_understanding": 3000,
    "command_center_plan": 1024,
    "historical_validation": 2048,
    "worth_gate": 2500,
}

# Stages allowed to spend into the $0.50 priority band above preferred ($1.50→$2.00).
PRIORITY_STAGES = frozenset(
    {
        "dual_pass",
        "dual_pass_pass1",
        "dual_pass_pass2",
        "worth_gate",
        "qualification",
        "quote_worthy",
        "bid_ready",
        "every_word_doc_read",
        "ai_document_analysis",
        "historical_validation",
        "priority",
    }
)

_lock = threading.Lock()

# Owner-authorized same-day ceiling bump is dual-written: durable volume file
# when writable, plus a DB spend-event marker so Railway workers can auto-revert
# even if the local agent cannot SSH-write /data. Never raises ceilings alone.
_TEMP_DAILY_BUDGET_NAME = "openai_temporary_daily_budget.json"
_TEMP_DAILY_BUDGET_OBJECTIVE = "system_temporary_daily_budget"


def _d(v: Any) -> Decimal:
    try:
        return Decimal(str(v))
    except Exception:
        return Decimal("0")


def absolute_daily_ceiling() -> Decimal:
    s = get_settings()
    raw = _d(getattr(s, "openai_absolute_daily_usd", None) or ABSOLUTE_DAILY_USD)
    return min(raw if raw > 0 else ABSOLUTE_DAILY_USD, ABSOLUTE_DAILY_USD)


def absolute_monthly_ceiling() -> Decimal:
    s = get_settings()
    raw = _d(getattr(s, "openai_absolute_monthly_usd", None) or ABSOLUTE_MONTHLY_USD)
    return min(raw if raw > 0 else ABSOLUTE_MONTHLY_USD, ABSOLUTE_MONTHLY_USD)


def preferred_daily_allocation() -> Decimal:
    s = get_settings()
    raw = _d(getattr(s, "openai_preferred_daily_usd", None) or PREFERRED_DAILY_USD)
    return min(max(Decimal("0"), raw), absolute_daily_ceiling())


def clamp_daily_budget_usd(value: Any) -> float:
    """Clamp any proposed daily ceiling into [0, absolute daily]."""
    return float(min(max(_d(value), Decimal("0")), absolute_daily_ceiling()))


def clamp_monthly_budget_usd(value: Any) -> float:
    return float(min(max(_d(value), Decimal("0")), absolute_monthly_ceiling()))


def _is_priority_spend(meta: dict | None, objective: str) -> bool:
    if not meta and not objective:
        return False
    m = meta or {}
    if m.get("priority") is True or str(m.get("priority") or "").lower() in {"1", "true", "yes"}:
        return True
    stage = str(m.get("stage") or objective or "").strip().lower()
    return stage in PRIORITY_STAGES


def temporary_daily_budget_path() -> Path:
    p = get_settings().data_root() / "nextbid_checkpoints"
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return p / _TEMP_DAILY_BUDGET_NAME


def _local_tz():
    from zoneinfo import ZoneInfo

    name = (get_settings().scheduler_timezone or "America/Denver").strip()
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("America/Denver")


def operational_spend_date() -> date:
    """Denver operational calendar day for OpenAI spend ledgers.

    Railway hosts use UTC ``date.today()``, which billed early-UTC commits to the
    next Denver day and left ``today_remaining`` wrong overnight. All new
    ``spend_date`` stamps and day totals use America/Denver.
    """
    try:
        return datetime.now(_local_tz()).date()
    except Exception:
        return date.today()


def _write_temporary_daily_budget_file(payload: dict[str, Any]) -> str | None:
    path = temporary_daily_budget_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return str(path)
    except OSError:
        return None


def _persist_temporary_daily_budget_db(db: Session, payload: dict[str, Any]) -> None:
    """Durable marker in Postgres so every Railway replica shares the window."""
    row = (
        db.query(ResearchSpendEvent)
        .filter(ResearchSpendEvent.objective == _TEMP_DAILY_BUDGET_OBJECTIVE)
        .order_by(ResearchSpendEvent.created_at.desc())
        .first()
    )
    meta = dict(payload)
    if row is None:
        row = ResearchSpendEvent(
            spend_date=operational_spend_date(),
            objective=_TEMP_DAILY_BUDGET_OBJECTIVE,
            model="system",
            status="reserved" if payload.get("active") else "committed",
            estimated_cost_usd=0.0,
            meta=meta,
        )
    else:
        row.status = "reserved" if payload.get("active") else "committed"
        row.meta = meta
        row.spend_date = operational_spend_date()
    db.add(row)


def _load_temporary_daily_budget_db(db: Session | None = None) -> dict[str, Any] | None:
    owns = False
    if db is None:
        from m3.db import SessionLocal

        db = SessionLocal()
        owns = True
    try:
        row = (
            db.query(ResearchSpendEvent)
            .filter(ResearchSpendEvent.objective == _TEMP_DAILY_BUDGET_OBJECTIVE)
            .order_by(ResearchSpendEvent.created_at.desc())
            .first()
        )
        if row is None or not isinstance(row.meta, dict):
            return None
        return dict(row.meta)
    except Exception:
        return None
    finally:
        if owns:
            db.close()


def load_temporary_daily_budget(db: Session | None = None) -> dict[str, Any] | None:
    path = temporary_daily_budget_path()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return _load_temporary_daily_budget_db(db)


def authorize_temporary_daily_budget(
    db: Session,
    *,
    daily_usd: float = 2.0,
    until_local_hhmm: str = "17:00",
    baseline_daily_usd: float = 1.50,
    reason: str = "owner_authorized_same_day_ceiling",
) -> dict[str, Any]:
    """Raise the OpenAI day ceiling until a local clock time, then auto-revert.

    Hard-capped at absolute daily ($2). Does not reset spend counters.
    """
    from m3.research.schedule_policy import local_now

    daily_usd = clamp_daily_budget_usd(daily_usd)
    baseline_daily_usd = clamp_daily_budget_usd(baseline_daily_usd)

    now = local_now()
    try:
        hh, mm = (until_local_hhmm or "17:00").split(":", 1)
        until = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
    except Exception:
        until = now.replace(hour=17, minute=0, second=0, microsecond=0)
    if until <= now:
        # If already past today's cutoff, do not extend into tomorrow.
        raise ValueError(
            f"temporary daily budget until {until_local_hhmm} local is already past "
            f"({now.isoformat()})"
        )

    payload = {
        "authorized": True,
        "reason": reason,
        "daily_usd": float(daily_usd),
        "per_user_daily_usd": float(daily_usd),
        "baseline_daily_usd": float(baseline_daily_usd),
        "baseline_per_user_daily_usd": float(baseline_daily_usd),
        "timezone": str(get_settings().scheduler_timezone or "America/Denver"),
        "until_local": until.isoformat(),
        "until_utc": until.astimezone(timezone.utc).isoformat(),
        "authorized_at": datetime.now(timezone.utc).isoformat(),
        "active": True,
        "reverted": False,
        "absolute_daily_usd": float(absolute_daily_ceiling()),
    }
    path = _write_temporary_daily_budget_file(payload)

    policy = ensure_budget_policy(db, apply_temporary=False)
    policy.daily_budget_usd = float(daily_usd)
    policy.per_user_daily_budget_usd = float(daily_usd)
    policy.updated_at = datetime.now(timezone.utc)
    db.add(policy)
    _persist_temporary_daily_budget_db(db, payload)
    db.commit()
    db.refresh(policy)
    try:
        from m3.policy.owner_settings import save_owner_settings

        save_owner_settings(
            {
                "openai_daily_budget_usd": float(daily_usd),
            },
            actor_id=None,
            actor_label="temporary_daily_budget_authorize",
        )
    except Exception:
        pass
    return {
        "ok": True,
        "path": path,
        "daily_budget_usd": float(policy.daily_budget_usd),
        "until_local": payload["until_local"],
        "baseline_daily_usd": float(baseline_daily_usd),
        "today_spent_usd": float(_period_sums(db)["day"]),
        "db_marker": True,
    }


def enforce_temporary_daily_budget_window(db: Session) -> dict[str, Any]:
    """If a same-day bump has expired, restore the baseline $1 ceiling."""
    data = load_temporary_daily_budget(db)
    if not data or not data.get("active") or data.get("reverted"):
        return {"ok": True, "action": "none"}
    until_raw = str(data.get("until_utc") or data.get("until_local") or "")
    try:
        until = datetime.fromisoformat(until_raw.replace("Z", "+00:00"))
        if until.tzinfo is None:
            until = until.replace(tzinfo=_local_tz())
        until_utc = until.astimezone(timezone.utc)
    except Exception:
        return {"ok": False, "action": "invalid_until", "data": data}

    now_utc = datetime.now(timezone.utc)
    if now_utc < until_utc:
        # Still inside the window — keep policy aligned to the authorized bump.
        policy = db.query(ResearchBudgetPolicy).order_by(ResearchBudgetPolicy.updated_at.desc()).first()
        target = float(data.get("daily_usd") or 2.0)
        dirty = False
        if policy and abs(float(policy.daily_budget_usd or 0) - target) > 0.001:
            policy.daily_budget_usd = target
            policy.per_user_daily_budget_usd = float(
                data.get("per_user_daily_usd") or target
            )
            dirty = True
        if policy and data.get("disable_paid_on_revert") and not policy.paid_research_enabled:
            policy.paid_research_enabled = True
            dirty = True
        if policy and dirty:
            db.add(policy)
            db.commit()
        return {
            "ok": True,
            "action": "active",
            "until_utc": until_utc.isoformat(),
            "daily_usd": target,
            "seconds_remaining": int((until_utc - now_utc).total_seconds()),
        }

    preferred = float(preferred_daily_allocation())
    baseline_raw = float(data.get("baseline_daily_usd") or preferred)
    baseline = preferred if baseline_raw <= 0.001 else clamp_daily_budget_usd(baseline_raw)
    policy = db.query(ResearchBudgetPolicy).order_by(ResearchBudgetPolicy.updated_at.desc()).first()
    if policy:
        policy.daily_budget_usd = baseline
        policy.per_user_daily_budget_usd = float(
            data.get("baseline_per_user_daily_usd") or baseline
        )
        s = get_settings()
        if s.openai_enabled and s.paid_research_enabled:
            policy.paid_research_enabled = True
        elif baseline <= 0.001 and data.get("disable_paid_on_revert"):
            policy.paid_research_enabled = False
        policy.updated_at = datetime.now(timezone.utc)
        db.add(policy)
    data["active"] = False
    data["reverted"] = True
    data["reverted_at"] = now_utc.isoformat()
    _write_temporary_daily_budget_file(data)
    _persist_temporary_daily_budget_db(db, data)
    db.commit()
    if policy:
        db.refresh(policy)
    try:
        from m3.policy.owner_settings import save_owner_settings

        save_owner_settings(
            {"openai_daily_budget_usd": baseline},
            actor_id=None,
            actor_label="temporary_daily_budget_revert",
        )
    except Exception:
        pass
    return {
        "ok": True,
        "action": "reverted_to_baseline",
        "daily_budget_usd": baseline,
        "paid_research_enabled": bool(policy.paid_research_enabled) if policy else None,
        "reverted_at": data["reverted_at"],
    }


def maybe_authorize_daily_openai_five_pm(
    db: Session,
    *,
    daily_usd: float | None = None,
    window_start_hhmm: str = "17:00",
    until_local_hhmm: str = "23:59",
) -> dict[str, Any]:
    """Optional Denver evening reminder — standing auth is preferred $1.50/day.

    Owner 2026-12-15: preferred operating $1.50 + absolute $2.00 is always the
    live policy when paid research is enabled. This helper no longer zeroes the
    baseline overnight. Before 17:00 it is a documented no-op; at/after 17:00 it
    only re-asserts preferred ceilings if somehow lowered.
    """
    from m3.research.schedule_policy import local_now

    preferred = float(daily_usd if daily_usd is not None else preferred_daily_allocation())
    # Standing auth: keep preferred ceilings live all day (not only after 17:00).
    try:
        policy = ensure_budget_policy(db, apply_temporary=False)
        dirty = False
        if float(policy.daily_budget_usd or 0) + 0.001 < preferred:
            policy.daily_budget_usd = preferred
            dirty = True
        if float(policy.per_user_daily_budget_usd or 0) + 0.001 < preferred:
            policy.per_user_daily_budget_usd = preferred
            dirty = True
        s = get_settings()
        if s.openai_enabled and s.paid_research_enabled and not policy.paid_research_enabled:
            policy.paid_research_enabled = True
            dirty = True
        if dirty:
            db.add(policy)
            db.commit()
    except Exception:
        pass

    now = local_now()
    try:
        sh, sm = (window_start_hhmm or "17:00").split(":", 1)
        start = now.replace(hour=int(sh), minute=int(sm), second=0, microsecond=0)
    except Exception:
        start = now.replace(hour=17, minute=0, second=0, microsecond=0)
    if now < start:
        return {
            "ok": True,
            "action": "before_window_standing_preferred_active",
            "local": now.isoformat(),
            "starts": start.isoformat(),
            "preferred_daily_usd": preferred,
            "note": "Standing preferred $1.50/day auth is live; 17:00 is not a spend gate.",
        }

    day_key = now.date().isoformat()
    # After 17:00: re-assert standing preferred only — do not create a temp
    # window that reverts overnight to $0 / paid=false (that starved dual spend).
    policy = ensure_budget_policy(db, apply_temporary=False)
    policy.paid_research_enabled = True
    policy.daily_budget_usd = preferred
    policy.per_user_daily_budget_usd = preferred
    if float(policy.monthly_budget_usd or 0) + 0.001 < float(absolute_monthly_ceiling()):
        policy.monthly_budget_usd = float(absolute_monthly_ceiling())
    db.add(policy)
    db.commit()
    return {
        "ok": True,
        "action": "standing_preferred_reasserted",
        "window_day": day_key,
        "preferred_daily_usd": preferred,
        "absolute_daily_usd": float(absolute_daily_ceiling()),
        "paid_research_enabled": True,
        "note": (
            "Single auth mechanism: preferred $1.50/day + $0.50 priority to "
            "absolute $2/day; $60/month. Denver spend_date. No $0 overnight revert."
        ),
    }


def default_policy_dict() -> dict[str, Any]:
    s = get_settings()
    return {
        "paid_research_enabled": bool(s.paid_research_enabled and s.openai_enabled),
        "daily_budget_usd": float(s.research_daily_budget_usd),
        "monthly_budget_usd": float(s.research_monthly_budget_usd),
        "per_job_budget_usd": float(s.research_per_job_budget_usd),
        "per_user_daily_budget_usd": float(s.research_per_user_daily_budget_usd),
        "max_research_depth": int(s.research_max_depth),
        "default_model": s.openai_default_model,
        "capable_model": s.openai_capable_model,
        "search_context_size": s.openai_search_context_size,
    }


def ensure_budget_policy(db: Session, *, apply_temporary: bool = True) -> ResearchBudgetPolicy:
    if apply_temporary:
        try:
            enforce_temporary_daily_budget_window(db)
        except Exception:
            pass
    row = db.query(ResearchBudgetPolicy).order_by(ResearchBudgetPolicy.updated_at.desc()).first()
    d = default_policy_dict()
    if row:
        # Env kill-switch / enable can turn paid research on without wiping owner ceilings
        s = get_settings()
        dirty = False
        if s.openai_enabled and s.paid_research_enabled and not row.paid_research_enabled:
            # Standing preferred auth: do not stay disabled after a $0 5pm baseline revert.
            temp = load_temporary_daily_budget(db) or {}
            temp_active = bool(temp.get("active") and not temp.get("reverted"))
            if not temp_active:
                row.paid_research_enabled = True
                dirty = True
        # Owner standing ceilings: preferred $1.50/day operating, $60/month, $1.50/user.
        # Lift stale $1.00 policy rows up to preferred (never above absolute).
        preferred = float(preferred_daily_allocation())
        abs_month = float(absolute_monthly_ceiling())
        day_c = clamp_daily_budget_usd(max(float(row.daily_budget_usd or 0), preferred))
        month_c = clamp_monthly_budget_usd(max(float(row.monthly_budget_usd or 0), abs_month))
        user_c = clamp_daily_budget_usd(
            max(float(row.per_user_daily_budget_usd or 0), preferred)
        )
        # If a same-day temp window is active, keep the authorized bump.
        temp = load_temporary_daily_budget(db) or {}
        if temp.get("active") and not temp.get("reverted"):
            day_c = clamp_daily_budget_usd(row.daily_budget_usd)
            user_c = clamp_daily_budget_usd(row.per_user_daily_budget_usd)
            month_c = clamp_monthly_budget_usd(row.monthly_budget_usd)
        if abs(float(row.daily_budget_usd or 0) - day_c) > 0.0001:
            row.daily_budget_usd = day_c
            dirty = True
        if abs(float(row.monthly_budget_usd or 0) - month_c) > 0.0001:
            row.monthly_budget_usd = month_c
            dirty = True
        if abs(float(row.per_user_daily_budget_usd or 0) - user_c) > 0.0001:
            row.per_user_daily_budget_usd = user_c
            dirty = True
        if dirty:
            db.add(row)
            db.commit()
            db.refresh(row)
        return row
    row = ResearchBudgetPolicy(
        paid_research_enabled=d["paid_research_enabled"],
        daily_budget_usd=clamp_daily_budget_usd(d["daily_budget_usd"]),
        monthly_budget_usd=clamp_monthly_budget_usd(d["monthly_budget_usd"]),
        per_job_budget_usd=d["per_job_budget_usd"],
        per_user_daily_budget_usd=clamp_daily_budget_usd(d["per_user_daily_budget_usd"]),
        max_research_depth=d["max_research_depth"],
        default_model=d["default_model"],
        capable_model=d["capable_model"],
        search_context_size=d["search_context_size"],
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def estimate_response_cost(
    *,
    model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    web_search_calls: int = 0,
    search_content_tokens: int | None = None,
) -> Decimal:
    """Application cost estimate from token/tool usage (not an OpenAI invoice).

    Build 002O: when the API already reports input_tokens that include tool/search
    content, do NOT add another assumed 8k search-content block (prior double-count).
    """
    rates = MODEL_RATES.get(model) or MODEL_RATES["gpt-4o-mini"]
    in_rate, out_rate = rates
    sc = search_content_tokens
    if sc is None and web_search_calls > 0 and model in {"gpt-4o-mini", "gpt-4.1-mini"}:
        # Assume fixed search-content block only when measured input is too small
        # to have already included it (pre-flight reserves still pass explicit sc).
        if int(input_tokens or 0) < MINI_SEARCH_CONTENT_TOKENS:
            sc = MINI_SEARCH_CONTENT_TOKENS * web_search_calls
        else:
            sc = 0
    sc = sc or 0
    token_cost = (Decimal(input_tokens + sc) / Decimal(1_000_000)) * in_rate
    token_cost += (Decimal(output_tokens) / Decimal(1_000_000)) * out_rate
    tool_cost = Decimal(web_search_calls) * WEB_SEARCH_CALL_USD
    return (token_cost + tool_cost).quantize(Decimal("0.0001"))


def max_output_tokens_for(objective: str | None = None, *, default: int | None = None) -> int:
    """Enforceable output cap for Responses API calls (billing-spike control)."""
    if objective:
        key = str(objective).strip().lower()
        if key in MAX_OUTPUT_BY_OBJECTIVE:
            return int(MAX_OUTPUT_BY_OBJECTIVE[key])
        for prefix, tok in MAX_OUTPUT_BY_OBJECTIVE.items():
            if key.startswith(prefix):
                return int(tok)
    return int(default or DEFAULT_MAX_OUTPUT_TOKENS)


def estimate_input_tokens_from_chars(text_chars: int, *, system_chars: int = 0) -> int:
    """Overestimate input tokens so reserves stay ahead of actual billing."""
    total_chars = max(0, int(text_chars or 0)) + max(0, int(system_chars or 0))
    # +400 for message framing / tool scaffolding.
    return max(64, (total_chars + 400) // CHARS_PER_TOKEN_CONSERVATIVE)


def conservative_reserve_usd(
    *,
    model: str,
    input_chars: int = 0,
    system_chars: int = 0,
    max_output_tokens: int | None = None,
    web_search_calls: int = 0,
    n_calls: int = 1,
    objective: str | None = None,
) -> Decimal:
    """Pre-flight reserve sized to max_output_tokens + safety pad.

    Requests that cannot fit this reserve in remaining budget must stay pending
    (BudgetDenied) — never start an unmetered or under-reserved OpenAI call.
    """
    out_tok = int(
        max_output_tokens
        if max_output_tokens is not None
        else max_output_tokens_for(objective)
    )
    in_tok = estimate_input_tokens_from_chars(input_chars, system_chars=system_chars)
    calls = max(1, int(n_calls or 1))
    search_calls = max(0, int(web_search_calls or 0))
    sc = 0
    if search_calls > 0:
        sc = (
            MINI_SEARCH_CONTENT_TOKENS * search_calls
            if str(model).endswith("mini")
            else 4000 * search_calls
        )
    per = estimate_response_cost(
        model=model,
        input_tokens=in_tok,
        output_tokens=out_tok,
        web_search_calls=search_calls,
        search_content_tokens=sc,
    )
    total = (per * Decimal(calls) * RESERVE_SAFETY_MULT).quantize(Decimal("0.0001"))
    # Floor so tiny prompts still reserve a meaningful commitment.
    return max(total, Decimal("0.005"))


def estimate_reserve_for_call(*, model: str, depth: int = 1) -> Decimal:
    """Conservative pre-flight reservation before initiating a paid request.

    Assumes a moderately large prompt and full max_output_tokens so concurrent
    workers cannot under-commit relative to possible billing.
    """
    calls = max(1, min(depth, 3))
    return conservative_reserve_usd(
        model=model,
        input_chars=12_000,
        system_chars=2_000,
        max_output_tokens=DEFAULT_MAX_OUTPUT_TOKENS,
        web_search_calls=calls,
        n_calls=1,
        objective="web_search",
    )


def _period_sums(db: Session, *, user_id: uuid.UUID | None = None) -> dict[str, Decimal]:
    today = operational_spend_date()
    month_start = today.replace(day=1)
    q = db.query(ResearchSpendEvent)
    rows = q.filter(ResearchSpendEvent.created_at >= datetime.combine(month_start, datetime.min.time()).replace(tzinfo=timezone.utc)).all()
    day_total = Decimal("0")
    month_total = Decimal("0")
    user_day = Decimal("0")
    reserved_open = Decimal("0")
    for r in rows:
        amt = _d(r.estimated_cost_usd)
        if r.status == "reserved":
            reserved_open += amt
        if r.status in {"reserved", "committed"}:
            month_total += amt
            if r.spend_date == today:
                day_total += amt
                if user_id and r.user_id == user_id:
                    user_day += amt
    return {
        "day": day_total,
        "month": month_total,
        "user_day": user_day,
        "reserved": reserved_open,
    }


def normalize_spend_meta(
    meta: dict | None,
    *,
    opportunity_id: str | None = None,
    stage: str | None = None,
    provider: str | None = None,
    call_outcome: str | None = None,
    identity_key: str | None = None,
) -> dict[str, Any]:
    """Stamp attribution fields used for per-opp / stage / provider rollups."""
    out = dict(meta or {})
    oid = opportunity_id or out.get("opportunity_id") or out.get("identity_key") or identity_key
    if oid:
        out["opportunity_id"] = str(oid)
        out.setdefault("identity_key", str(oid))
    if stage or out.get("stage"):
        out["stage"] = str(stage or out.get("stage") or "")[:64]
    if provider or out.get("provider"):
        out["provider"] = str(provider or out.get("provider") or "openai")[:64]
    else:
        out.setdefault("provider", "openai")
    if call_outcome:
        out["call_outcome"] = str(call_outcome)[:32]
    return out


def record_provider_call_outcome(
    db: Session,
    *,
    provider: str,
    objective: str,
    call_outcome: str,
    opportunity_id: str | None = None,
    stage: str | None = None,
    estimated_cost_usd: float = 0.0,
    meta: dict | None = None,
) -> ResearchSpendEvent:
    """Record duplicate / failed / skipped provider calls (cost may be zero)."""
    ev = ResearchSpendEvent(
        spend_date=operational_spend_date(),
        objective=str(objective or "provider_call")[:64],
        model=str(provider or "provider")[:64],
        status="committed" if call_outcome == "ok" else "released",
        estimated_cost_usd=float(estimated_cost_usd or 0),
        meta=normalize_spend_meta(
            meta,
            opportunity_id=opportunity_id,
            stage=stage,
            provider=provider,
            call_outcome=call_outcome,
        ),
    )
    db.add(ev)
    db.commit()
    db.refresh(ev)
    return ev


def _meta_get(row: ResearchSpendEvent, key: str) -> str:
    meta = row.meta if isinstance(row.meta, dict) else {}
    return str(meta.get(key) or "").strip()


def opportunity_cost_rollup(
    db: Session,
    opportunity_id: str,
    *,
    since: date | None = None,
) -> dict[str, Any]:
    """Sum committed spend for one opportunity, by stage and provider."""
    q = db.query(ResearchSpendEvent).filter(ResearchSpendEvent.status == "committed")
    if since is not None:
        q = q.filter(ResearchSpendEvent.spend_date >= since)
    by_stage: dict[str, float] = {}
    by_provider: dict[str, float] = {}
    total = 0.0
    events = 0
    rejected_spend = 0.0
    for row in q.all():
        meta = row.meta if isinstance(row.meta, dict) else {}
        oid = str(meta.get("opportunity_id") or meta.get("identity_key") or "")
        if oid != str(opportunity_id):
            continue
        amt = float(row.estimated_cost_usd or 0)
        total += amt
        events += 1
        stage = str(meta.get("stage") or row.objective or "unknown")[:64]
        provider = str(meta.get("provider") or "openai")[:64]
        by_stage[stage] = by_stage.get(stage, 0.0) + amt
        by_provider[provider] = by_provider.get(provider, 0.0) + amt
        if meta.get("opportunity_later_rejected") or meta.get("rejected_after_spend"):
            rejected_spend += amt
    return {
        "opportunity_id": str(opportunity_id),
        "total_usd": round(total, 6),
        "events": events,
        "by_stage": by_stage,
        "by_provider": by_provider,
        "rejected_after_spend_usd": round(rejected_spend, 6),
        "cost_basis": "application_estimate_not_invoice",
    }


def attribution_snapshot(db: Session, *, days: int = 30) -> dict[str, Any]:
    """Owner-facing rollup: spend by stage/provider and top opportunities."""
    from datetime import timedelta

    since = operational_spend_date() - timedelta(days=max(1, int(days)))
    q = (
        db.query(ResearchSpendEvent)
        .filter(ResearchSpendEvent.status == "committed")
        .filter(ResearchSpendEvent.spend_date >= since)
    )
    by_stage: dict[str, float] = {}
    by_provider: dict[str, float] = {}
    by_opp: dict[str, float] = {}
    outcomes: dict[str, int] = {}
    total = 0.0
    for row in q.all():
        meta = row.meta if isinstance(row.meta, dict) else {}
        amt = float(row.estimated_cost_usd or 0)
        total += amt
        stage = str(meta.get("stage") or row.objective or "unknown")[:64]
        provider = str(meta.get("provider") or "openai")[:64]
        by_stage[stage] = by_stage.get(stage, 0.0) + amt
        by_provider[provider] = by_provider.get(provider, 0.0) + amt
        oid = str(meta.get("opportunity_id") or meta.get("identity_key") or "")
        if oid:
            by_opp[oid] = by_opp.get(oid, 0.0) + amt
        outcome = str(meta.get("call_outcome") or "ok")[:32]
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    top = sorted(by_opp.items(), key=lambda kv: kv[1], reverse=True)[:20]
    settings = get_settings()
    return {
        "since": since.isoformat(),
        "total_usd": round(total, 6),
        "by_stage": {k: round(v, 6) for k, v in sorted(by_stage.items(), key=lambda kv: -kv[1])[:30]},
        "by_provider": {k: round(v, 6) for k, v in sorted(by_provider.items(), key=lambda kv: -kv[1])},
        "call_outcomes": outcomes,
        "top_opportunities": [{"opportunity_id": k, "usd": round(v, 6)} for k, v in top],
        "live_daily_budget_usd": float(settings.research_daily_budget_usd),
        "planning_daily_usd": float(getattr(settings, "planning_openai_daily_usd", 3.0) or 3.0),
        "planning_monthly_hard_ceiling_usd": float(
            getattr(settings, "planning_openai_monthly_hard_ceiling_usd", 100.0) or 100.0
        ),
        "planning_note": "Planning ceilings are not live until owner approves a raise.",
        "cost_basis": "application_estimate_not_invoice",
    }


def spending_snapshot(db: Session, *, user_id: uuid.UUID | None = None) -> dict[str, Any]:
    policy = ensure_budget_policy(db)
    sums = _period_sums(db, user_id=user_id)
    abs_day = absolute_daily_ceiling()
    abs_month = absolute_monthly_ceiling()
    preferred = preferred_daily_allocation()
    daily = min(_d(policy.daily_budget_usd), abs_day)
    monthly = min(_d(policy.monthly_budget_usd), abs_month)
    reserved_outstanding = _d(sums.get("reserved") or 0)
    temp = load_temporary_daily_budget(db) or {}
    temp_active = bool(temp.get("active") and not temp.get("reverted"))
    settings = get_settings()
    operating_remaining = max(Decimal("0"), preferred - sums["day"])
    absolute_remaining = max(Decimal("0"), abs_day - sums["day"])
    priority_remaining = max(Decimal("0"), absolute_remaining - operating_remaining)
    return {
        "paid_research_enabled": bool(policy.paid_research_enabled),
        "daily_budget_usd": float(daily),
        "monthly_budget_usd": float(monthly),
        "preferred_daily_usd": float(preferred),
        "absolute_daily_usd": float(abs_day),
        "absolute_monthly_usd": float(abs_month),
        "priority_reserve_usd": float(PRIORITY_RESERVE_USD),
        "per_job_budget_usd": float(policy.per_job_budget_usd),
        "per_user_daily_budget_usd": float(
            min(_d(policy.per_user_daily_budget_usd), abs_day)
        ),
        "max_research_depth": int(policy.max_research_depth or 2),
        "default_model": policy.default_model,
        "capable_model": policy.capable_model,
        "search_context_size": policy.search_context_size,
        "today_spent_usd": float(sums["day"]),
        "month_spent_usd": float(sums["month"]),
        "committed_or_reserved_today_usd": float(sums["day"]),
        "outstanding_reservations_usd": float(reserved_outstanding),
        "today_remaining_usd": float(max(Decimal("0"), daily - sums["day"])),
        "operating_remaining_usd": float(operating_remaining),
        "priority_remaining_usd": float(priority_remaining),
        "absolute_daily_remaining_usd": float(absolute_remaining),
        "month_remaining_usd": float(max(Decimal("0"), monthly - sums["month"])),
        "temporary_daily_budget_active": temp_active,
        "temporary_daily_budget_until": temp.get("until_local") if temp_active else None,
        "planning_openai_daily_usd": float(
            getattr(settings, "planning_openai_daily_usd", 1.5) or 1.5
        ),
        "planning_openai_monthly_hard_ceiling_usd": float(abs_month),
        "planning_note": (
            "Standing auth: preferred $1.50/day + $0.50 priority to absolute $2/day; "
            "$60/month. Spend day = America/Denver."
        ),
        "cost_basis": "application_estimate_not_invoice",
        "spend_day_tz": "America/Denver",
        "operational_spend_date": operational_spend_date().isoformat(),
        "note": (
            "Estimated costs enforce budgets; OpenAI invoices may differ. "
            "External billing can exceed internal estimates if usage tokens "
            "exceed reserved estimates before commit — fail-closed on reserve."
        ),
    }


class BudgetDenied(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def reserve_budget(
    db: Session,
    *,
    user_id: uuid.UUID | None,
    objective: str,
    model: str,
    estimated_usd: Decimal,
    research_run_id: uuid.UUID | None = None,
    job_spent_usd: Decimal = Decimal("0"),
    meta: dict | None = None,
) -> ResearchSpendEvent:
    """Atomically reserve estimated spend or raise BudgetDenied."""
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        with _lock:
            return _reserve_budget_locked(
                db, user_id=user_id, objective=objective, model=model,
                estimated_usd=estimated_usd, research_run_id=research_run_id,
                job_spent_usd=job_spent_usd, meta=meta,
            )
    from sqlalchemy import text

    # The OpenAI lane runs in its own process; _lock only covers this one.
    # Held on a dedicated connection so a deny or caller txn never leaks it.
    engine = getattr(bind, "engine", bind)
    with _lock, engine.connect() as lk:
        lk.execute(text("select pg_advisory_lock(733001)"))
        try:
            return _reserve_budget_locked(
                db, user_id=user_id, objective=objective, model=model,
                estimated_usd=estimated_usd, research_run_id=research_run_id,
                job_spent_usd=job_spent_usd, meta=meta,
            )
        finally:
            lk.execute(text("select pg_advisory_unlock(733001)"))
            lk.commit()


def _reserve_budget_locked(
    db: Session,
    *,
    user_id: uuid.UUID | None,
    objective: str,
    model: str,
    estimated_usd: Decimal,
    research_run_id: uuid.UUID | None,
    job_spent_usd: Decimal,
    meta: dict | None,
) -> ResearchSpendEvent:
    policy = ensure_budget_policy(db)
    if not policy.paid_research_enabled:
        raise BudgetDenied("Paid OpenAI research is disabled by owner policy.")
    settings = get_settings()
    if not (settings.openai_enabled and settings.openai_api_key):
        raise BudgetDenied("OpenAI is not configured or enabled.")
    est = _d(estimated_usd)
    if est <= 0:
        est = estimate_reserve_for_call(model=model)
    sums = _period_sums(db, user_id=user_id)
    abs_day = absolute_daily_ceiling()
    abs_month = absolute_monthly_ceiling()
    preferred = preferred_daily_allocation()
    # Policy ceilings cannot exceed absolute hard caps.
    policy_day = min(_d(policy.daily_budget_usd), abs_day)
    policy_month = min(_d(policy.monthly_budget_usd), abs_month)
    policy_user = min(_d(policy.per_user_daily_budget_usd), abs_day)
    priority = _is_priority_spend(meta, objective)
    # Normal work stops at preferred ($1.50); priority stages may use up to absolute ($2).
    operating_day = abs_day if priority else min(policy_day, preferred)
    if sums["month"] + est > policy_month:
        raise BudgetDenied(
            f"Monthly research budget exhausted "
            f"(absolute ceiling ${float(abs_month):.2f})."
        )
    if sums["day"] + est > abs_day:
        raise BudgetDenied(
            f"Absolute daily research budget exhausted (${float(abs_day):.2f})."
        )
    if sums["day"] + est > operating_day:
        band = "priority" if priority else "preferred_operating"
        raise BudgetDenied(
            f"Daily research budget exhausted ({band} "
            f"${float(operating_day):.2f}; absolute ${float(abs_day):.2f})."
        )
    if user_id and sums["user_day"] + est > policy_user:
        raise BudgetDenied("Per-user daily research budget exhausted.")
    if job_spent_usd + est > _d(policy.per_job_budget_usd):
        raise BudgetDenied("Per-job research budget exhausted.")
    ev = ResearchSpendEvent(
        user_id=user_id,
        research_run_id=research_run_id,
        objective=objective,
        model=model,
        status="reserved",
        estimated_cost_usd=float(est),
        spend_date=operational_spend_date(),
        meta=normalize_spend_meta(
            {
                **(meta or {}),
                "priority": priority,
                "operating_day_ceiling_usd": float(operating_day),
                "absolute_day_ceiling_usd": float(abs_day),
                "absolute_month_ceiling_usd": float(abs_month),
                "spend_day_tz": "America/Denver",
            },
            stage=str((meta or {}).get("stage") or objective or "")[:64],
            provider=str((meta or {}).get("provider") or "openai"),
            identity_key=str((meta or {}).get("identity_key") or "") or None,
        ),
    )
    db.add(ev)
    db.commit()
    db.refresh(ev)
    return ev


def commit_spend(
    db: Session,
    reservation: ResearchSpendEvent,
    *,
    actual_estimated_usd: Decimal,
    input_tokens: int = 0,
    output_tokens: int = 0,
    web_search_calls: int = 0,
    response_id: str | None = None,
    meta: dict | None = None,
) -> ResearchSpendEvent:
    with _lock:
        reservation.status = "committed"
        reservation.estimated_cost_usd = float(actual_estimated_usd)
        reservation.input_tokens = int(input_tokens or 0)
        reservation.output_tokens = int(output_tokens or 0)
        reservation.web_search_calls = int(web_search_calls or 0)
        reservation.response_id = response_id
        reservation.meta = normalize_spend_meta(
            {**(reservation.meta or {}), **(meta or {}), "cost_basis": "application_estimate_not_invoice"},
            call_outcome="ok",
            stage=str((meta or {}).get("stage") or reservation.objective or "")[:64],
            provider=str((meta or {}).get("provider") or "openai"),
        )
        db.add(reservation)
        db.commit()
        db.refresh(reservation)
        return reservation


def release_reservation(db: Session, reservation: ResearchSpendEvent, *, reason: str = "") -> None:
    with _lock:
        reservation.status = "released"
        reservation.meta = {**(reservation.meta or {}), "release_reason": reason}
        db.add(reservation)
        db.commit()


def update_owner_policy(
    db: Session,
    *,
    actor_id: uuid.UUID,
    **fields: Any,
) -> ResearchBudgetPolicy:
    policy = ensure_budget_policy(db)
    allowed = {
        "paid_research_enabled",
        "daily_budget_usd",
        "monthly_budget_usd",
        "per_job_budget_usd",
        "per_user_daily_budget_usd",
        "max_research_depth",
        "default_model",
        "capable_model",
        "search_context_size",
    }
    for k, v in fields.items():
        if k not in allowed or v is None:
            continue
        if k == "daily_budget_usd":
            v = clamp_daily_budget_usd(v)
        elif k == "monthly_budget_usd":
            v = clamp_monthly_budget_usd(v)
        elif k == "per_user_daily_budget_usd":
            v = clamp_daily_budget_usd(v)
        setattr(policy, k, v)
    # Always re-clamp persisted ceilings against absolute hard caps.
    policy.daily_budget_usd = clamp_daily_budget_usd(policy.daily_budget_usd)
    policy.monthly_budget_usd = clamp_monthly_budget_usd(policy.monthly_budget_usd)
    policy.per_user_daily_budget_usd = clamp_daily_budget_usd(
        policy.per_user_daily_budget_usd
    )
    policy.updated_by = actor_id
    policy.updated_at = datetime.now(timezone.utc)
    db.add(policy)
    db.commit()
    db.refresh(policy)
    # Keep canonical company policy file in sync for OpenAI ceilings.
    try:
        from m3.policy.owner_settings import save_owner_settings

        sync: dict[str, Any] = {}
        if "daily_budget_usd" in fields and fields["daily_budget_usd"] is not None:
            sync["openai_daily_budget_usd"] = float(policy.daily_budget_usd)
        if "per_job_budget_usd" in fields and fields["per_job_budget_usd"] is not None:
            sync["openai_per_job_budget_usd"] = float(fields["per_job_budget_usd"])
        # paid_research_enabled gates OpenAI analysis spend — NOT paid web_search.
        # Web search remains a separate owner authorization flag.
        if sync:
            save_owner_settings(
                sync,
                actor_id=str(actor_id),
                actor_label="research_budget_policy_sync",
            )
    except Exception:
        pass
    return policy
