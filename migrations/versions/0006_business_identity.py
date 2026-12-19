from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_business_identity"
down_revision = "0005_intelligence_observations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Volatile default assigns a different identifier to every existing row.
    op.add_column("leads", sa.Column("business_id", sa.Text(), nullable=False,
                                    server_default=sa.text("gen_random_uuid()::text")))
    op.add_column("leads", sa.Column("branch_identity", sa.Text()))
    op.create_unique_constraint("ux_leads_workspace_business", "leads", ["workspace_id", "business_id"])
    op.create_index("ix_leads_workspace_url", "leads", ["workspace_id", "normalized_url"])
    op.drop_constraint("ux_leads_workspace_normalized_url", "leads", type_="unique")

    # Preserve the pre-resolution branch description for future seed matching.
    from types import SimpleNamespace
    from src.storage.identity import branch_identity
    from src.storage.evidence import project_evidence

    db = op.get_bind()
    leads = sa.Table("leads", sa.MetaData(), autoload_with=db)
    observations = sa.Table("intelligence_observations", sa.MetaData(), autoload_with=db)
    for row in db.execute(sa.select(leads)).mappings():
        history = db.execute(sa.select(observations).where(
            observations.c.workspace_id == row.workspace_id,
            observations.c.lead_id == row.id,
        ).order_by(observations.c.id)).mappings().all()
        values = project_evidence(dict(row), history)["lead"]
        changes = {key: values[key] for key in row if values[key] != row[key]}
        changes["branch_identity"] = branch_identity(SimpleNamespace(**row))
        db.execute(leads.update().where(leads.c.id == row.id,
                                       leads.c.workspace_id == row.workspace_id).values(**changes))

    for field in ("business_name", "osm_id"):
        op.create_index(f"ix_leads_workspace_{field}", "leads",
                        ["workspace_id", sa.text(f"(branch_identity::jsonb ->> '{field}')")])


def downgrade() -> None:
    # Refuse a lossy downgrade if branches now share a website.
    op.create_unique_constraint("ux_leads_workspace_normalized_url", "leads", ["workspace_id", "normalized_url"])
    op.drop_index("ix_leads_workspace_url", table_name="leads")
    op.drop_constraint("ux_leads_workspace_business", "leads", type_="unique")
    op.drop_column("leads", "branch_identity")
    op.drop_column("leads", "business_id")
