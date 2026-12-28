"""Per-grant allowance and one attempt per source event. No backfill."""

import sqlalchemy as sa

from alembic import op

revision = "0348_concierge_claude"
down_revision = "0347_field_desk_handoffs"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "concierge_claude_cycles",
        sa.Column("ends_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("opening_micros", sa.Integer(), nullable=False),
        sa.Column("used_micros", sa.Integer(), nullable=False),
        sa.Column("held_micros", sa.Integer(), nullable=False),
        sa.Column("stop_reason", sa.String(32)),
        sa.Column("pause_until", sa.DateTime(timezone=True)),
        sa.Column("notice_retry_at", sa.DateTime(timezone=True)),
        sa.Column("notices", sa.String(128), nullable=False),
        sa.Column("pending", sa.String(128), nullable=False),
    )
    op.create_table(
        "concierge_claude_attempts",
        sa.Column(
            "event_id",
            sa.Uuid(),
            sa.ForeignKey("concierge_events.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
    )
    op.create_index("ix_claude_recover", "concierge_claude_attempts", ["status", "started_at"])


def downgrade():
    op.drop_table("concierge_claude_attempts")
    op.drop_table("concierge_claude_cycles")
