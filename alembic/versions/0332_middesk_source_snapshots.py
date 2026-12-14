"""Preserve exact Smart Populate observations and bind them to UltraFlex drafts."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0332_middesk_source_snapshots"
down_revision = "0331_staff_cockpit_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "middesk_prefill_snapshots",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("ein_fingerprint", sa.String(64), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("suggestions", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column("encrypted_body", sa.LargeBinary(), nullable=False),
    )
    op.create_index("ix_middesk_prefill_snapshots_fetched_at", "middesk_prefill_snapshots", ["fetched_at"])
    op.add_column("middesk_prefill_cache", sa.Column("snapshot_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_middesk_prefill_cache_snapshot", "middesk_prefill_cache", "middesk_prefill_snapshots",
        ["snapshot_id"], ["id"], ondelete="SET NULL",
    )
    op.create_index("ix_middesk_prefill_cache_snapshot_id", "middesk_prefill_cache", ["snapshot_id"])
    op.add_column("ultraflex_drafts", sa.Column("middesk_prefill_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_ultraflex_drafts_middesk_snapshot", "ultraflex_drafts", "middesk_prefill_snapshots",
        ["middesk_prefill_id"], ["id"], ondelete="RESTRICT",
    )
    op.create_index("ix_ultraflex_drafts_middesk_prefill_id", "ultraflex_drafts", ["middesk_prefill_id"])


def downgrade() -> None:
    op.drop_index("ix_ultraflex_drafts_middesk_prefill_id", table_name="ultraflex_drafts")
    op.drop_constraint("fk_ultraflex_drafts_middesk_snapshot", "ultraflex_drafts", type_="foreignkey")
    op.drop_column("ultraflex_drafts", "middesk_prefill_id")
    op.drop_index("ix_middesk_prefill_cache_snapshot_id", table_name="middesk_prefill_cache")
    op.drop_constraint("fk_middesk_prefill_cache_snapshot", "middesk_prefill_cache", type_="foreignkey")
    op.drop_column("middesk_prefill_cache", "snapshot_id")
    op.drop_index("ix_middesk_prefill_snapshots_fetched_at", table_name="middesk_prefill_snapshots")
    op.drop_table("middesk_prefill_snapshots")
