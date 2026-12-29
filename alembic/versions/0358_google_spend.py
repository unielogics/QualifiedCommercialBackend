"""Store only the latest reconciled Google delivery snapshot."""

import sqlalchemy as sa

from alembic import op

revision = "0358_google_spend"
down_revision = "0357_search_counters"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "google_spend_cache",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("account_id", sa.String(10), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_through", sa.Date(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_google_spend_singleton"),
    )


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM google_spend_cache LIMIT 1")).first():
        raise RuntimeError("Keep Google spend evidence during an application rollback.")
    op.drop_table("google_spend_cache")
