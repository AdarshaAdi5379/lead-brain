"""Durable URL frontier and normalized document metadata."""
from alembic import op

revision = "0009_acquisition"
down_revision = "0008_task_spec"


def upgrade():
    op.execute("CREATE UNIQUE INDEX ux_jobs_workspace_acquisition ON jobs(workspace_id,id)")
    op.execute("""
        CREATE TABLE crawl_frontier (
          id bigserial PRIMARY KEY, workspace_id uuid NOT NULL, job_id uuid NOT NULL,
          url text NOT NULL, depth integer NOT NULL, source jsonb NOT NULL,
          status text NOT NULL DEFAULT 'pending', attempts integer NOT NULL DEFAULT 0,
          UNIQUE(workspace_id,job_id,url), UNIQUE(workspace_id,job_id,id),
          FOREIGN KEY(workspace_id,job_id) REFERENCES jobs(workspace_id,id) ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_frontier_pending ON crawl_frontier(workspace_id,job_id,status,depth,id)")
    op.execute("""
        CREATE TABLE documents (
          item_id bigint PRIMARY KEY, workspace_id uuid NOT NULL, job_id uuid NOT NULL,
          final_url text NOT NULL, retrieved_at timestamptz NOT NULL DEFAULT now(),
          status text NOT NULL, http_status integer, media_type text,
          content_hash text, size_bytes integer NOT NULL, artifact_key text,
          freshness jsonb NOT NULL, title text, engine text NOT NULL,
          FOREIGN KEY(workspace_id,job_id,item_id)
            REFERENCES crawl_frontier(workspace_id,job_id,id) ON DELETE CASCADE
        )""")


def downgrade():
    op.drop_table("documents")
    op.drop_table("crawl_frontier")
    op.drop_index("ux_jobs_workspace_acquisition", table_name="jobs")
