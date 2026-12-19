"""Initial multi-tenant PostgreSQL + pgvector schema.

Revision ID: 0001_initial_pgvector
Revises:
Create Date: 2026-12-04
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision = "0001_initial_pgvector"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "workspaces",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("slug", sa.String(120), nullable=False, unique=True),
        sa.Column("clerk_org_id", sa.String(128), unique=True),
        sa.Column("plan_tier", sa.String(32), nullable=False, server_default="free"),
        sa.Column("credit_balance", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )

    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("clerk_user_id", sa.String(128), unique=True),
        sa.Column("email", sa.String(320), nullable=False, unique=True),
        sa.Column("full_name", sa.String(160)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )

    op.create_table(
        "workspace_members",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role", sa.String(32), nullable=False, server_default="member"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("workspace_id", "user_id", name="ux_workspace_members_ws_user"),
    )
    op.create_index("ix_workspace_members_workspace_id", "workspace_members", ["workspace_id"])
    op.create_index("ix_workspace_members_user_id", "workspace_members", ["user_id"])

    op.create_table(
        "subscriptions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("external_customer_id", sa.String(128)),
        sa.Column("external_subscription_id", sa.String(128), unique=True),
        sa.Column("plan_tier", sa.String(32), nullable=False, server_default="starter"),
        sa.Column("status", sa.String(32), nullable=False, server_default="active"),
        sa.Column("monthly_credits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("current_period_start", sa.DateTime(timezone=True)),
        sa.Column("current_period_end", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_subscriptions_workspace_id", "subscriptions", ["workspace_id"])

    op.create_table(
        "jobs",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_by_user_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("job_type", sa.String(64), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="queued"),
        sa.Column("total_items", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("processed_items", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_items", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text()),
        sa.Column("params_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_jobs_workspace_id", "jobs", ["workspace_id"])
    op.create_index("ix_jobs_status", "jobs", ["status"])

    op.create_table(
        "credit_ledger",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("job_id", sa.Uuid(as_uuid=True), sa.ForeignKey("jobs.id", ondelete="SET NULL")),
        sa.Column("delta", sa.Integer(), nullable=False),
        sa.Column("balance_after", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(64), nullable=False),
        sa.Column("idempotency_key", sa.String(128)),
        sa.Column("metadata_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("workspace_id", "idempotency_key", name="ux_credit_ledger_ws_idempotency"),
    )
    op.create_index("ix_credit_ledger_workspace_id", "credit_ledger", ["workspace_id"])

    op.create_table(
        "runs",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("job_id", sa.Uuid(as_uuid=True), sa.ForeignKey("jobs.id", ondelete="SET NULL")),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("total_urls_processed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("successful_extractions", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_extractions", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.UniqueConstraint("workspace_id", "id", name="ux_runs_workspace_id"),
    )
    op.create_index("ix_runs_workspace_id", "runs", ["workspace_id"])

    op.create_table(
        "leads",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("run_id", sa.BigInteger(), sa.ForeignKey("runs.id", ondelete="SET NULL")),
        sa.Column("business_name", sa.Text()),
        sa.Column("phone", sa.Text()),
        sa.Column("email", sa.Text()),
        sa.Column("phone_source", sa.String(64)),
        sa.Column("email_source", sa.String(64)),
        sa.Column("phone_confidence", sa.Float()),
        sa.Column("email_confidence", sa.Float()),
        sa.Column("website_url", sa.Text()),
        sa.Column("normalized_url", sa.Text(), nullable=False),
        sa.Column("platform", sa.String(64)),
        sa.Column("complexity", sa.String(32)),
        sa.Column("load_speed", sa.String(32)),
        sa.Column("city", sa.Text()),
        sa.Column("state", sa.Text()),
        sa.Column("category", sa.Text()),
        sa.Column("score", sa.Integer()),
        sa.Column("priority", sa.String(32)),
        sa.Column("extraction_success", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("extracted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("outreach_sent", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("outreach_sent_at", sa.DateTime(timezone=True)),
        sa.Column("notes", sa.Text()),
        sa.Column("last_error", sa.Text()),
        sa.Column("source", sa.String(64)),
        sa.Column("osm_id", sa.String(128)),
        sa.Column("osm_type", sa.String(32)),
        sa.Column("latitude", sa.Float()),
        sa.Column("longitude", sa.Float()),
        sa.Column("address", sa.Text()),
        sa.Column("opening_hours", sa.Text()),
        sa.Column("country", sa.Text()),
        sa.Column("owner_name", sa.Text()),
        sa.Column("postal_code", sa.String(32)),
        sa.Column("facebook_url", sa.Text()),
        sa.Column("instagram_url", sa.Text()),
        sa.Column("linkedin_url", sa.Text()),
        sa.Column("twitter_url", sa.Text()),
        sa.Column("youtube_url", sa.Text()),
        sa.Column("whatsapp_url", sa.Text()),
        sa.Column("contact_page_url", sa.Text()),
        sa.Column("contact_form_url", sa.Text()),
        sa.Column("google_maps_url", sa.Text()),
        sa.Column("service_areas_json", sa.Text()),
        sa.Column("status", sa.String(64)),
        sa.Column("last_contacted", sa.String(64)),
        sa.Column("next_follow_up", sa.String(64)),
        sa.Column("assigned_to", sa.String(160)),
        sa.Column("best_contact_method", sa.String(64)),
        sa.Column("enrichment_status", sa.String(32)),
        sa.Column("enrichment_source", sa.String(64)),
        sa.Column("enrichment_confidence", sa.Float()),
        sa.Column("enrichment_last_error", sa.Text()),
        sa.Column("enrichment_last_checked_at", sa.String(64)),
        sa.UniqueConstraint("workspace_id", "normalized_url", name="ux_leads_workspace_normalized_url"),
        sa.UniqueConstraint("workspace_id", "id", name="ux_leads_workspace_id"),
    )
    op.create_index("ix_leads_workspace_id", "leads", ["workspace_id"])
    op.create_index("ix_leads_run_id", "leads", ["run_id"])
    op.create_index("ix_leads_workspace_score", "leads", ["workspace_id", "score"])
    op.create_index("ix_leads_workspace_priority", "leads", ["workspace_id", "priority"])

    op.create_table(
        "lead_technologies",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("lead_id", sa.BigInteger(), nullable=False),
        sa.Column("technology_name", sa.String(160), nullable=False),
        sa.Column("category", sa.String(64), nullable=False),
        sa.Column("confidence", sa.Integer(), nullable=False),
        sa.Column("evidence_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(
            ["workspace_id", "lead_id"],
            ["leads.workspace_id", "leads.id"],
            ondelete="CASCADE",
            name="fk_lead_technologies_ws_lead",
        ),
    )
    op.create_index("ix_lead_technologies_ws_lead", "lead_technologies", ["workspace_id", "lead_id"])
    op.create_index("ix_lead_technologies_ws_category", "lead_technologies", ["workspace_id", "category"])

    op.create_table(
        "seo_audits",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("lead_id", sa.BigInteger(), nullable=False),
        sa.Column("site_score", sa.Integer(), nullable=False),
        sa.Column("overall_health", sa.String(32), nullable=False),
        sa.Column("total_pages_audited", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("html_pages", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_title", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_meta_description", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_h1", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_multiple_h1", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_noindex", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_canonical", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_json_ld", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_images_missing_alt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_duplicate_titles", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_duplicate_descriptions", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_thin_content", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_mixed_content", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("robots_txt_detected", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sitemap_detected", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("severity_summary_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("raw_summary_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("audited_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(
            ["workspace_id", "lead_id"],
            ["leads.workspace_id", "leads.id"],
            ondelete="CASCADE",
            name="fk_seo_audits_ws_lead",
        ),
        sa.UniqueConstraint("workspace_id", "lead_id", name="ux_seo_audits_ws_lead"),
        sa.UniqueConstraint("workspace_id", "id", name="ux_seo_audits_ws_id"),
    )
    op.create_index("ix_seo_audits_ws_score", "seo_audits", ["workspace_id", "site_score"])

    op.create_table(
        "seo_page_audits",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("seo_audit_id", sa.BigInteger(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("page_type", sa.String(64)),
        sa.Column("html_available", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("title_present", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("title_length", sa.Integer()),
        sa.Column("meta_description_present", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("meta_description_length", sa.Integer()),
        sa.Column("h1_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("h2_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("canonical_present", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("robots_meta", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("viewport_present", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("noindex", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("nofollow", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("word_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("image_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("images_missing_alt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("json_ld_present", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("schema_present", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("og_title_present", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("og_description_present", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("twitter_card_present", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("internal_link_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("health", sa.String(32), nullable=False, server_default="Excellent"),
        sa.Column("issues_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.ForeignKeyConstraint(
            ["workspace_id", "seo_audit_id"],
            ["seo_audits.workspace_id", "seo_audits.id"],
            ondelete="CASCADE",
            name="fk_seo_page_audits_ws_audit",
        ),
    )
    op.create_index("ix_seo_page_audits_ws_audit", "seo_page_audits", ["workspace_id", "seo_audit_id"])

    op.create_table(
        "visual_audits",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("lead_id", sa.BigInteger(), nullable=False),
        sa.Column("visual_score", sa.Integer(), nullable=False),
        sa.Column("visual_health_label", sa.String(32), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False, server_default=""),
        sa.Column("total_pages_audited", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_desktop_screenshot", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_mobile_screenshot", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_modern_design_signal", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_clutter_signal", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_weak_hierarchy_signal", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_weak_mobile_signal", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_weak_cta_signal", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_with_strong_brand_signal", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("llm_summary", sa.Text()),
        sa.Column("raw_summary_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("audited_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(
            ["workspace_id", "lead_id"],
            ["leads.workspace_id", "leads.id"],
            ondelete="CASCADE",
            name="fk_visual_audits_ws_lead",
        ),
        sa.UniqueConstraint("workspace_id", "lead_id", name="ux_visual_audits_ws_lead"),
        sa.UniqueConstraint("workspace_id", "id", name="ux_visual_audits_ws_id"),
    )
    op.create_index("ix_visual_audits_ws_score", "visual_audits", ["workspace_id", "visual_score"])

    op.create_table(
        "visual_page_audits",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("visual_audit_id", sa.BigInteger(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("page_type", sa.String(64)),
        sa.Column("screenshot_available", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("mobile_screenshot_available", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("screenshot_path", sa.Text()),
        sa.Column("mobile_screenshot_path", sa.Text()),
        sa.Column("screenshot_hash", sa.String(128)),
        sa.Column("visual_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("layout_quality", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("readability_quality", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("branding_quality", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("mobile_quality", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("conversion_quality", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("confidence", sa.Float(), nullable=False, server_default="0"),
        sa.Column("issues_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("strengths_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("evidence_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.ForeignKeyConstraint(
            ["workspace_id", "visual_audit_id"],
            ["visual_audits.workspace_id", "visual_audits.id"],
            ondelete="CASCADE",
            name="fk_visual_page_audits_ws_audit",
        ),
    )
    op.create_index("ix_visual_page_audits_ws_audit", "visual_page_audits", ["workspace_id", "visual_audit_id"])

    op.create_table(
        "lead_scores",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("lead_id", sa.BigInteger(), nullable=False),
        sa.Column("final_score", sa.Integer(), nullable=False),
        sa.Column("priority_label", sa.String(32), nullable=False),
        sa.Column("discovery_quality_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("contactability_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("technical_health_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("seo_health_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("content_strength_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("trust_professionalism_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("outreach_potential_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("visual_presentation_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("dimension_reasons_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("top_positive_reasons_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("top_negative_reasons_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("recommended_outreach_angle", sa.Text(), nullable=False, server_default=""),
        sa.Column("scored_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(
            ["workspace_id", "lead_id"],
            ["leads.workspace_id", "leads.id"],
            ondelete="CASCADE",
            name="fk_lead_scores_ws_lead",
        ),
        sa.UniqueConstraint("workspace_id", "lead_id", name="ux_lead_scores_ws_lead"),
    )
    op.create_index("ix_lead_scores_ws_final", "lead_scores", ["workspace_id", "final_score"])

    op.create_table(
        "business_opportunities",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("lead_id", sa.BigInteger(), nullable=False),
        sa.Column("category", sa.String(64), nullable=False),
        sa.Column("label", sa.String(160), nullable=False),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.Column("severity", sa.String(32), nullable=False),
        sa.Column("confidence", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("priority", sa.String(64), nullable=False, server_default=""),
        sa.Column("business_impact", sa.Text(), nullable=False, server_default=""),
        sa.Column("implementation_effort", sa.String(64), nullable=False, server_default=""),
        sa.Column("recommended_services_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("evidence_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(
            ["workspace_id", "lead_id"],
            ["leads.workspace_id", "leads.id"],
            ondelete="CASCADE",
            name="fk_business_opportunities_ws_lead",
        ),
    )
    op.create_index("ix_business_opportunities_ws_lead", "business_opportunities", ["workspace_id", "lead_id"])
    op.create_index("ix_business_opportunities_ws_category", "business_opportunities", ["workspace_id", "category"])

    op.create_table(
        "lead_embeddings",
        sa.Column("lead_id", sa.BigInteger(), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("document_hash", sa.String(128), nullable=False),
        sa.Column("embedding_hash", sa.String(128), nullable=False),
        sa.Column("embedder_id", sa.String(128), nullable=False),
        sa.Column("document_text", sa.Text(), nullable=False),
        sa.Column("metadata_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("embedding", Vector(384), nullable=False),
        sa.Column("embedding_dim", sa.Integer(), nullable=False, server_default="384"),
        sa.Column(
            "search_vector",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('english', coalesce(document_text, ''))", persisted=True),
            nullable=False,
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(
            ["workspace_id", "lead_id"],
            ["leads.workspace_id", "leads.id"],
            ondelete="CASCADE",
            name="fk_lead_embeddings_ws_lead",
        ),
    )
    op.create_index("ix_lead_embeddings_workspace_id", "lead_embeddings", ["workspace_id"])
    op.create_index("ix_lead_embeddings_ws_updated", "lead_embeddings", ["workspace_id", "updated_at"])
    op.execute(
        "CREATE INDEX ix_lead_embeddings_embedding_hnsw "
        "ON lead_embeddings USING hnsw (embedding vector_cosine_ops) "
        "WITH (m = 16, ef_construction = 64)"
    )
    op.create_index(
        "ix_lead_embeddings_search_vector",
        "lead_embeddings",
        ["search_vector"],
        postgresql_using="gin",
    )

    op.create_table(
        "chat_sessions",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("session_id", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("workspace_id", "session_id", name="ux_chat_sessions_ws_session"),
    )
    op.create_index("ix_chat_sessions_workspace_id", "chat_sessions", ["workspace_id"])

    op.create_table(
        "chat_messages",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("session_id", sa.String(128), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("retrieved_lead_ids_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("intent", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(
            ["workspace_id", "session_id"],
            ["chat_sessions.workspace_id", "chat_sessions.session_id"],
            ondelete="CASCADE",
            name="fk_chat_messages_ws_session",
        ),
    )
    op.create_index(
        "ix_chat_messages_ws_session_created",
        "chat_messages",
        ["workspace_id", "session_id", "created_at"],
    )

    op.create_table(
        "website_enrichment_cache",
        sa.Column("query_key", sa.String(128), primary_key=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("website_url", sa.Text()),
        sa.Column("source", sa.String(64)),
        sa.Column("confidence", sa.Float()),
        sa.Column("error", sa.Text()),
        sa.Column("checked_at", sa.Float(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("website_enrichment_cache")
    op.drop_table("chat_messages")
    op.drop_table("chat_sessions")
    op.drop_table("lead_embeddings")
    op.drop_table("business_opportunities")
    op.drop_table("lead_scores")
    op.drop_table("visual_page_audits")
    op.drop_table("visual_audits")
    op.drop_table("seo_page_audits")
    op.drop_table("seo_audits")
    op.drop_table("lead_technologies")
    op.drop_table("leads")
    op.drop_table("runs")
    op.drop_table("credit_ledger")
    op.drop_table("jobs")
    op.drop_table("subscriptions")
    op.drop_table("workspace_members")
    op.drop_table("users")
    op.drop_table("workspaces")
