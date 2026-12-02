"""DB init, owner bootstrap, source seeds."""

from __future__ import annotations

from sqlalchemy import text

from m3.config import get_settings
from m3.db import Base, SessionLocal, get_engine
from m3.research.engine import ensure_source_registry
from m3.services import create_user, find_user_by_email


def _ensure_columns(engine) -> None:
    """Additive migrations for Build 001A/001B without wiping data."""
    stmts = [
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_primary_owner BOOLEAN DEFAULT FALSE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS session_version INTEGER DEFAULT 1",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS team_status VARCHAR(32) DEFAULT 'active'",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS pending_email VARCHAR(255)",
        "ALTER TABLE user_invitations ADD COLUMN IF NOT EXISTS invited_name VARCHAR(255)",
        "ALTER TABLE user_invitations ADD COLUMN IF NOT EXISTS purpose VARCHAR(32) DEFAULT 'new_user'",
        "ALTER TABLE user_invitations ADD COLUMN IF NOT EXISTS target_user_id UUID",
        "ALTER TABLE research_runs ADD COLUMN IF NOT EXISTS result_snapshot JSONB DEFAULT '[]'::jsonb",
        "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS requirement_class VARCHAR(64)",
        "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS quantity VARCHAR(128)",
        "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS data_origin VARCHAR(64) DEFAULT 'operator'",
        "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS display_title VARCHAR(512)",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS business_address TEXT",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS address_type VARCHAR(64)",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS general_phone VARCHAR(64)",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS general_email VARCHAR(255)",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS data_origin VARCHAR(64) DEFAULT 'operator'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS record_status VARCHAR(32) DEFAULT 'active'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS internal_notes TEXT",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS net30_available VARCHAR(32) DEFAULT 'unknown'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS net45_available VARCHAR(32) DEFAULT 'unknown'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS net60_available VARCHAR(32) DEFAULT 'unknown'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS willing_to_reconsider VARCHAR(32) DEFAULT 'unknown'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS denial_reason TEXT",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS gov_reseller_pricing VARCHAR(32) DEFAULT 'unknown'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS blind_shipping VARCHAR(32) DEFAULT 'unknown'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS freight_arrangements TEXT",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS lead_time_notes TEXT",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS return_policy TEXT",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS restocking_fees TEXT",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS gpc_accepted VARCHAR(32) DEFAULT 'unknown'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS terms_last_verified_on DATE",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS docs_checklist JSONB DEFAULT '{}'::jsonb",
        "ALTER TABLE supplier_contacts ADD COLUMN IF NOT EXISTS preferred_method VARCHAR(32)",
        "ALTER TABLE supplier_contacts ADD COLUMN IF NOT EXISTS notes TEXT",
        "ALTER TABLE supplier_contacts ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()",
        "ALTER TABLE supplier_contacts ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT NOW()",
        "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS category VARCHAR(64)",
        "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS supplier_id UUID",
        "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS contact_id UUID",
        "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ",
        "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS completed_by UUID",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS trading_name VARCHAR(255)",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS organization_kind VARCHAR(32) DEFAULT 'supplier'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS company_description TEXT",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS accepts_lender_direct_pay VARCHAR(32) DEFAULT 'unknown'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS accepts_factoring_remit VARCHAR(32) DEFAULT 'unknown'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS accepts_loc_or_assurance VARCHAR(32) DEFAULT 'unknown'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS ship_after_lender_pay VARCHAR(32) DEFAULT 'unknown'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS deposit_required VARCHAR(32) DEFAULT 'unknown'",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS deposit_percentage VARCHAR(64)",
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS fulfillment_profile JSONB DEFAULT '{}'::jsonb",
        "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS subject VARCHAR(512)",
        "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS verification_status VARCHAR(64) DEFAULT 'unverified'",
        "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS pinned BOOLEAN DEFAULT FALSE",
        "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS financing_program_id UUID",
        "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS opportunity_id UUID",
        "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS follow_up_on DATE",
        "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS updated_by UUID",
        "ALTER TABLE supplier_activities ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT NOW()",
        "ALTER TABLE research_runs ADD COLUMN IF NOT EXISTS progress JSONB DEFAULT '{}'::jsonb",
        "ALTER TABLE research_runs ADD COLUMN IF NOT EXISTS estimated_cost_usd DOUBLE PRECISION DEFAULT 0",
        "ALTER TABLE research_runs ADD COLUMN IF NOT EXISTS cancel_requested BOOLEAN DEFAULT FALSE",
        "ALTER TABLE research_runs ADD COLUMN IF NOT EXISTS parent_run_id UUID",
        "ALTER TABLE solicitation_packages ALTER COLUMN solicitation_number TYPE VARCHAR(255)",
        # Phase 1 — company registration + opportunity readiness (additive)
        "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS cage_code VARCHAR(16)",
        "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS uei VARCHAR(32)",
        "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS sam_registration_status VARCHAR(64)",
        "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS sam_expiration_date DATE",
        "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS naics_codes JSONB DEFAULT '[]'::jsonb",
        "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS dibbs_registration_status VARCHAR(64)",
        "ALTER TABLE company_financial_profiles ADD COLUMN IF NOT EXISTS piee_registration_status VARCHAR(64)",
        "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS readiness_stage VARCHAR(64)",
        "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS readiness_updated_at TIMESTAMPTZ",
        "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS readiness_blockers JSONB DEFAULT '{}'::jsonb",
        "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS committed_award_value DOUBLE PRECISION",
        "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS proposed_bid_value DOUBLE PRECISION",
        "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS financing_lane_id VARCHAR(64)",
        "ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS financing_checkpoint_status VARCHAR(64)",
    ]
    with engine.begin() as conn:
        for s in stmts:
            try:
                conn.execute(text(s))
            except Exception:
                pass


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
        try:
            _backfill_opportunity_titles(db)
        except Exception:
            pass
        try:
            _seed_supplier_categories(db)
        except Exception:
            pass
        try:
            _seed_financing_orgs(db)
        except Exception:
            pass
        try:
            from m3.ops.company_profile import ensure_profile

            ensure_profile(db)
        except Exception:
            pass
    finally:
        db.close()


def _seed_financing_orgs(db) -> None:
    """Starter financing providers + programs — not approvals. Never overwrite existing."""
    from m3.ops.constants import SEED_FINANCING_ORGS
    from m3.models import FinancingProgram, Supplier
    from m3.services import normalize_supplier_key

    for spec in SEED_FINANCING_ORGS:
        name = spec["name"]
        key = normalize_supplier_key(name, spec.get("website"))
        existing = db.query(Supplier).filter(
            (Supplier.normalized_key == key) | (Supplier.name.ilike(name))
        ).first()
        if existing:
            if existing.organization_kind == "supplier":
                existing.organization_kind = "both"
                db.add(existing)
            continue
        org = Supplier(
            name=name,
            website=spec.get("website"),
            organization_kind=spec.get("organization_kind") or "financing",
            company_description=spec.get("company_description"),
            normalized_key=key,
            data_origin="ops_seed",
            record_status="active",
            relationship_status="lead",
            personal_guarantee_required="unknown",
            personal_credit_required="unknown",
        )
        db.add(org)
        db.flush()
        for p in spec.get("programs") or []:
            db.add(
                FinancingProgram(
                    provider_id=org.id,
                    name=p["name"],
                    financing_type=p.get("financing_type") or "other",
                    description=p.get("description"),
                    terms=p.get("terms") or {},
                    relationship_meta=p.get("relationship") or {"contact_status": "not_contacted"},
                )
            )
    db.commit()
