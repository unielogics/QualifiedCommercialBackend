"""Reuse recent public UltraFlex Smart Populate results."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0328_middesk_prefill_cache"
down_revision = "0327_partner_file_comments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "middesk_prefill_cache",
        sa.Column("fingerprint", sa.String(64), primary_key=True),
        sa.Column("result", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_middesk_prefill_cache_expires_at", "middesk_prefill_cache", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_middesk_prefill_cache_expires_at", table_name="middesk_prefill_cache")
    op.drop_table("middesk_prefill_cache")
