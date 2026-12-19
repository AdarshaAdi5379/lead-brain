"""Versioned extraction results and document checkpoints."""
from alembic import op

revision = "0010_datasets"
down_revision = "0009_acquisition"


def upgrade():
    op.execute("""
        CREATE TABLE datasets (
            workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            id uuid NOT NULL, latest integer NOT NULL DEFAULT 0,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY(workspace_id,id)
        )""")
    op.execute("""
        CREATE TABLE dataset_versions (
            workspace_id uuid NOT NULL, dataset_id uuid NOT NULL, version integer NOT NULL,
            job_id uuid NOT NULL, schema_json jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY(workspace_id,dataset_id,version), UNIQUE(workspace_id,job_id),
            FOREIGN KEY(workspace_id,dataset_id) REFERENCES datasets(workspace_id,id) ON DELETE CASCADE,
            FOREIGN KEY(workspace_id,job_id) REFERENCES jobs(workspace_id,id) ON DELETE CASCADE
        )""")
    op.execute("""
        CREATE TABLE dataset_records (
            id bigserial PRIMARY KEY, workspace_id uuid NOT NULL, job_id uuid NOT NULL,
            record_key text NOT NULL, data jsonb NOT NULL, evidence jsonb NOT NULL,
            issues jsonb NOT NULL, status text NOT NULL,
            UNIQUE(workspace_id,job_id,record_key),
            FOREIGN KEY(workspace_id,job_id) REFERENCES dataset_versions(workspace_id,job_id) ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_dataset_page ON dataset_records(workspace_id,job_id,id)")
    op.execute("CREATE UNIQUE INDEX ux_dataset_source ON documents(workspace_id,item_id)")
    op.execute("""
        CREATE TABLE dataset_documents (
            workspace_id uuid NOT NULL, job_id uuid NOT NULL, item_id bigint NOT NULL,
            status text NOT NULL, PRIMARY KEY(workspace_id,job_id,item_id),
            FOREIGN KEY(workspace_id,job_id) REFERENCES dataset_versions(workspace_id,job_id) ON DELETE CASCADE,
            FOREIGN KEY(workspace_id,item_id) REFERENCES documents(workspace_id,item_id) ON DELETE CASCADE
        )""")


def downgrade():
    op.drop_table("dataset_documents")
    op.drop_index("ux_dataset_source", table_name="documents")
    op.drop_table("dataset_records")
    op.drop_table("dataset_versions")
    op.drop_table("datasets")
