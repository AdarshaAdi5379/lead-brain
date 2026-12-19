from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    Computed,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    JSON,
    String,
    Text,
    text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _json_type() -> Any:
    return JSON().with_variant(JSONB(), "postgresql")


class Base(DeclarativeBase):
    """Declarative base for multi-tenant SaaS PostgreSQL models."""


class Workspace(Base):
    __tablename__ = "workspaces"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    slug: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    clerk_org_id: Mapped[Optional[str]] = mapped_column(String(128), unique=True)
    plan_tier: Mapped[str] = mapped_column(String(32), nullable=False, default="free")
    credit_balance: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clerk_user_id: Mapped[Optional[str]] = mapped_column(String(128), unique=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True)
    full_name: Mapped[Optional[str]] = mapped_column(String(160))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class WorkspaceMember(Base):
    __tablename__ = "workspace_members"
    __table_args__ = (
        UniqueConstraint("workspace_id", "user_id", name="ux_workspace_members_ws_user"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="member")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class WorkspaceApiKey(Base):
    __tablename__ = "workspace_api_keys"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(24), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class Subscription(Base):
    __tablename__ = "subscriptions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    external_customer_id: Mapped[Optional[str]] = mapped_column(String(128))
    external_subscription_id: Mapped[Optional[str]] = mapped_column(String(128), unique=True)
    plan_tier: Mapped[str] = mapped_column(String(32), nullable=False, default="starter")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    monthly_credits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    current_period_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    current_period_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    job_type: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued", index=True)
    total_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    processed_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[Optional[str]] = mapped_column(Text)
    params_json: Mapped[dict[str, Any]] = mapped_column(_json_type(), nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # Immutable request snapshot. Runtime progress belongs in job state.
    task_spec: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"), nullable=True)
    discovery_status: Mapped[Optional[str]] = mapped_column(String(32))
    discovery_claim_token: Mapped[Optional[uuid.UUID]] = mapped_column(Uuid(as_uuid=True))
    discovery_lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class JobEvent(Base):
    __tablename__ = "job_events"
    __table_args__ = (Index("ix_job_events_workspace_job_id", "workspace_id", "job_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    job_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(_json_type(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class ArtifactStage(Base):
    __tablename__ = "artifact_stages"
    __table_args__ = (Index("ix_artifact_stages_check", "last_checked_at", "staged_at"),)

    key: Mapped[str] = mapped_column(String(512), primary_key=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    staged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    last_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class JobSeed(Base):
    __tablename__ = "job_seeds"
    __table_args__ = (
        UniqueConstraint("workspace_id", "job_id", "seed_key", name="ux_job_seed_identity"),
        Index("ix_job_seeds_claim", "workspace_id", "job_id", "status", "lease_expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    job_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    seed_key: Mapped[str] = mapped_column(String(160), nullable=False)
    seed_index: Mapped[int] = mapped_column(Integer, nullable=False)
    seed_json: Mapped[dict[str, Any]] = mapped_column(_json_type(), nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    claim_token: Mapped[Optional[uuid.UUID]] = mapped_column(Uuid(as_uuid=True))
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    billable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    extraction_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    cost_recorded_token: Mapped[Optional[uuid.UUID]] = mapped_column(Uuid(as_uuid=True))
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    llm_skipped: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    lead_id: Mapped[Optional[int]] = mapped_column(BigInteger, ForeignKey("leads.id", ondelete="SET NULL"))
    indexed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class CreditLedgerEntry(Base):
    __tablename__ = "credit_ledger"
    __table_args__ = (
        UniqueConstraint("workspace_id", "idempotency_key", name="ux_credit_ledger_ws_idempotency"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False, index=True
    )
    job_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL")
    )
    delta: Mapped[int] = mapped_column(Integer, nullable=False)
    balance_after: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(128))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(_json_type(), nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="ux_runs_workspace_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False, index=True
    )
    job_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL")
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    total_urls_processed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    successful_extractions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_extractions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)


class Lead(Base):
    __tablename__ = "leads"
    __table_args__ = (
        UniqueConstraint("workspace_id", "business_id", name="ux_leads_workspace_business"),
        Index("ix_leads_workspace_url", "workspace_id", "normalized_url"),
        UniqueConstraint("workspace_id", "id", name="ux_leads_workspace_id"),
        Index("ix_leads_workspace_score", "workspace_id", "score"),
        Index("ix_leads_workspace_priority", "workspace_id", "priority"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False, index=True
    )
    run_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("runs.id", ondelete="SET NULL"), index=True
    )

    business_name: Mapped[Optional[str]] = mapped_column(Text)
    phone: Mapped[Optional[str]] = mapped_column(Text)
    email: Mapped[Optional[str]] = mapped_column(Text)
    phone_source: Mapped[Optional[str]] = mapped_column(String(64))
    email_source: Mapped[Optional[str]] = mapped_column(String(64))
    phone_confidence: Mapped[Optional[float]] = mapped_column(Float)
    email_confidence: Mapped[Optional[float]] = mapped_column(Float)

    website_url: Mapped[Optional[str]] = mapped_column(Text)
    business_id: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("gen_random_uuid()::text"))
    branch_identity: Mapped[Optional[str]] = mapped_column(Text)
    normalized_url: Mapped[str] = mapped_column(Text, nullable=False)

    platform: Mapped[Optional[str]] = mapped_column(String(64))
    complexity: Mapped[Optional[str]] = mapped_column(String(32))
    load_speed: Mapped[Optional[str]] = mapped_column(String(32))

    city: Mapped[Optional[str]] = mapped_column(Text)
    state: Mapped[Optional[str]] = mapped_column(Text)
    category: Mapped[Optional[str]] = mapped_column(Text)

    score: Mapped[Optional[int]] = mapped_column(Integer)
    priority: Mapped[Optional[str]] = mapped_column(String(32))

    extraction_success: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    extracted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    outreach_sent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    outreach_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    notes: Mapped[Optional[str]] = mapped_column(Text)
    last_error: Mapped[Optional[str]] = mapped_column(Text)

    source: Mapped[Optional[str]] = mapped_column(String(64))
    osm_id: Mapped[Optional[str]] = mapped_column(String(128))
    osm_type: Mapped[Optional[str]] = mapped_column(String(32))
    latitude: Mapped[Optional[float]] = mapped_column(Float)
    longitude: Mapped[Optional[float]] = mapped_column(Float)
    address: Mapped[Optional[str]] = mapped_column(Text)
    opening_hours: Mapped[Optional[str]] = mapped_column(Text)
    country: Mapped[Optional[str]] = mapped_column(Text)

    owner_name: Mapped[Optional[str]] = mapped_column(Text)
    postal_code: Mapped[Optional[str]] = mapped_column(String(32))
    facebook_url: Mapped[Optional[str]] = mapped_column(Text)
    instagram_url: Mapped[Optional[str]] = mapped_column(Text)
    linkedin_url: Mapped[Optional[str]] = mapped_column(Text)
    twitter_url: Mapped[Optional[str]] = mapped_column(Text)
    youtube_url: Mapped[Optional[str]] = mapped_column(Text)
    whatsapp_url: Mapped[Optional[str]] = mapped_column(Text)
    contact_page_url: Mapped[Optional[str]] = mapped_column(Text)
    contact_form_url: Mapped[Optional[str]] = mapped_column(Text)
    google_maps_url: Mapped[Optional[str]] = mapped_column(Text)
    service_areas_json: Mapped[Optional[str]] = mapped_column(Text)

    status: Mapped[Optional[str]] = mapped_column(String(64))
    last_contacted: Mapped[Optional[str]] = mapped_column(String(64))
    next_follow_up: Mapped[Optional[str]] = mapped_column(String(64))
    assigned_to: Mapped[Optional[str]] = mapped_column(String(160))
    best_contact_method: Mapped[Optional[str]] = mapped_column(String(64))

    enrichment_status: Mapped[Optional[str]] = mapped_column(String(32))
    enrichment_source: Mapped[Optional[str]] = mapped_column(String(64))
    enrichment_confidence: Mapped[Optional[float]] = mapped_column(Float)
    enrichment_last_error: Mapped[Optional[str]] = mapped_column(Text)
    enrichment_last_checked_at: Mapped[Optional[str]] = mapped_column(String(64))


class IntelligenceObservation(Base):
    __tablename__ = "intelligence_observations"
    __table_args__ = (
        ForeignKeyConstraint(["workspace_id", "lead_id"], ["leads.workspace_id", "leads.id"],
                             ondelete="CASCADE", name="fk_observations_ws_lead"),
        Index("ix_observations_ws_lead", "workspace_id", "lead_id", "field"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    lead_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    field: Mapped[str] = mapped_column(String(128), nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    observed_at: Mapped[Optional[str]] = mapped_column(String(64))
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    method: Mapped[str] = mapped_column(String(64), nullable=False)
    verification_status: Mapped[str] = mapped_column(String(32), nullable=False)


class LeadTechnology(Base):
    __tablename__ = "lead_technologies"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "lead_id"],
            ["leads.workspace_id", "leads.id"],
            ondelete="CASCADE",
            name="fk_lead_technologies_ws_lead",
        ),
        Index("ix_lead_technologies_ws_lead", "workspace_id", "lead_id"),
        Index("ix_lead_technologies_ws_category", "workspace_id", "category"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    lead_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    technology_name: Mapped[str] = mapped_column(String(160), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    confidence: Mapped[int] = mapped_column(Integer, nullable=False)
    evidence_json: Mapped[list[Any]] = mapped_column(_json_type(), nullable=False, default=list)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class SeoAudit(Base):
    __tablename__ = "seo_audits"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "lead_id"],
            ["leads.workspace_id", "leads.id"],
            ondelete="CASCADE",
            name="fk_seo_audits_ws_lead",
        ),
        UniqueConstraint("workspace_id", "lead_id", name="ux_seo_audits_ws_lead"),
        UniqueConstraint("workspace_id", "id", name="ux_seo_audits_ws_id"),
        Index("ix_seo_audits_ws_score", "workspace_id", "site_score"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    lead_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    site_score: Mapped[int] = mapped_column(Integer, nullable=False)
    overall_health: Mapped[str] = mapped_column(String(32), nullable=False)
    total_pages_audited: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    html_pages: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_title: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_meta_description: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_h1: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_multiple_h1: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_noindex: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_canonical: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_json_ld: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_images_missing_alt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_duplicate_titles: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_duplicate_descriptions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_thin_content: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_mixed_content: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    robots_txt_detected: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sitemap_detected: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    severity_summary_json: Mapped[list[Any]] = mapped_column(_json_type(), nullable=False, default=list)
    raw_summary_json: Mapped[dict[str, Any]] = mapped_column(_json_type(), nullable=False, default=dict)
    audited_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class SeoPageAudit(Base):
    __tablename__ = "seo_page_audits"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "seo_audit_id"],
            ["seo_audits.workspace_id", "seo_audits.id"],
            ondelete="CASCADE",
            name="fk_seo_page_audits_ws_audit",
        ),
        Index("ix_seo_page_audits_ws_audit", "workspace_id", "seo_audit_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    seo_audit_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    page_type: Mapped[Optional[str]] = mapped_column(String(64))
    html_available: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    title_present: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    title_length: Mapped[Optional[int]] = mapped_column(Integer)
    meta_description_present: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    meta_description_length: Mapped[Optional[int]] = mapped_column(Integer)
    h1_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    h2_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    canonical_present: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    robots_meta: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    viewport_present: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    noindex: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    nofollow: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    word_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    image_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    images_missing_alt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    json_ld_present: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    schema_present: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    og_title_present: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    og_description_present: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    twitter_card_present: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    internal_link_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    health: Mapped[str] = mapped_column(String(32), nullable=False, default="Excellent")
    issues_json: Mapped[list[Any]] = mapped_column(_json_type(), nullable=False, default=list)


class VisualAudit(Base):
    __tablename__ = "visual_audits"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "lead_id"],
            ["leads.workspace_id", "leads.id"],
            ondelete="CASCADE",
            name="fk_visual_audits_ws_lead",
        ),
        UniqueConstraint("workspace_id", "lead_id", name="ux_visual_audits_ws_lead"),
        UniqueConstraint("workspace_id", "id", name="ux_visual_audits_ws_id"),
        Index("ix_visual_audits_ws_score", "workspace_id", "visual_score"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    lead_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    visual_score: Mapped[int] = mapped_column(Integer, nullable=False)
    visual_health_label: Mapped[str] = mapped_column(String(32), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    total_pages_audited: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_desktop_screenshot: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_mobile_screenshot: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_modern_design_signal: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_clutter_signal: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_weak_hierarchy_signal: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_weak_mobile_signal: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_weak_cta_signal: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_with_strong_brand_signal: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    llm_summary: Mapped[Optional[str]] = mapped_column(Text)
    raw_summary_json: Mapped[dict[str, Any]] = mapped_column(_json_type(), nullable=False, default=dict)
    audited_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class VisualPageAudit(Base):
    __tablename__ = "visual_page_audits"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "visual_audit_id"],
            ["visual_audits.workspace_id", "visual_audits.id"],
            ondelete="CASCADE",
            name="fk_visual_page_audits_ws_audit",
        ),
        Index("ix_visual_page_audits_ws_audit", "workspace_id", "visual_audit_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    visual_audit_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    page_type: Mapped[Optional[str]] = mapped_column(String(64))
    screenshot_available: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mobile_screenshot_available: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    screenshot_path: Mapped[Optional[str]] = mapped_column(Text)
    mobile_screenshot_path: Mapped[Optional[str]] = mapped_column(Text)
    screenshot_hash: Mapped[Optional[str]] = mapped_column(String(128))
    visual_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    layout_quality: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    readability_quality: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    branding_quality: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mobile_quality: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    conversion_quality: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    issues_json: Mapped[list[Any]] = mapped_column(_json_type(), nullable=False, default=list)
    strengths_json: Mapped[list[Any]] = mapped_column(_json_type(), nullable=False, default=list)
    evidence_json: Mapped[dict[str, Any]] = mapped_column(_json_type(), nullable=False, default=dict)


class LeadScoreRecord(Base):
    __tablename__ = "lead_scores"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "lead_id"],
            ["leads.workspace_id", "leads.id"],
            ondelete="CASCADE",
            name="fk_lead_scores_ws_lead",
        ),
        UniqueConstraint("workspace_id", "lead_id", name="ux_lead_scores_ws_lead"),
        Index("ix_lead_scores_ws_final", "workspace_id", "final_score"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    lead_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    final_score: Mapped[int] = mapped_column(Integer, nullable=False)
    priority_label: Mapped[str] = mapped_column(String(32), nullable=False)
    discovery_quality_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    contactability_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    technical_health_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    seo_health_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content_strength_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    trust_professionalism_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    outreach_potential_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    visual_presentation_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    dimension_reasons_json: Mapped[dict[str, Any]] = mapped_column(_json_type(), nullable=False, default=dict)
    top_positive_reasons_json: Mapped[list[Any]] = mapped_column(_json_type(), nullable=False, default=list)
    top_negative_reasons_json: Mapped[list[Any]] = mapped_column(_json_type(), nullable=False, default=list)
    recommended_outreach_angle: Mapped[str] = mapped_column(Text, nullable=False, default="")
    scored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class BusinessOpportunity(Base):
    __tablename__ = "business_opportunities"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "lead_id"],
            ["leads.workspace_id", "leads.id"],
            ondelete="CASCADE",
            name="fk_business_opportunities_ws_lead",
        ),
        Index("ix_business_opportunities_ws_lead", "workspace_id", "lead_id"),
        Index("ix_business_opportunities_ws_category", "workspace_id", "category"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    lead_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(String(160), nullable=False)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    severity: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    priority: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    business_impact: Mapped[str] = mapped_column(Text, nullable=False, default="")
    implementation_effort: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    recommended_services_json: Mapped[list[Any]] = mapped_column(_json_type(), nullable=False, default=list)
    evidence_json: Mapped[list[Any]] = mapped_column(_json_type(), nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class LeadEmbedding(Base):
    __tablename__ = "lead_embeddings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "lead_id"],
            ["leads.workspace_id", "leads.id"],
            ondelete="CASCADE",
            name="fk_lead_embeddings_ws_lead",
        ),
        Index("ix_lead_embeddings_ws_updated", "workspace_id", "updated_at"),
        Index(
            "ix_lead_embeddings_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        Index(
            "ix_lead_embeddings_search_vector",
            "search_vector",
            postgresql_using="gin",
        ),
    )

    lead_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    document_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    embedding_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    embedder_id: Mapped[str] = mapped_column(String(128), nullable=False)
    document_text: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(_json_type(), nullable=False, default=dict)
    embedding: Mapped[list[float]] = mapped_column(Vector(384), nullable=False)
    embedding_dim: Mapped[int] = mapped_column(Integer, nullable=False, default=384)
    search_vector: Mapped[Any] = mapped_column(
        TSVECTOR,
        Computed("to_tsvector('english', coalesce(document_text, ''))", persisted=True),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class ChatSession(Base):
    __tablename__ = "chat_sessions"
    __table_args__ = (
        UniqueConstraint("workspace_id", "session_id", name="ux_chat_sessions_ws_session"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_id: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "session_id"],
            ["chat_sessions.workspace_id", "chat_sessions.session_id"],
            ondelete="CASCADE",
            name="fk_chat_messages_ws_session",
        ),
        Index("ix_chat_messages_ws_session_created", "workspace_id", "session_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    session_id: Mapped[str] = mapped_column(String(128), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    retrieved_lead_ids_json: Mapped[list[int]] = mapped_column(_json_type(), nullable=False, default=list)
    intent: Mapped[Optional[str]] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class WebsiteEnrichmentCache(Base):
    __tablename__ = "website_enrichment_cache"

    query_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    website_url: Mapped[Optional[str]] = mapped_column(Text)
    source: Mapped[Optional[str]] = mapped_column(String(64))
    confidence: Mapped[Optional[float]] = mapped_column(Float)
    error: Mapped[Optional[str]] = mapped_column(Text)
    checked_at: Mapped[float] = mapped_column(Float, nullable=False)
