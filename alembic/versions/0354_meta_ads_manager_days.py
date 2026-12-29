"""Independent, append-only Ads Manager account reporting days."""

import sqlalchemy as sa

from alembic import op

revision = "0354_meta_ads_manager_days"
down_revision = "0353_field_repeat_requests"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "meta_ads_manager_days",
        sa.Column("account_id", sa.String(20), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
    )


def downgrade():
    # An application rollback can leave the table intact. Never erase daily evidence.
    if op.get_bind().execute(sa.text("SELECT 1 FROM meta_ads_manager_days LIMIT 1")).first():
        raise RuntimeError("Retain the Ads Manager reporting table while it contains evidence.")
    op.drop_table("meta_ads_manager_days")
