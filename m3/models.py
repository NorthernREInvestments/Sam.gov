"""Authoritative business records for M3 2.0 Build 001."""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from m3.db import Base


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


class RoleName(str, enum.Enum):
    owner = "owner"
    supplier_manager = "supplier_manager"
    contract_specialist = "contract_specialist"
    custom = "custom"


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(255))
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    role: Mapped[str] = mapped_column(String(64), default=RoleName.contract_specialist.value)
    # Extra permission keys beyond role defaults
    extra_permissions: Mapped[dict] = mapped_column(JSONB, default=dict)
    # Only the original bootstrap owner — not delegable via role assignment
    is_primary_owner: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    # Bumped on deactivate / password reset to invalidate cookies
    session_version: Mapped[int] = mapped_column(Integer, default=1)
    # active = shown on Team; archived = removed from team but attribution preserved
    team_status: Mapped[str] = mapped_column(String(32), default="active", index=True)
    pending_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    actor_label: Mapped[str] = mapped_column(String(128))  # user email or "system:research"
    action: Mapped[str] = mapped_column(String(64), index=True)
    entity_type: Mapped[str] = mapped_column(String(64), index=True)
    entity_id: Mapped[str] = mapped_column(String(128), index=True)
    before: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    after: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    origin: Mapped[str] = mapped_column(String(32), default="manual")  # manual | automated
    research_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    meta: Mapped[dict] = mapped_column(JSONB, default=dict)


class SourceRegistry(Base):
    __tablename__ = "source_registry"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    source_key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    base_url: Mapped[str] = mapped_column(String(1024))
    source_kind: Mapped[str] = mapped_column(String(64))  # socrata | state_portal | opengov | manufacturer | other
    information_available: Mapped[str] = mapped_column(Text, default="")
    retrieval_method: Mapped[str] = mapped_column(String(64), default="http_get")
    search_capabilities: Mapped[dict] = mapped_column(JSONB, default=dict)
    document_access: Mapped[str] = mapped_column(String(64), default="unknown")
    auth_required: Mapped[bool] = mapped_column(Boolean, default=False)
    access_cost: Mapped[str] = mapped_column(String(32), default="free")
    documented_ok: Mapped[bool] = mapped_column(Boolean, default=True)
    experimentally_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_failure_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_history: Mapped[list] = mapped_column(JSONB, default=list)
    known_limitations: Mapped[str] = mapped_column(Text, default="")
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    adapter: Mapped[str] = mapped_column(String(64), default="http_listing")
    config: Mapped[dict] = mapped_column(JSONB, default=dict)


class ResearchRun(Base):
    __tablename__ = "research_runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    objective: Mapped[str] = mapped_column(String(64), index=True)
    requested_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    params: Mapped[dict] = mapped_column(JSONB, default=dict)
    status: Mapped[str] = mapped_column(String(32), default="running")  # running|completed|partial|cancelled|failed
    result_count: Mapped[int] = mapped_column(Integer, default=0)
    sources_tried: Mapped[list] = mapped_column(JSONB, default=list)
    sources_succeeded: Mapped[list] = mapped_column(JSONB, default=list)
    limitations: Mapped[list] = mapped_column(JSONB, default=list)
    result_snapshot: Mapped[list] = mapped_column(JSONB, default=list)
    progress: Mapped[dict] = mapped_column(JSONB, default=dict)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    parent_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("research_runs.id"), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class Opportunity(Base):
    """Saved opportunities only — discovery hits are not auto-persisted."""

    __tablename__ = "opportunities"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    external_key: Mapped[str] = mapped_column(String(512), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(512))
    solicitation_number: Mapped[str | None] = mapped_column(String(255), nullable=True)
    buyer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    geo_state: Mapped[str | None] = mapped_column(String(8), nullable=True, index=True)
    geo_location: Mapped[str | None] = mapped_column(String(255), nullable=True)
    posted_at: Mapped[date | None] = mapped_column(Date, nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    procurement_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    product_category: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    set_aside: Mapped[str | None] = mapped_column(String(64), nullable=True)
    set_aside_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    estimated_value_min: Mapped[float | None] = mapped_column(Float, nullable=True)
    estimated_value_max: Mapped[float | None] = mapped_column(Float, nullable=True)
    estimated_value_unknown: Mapped[bool] = mapped_column(Boolean, default=True)
    value_estimate_method: Mapped[str | None] = mapped_column(String(128), nullable=True)
    value_evidence: Mapped[dict] = mapped_column(JSONB, default=dict)
    official_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    documents_available: Mapped[str] = mapped_column(String(32), default="unknown")
    source_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    requirement_class: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    quantity: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # saved | pursuing | archived | not_interested
    status: Mapped[str] = mapped_column(String(32), default="saved", index=True)
    # operator | acceptance_harness | ambiguous
    data_origin: Mapped[str] = mapped_column(String(64), default="operator", index=True)
    display_title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # discovered → … → bid_ready → owner_approved → submitted (see m3.policy.READINESS_STAGES)
    readiness_stage: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    readiness_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    readiness_blockers: Mapped[dict] = mapped_column(JSONB, default=dict)
    # Value fields are NOT interchangeable — see m3.policy.VALUE_FIELD_KINDS
    committed_award_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    proposed_bid_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    financing_lane_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # not_evaluated | preliminary_financing_qualification | financing_application_pending |
    # financing_approved | funding_available — see m3.policy.financing_workflow
    financing_checkpoint_status: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True, default="not_evaluated"
    )
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    saved_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    raw_evidence: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SearchProfile(Base):
    __tablename__ = "search_profiles"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    kind: Mapped[str] = mapped_column(String(32), default="contracts")  # contracts | suppliers
    filters: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Supplier(Base):
    __tablename__ = "suppliers"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(255), index=True)
    trading_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # supplier | financing | both
    organization_kind: Mapped[str] = mapped_column(String(32), default="supplier", index=True)
    company_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    website: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # Company-level contact (separate from individual sales contacts)
    business_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    address_type: Mapped[str | None] = mapped_column(String(64), nullable=True)  # headquarters | sales_office | …
    general_phone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    general_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    normalized_key: Mapped[str] = mapped_column(String(512), unique=True, index=True)
    supplier_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # operator | acceptance_harness | ambiguous
    data_origin: Mapped[str] = mapped_column(String(64), default="operator", index=True)
    product_categories: Mapped[list] = mapped_column(JSONB, default=list)
    brands: Mapped[list] = mapped_column(JSONB, default=list)
    geo_coverage: Mapped[str | None] = mapped_column(String(255), nullable=True)
    relationship_status: Mapped[str] = mapped_column(String(64), default="lead")
    reseller_application_status: Mapped[str] = mapped_column(String(64), default="not_started")
    credit_application_status: Mapped[str] = mapped_column(String(64), default="not_started")
    account_approval_status: Mapped[str] = mapped_column(String(64), default="not_started")
    dealer_authorization_status: Mapped[str] = mapped_column(String(64), default="not_started")
    reseller_application_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    credit_application_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    published_terms: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_credit_limit: Mapped[float | None] = mapped_column(Float, nullable=True)
    payment_terms: Mapped[str | None] = mapped_column(String(128), nullable=True)
    personal_guarantee_required: Mapped[str] = mapped_column(String(32), default="unknown")
    personal_credit_required: Mapped[str] = mapped_column(String(32), default="unknown")
    minimum_order: Mapped[str | None] = mapped_column(String(128), nullable=True)
    shipping_policy: Mapped[str | None] = mapped_column(Text, nullable=True)
    dropship_capability: Mapped[str] = mapped_column(String(32), default="unknown")
    discounts_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    catalog_available: Mapped[str] = mapped_column(String(32), default="unknown")
    # Online catalog access (Sam-entered): URL + optional portal login.
    catalog_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    catalog_login_required: Mapped[bool] = mapped_column(Boolean, default=False)
    catalog_username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    catalog_password: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Supplier pricing/API access (Sam-entered). Plaintext by owner choice —
    # e.g. TD SYNNEX Digital Bridge / StreamOne key (+ optional secret).
    api_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    api_secret: Mapped[str | None] = mapped_column(Text, nullable=True)
    api_base_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    api_account_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    api_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    api_configured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Last live connection probe (auth / Stellr / hardware PA). No secrets.
    api_last_check: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    verification_status: Mapped[str] = mapped_column(String(32), default="unverified")
    source_urls: Mapped[list] = mapped_column(JSONB, default=list)
    next_action: Mapped[str | None] = mapped_column(Text, nullable=True)
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    follow_up_on: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    # Phase 1 Sam ops — additive credit / shipping / account fields (unknown ≠ no)
    record_status: Mapped[str] = mapped_column(String(32), default="active", index=True)  # active|archived
    internal_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    net30_available: Mapped[str] = mapped_column(String(32), default="unknown")
    net45_available: Mapped[str] = mapped_column(String(32), default="unknown")
    net60_available: Mapped[str] = mapped_column(String(32), default="unknown")
    willing_to_reconsider: Mapped[str] = mapped_column(String(32), default="unknown")
    denial_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    gov_reseller_pricing: Mapped[str] = mapped_column(String(32), default="unknown")
    blind_shipping: Mapped[str] = mapped_column(String(32), default="unknown")
    freight_arrangements: Mapped[str | None] = mapped_column(Text, nullable=True)
    lead_time_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    return_policy: Mapped[str | None] = mapped_column(Text, nullable=True)
    restocking_fees: Mapped[str | None] = mapped_column(Text, nullable=True)
    gpc_accepted: Mapped[str] = mapped_column(String(32), default="unknown")
    terms_last_verified_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    docs_checklist: Mapped[dict] = mapped_column(JSONB, default=dict)  # requested/supplied flags only
    # Third-party financing acceptance + extended fulfillment (unknown ≠ no)
    accepts_lender_direct_pay: Mapped[str] = mapped_column(String(32), default="unknown")
    accepts_factoring_remit: Mapped[str] = mapped_column(String(32), default="unknown")
    accepts_loc_or_assurance: Mapped[str] = mapped_column(String(32), default="unknown")
    ship_after_lender_pay: Mapped[str] = mapped_column(String(32), default="unknown")
    deposit_required: Mapped[str] = mapped_column(String(32), default="unknown")
    deposit_percentage: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fulfillment_profile: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    contacts: Mapped[list[SupplierContact]] = relationship(back_populates="supplier", cascade="all, delete-orphan")
    notes: Mapped[list[SupplierNote]] = relationship(back_populates="supplier", cascade="all, delete-orphan")
    applications: Mapped[list["SupplierApplication"]] = relationship(
        back_populates="supplier", cascade="all, delete-orphan"
    )
    activities: Mapped[list["SupplierActivity"]] = relationship(
        back_populates="supplier", cascade="all, delete-orphan"
    )
    category_links: Mapped[list["SupplierCategoryLink"]] = relationship(
        back_populates="supplier", cascade="all, delete-orphan"
    )
    financing_programs: Mapped[list["FinancingProgram"]] = relationship(
        back_populates="provider", cascade="all, delete-orphan"
    )


class SupplierContact(Base):
    __tablename__ = "supplier_contacts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    supplier_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("suppliers.id"), index=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    role: Mapped[str | None] = mapped_column(String(128), nullable=True)  # job title
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    preferred_method: Mapped[str | None] = mapped_column(String(32), nullable=True)  # phone|email|either
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    supplier: Mapped[Supplier] = relationship(back_populates="contacts")


class SupplierNote(Base):
    __tablename__ = "supplier_notes"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    supplier_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("suppliers.id"), index=True)
    author_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    body: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(32), default="note")  # note | conversation | follow_up
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    supplier: Mapped[Supplier] = relationship(back_populates="notes")


class CatalogUpload(Base):
    __tablename__ = "catalog_uploads"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    supplier_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("suppliers.id"), index=True)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    original_filename: Mapped[str] = mapped_column(String(512))
    stored_path: Mapped[str] = mapped_column(String(1024))
    content_type: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(32), default="uploaded")
    product_count: Mapped[int] = mapped_column(Integer, default=0)
    uncertain_count: Mapped[int] = mapped_column(Integer, default=0)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CatalogProduct(Base):
    __tablename__ = "catalog_products"
    __table_args__ = (UniqueConstraint("catalog_upload_id", "row_index", name="uq_catalog_row"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    catalog_upload_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("catalog_uploads.id"), index=True)
    supplier_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("suppliers.id"), index=True)
    row_index: Mapped[int] = mapped_column(Integer)
    manufacturer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    brand: Mapped[str | None] = mapped_column(String(255), nullable=True)
    mpn: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    supplier_sku: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    specifications: Mapped[str | None] = mapped_column(Text, nullable=True)
    unit_of_measure: Mapped[str | None] = mapped_column(String(64), nullable=True)
    package_qty: Mapped[str | None] = mapped_column(String(64), nullable=True)
    published_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_basis: Mapped[str | None] = mapped_column(String(64), nullable=True)
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    price_effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    availability: Mapped[str | None] = mapped_column(String(128), nullable=True)
    extraction_uncertain: Mapped[bool] = mapped_column(Boolean, default=False)
    source_location: Mapped[str | None] = mapped_column(String(255), nullable=True)
    raw: Mapped[dict] = mapped_column(JSONB, default=dict)


class UserInvitation(Base):
    """Primary-owner invitation tokens — single-use, expiring, invitation-only signup."""

    __tablename__ = "user_invitations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    email: Mapped[str] = mapped_column(String(255), index=True)
    invited_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    role: Mapped[str] = mapped_column(String(64), default=RoleName.contract_specialist.value)
    extra_permissions: Mapped[dict] = mapped_column(JSONB, default=dict)
    # new_user | email_change
    purpose: Mapped[str] = mapped_column(String(32), default="new_user")
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    invited_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)  # pending | accepted | revoked | expired
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    accepted_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(String(512))
    body: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(32), default="open", index=True)  # open|completed|cancelled
    priority: Mapped[str] = mapped_column(String(16), default="normal")  # low|normal|high
    category: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    due_on: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    entity_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    supplier_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suppliers.id"), nullable=True, index=True
    )
    contact_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("supplier_contacts.id"), nullable=True, index=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SupplierCategory(Base):
    """Configurable supplier product categories (UI-managed, no code changes)."""

    __tablename__ = "supplier_categories"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    slug: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=100)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SupplierCategoryLink(Base):
    __tablename__ = "supplier_category_links"
    __table_args__ = (UniqueConstraint("supplier_id", "category_id", name="uq_supplier_category"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    supplier_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("suppliers.id"), index=True)
    category_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("supplier_categories.id"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    supplier: Mapped[Supplier] = relationship(back_populates="category_links")
    category: Mapped[SupplierCategory] = relationship()


class SupplierApplication(Base):
    """Credit / account application tracking for a supplier (history preserved)."""

    __tablename__ = "supplier_applications"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    supplier_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("suppliers.id"), index=True)
    status: Mapped[str] = mapped_column(String(64), default="not_contacted", index=True)
    submitted_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_response_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    approved_credit_terms: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_limit: Mapped[float | None] = mapped_column(Float, nullable=True)
    next_action: Mapped[str | None] = mapped_column(Text, nullable=True)
    follow_up_on: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    supplier: Mapped[Supplier] = relationship(back_populates="applications")
    events: Mapped[list["SupplierApplicationEvent"]] = relationship(
        back_populates="application", cascade="all, delete-orphan", order_by="SupplierApplicationEvent.created_at"
    )


class SupplierApplicationEvent(Base):
    """Immutable status-change history for supplier applications."""

    __tablename__ = "supplier_application_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    application_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("supplier_applications.id"), index=True
    )
    from_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    to_status: Mapped[str] = mapped_column(String(64))
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)

    application: Mapped[SupplierApplication] = relationship(back_populates="events")


class SupplierActivity(Base):
    """Permanent supplier activity timeline (calls, emails, notes, status changes)."""

    __tablename__ = "supplier_activities"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    supplier_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("suppliers.id"), index=True)
    contact_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("supplier_contacts.id"), nullable=True, index=True
    )
    activity_type: Mapped[str] = mapped_column(String(64), index=True)
    summary: Mapped[str] = mapped_column(Text)
    subject: Mapped[str | None] = mapped_column(String(512), nullable=True)
    outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_action: Mapped[str | None] = mapped_column(Text, nullable=True)
    verification_status: Mapped[str] = mapped_column(String(64), default="unverified")
    pinned: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    # Soft links (no hard FK order dependency on financing_programs create)
    financing_program_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    follow_up_on: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    recorded_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    meta: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    supplier: Mapped[Supplier] = relationship(back_populates="activities")


class FinancingProgram(Base):
    """A distinct financing product offered by a financing provider (or both-type org)."""

    __tablename__ = "financing_programs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    provider_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("suppliers.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    financing_type: Mapped[str] = mapped_column(String(128), default="unknown", index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    program_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    application_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_verified_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    evidence_source: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Eligibility / liability / costs / ops — unknown stays unknown
    terms: Mapped[dict] = mapped_column(JSONB, default=dict)
    relationship_meta: Mapped[dict] = mapped_column(JSONB, default=dict)
    record_status: Mapped[str] = mapped_column(String(32), default="active", index=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    provider: Mapped[Supplier] = relationship(back_populates="financing_programs")


class OpsChecklistAnswer(Base):
    """Contextual question answers for suppliers or financing programs."""

    __tablename__ = "ops_checklist_answers"
    __table_args__ = (
        UniqueConstraint("org_id", "program_id", "question_key", name="uq_ops_checklist_answer"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("suppliers.id"), index=True)
    program_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("financing_programs.id"), nullable=True, index=True
    )
    question_key: Mapped[str] = mapped_column(String(128), index=True)
    status: Mapped[str] = mapped_column(String(32), default="unanswered")  # answered|unanswered|na|needs_verification
    answer_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    yn_value: Mapped[str] = mapped_column(String(32), default="unknown")
    verification_status: Mapped[str] = mapped_column(String(64), default="unverified")
    updated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FinancingArrangement(Base):
    """Proposed/approved multi-party financing path for an opportunity or firm PO."""

    __tablename__ = "financing_arrangements"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(255))
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opportunities.id"), nullable=True, index=True
    )
    government_customer: Mapped[str | None] = mapped_column(String(512), nullable=True)
    firm_po_reference: Mapped[str | None] = mapped_column(String(255), nullable=True)
    contract_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    product_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    freight_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    other_costs: Mapped[float | None] = mapped_column(Float, nullable=True)
    financing_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    financing_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    scenario: Mapped[dict] = mapped_column(JSONB, default=dict)
    stages: Mapped[dict] = mapped_column(JSONB, default=dict)
    classification: Mapped[str] = mapped_column(String(64), default="more_information_needed", index=True)
    classification_reasons: Mapped[list] = mapped_column(JSONB, default=list)
    assumption_label: Mapped[str] = mapped_column(String(64), default="estimated")
    owner_decision: Mapped[str] = mapped_column(String(64), default="pending", index=True)
    # pending | proposed | approved_for_use | rejected | withdrawn
    approval_status: Mapped[str] = mapped_column(String(64), default="draft", index=True)
    outstanding_requirements: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    parties: Mapped[list["FinancingArrangementParty"]] = relationship(
        back_populates="arrangement", cascade="all, delete-orphan"
    )


class FinancingArrangementParty(Base):
    __tablename__ = "financing_arrangement_parties"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    arrangement_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("financing_arrangements.id"), index=True
    )
    role: Mapped[str] = mapped_column(String(64))  # supplier | lender_program
    org_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suppliers.id"), nullable=True, index=True
    )
    program_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("financing_programs.id"), nullable=True, index=True
    )
    meta: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    arrangement: Mapped[FinancingArrangement] = relationship(back_populates="parties")


class OpportunityOrgLink(Base):
    """Manual / suggested link between an opportunity and a supplier or financing org."""

    __tablename__ = "opportunity_org_links"
    __table_args__ = (UniqueConstraint("opportunity_id", "org_id", "link_role", name="uq_opp_org_link"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    opportunity_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("opportunities.id"), index=True)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("suppliers.id"), index=True)
    link_role: Mapped[str] = mapped_column(String(64), default="supplier")  # supplier | financing | both
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CompanyFinancialProfile(Base):
    """Authoritative M3 company financial facts for financing eligibility (single active row)."""

    __tablename__ = "company_financial_profiles"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    legal_name: Mapped[str] = mapped_column(String(255), default="M3 Supply LLC")
    state: Mapped[str] = mapped_column(String(8), default="NE")
    formation_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # Actual completed business revenue only — never bid values or financing proceeds
    trailing_12_month_revenue: Mapped[float | None] = mapped_column(Float, nullable=True)
    calendar_year_revenue: Mapped[float | None] = mapped_column(Float, nullable=True)
    calendar_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revenue_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Federal registration — owner-editable; do not hardcode across modules
    cage_code: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    uei: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    sam_registration_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sam_expiration_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    naics_codes: Mapped[dict] = mapped_column(JSONB, default=list)
    dibbs_registration_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    piee_registration_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SupplierQuote(Base):
    """Firm or draft supplier quote for an opportunity — never silently replace approved pricing."""

    __tablename__ = "supplier_quotes"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    opportunity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opportunities.id"), index=True
    )
    supplier_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suppliers.id"), nullable=True, index=True
    )
    # draft | firm | expired | superseded
    status: Mapped[str] = mapped_column(String(32), default="draft", index=True)
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    quote_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    lead_time_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    freight_terms: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payment_terms: Mapped[str | None] = mapped_column(String(255), nullable=True)
    total_product_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    freight_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    other_costs: Mapped[float | None] = mapped_column(Float, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    documentation_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("supplier_quotes.id"), nullable=True
    )
    entered_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    raw_evidence: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SupplierQuoteLine(Base):
    __tablename__ = "supplier_quote_lines"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    quote_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("supplier_quotes.id"), index=True
    )
    line_number: Mapped[int] = mapped_column(Integer, default=1)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    manufacturer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    mpn: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    nsn: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    quantity: Mapped[float | None] = mapped_column(Float, nullable=True)
    unit_of_measure: Mapped[str | None] = mapped_column(String(32), nullable=True)
    unit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    extended_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    catalog_product_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("catalog_products.id"), nullable=True
    )
    meta: Mapped[dict] = mapped_column(JSONB, default=dict)


class BidPackage(Base):
    """Outbound bid package metadata — never an auto-submit vehicle."""

    __tablename__ = "bid_packages"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    opportunity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opportunities.id"), index=True
    )
    # draft | ready_for_owner_review | owner_approved | invalidated | withdrawn
    status: Mapped[str] = mapped_column(String(32), default="draft", index=True)
    current_version: Mapped[int] = mapped_column(Integer, default=0)
    label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class BidPackageVersion(Base):
    """Immutable snapshot of a bid package version. Material changes require a new version."""

    __tablename__ = "bid_package_versions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    package_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bid_packages.id"), index=True
    )
    version: Mapped[int] = mapped_column(Integer, index=True)
    # draft | pending_owner_review | owner_approved | invalidated | superseded
    status: Mapped[str] = mapped_column(String(32), default="draft", index=True)
    # Completeness label: submission_ready | needs_manual_completion
    completeness_label: Mapped[str] = mapped_column(String(64), default="needs_manual_completion")
    proposed_bid_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    supplier_quote_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("supplier_quotes.id"), nullable=True
    )
    cost_estimate_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opportunity_cost_estimates.id"), nullable=True
    )
    financing_arrangement_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("financing_arrangements.id"), nullable=True
    )
    input_fingerprint: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    snapshot: Mapped[dict] = mapped_column(JSONB, default=dict)
    checklist: Mapped[dict] = mapped_column(JSONB, default=dict)
    storage_path: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approval_invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approval_invalidation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    submission_channel: Mapped[str | None] = mapped_column(String(128), nullable=True)
    submission_confirmation: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OpportunityCostEstimate(Base):
    """Fulfillment cost snapshot for an opportunity — draft vs quoted vs confirmed.

    History is append-only: superseding creates a new row and clears is_current on the prior.
    Draft estimates never imply confirmed profitability or executable financing.
    """

    __tablename__ = "opportunity_cost_estimates"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    opportunity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opportunities.id"), index=True
    )
    # draft_estimate | supplier_quoted | confirmed_cost
    classification: Mapped[str] = mapped_column(String(32), index=True)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opportunity_cost_estimates.id"), nullable=True
    )
    unit_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    quantity: Mapped[float | None] = mapped_column(Float, nullable=True)
    product_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    freight_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    other_costs: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_fulfillment_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    supplier_org_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suppliers.id"), nullable=True, index=True
    )
    quote_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    quote_valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    source_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    documentation_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    entered_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ResearchBudgetPolicy(Base):
    """Owner-configurable OpenAI research spending ceilings (single active row)."""

    __tablename__ = "research_budget_policy"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    paid_research_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    daily_budget_usd: Mapped[float] = mapped_column(Float, default=1.0)
    monthly_budget_usd: Mapped[float] = mapped_column(Float, default=30.0)
    per_job_budget_usd: Mapped[float] = mapped_column(Float, default=0.50)
    per_user_daily_budget_usd: Mapped[float] = mapped_column(Float, default=1.0)
    max_research_depth: Mapped[int] = mapped_column(Integer, default=2)
    default_model: Mapped[str] = mapped_column(String(64), default="gpt-4o-mini")
    capable_model: Mapped[str] = mapped_column(String(64), default="gpt-5-mini")
    search_context_size: Mapped[str] = mapped_column(String(16), default="low")
    updated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ResearchSpendEvent(Base):
    """Metered OpenAI usage — application estimates for enforcement, not invoice totals."""

    __tablename__ = "research_spend_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    spend_date: Mapped[date] = mapped_column(Date, index=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    research_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("research_runs.id"), nullable=True)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("upload_batches.id", ondelete="SET NULL"), nullable=True, index=True
    )
    objective: Mapped[str] = mapped_column(String(64), index=True)
    model: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(32), default="reserved", index=True)  # reserved|committed|released
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    web_search_calls: Mapped[int] = mapped_column(Integer, default=0)
    response_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    meta: Mapped[dict] = mapped_column(JSONB, default=dict)


class ResearchCache(Base):
    """Bounded cache for successful research methods / source discoveries."""

    __tablename__ = "research_cache"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    cache_key: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(64), index=True)
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    hit_count: Mapped[int] = mapped_column(Integer, default=0)


class SolicitationPackage(Base):
    """Authoritative solicitation package acquisition state (Build 002D)."""

    __tablename__ = "solicitation_packages"
    __table_args__ = (
        UniqueConstraint("identity_key", name="uq_solicitation_packages_identity"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    identity_key: Mapped[str] = mapped_column(String(255), index=True)
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opportunities.id", ondelete="SET NULL"), nullable=True, index=True
    )
    research_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("research_runs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    external_key: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    solicitation_number: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    title: Mapped[str] = mapped_column(Text, default="")
    buyer: Mapped[str] = mapped_column(String(255), default="")
    source_key: Mapped[str] = mapped_column(String(128), default="", index=True)
    platform: Mapped[str] = mapped_column(String(64), default="", index=True)
    authoritative_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    url_kind: Mapped[str] = mapped_column(String(64), default="unknown")  # detail|listing|document|unknown
    package_status: Mapped[str] = mapped_column(String(48), default="NOT_ACQUIRED", index=True)
    extraction_status: Mapped[str] = mapped_column(String(48), default="NOT_STARTED")
    identified_count: Mapped[int] = mapped_column(Integer, default=0)
    downloaded_count: Mapped[int] = mapped_column(Integer, default=0)
    missing_count: Mapped[int] = mapped_column(Integer, default=0)
    extracted_count: Mapped[int] = mapped_column(Integer, default=0)
    detail_fields: Mapped[dict] = mapped_column(JSONB, default=dict)
    access_issues: Mapped[list] = mapped_column(JSONB, default=list)
    amendment_summary: Mapped[dict] = mapped_column(JSONB, default=dict)
    classification_hint: Mapped[dict] = mapped_column(JSONB, default=dict)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    storage_bytes: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    documents: Mapped[list["PackageDocument"]] = relationship(
        back_populates="package", cascade="all, delete-orphan"
    )


class PackageDocument(Base):
    """One identified/downloaded document in a solicitation package."""

    __tablename__ = "package_documents"
    __table_args__ = (
        UniqueConstraint("package_id", "source_url_hash", name="uq_package_doc_url"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    package_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("solicitation_packages.id", ondelete="CASCADE"), index=True
    )
    source_url: Mapped[str] = mapped_column(Text)
    source_url_hash: Mapped[str] = mapped_column(String(64), index=True)
    original_filename: Mapped[str] = mapped_column(String(512), default="")
    document_title: Mapped[str] = mapped_column(String(512), default="")
    document_type: Mapped[str] = mapped_column(String(64), default="attachment")
    source_document_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    download_status: Mapped[str] = mapped_column(String(32), default="identified", index=True)
    extraction_status: Mapped[str] = mapped_column(String(32), default="pending")
    file_format: Mapped[str] = mapped_column(String(32), default="")
    file_size: Mapped[int] = mapped_column(Integer, default=0)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    storage_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_amendment: Mapped[bool] = mapped_column(Boolean, default=False)
    superseded: Mapped[bool] = mapped_column(Boolean, default=False)
    version_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    extracted_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    meta: Mapped[dict] = mapped_column(JSONB, default=dict)
    retrieved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    package: Mapped["SolicitationPackage"] = relationship(back_populates="documents")


class PackageAcquisitionJob(Base):
    """Background / resumable package acquisition job."""

    __tablename__ = "package_acquisition_jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True)
    priority: Mapped[str] = mapped_column(String(32), default="normal")
    mode: Mapped[str] = mapped_column(String(64), default="population")  # population|saved|manual|recovery
    total: Mapped[int] = mapped_column(Integer, default=0)
    queued: Mapped[int] = mapped_column(Integer, default=0)
    processing: Mapped[int] = mapped_column(Integer, default=0)
    completed: Mapped[int] = mapped_column(Integer, default=0)
    partial: Mapped[int] = mapped_column(Integer, default=0)
    restricted: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    progress: Mapped[dict] = mapped_column(JSONB, default=dict)
    checkpoint: Mapped[dict] = mapped_column(JSONB, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    items: Mapped[list["PackageJobItem"]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )


class PackageJobItem(Base):
    """Durable queue row for full-population acquisition (survives local↔Railway)."""

    __tablename__ = "package_job_items"
    __table_args__ = (
        UniqueConstraint("job_id", "seq", name="uq_package_job_item_seq"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("package_acquisition_jobs.id", ondelete="CASCADE"), index=True
    )
    seq: Mapped[int] = mapped_column(Integer, index=True)
    external_key: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)  # pending|done|error
    package_status: Mapped[str | None] = mapped_column(String(48), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    job: Mapped["PackageAcquisitionJob"] = relationship(back_populates="items")


class ProcurementRecord(Base):
    """Permanent discovered-solicitation identity (Build 002L). Soft-archive only."""

    __tablename__ = "procurement_records"
    __table_args__ = (
        UniqueConstraint("record_id", name="uq_procurement_records_record_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    record_id: Mapped[str] = mapped_column(String(64), index=True)
    canonical_key: Mapped[str] = mapped_column(String(128), index=True)
    provider: Mapped[str] = mapped_column(String(64), default="", index=True)
    provider_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    nb_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    solicitation_number: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    title: Mapped[str] = mapped_column(Text, default="")
    agency: Mapped[str | None] = mapped_column(String(255), nullable=True)
    official_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    deadline_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    quantity: Mapped[str | None] = mapped_column(String(128), nullable=True)
    quantity_semantic: Mapped[str | None] = mapped_column(String(64), nullable=True)
    requirement_class: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    procurement_stage: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    package_status: Mapped[str] = mapped_column(String(48), default="UNKNOWN", index=True)
    lifecycle_status: Mapped[str] = mapped_column(String(64), default="active_or_unknown", index=True)
    active_queue: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    archived: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    protected: Mapped[bool] = mapped_column(Boolean, default=False)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    first_discovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exclusion_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    classification_history: Mapped[list] = mapped_column(JSONB, default=list)
    source_provenance: Mapped[list] = mapped_column(JSONB, default=list)
    document_manifest: Mapped[list] = mapped_column(JSONB, default=list)
    raw_snapshot: Mapped[dict] = mapped_column(JSONB, default=dict)
    build_origins: Mapped[list] = mapped_column(JSONB, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ProcurementRecordEvent(Base):
    """Append-only change history for procurement records (Build 002L)."""

    __tablename__ = "procurement_record_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    record_id: Mapped[str] = mapped_column(String(64), index=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    actor: Mapped[str] = mapped_column(String(64), default="system")
    detail: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class ProcurementSourceLink(Base):
    """Source-specific identity linked to a canonical procurement record."""

    __tablename__ = "procurement_source_links"
    __table_args__ = (
        UniqueConstraint("record_id", "source", "source_record_id", name="uq_procurement_source_link"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    record_id: Mapped[str] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(64), index=True)
    source_record_id: Mapped[str] = mapped_column(String(128), index=True)
    official_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    meta: Mapped[dict] = mapped_column(JSONB, default=dict)
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BidFollowupThread(Base):
    """Sam bid follow-up correspondence tied to an opportunity (and optional supplier)."""

    __tablename__ = "bid_followup_threads"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    opportunity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opportunities.id"), index=True
    )
    supplier_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suppliers.id"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(255), default="Bid follow-up")
    status: Mapped[str] = mapped_column(String(32), default="active", index=True)  # active | soft_hidden
    contract_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Keep available until 6 months after contract complete; then soft-hide from active lists.
    retain_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class BidFollowupMessage(Base):
    """One Q&A / note / reply in a bid follow-up thread."""

    __tablename__ = "bid_followup_messages"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    thread_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bid_followup_threads.id"), index=True
    )
    # note | question | answer | call | email
    kind: Mapped[str] = mapped_column(String(32), default="note", index=True)
    body: Mapped[str] = mapped_column(Text, default="")
    author_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    author_label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    meta: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CommandCenterSession(Base):
    """Owner AI command-center conversation — temporary criteria stay session-scoped."""

    __tablename__ = "command_center_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(255), default="M3 AI command center")
    # Session-only search/filter overrides — never written to company policy without explicit approval
    session_criteria: Mapped[dict] = mapped_column(JSONB, default=dict)
    messages: Mapped[list] = mapped_column(JSONB, default=list)
    status: Mapped[str] = mapped_column(String(32), default="active", index=True)  # active | archived
    last_progress: Mapped[dict] = mapped_column(JSONB, default=dict)
    estimated_spend_usd: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class UploadBatch(Base):
    """Owner-uploaded procurement source batch (primary intake for Option B architecture)."""

    __tablename__ = "upload_batches"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    source_type: Mapped[str] = mapped_column(String(64), default="sam_csv", index=True)  # sam_csv (dibbs deferred)
    filename: Mapped[str] = mapped_column(String(255), default="")
    file_sha256: Mapped[str] = mapped_column(String(64), index=True)
    # importing | active | paused | completed | archived | shadow
    status: Mapped[str] = mapped_column(String(32), default="active", index=True)
    is_shadow: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    priority_weight: Mapped[int] = mapped_column(Integer, default=100, index=True)
    reference_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    counts_json: Mapped[dict] = mapped_column(JSONB, default=dict)
    meta_json: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class UploadBatchItem(Base):
    """Authoritative pipeline state row for one unique solicitation inside an UploadBatch.

    Active orchestration queries ONLY UploadBatchItem rows joined to active UploadBatch
    records, isolating unrelated historical Opportunity rows without deleting them.
    """

    __tablename__ = "upload_batch_items"
    __table_args__ = (
        UniqueConstraint("batch_id", "external_key", name="uq_upload_batch_items_batch_extkey"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("upload_batches.id", ondelete="CASCADE"), index=True
    )
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opportunities.id", ondelete="SET NULL"), nullable=True, index=True
    )
    external_key: Mapped[str] = mapped_column(String(255), index=True)
    notice_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    solicitation_number: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    title: Mapped[str] = mapped_column(Text, default="")
    buyer_name: Mapped[str] = mapped_column(String(255), default="")
    notice_type: Mapped[str] = mapped_column(String(128), default="")
    set_aside: Mapped[str] = mapped_column(String(255), default="")
    naics: Mapped[str] = mapped_column(String(255), default="")
    psc: Mapped[str] = mapped_column(String(255), default="")
    pop_country: Mapped[str] = mapped_column(String(64), default="")
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    public_attachment_count: Mapped[int] = mapped_column(Integer, default=0)

    # Import & dedup disposition: new | amended | unchanged_reused | award_intel | missing_key
    import_disposition: Mapped[str] = mapped_column(String(48), default="new", index=True)
    # Authoritative progressive stage:
    # stage0_imported | stage1_excluded | stage1_screened | stage2_docs_pending |
    # stage2_docs_ready | stage3_prelim_ready | stage4_deep_research |
    # stage5_qualified | rejected_confirmed
    stage: Mapped[str] = mapped_column(String(48), default="stage0_imported", index=True)
    stage1_result: Mapped[str] = mapped_column(String(48), default="pending", index=True)
    stage1_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Auto-investigable missing evidence vs. genuine owner-action hold:
    # none | needs_m3_investigation | hold_owner_action
    hold_kind: Mapped[str] = mapped_column(String(48), default="none", index=True)
    hold_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Transparent non-destructive ranking signals (never unsupported rejection)
    priority_band: Mapped[int] = mapped_column(Integer, default=2, index=True)  # 1=high, 2=std/ambig, 3=lower
    priority_score: Mapped[int] = mapped_column(Integer, default=0, index=True)
    priority_signals_json: Mapped[dict] = mapped_column(JSONB, default=dict)

    # Cross-batch evidence reuse & amendment delta tracking
    existing_evidence_json: Mapped[dict] = mapped_column(JSONB, default=dict)
    amendment_changes_json: Mapped[dict] = mapped_column(JSONB, default=dict)
    row_fingerprint: Mapped[str] = mapped_column(String(64), default="", index=True)
    duplicate_rows_collapsed: Mapped[int] = mapped_column(Integer, default=0)
    row_payload_json: Mapped[dict] = mapped_column(JSONB, default=dict)

    # Genuine forward research progression timestamp (distinct from status reconciliation)
    last_progressed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PreliminaryAssessment(Base):
    """Structured Stage 3 Preliminary AI Qualification record (provisioned for Step 3).

    Never substitutes for comprehensive Phase 2 dual-pass verification or final bid qualification.
    """

    __tablename__ = "preliminary_assessments"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    batch_item_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("upload_batch_items.id", ondelete="SET NULL"), nullable=True, index=True
    )
    opportunity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("opportunities.id", ondelete="CASCADE"), index=True
    )
    doc_fingerprint: Mapped[str] = mapped_column(String(64), default="", index=True)
    prompt_version: Mapped[str] = mapped_column(String(64), default="")
    model: Mapped[str] = mapped_column(String(64), default="")
    # HIGH_PRIORITY | MEDIUM_PRIORITY | LOW_PRIORITY | HOLD_MISSING_EVIDENCE | REJECT_CONFIRMED_DISQUALIFIER
    tier: Mapped[str] = mapped_column(String(48), index=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    payload_json: Mapped[dict] = mapped_column(JSONB, default=dict)
    spend_event_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("research_spend_events.id", ondelete="SET NULL"), nullable=True
    )
    complete_doc_review: Mapped[bool] = mapped_column(Boolean, default=False)
    final_qualification: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


# Fix forward refs for relationship typing under from __future__ annotations
from typing import TYPE_CHECKING  # noqa: E402

if TYPE_CHECKING:
    pass
