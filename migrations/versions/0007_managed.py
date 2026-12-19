"""Managed accounts, reconciliation and durable usage counters."""
from alembic import op

revision = "0007_managed"
down_revision = "0006_business_identity"


def upgrade():
    op.execute("""
        CREATE TABLE managed_accounts (
          workspace_id uuid PRIMARY KEY REFERENCES workspaces ON DELETE CASCADE,
          customer_id text UNIQUE,
          reconcile_after timestamptz NOT NULL DEFAULT now(),
          reconciled_at timestamptz,
          pending_checkout text,
          pending_until timestamptz,
          consent_origin text,
          consent_actor uuid REFERENCES users ON DELETE SET NULL,
          consent_at timestamptz
        )
    """)
    op.execute("""
        CREATE TABLE managed_usage (
          workspace_id uuid REFERENCES workspaces ON DELETE CASCADE,
          month date NOT NULL,
          chats integer NOT NULL DEFAULT 0,
          requests integer NOT NULL DEFAULT 0,
          PRIMARY KEY(workspace_id, month)
        )
    """)


def downgrade():
    op.drop_table("managed_usage")
    op.drop_table("managed_accounts")
