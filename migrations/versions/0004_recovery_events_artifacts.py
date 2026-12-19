"""Discovery leases, durable job events, and screenshot cleanup manifests.

Revision ID: 0004_recovery_events_artifacts
Revises: 0003_job_seed_execution
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_recovery_events_artifacts"
down_revision = "0003_job_seed_execution"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("discovery_status", sa.String(32)))
    op.add_column("jobs", sa.Column("discovery_claim_token", sa.Uuid(as_uuid=True)))
    op.add_column("jobs", sa.Column("discovery_lease_expires_at", sa.DateTime(timezone=True)))
    op.create_table(
        "job_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("job_id", sa.Uuid(as_uuid=True), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("payload_json", sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_job_events_workspace_job_id", "job_events", ["workspace_id", "job_id", "id"])
    op.create_table(
        "artifact_stages",
        sa.Column("key", sa.String(512), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("staged_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("last_checked_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_artifact_stages_check", "artifact_stages", ["last_checked_at", "staged_at"])


def downgrade() -> None:
    op.drop_index("ix_artifact_stages_check", table_name="artifact_stages")
    op.drop_table("artifact_stages")
    op.drop_index("ix_job_events_workspace_job_id", table_name="job_events")
    op.drop_table("job_events")
    op.drop_column("jobs", "discovery_lease_expires_at")
    op.drop_column("jobs", "discovery_claim_token")
    op.drop_column("jobs", "discovery_status")
