"""Schedule reads of existing production orders, including historical pending add-ons."""

import sqlalchemy as sa

from alembic import op

revision = "0337_middesk_verify_sync"
down_revision = "0336_middesk_verify_access"
branch_labels = None
depends_on = None

TABLE = "middesk_verify_runs"
INDEX = "ix_middesk_verify_runs_next_sync_at"


def upgrade() -> None:
    for column in ("last_synced_at", "next_sync_at", "sync_lease_until"):
        op.add_column(TABLE, sa.Column(column, sa.DateTime(timezone=True), nullable=True))
    op.add_column(TABLE, sa.Column("sync_failures", sa.Integer(), nullable=False, server_default="0"))
    op.create_index(INDEX, TABLE, ["next_sync_at"])
    op.create_table(
        "middesk_verify_events",
        sa.Column("fingerprint", sa.String(64), primary_key=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    # A completed Verify receipt may still have outstanding risk orders. Do not
    # fabricate a last sync from the local order or provider modification date.
    runs = sa.table(
        TABLE, sa.column("status", sa.String()), sa.column("provider_business_id", sa.Uuid()),
        sa.column("research", sa.JSON()), sa.column("next_sync_at", sa.DateTime(timezone=True)),
    )
    outstanding = ("pending", "submitting", "submission_unconfirmed")
    products = ("web_analysis", "industry_classification", "tax_liens", "ucc_liens", "litigations", "bankruptcies")
    research = runs.c.research
    op.execute(runs.update().where(
        runs.c.provider_business_id.is_not(None),
        sa.or_(
            runs.c.status.in_(outstanding),
            research["ucc"]["status"].as_string().in_(outstanding),
            *(research["product_states"][key]["status"].as_string().in_(outstanding) for key in products),
        ),
    ).values(next_sync_at=sa.func.now()))


def downgrade() -> None:
    op.drop_table("middesk_verify_events")
    op.drop_index(INDEX, table_name=TABLE)
    for column in ("sync_failures", "sync_lease_until", "next_sync_at", "last_synced_at"):
        op.drop_column(TABLE, column)
