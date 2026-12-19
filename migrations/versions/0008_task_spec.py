"""Optional immutable submission snapshot on the existing workspace job."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0008_task_spec"
down_revision = "0007_managed"


def upgrade():
    op.add_column("jobs", sa.Column("task_spec", JSONB(), nullable=True))


def downgrade():
    op.drop_column("jobs", "task_spec")
