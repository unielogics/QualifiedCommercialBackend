"""Cache read-only Meta ad delivery and last successful coverage by account."""

import sqlalchemy as sa

from alembic import op

revision = "0341_meta_ads_reporting"
down_revision = "0340_audit_bank_cadence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "meta_ads_sync",
        sa.Column("account_id", sa.String(32), primary_key=True),
        sa.Column("timezone", sa.String(128)),
        sa.Column("currency", sa.String(3)),
        sa.Column("coverage_from", sa.Date()),
        sa.Column("coverage_to", sa.Date()),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("last_synced_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String(24)),
    )
    op.create_table(
        "meta_ad_delivery",
        sa.Column("account_id", sa.String(32), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("ad_id", sa.String(32), primary_key=True),
        sa.Column("spend", sa.Numeric(22, 6), nullable=False),
        sa.Column("link_clicks", sa.BigInteger()),
        sa.Column("outbound_clicks", sa.BigInteger()),
    )


def downgrade() -> None:
    op.drop_table("meta_ad_delivery")
    op.drop_table("meta_ads_sync")
