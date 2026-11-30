"""M3 company financial profile — DB authoritative, env as temporary fallback.

Unknown stays unknown. Never infer revenue from bids, expected awards, or financing proceeds.
Months in business are derived from formation_date only.
"""

from __future__ import annotations

import os
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from m3.models import CompanyFinancialProfile, User


def months_since(formation: date | None, *, as_of: date | None = None) -> int | None:
    if formation is None:
        return None
    today = as_of or date.today()
    if formation > today:
        return 0
    return (today.year - formation.year) * 12 + (today.month - formation.month)


def _env_int(name: str) -> int | None:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    try:
        return int(float(raw))
    except ValueError:
        return None


def _env_float(name: str) -> float | None:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _env_date(name: str) -> date | None:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _yn_env(name: str) -> str:
    v = (os.getenv(name) or "unknown").strip().lower()
    return v if v in {"yes", "no", "unknown"} else "unknown"


def get_active_profile(db: Session) -> CompanyFinancialProfile | None:
    return (
        db.query(CompanyFinancialProfile)
        .filter(CompanyFinancialProfile.is_active.is_(True))
        .order_by(CompanyFinancialProfile.updated_at.desc())
        .first()
    )


def ensure_profile(db: Session) -> CompanyFinancialProfile:
    row = get_active_profile(db)
    if row:
        return row
    row = CompanyFinancialProfile(
        legal_name="M3 Supply LLC",
        state="NE",
        formation_date=_env_date("M3_FORMATION_DATE"),
        trailing_12_month_revenue=_env_float("M3_ANNUAL_REVENUE"),
        calendar_year_revenue=None,
        calendar_year=None,
        revenue_notes=(
            "New Nebraska product-resale LLC. Seeded from env fallback if present; "
            "owner should confirm actual completed revenue (not projections)."
        ),
        is_active=True,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def profile_snapshot(row: CompanyFinancialProfile | None) -> dict[str, Any]:
    """Serialize for UI / eligibility. Missing values stay None (UNKNOWN)."""
    if not row:
        return _env_fallback_snapshot()
    months = months_since(row.formation_date)
    trailing = row.trailing_12_month_revenue
    return {
        "id": str(row.id),
        "legal_name": row.legal_name or "M3 Supply LLC",
        "state": row.state or "NE",
        "formation_date": row.formation_date.isoformat() if row.formation_date else None,
        "months_in_business": months,
        "months_in_business_display": str(months) if months is not None else "UNKNOWN",
        # Lender eligibility uses trailing-12 actual revenue only
        "annual_revenue": trailing,
        "trailing_12_month_revenue": trailing,
        "trailing_12_month_revenue_display": (
            f"${trailing:,.0f}" if trailing is not None else "UNKNOWN"
        ),
        "calendar_year_revenue": row.calendar_year_revenue,
        "calendar_year": row.calendar_year,
        "calendar_year_revenue_display": (
            f"${row.calendar_year_revenue:,.0f}"
            if row.calendar_year_revenue is not None
            else "UNKNOWN"
        ),
        "revenue_notes": row.revenue_notes,
        "has_operating_revenue": (
            "yes"
            if trailing is not None and trailing > 0
            else ("no" if trailing == 0 else "unknown")
        ),
        "source": "database",
        "owner_cash_available_for_deals": "no",
        "owner_personal_guarantee_allowed": "no",
        "owner_personal_credit_allowed": "no",
        "notes": row.revenue_notes
        or (
            "Official company financial profile. Revenue must reflect actual completed "
            "business revenue — never projected awards or financing proceeds."
        ),
    }


def _env_fallback_snapshot() -> dict[str, Any]:
    formation = _env_date("M3_FORMATION_DATE")
    months = months_since(formation)
    if months is None:
        months = _env_int("M3_MONTHS_IN_BUSINESS")
    trailing = _env_float("M3_ANNUAL_REVENUE")
    return {
        "id": None,
        "legal_name": "M3 Supply LLC",
        "state": "NE",
        "formation_date": formation.isoformat() if formation else None,
        "months_in_business": months,
        "months_in_business_display": str(months) if months is not None else "UNKNOWN",
        "annual_revenue": trailing,
        "trailing_12_month_revenue": trailing,
        "trailing_12_month_revenue_display": (
            f"${trailing:,.0f}" if trailing is not None else "UNKNOWN"
        ),
        "calendar_year_revenue": None,
        "calendar_year": None,
        "calendar_year_revenue_display": "UNKNOWN",
        "revenue_notes": None,
        "has_operating_revenue": _yn_env("M3_HAS_OPERATING_REVENUE"),
        "source": "env_fallback",
        "owner_cash_available_for_deals": "no",
        "owner_personal_guarantee_allowed": "no",
        "owner_personal_credit_allowed": "no",
        "notes": (
            "Temporary env fallback — create/edit Owner Business Profile in Ops for "
            "authoritative values. Missing values remain UNKNOWN."
        ),
    }


def m3_profile(db: Session | None = None) -> dict[str, Any]:
    """Company facts for eligibility. Prefer DB; env only when no profile row."""
    if db is not None:
        row = get_active_profile(db)
        if row:
            return profile_snapshot(row)
        # Soft-create so financing always has a place to write later
        try:
            return profile_snapshot(ensure_profile(db))
        except Exception:
            return _env_fallback_snapshot()
    return _env_fallback_snapshot()


def update_profile(
    db: Session,
    *,
    actor: User,
    formation_date: date | None,
    trailing_12_month_revenue: float | None,
    calendar_year_revenue: float | None,
    calendar_year: int | None,
    revenue_notes: str | None,
    legal_name: str | None = None,
    state: str | None = None,
) -> CompanyFinancialProfile:
    from m3.audit import record_audit

    row = ensure_profile(db)
    before = {
        "formation_date": row.formation_date.isoformat() if row.formation_date else None,
        "trailing_12_month_revenue": row.trailing_12_month_revenue,
        "calendar_year_revenue": row.calendar_year_revenue,
        "calendar_year": row.calendar_year,
        "revenue_notes": row.revenue_notes,
        "legal_name": row.legal_name,
        "state": row.state,
    }
    if legal_name is not None:
        row.legal_name = legal_name.strip() or row.legal_name
    if state is not None:
        row.state = state.strip()[:8] or row.state
    row.formation_date = formation_date
    row.trailing_12_month_revenue = trailing_12_month_revenue
    row.calendar_year_revenue = calendar_year_revenue
    row.calendar_year = calendar_year
    row.revenue_notes = (revenue_notes or "").strip() or None
    row.updated_by = actor.id
    db.add(row)
    after = {
        "formation_date": row.formation_date.isoformat() if row.formation_date else None,
        "trailing_12_month_revenue": row.trailing_12_month_revenue,
        "calendar_year_revenue": row.calendar_year_revenue,
        "calendar_year": row.calendar_year,
        "revenue_notes": row.revenue_notes,
        "legal_name": row.legal_name,
        "state": row.state,
        "months_in_business": months_since(row.formation_date),
    }
    record_audit(
        db,
        action="company_finance.update",
        entity_type="company_financial_profile",
        entity_id=str(row.id),
        actor_user_id=actor.id,
        actor_label=actor.email,
        before=before,
        after=after,
        origin="manual",
        meta={"note": "Official financial data — owner edit only"},
    )
    db.commit()
    db.refresh(row)
    return row


def recent_finance_audits(db: Session, *, limit: int = 20) -> list:
    from m3.models import AuditEvent

    return (
        db.query(AuditEvent)
        .filter(AuditEvent.entity_type == "company_financial_profile")
        .order_by(AuditEvent.at.desc())
        .limit(limit)
        .all()
    )
