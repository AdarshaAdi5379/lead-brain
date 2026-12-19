"""Add tenant-scoped page-backed intelligence observations.

Revision ID: 0005_intelligence_observations
Revises: 0004_recovery_events_artifacts
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_intelligence_observations"
down_revision = "0004_recovery_events_artifacts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "intelligence_observations",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("lead_id", sa.BigInteger(), nullable=False),
        sa.Column("field", sa.String(128), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.Column("observed_at", sa.String(64)),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("method", sa.String(64), nullable=False),
        sa.Column("verification_status", sa.String(32), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id", "lead_id"], ["leads.workspace_id", "leads.id"],
                                ondelete="CASCADE", name="fk_observations_ws_lead"),
    )
    op.create_index("ix_observations_ws_lead", "intelligence_observations", ["workspace_id", "lead_id", "field"])


def downgrade() -> None:
    op.drop_index("ix_observations_ws_lead", table_name="intelligence_observations")
    op.drop_table("intelligence_observations")
