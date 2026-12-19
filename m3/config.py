"""Runtime configuration from environment. Secrets never hardcoded."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "M3 Supply"
    build_id: str = "20261219-stage2-queue-progress-fix"
    secret_key: str = ""
    database_url: str = "postgresql://localhost/m3"
    m3_data_root: str = ""
    session_cookie: str = "m3_session"
    session_max_age_seconds: int = 60 * 60 * 12
    # Owner bootstrap (env only)
    m3_owner_email: str = ""
    m3_owner_password: str = ""
    m3_owner_name: str = "Owner"
    # Legacy APP_EMAIL/APP_PASSWORD accepted as fallback for owner bootstrap
    app_email: str = ""
    app_password: str = ""
    # Feature gates — SAM.gov owner-unlocked when sam_live_enabled + discovery flag
    sam_live_enabled: bool = False
    sam_federal_discovery_enabled: bool = False
    sam_gov_api_key: str = ""
    # Search/API daily call budget (no hard 10 cap — owner configures via Railway)
    sam_daily_api_budget: int = 0
    sam_api_call_limit: int = 0
    sam_daily_call_budget: int = 0
    # Unkeyed attachment operational capacity (NOT GSA keyed quota).
    # Prefer env SAM_UNKEYED_ATTACHMENT_BUDGET; code default when unset is 2500
    # (max capacity, not a download target). Zero here means "use function default".
    sam_pdf_download_budget: int = 0
    sam_unkeyed_attachment_budget: int = 0
    # Historical pricing must NOT burn SAM Opportunities API/PDF by default.
    # Owner must explicitly enable after free sources are exhausted.
    hist_sam_api_enabled: bool = False
    # Set-aside programs the owner's bidding company qualifies for (comma list): small_business, 8a,
    # hubzone, sdvosb, vosb, wosb, edwosb. Restricted set-asides outside this
    # list fail the eligibility gate.
    m3_set_aside_eligibility: str = "small_business"
    sam_federal_days_back: int = 30
    bidnet_enabled: bool = False
    euna_enabled: bool = False
    paid_research_enabled: bool = False
    openai_enabled: bool = False
    openai_api_key: str = ""
    # Official deprecations (developers.openai.com/api/docs/deprecations):
    # gpt-5-mini shuts down 2026-12-11 → gpt-6.1-terra; gpt-4o-mini shuts down
    # 2027-01-14 → gpt-6-luna. Keep the inexpensive default; capable uses the
    # supported replacement before the Dec 11 cutoff.
    openai_default_model: str = "gpt-4o-mini"
    openai_capable_model: str = "gpt-6-luna"
    openai_default_model_replacement: str = "gpt-6-luna"
    openai_capable_model_replacement: str = "gpt-6.1-terra"
    # Optional cheaper dual-pass Pass1 model (e.g. gpt-5-nano). Empty = use default.
    # Pass2 (independent review) always uses openai_default_model unless overridden.
    openai_dual_pass_economy_model: str = ""
    openai_search_context_size: str = "low"
    # Research budget ceilings (owner-overridable in DB policy up to absolute hard caps).
    # Owner 2026-12-14: preferred $1.50/day operating; absolute $2.00/day + $60/month.
    # Hard caps are enforced in m3.research.budget — UI/policy cannot exceed them.
    research_daily_budget_usd: float = 1.50
    research_monthly_budget_usd: float = 60.0
    research_per_job_budget_usd: float = 0.50
    research_per_user_daily_budget_usd: float = 1.50
    # Absolute application hard ceilings (fail-closed; never auto-increased).
    openai_absolute_daily_usd: float = 2.0
    openai_absolute_monthly_usd: float = 60.0
    openai_preferred_daily_usd: float = 1.50
    openai_priority_reserve_usd: float = 0.50
    # Planning targets only — not live enforcement.
    planning_openai_daily_usd: float = 1.50
    planning_openai_monthly_usd: float = 60.0
    planning_openai_monthly_hard_ceiling_usd: float = 60.0
    # Daily OpenAI window (Denver time): opens at start with preferred ceiling.
    openai_window_daily_usd: float = 1.50
    openai_window_start: str = "17:00"
    # Federal-only operating mode: park state/local discovery (code preserved).
    federal_only_mode: bool = True
    state_local_discovery_enabled: bool = False
    # Bounded advanced (expensive) research queue — finish in-flight before admitting more.
    advanced_research_queue_limit: int = 25
    research_max_depth: int = 2
    # Four-phase research (Find / Understand / Research / Decide). Default off
    # so the legacy ladder remains the production path until the owner enables it.
    four_phase_research_enabled: bool = False
    # Option B Batch Pipeline Orchestrator: single canonical automatic research loop
    # for uploaded SAM CSV batches (isolates legacy parallel_lanes & auto_pipeline).
    batch_orchestrator_enabled: bool = True
    # Discovery — no artificial commercial ceiling; page size is display/slice only
    research_display_page_size: int = 100
    research_socrata_page_size: int = 500
    # Build 002A: remove prior 3-page acceptance harness / 8-page soft cap.
    # 200 × 500 = up to 100k rows/source per job; incomplete sources report more_available.
    research_max_pages_per_source: int = 200
    # HTTP research
    research_timeout_seconds: float = 25.0
    research_max_retries: int = 2
    # General attachment ceiling. Catalog price lists use catalog_max_bytes() (512 MB).
    upload_max_bytes: int = 50 * 1024 * 1024
    # FedSift (read-only supplemental federal). Owner unlock: FEDSIFT_ENABLED + token.
    fedsift_enabled: bool = False
    fedsift_api_token: str = ""
    fedsift_mcp_url: str = "https://api.fedsift.app/api/mcp"
    # Soft rate awareness (FedSift publishes 60/min · 1000/day)
    fedsift_daily_call_limit: int = 1000
    fedsift_per_minute_limit: int = 60
    # NextBid Data API (paid; never log the key)
    nextbid_api_key: str = ""
    # Default OFF + emergency stop ON (Build 002J fail-closed)
    nextbid_enabled: bool = False
    nextbid_emergency_stop: bool = True
    nextbid_page_size: int = 25
    # Soft bucket planning (controller enforces hard daily/job/reserve)
    nextbid_budget_discovery: int = 50
    nextbid_budget_detail: int = 30
    nextbid_budget_documents: int = 20
    nextbid_budget_reserve: int = 1000
    nextbid_hard_stop_remaining: int = 1000
    nextbid_schedule_minutes: int = 180
    # Hard enforceable ceilings (controller clamps daily ≤ 100)
    # December 2026 owner: 200 credits/day. Hard ceiling also date-gated in controller.
    nextbid_daily_call_limit: int = 200
    nextbid_job_call_limit: int = 50
    nextbid_max_concurrency: int = 4
    # Free-portal weekday auto-pulls (NextBid still gated separately)
    scheduler_enabled: bool = False
    free_scheduler_enabled: bool = True
    sam_scheduler_enabled: bool = True
    free_refresh_times: str = "08:00,15:00"
    sam_refresh_times: str = "05:00,12:00,17:00"
    paid_refresh_time: str = "08:00"
    scheduler_timezone: str = "America/Denver"
    sam_max_calls_per_slot: int = 15
    # Default ON: never harvest or resume acquisition jobs on process start
    m3_disable_startup_discovery: bool = True

    def resolved_secret(self) -> str:
        key = (self.secret_key or os.getenv("SECRET_KEY") or "").strip()
        if not key:
            raise RuntimeError("SECRET_KEY must be set in the environment")
        return key

    def resolved_database_url(self) -> str:
        return (self.database_url or os.getenv("DATABASE_URL") or "").strip()

    def data_root(self) -> Path:
        raw = (self.m3_data_root or os.getenv("M3_DATA_ROOT") or "").strip()
        if raw:
            p = Path(raw)
        else:
            p = Path(__file__).resolve().parents[1] / "data"
        p.mkdir(parents=True, exist_ok=True)
        (p / "uploads").mkdir(parents=True, exist_ok=True)
        (p / "cache").mkdir(parents=True, exist_ok=True)
        return p

    def owner_bootstrap(self) -> tuple[str, str, str] | None:
        email = (self.m3_owner_email or self.app_email or "").strip().lower()
        password = (self.m3_owner_password or self.app_password or "").strip()
        name = (self.m3_owner_name or "Owner").strip()
        if email and password:
            return email, password, name
        return None


@lru_cache
def get_settings() -> Settings:
    return Settings()
