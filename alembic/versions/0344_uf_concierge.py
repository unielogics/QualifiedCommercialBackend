"""Per-intake assistance. Additive only, without backfill or enrollment."""

import sqlalchemy as sa

from alembic import op

revision = "0344_uf_concierge"
down_revision = "0343_pipeline_follow_up"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "concierge_conversations",
        sa.Column(
            "intake_id",
            sa.Uuid(),
            sa.ForeignKey("public_underwriting_intakes.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("recipient_key", sa.String(length=64), nullable=False),
        sa.Column("program", sa.String(length=32), nullable=False),
        sa.Column("locale", sa.String(length=2), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("sms", sa.Boolean(), nullable=False),
        sa.Column("whatsapp", sa.Boolean(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("handoff", sa.Boolean(), nullable=False),
        sa.Column("escalated", sa.Boolean(), nullable=False),
        sa.Column("callback_requested", sa.Boolean(), nullable=False),
        sa.Column("inactive", sa.Boolean(), nullable=False),
        sa.Column("ai_assisted", sa.Boolean(), nullable=False),
        sa.Column("suggestion", sa.String(length=640)),
        sa.Column("intent", sa.String(length=24), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("last_action", sa.String(length=32), nullable=False),
        sa.Column("last_action_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("due_at", sa.DateTime(timezone=True)),
        sa.Column("idle_at", sa.DateTime(timezone=True)),
        sa.Column("accepted_at", sa.DateTime(timezone=True)),
        sa.Column("delivered_at", sa.DateTime(timezone=True)),
        sa.Column("reply_at", sa.DateTime(timezone=True)),
        sa.Column("callback_at", sa.DateTime(timezone=True)),
        sa.Column("duplicates", sa.Integer(), nullable=False),
    )
    op.create_index("ix_concierge_due", "concierge_conversations", ["due_at"])
    op.create_index("ix_concierge_idle", "concierge_conversations", ["idle_at"])
    op.create_index("ix_concierge_recipient", "concierge_conversations", ["recipient_key"])
    op.create_table(
        "concierge_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "intake_id",
            sa.Uuid(),
            sa.ForeignKey("concierge_conversations.intake_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("dedupe", sa.String(length=80), nullable=False),
        sa.Column("locale", sa.String(length=2), nullable=False),
        sa.Column("disclosure", sa.String(length=32)),
        sa.Column("sms", sa.Boolean(), nullable=False),
        sa.Column("whatsapp", sa.Boolean(), nullable=False),
        sa.Column("state", sa.String(length=24), nullable=False),
        sa.Column("channel", sa.String(length=12)),
        sa.Column("next_at", sa.DateTime(timezone=True)),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=24)),
        sa.Column("receipt", sa.String(length=64)),
        sa.Column("answered_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("intake_id", "dedupe"),
        sa.UniqueConstraint("provider", "receipt"),
    )
    op.create_index("ix_concierge_history", "concierge_events", ["intake_id", "at"])
    op.create_index("ix_concierge_queue", "concierge_events", ["state", "next_at"])


def downgrade() -> None:
    op.drop_table("concierge_events")
    op.drop_table("concierge_conversations")
