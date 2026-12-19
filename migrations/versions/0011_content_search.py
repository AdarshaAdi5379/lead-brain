"""Bounded searchable document text. Old documents retain title and URL search."""
from alembic import op

revision = "0011_content_search"
down_revision = "0010_datasets"


def upgrade():
    op.execute("ALTER TABLE documents ADD COLUMN search_text text NOT NULL DEFAULT ''")
    op.execute("""CREATE INDEX ix_document_terms ON documents USING gin(
        to_tsvector('simple', coalesce(title,'') || ' ' || final_url || ' ' || search_text))""")
    op.execute("""CREATE INDEX ix_dataset_terms ON dataset_records USING gin(
        to_tsvector('simple', data))""")


def downgrade():
    op.drop_index("ix_dataset_terms", table_name="dataset_records")
    op.drop_index("ix_document_terms", table_name="documents")
    op.drop_column("documents", "search_text")
