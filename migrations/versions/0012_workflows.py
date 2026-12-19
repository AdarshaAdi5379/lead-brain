"""Workspace policies, recurring task definitions and idempotent run history."""
from alembic import op

revision = "0012_workflows"
down_revision = "0011_content_search"


def upgrade():
    op.execute("""CREATE TABLE task_settings (
        workspace_id uuid PRIMARY KEY REFERENCES workspaces ON DELETE CASCADE,
        config jsonb NOT NULL)""")
    op.execute("""CREATE TABLE workflows (
        id uuid PRIMARY KEY, workspace_id uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
        owner_id uuid REFERENCES users ON DELETE SET NULL, name text NOT NULL, spec jsonb NOT NULL,
        minutes integer NOT NULL, due timestamptz, created_at timestamptz NOT NULL DEFAULT now(),
        last_digest text, last_job uuid, error text, UNIQUE(workspace_id,id))""")
    op.execute("CREATE INDEX workflow_due ON workflows(due) WHERE due IS NOT NULL")
    op.execute("""CREATE TABLE workflow_runs (
        workspace_id uuid NOT NULL, workflow_id uuid NOT NULL, slot text NOT NULL,
        job_id uuid NOT NULL UNIQUE, created_at timestamptz NOT NULL DEFAULT now(),
        change text, digest text, PRIMARY KEY(workflow_id,slot),
        FOREIGN KEY(workspace_id,workflow_id) REFERENCES workflows(workspace_id,id) ON DELETE CASCADE,
        FOREIGN KEY(workspace_id,job_id) REFERENCES jobs(workspace_id,id) ON DELETE CASCADE)""")


def downgrade():
    op.drop_table("workflow_runs")
    op.drop_table("workflows")
    op.drop_table("task_settings")
