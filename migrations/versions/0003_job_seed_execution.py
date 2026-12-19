"""Durable per-seed claims and publication state.

Revision ID: 0003_job_seed_execution
Revises: 0002_workspace_api_keys
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_job_seed_execution"
down_revision = "0002_workspace_api_keys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "job_seeds",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("job_id", sa.Uuid(as_uuid=True), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seed_key", sa.String(160), nullable=False),
        sa.Column("seed_index", sa.Integer(), nullable=False),
        sa.Column("seed_json", sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql"), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("claim_token", sa.Uuid(as_uuid=True)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("billable", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("extraction_ok", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("cost_recorded_token", sa.Uuid(as_uuid=True)),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("llm_skipped", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("lead_id", sa.BigInteger(), sa.ForeignKey("leads.id", ondelete="SET NULL")),
        sa.Column("indexed_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text()),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("workspace_id", "job_id", "seed_key", name="ux_job_seed_identity"),
    )
    op.create_index("ix_job_seeds_claim", "job_seeds", ["workspace_id", "job_id", "status", "lease_expires_at"])


def downgrade() -> None:
    op.drop_index("ix_job_seeds_claim", table_name="job_seeds")
    op.drop_table("job_seeds")
