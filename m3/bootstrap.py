"""DB init, owner bootstrap, source seeds."""

from __future__ import annotations

from sqlalchemy import text

from m3.config import get_settings
from m3.db import Base, SessionLocal, get_engine
from m3.research.engine import ensure_source_registry
from m3.services import create_user, find_user_by_email


_SCHEMA_LOCK_KEY = 87231401  # arbitrary stable advisory lock for additive migrations


def _column_exists(conn, table: str, column: str) -> bool:
    row = conn.execute(
        text(
            """
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = :table
              AND column_name = :column
            LIMIT 1
            """
        ),
        {"table": table, "column": column},
    ).fetchone()
    return row is not None


def _ensure_columns(engine) -> None:
    """Additive migrations without wiping data.

    Uses a Postgres advisory lock so concurrent app boots / `railway run`
    scripts cannot stack ALTER TABLE locks and freeze the UI (seen as
    multi-minute waits on SELECT users / login).
    """
    # (table, column, alter sql) — skip ALTER when column already present.
    column_alters: list[tuple[str, str, str]] = [
        ("users", "is_primary_owner", "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_primary_owner BOOLEAN DEFAULT FALSE"),
        ("users", "session_version", "ALTER TABLE users ADD COLUMN IF NOT EXISTS session_version INTEGER DEFAULT 1"),
        ("users", "team_status", "ALTER TABLE users ADD COLUMN IF NOT EXISTS team_status VARCHAR(32) DEFAULT 'active'"),
        ("users", "pending_email", "ALTER TABLE users ADD COLUMN IF NOT EXISTS pending_email VARCHAR(255)"),
        ("user_invitations", "invited_name", "ALTER TABLE user_invitations ADD COLUMN IF NOT EXISTS invited_name VARCHAR(255)"),
        ("user_invitations", "purpose", "ALTER TABLE user_invitations ADD COLUMN IF NOT EXISTS purpose VARCHAR(32) DEFAULT 'new_user'"),
        ("user_invitations", "target_user_id", "ALTER TABLE user_invitations ADD COLUMN IF NOT EXISTS target_user_id UUID"),
        ("research_runs", "result_snapshot", "ALTER TABLE research_runs ADD COLUMN IF NOT EXISTS result_snapshot JSONB DEFAULT '[]'::jsonb"),
        ("opportunities", "requirement_class", "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS requirement_class VARCHAR(64)"),
        ("opportunities", "quantity", "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS quantity VARCHAR(128)"),
        ("opportunities", "data_origin", "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS data_origin VARCHAR(64) DEFAULT 'operator'"),
        ("opportunities", "display_title", "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS display_title VARCHAR(512)"),
        ("suppliers", "business_address", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS business_address TEXT"),
        ("suppliers", "address_type", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS address_type VARCHAR(64)"),
        ("suppliers", "general_phone", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS general_phone VARCHAR(64)"),
        ("suppliers", "general_email", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS general_email VARCHAR(255)"),
        ("suppliers", "data_origin", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS data_origin VARCHAR(64) DEFAULT 'operator'"),
        ("suppliers", "record_status", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS record_status VARCHAR(32) DEFAULT 'active'"),
        ("suppliers", "catalog_url", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS catalog_url VARCHAR(2048)"),
        ("suppliers", "catalog_login_required", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS catalog_login_required BOOLEAN DEFAULT FALSE"),
        ("suppliers", "catalog_username", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS catalog_username VARCHAR(255)"),
        ("suppliers", "catalog_password", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS catalog_password TEXT"),
        ("suppliers", "api_enabled", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS api_enabled BOOLEAN DEFAULT FALSE"),
        ("suppliers", "api_key", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS api_key TEXT"),
        ("suppliers", "api_secret", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS api_secret TEXT"),
        ("suppliers", "api_base_url", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS api_base_url VARCHAR(2048)"),
        ("suppliers", "api_account_id", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS api_account_id VARCHAR(255)"),
        ("suppliers", "api_notes", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS api_notes TEXT"),
        ("suppliers", "api_configured_at", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS api_configured_at TIMESTAMPTZ"),
        ("suppliers", "api_last_check", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS api_last_check JSONB"),
        ("suppliers", "internal_notes", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS internal_notes TEXT"),
        ("suppliers", "net30_available", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS net30_available VARCHAR(32) DEFAULT 'unknown'"),
        ("suppliers", "net45_available", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS net45_available VARCHAR(32) DEFAULT 'unknown'"),
        ("suppliers", "net60_available", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS net60_available VARCHAR(32) DEFAULT 'unknown'"),
        ("suppliers", "willing_to_reconsider", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS willing_to_reconsider VARCHAR(32) DEFAULT 'unknown'"),
        ("suppliers", "denial_reason", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS denial_reason TEXT"),
        ("suppliers", "gov_reseller_pricing", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS gov_reseller_pricing VARCHAR(32) DEFAULT 'unknown'"),
        ("suppliers", "blind_shipping", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS blind_shipping VARCHAR(32) DEFAULT 'unknown'"),
        ("suppliers", "freight_arrangements", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS freight_arrangements TEXT"),
        ("suppliers", "lead_time_notes", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS lead_time_notes TEXT"),
        ("suppliers", "return_policy", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS return_policy TEXT"),
        ("suppliers", "restocking_fees", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS restocking_fees TEXT"),
        ("suppliers", "gpc_accepted", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS gpc_accepted VARCHAR(32) DEFAULT 'unknown'"),
        ("suppliers", "terms_last_verified_on", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS terms_last_verified_on DATE"),
        ("suppliers", "docs_checklist", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS docs_checklist JSONB DEFAULT '{}'::jsonb"),
        ("supplier_contacts", "preferred_method", "ALTER TABLE supplier_contacts ADD COLUMN IF NOT EXISTS preferred_method VARCHAR(32)"),
        ("supplier_contacts", "notes", "ALTER TABLE supplier_contacts ADD COLUMN IF NOT EXISTS notes TEXT"),
        ("supplier_contacts", "created_at", "ALTER TABLE supplier_contacts ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()"),
        ("supplier_contacts", "updated_at", "ALTER TABLE supplier_contacts ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT NOW()"),
        ("tasks", "category", "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS category VARCHAR(64)"),
        ("tasks", "supplier_id", "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS supplier_id UUID"),
        ("tasks", "contact_id", "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS contact_id UUID"),
        ("tasks", "completed_at", "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ"),
        ("tasks", "completed_by", "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS completed_by UUID"),
        ("suppliers", "trading_name", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS trading_name VARCHAR(255)"),
        ("suppliers", "organization_kind", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS organization_kind VARCHAR(32) DEFAULT 'supplier'"),
        ("suppliers", "company_description", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS company_description TEXT"),
        ("suppliers", "accepts_lender_direct_pay", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS accepts_lender_direct_pay VARCHAR(32) DEFAULT 'unknown'"),
        ("suppliers", "accepts_factoring_remit", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS accepts_factoring_remit VARCHAR(32) DEFAULT 'unknown'"),
        ("suppliers", "accepts_loc_or_assurance", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS accepts_loc_or_assurance VARCHAR(32) DEFAULT 'unknown'"),
        ("suppliers", "ship_after_lender_pay", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS ship_after_lender_pay VARCHAR(32) DEFAULT 'unknown'"),
        ("suppliers", "deposit_required", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS deposit_required VARCHAR(32) DEFAULT 'unknown'"),
        ("suppliers", "deposit_percentage", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS deposit_percentage VARCHAR(64)"),
        ("suppliers", "fulfillment_profile", "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS fulfillment_profile JSONB DEFAULT '{}'::jsonb"),
        ("supplier_activities", "subject", "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS subject VARCHAR(512)"),
        ("supplier_activities", "verification_status", "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS verification_status VARCHAR(64) DEFAULT 'unverified'"),
        ("supplier_activities", "pinned", "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS pinned BOOLEAN DEFAULT FALSE"),
        ("supplier_activities", "financing_program_id", "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS financing_program_id UUID"),
        ("supplier_activities", "opportunity_id", "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS opportunity_id UUID"),
        ("supplier_activities", "follow_up_on", "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS follow_up_on DATE"),
        ("supplier_activities", "updated_by", "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS updated_by UUID"),
        ("supplier_activities", "updated_at", "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT NOW()"),
        ("research_runs", "progress", "ALTER TABLE research_runs ADD COLUMN IF NOT EXISTS progress JSONB DEFAULT '{}'::jsonb"),
        ("research_runs", "estimated_cost_usd", "ALTER TABLE research_runs ADD COLUMN IF NOT EXISTS estimated_cost_usd DOUBLE PRECISION DEFAULT 0"),
        ("research_runs", "cancel_requested", "ALTER TABLE research_runs ADD COLUMN IF NOT EXISTS cancel_requested BOOLEAN DEFAULT FALSE"),
        ("research_runs", "parent_run_id", "ALTER TABLE research_runs ADD COLUMN IF NOT EXISTS parent_run_id UUID"),
        ("company_financial_profiles", "cage_code", "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS cage_code VARCHAR(16)"),
        ("company_financial_profiles", "uei", "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS uei VARCHAR(32)"),
        ("company_financial_profiles", "sam_registration_status", "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS sam_registration_status VARCHAR(64)"),
        ("company_financial_profiles", "sam_expiration_date", "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS sam_expiration_date DATE"),
        ("company_financial_profiles", "naics_codes", "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS naics_codes JSONB DEFAULT '[]'::jsonb"),
        ("company_financial_profiles", "dibbs_registration_status", "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS dibbs_registration_status VARCHAR(64)"),
        ("company_financial_profiles", "piee_registration_status", "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS piee_registration_status VARCHAR(64)"),
        ("opportunities", "readiness_stage", "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS readiness_stage VARCHAR(64)"),
        ("opportunities", "readiness_updated_at", "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS readiness_updated_at TIMESTAMPTZ"),
        ("opportunities", "readiness_blockers", "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS readiness_blockers JSONB DEFAULT '{}'::jsonb"),
        ("opportunities", "committed_award_value", "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS committed_award_value DOUBLE PRECISION"),
        ("opportunities", "proposed_bid_value", "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS proposed_bid_value DOUBLE PRECISION"),
        ("opportunities", "financing_lane_id", "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS financing_lane_id VARCHAR(64)"),
        ("opportunities", "financing_checkpoint_status", "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS financing_checkpoint_status VARCHAR(64)"),
    ]
    other_stmts = [
        "ALTER TABLE solicitation_packages ALTER COLUMN solicitation_number TYPE VARCHAR(255)",
    ]
    with engine.begin() as conn:
        # Non-blocking try first: if another migrator is mid-flight, skip.
        got = conn.execute(
            text("SELECT pg_try_advisory_lock(:k)"),
            {"k": _SCHEMA_LOCK_KEY},
        ).scalar()
        if not got:
            print("ensure_columns skipped — another migrator holds the advisory lock", flush=True)
            return
        try:
            for table, column, sql in column_alters:
                try:
                    if _column_exists(conn, table, column):
                        continue
                    conn.execute(text(sql))
                except Exception:
                    pass
            for s in other_stmts:
                try:
                    conn.execute(text(s))
                except Exception:
                    pass
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _SCHEMA_LOCK_KEY})


def _seed_supplier_categories(db) -> None:
    from m3.ops.constants import DEFAULT_SUPPLIER_CATEGORIES
    from m3.models import SupplierCategory

    existing = {c.slug for c in db.query(SupplierCategory).all()}
    for i, (name, slug) in enumerate(DEFAULT_SUPPLIER_CATEGORIES):
        if slug in existing:
            continue
        db.add(SupplierCategory(name=name, slug=slug, sort_order=(i + 1) * 10, is_active=True))
    db.commit()


def _backfill_opportunity_titles(db) -> None:
    """One-time soft backfill for display titles + service classification (no deletes)."""
    from m3.models import Opportunity
    from m3.research.classify import classify_requirement
    from m3.web.titles import build_display_title

    rows = db.query(Opportunity).filter(
        (Opportunity.display_title.is_(None)) | (Opportunity.display_title == "")
    ).limit(500).all()
    changed = 0
    for o in rows:
        titles = build_display_title(
            official_title=o.title,
            buyer_name=o.buyer_name,
            solicitation_number=o.solicitation_number,
        )
        o.display_title = titles["display_title"]
        if not o.requirement_class or o.requirement_class == "unknown_mixed":
            clf = classify_requirement(o.title or "", category_raw=o.product_category, procurement_type=o.procurement_type)
            o.requirement_class = clf["requirement_class"]
        db.add(o)
        changed += 1
    if changed:
        db.commit()


def init_database() -> None:
    # Register all models on Base.metadata before create_all (incl. Sam ops tables).
    import m3.models  # noqa: F401

    engine = get_engine()
    Base.metadata.create_all(bind=engine)
    _ensure_columns(engine)
    db = SessionLocal()
    try:
        ensure_source_registry(db)
        settings = get_settings()
        boot = settings.owner_bootstrap()
        if boot:
            email, password, name = boot
            existing = find_user_by_email(db, email)
            if not existing:
                owner = create_user(db, email=email, full_name=name, password=password, role="owner", actor=None)
                owner.is_primary_owner = True
                db.add(owner)
                db.commit()
            else:
                # Reconcile primary-owner flag for the bootstrap account only
                if not existing.is_primary_owner:
                    existing.is_primary_owner = True
                    existing.role = "owner"
                    db.add(existing)
                    db.commit()
        # Soft title backfill is intentionally NOT on the startup path — it
        # scans the whole opportunity pool and previously hung Railway boots
        # long enough to fail healthchecks / leave schedulers unstarted.
        try:
            _seed_supplier_categories(db)
        except Exception:
            pass
        # No starter financing companies are seeded: Sam creates financing
        # providers from the template and only real, noted records are kept.
        try:
            from m3.ops.company_profile import ensure_profile

            ensure_profile(db)
        except Exception:
            pass
    finally:
        db.close()