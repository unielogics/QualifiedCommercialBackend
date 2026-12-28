"""Internal response deadlines on new funding events only. No historical enrollment."""

import sqlalchemy as sa

from alembic import op

revision = "0346_lead_response"
down_revision = "0345_ez_term_drafts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "concierge_response_leads",
        sa.Column(
            "intake_id",
            sa.Uuid(),
            sa.ForeignKey("public_underwriting_intakes.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=40), nullable=False),
        sa.Column("mode", sa.String(length=16), nullable=False),
        sa.Column("assistant_status", sa.String(length=16), nullable=False),
        sa.Column("assistant_event_id", sa.Uuid()),
        sa.Column("assistant_eligible_at", sa.DateTime(timezone=True)),
        sa.Column("assistant_attempted_at", sa.DateTime(timezone=True)),
        sa.Column("assistant_accepted_at", sa.DateTime(timezone=True)),
        sa.Column("assistant_delivered_at", sa.DateTime(timezone=True)),
        sa.Column("callback_requested_at", sa.DateTime(timezone=True)),
        sa.Column("callback_completed_at", sa.DateTime(timezone=True)),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("phase", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_at", sa.DateTime(timezone=True)),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True)),
        sa.Column("attempted_at", sa.DateTime(timezone=True)),
        sa.Column("connected_at", sa.DateTime(timezone=True)),
        sa.Column("submitted_at", sa.DateTime(timezone=True)),
        sa.Column("last_event", sa.String(length=32), nullable=False),
        sa.Column("last_event_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_response_open", "concierge_response_leads", ["status", "started_at"])
    op.create_index("ix_response_wake", "concierge_response_leads", ["next_at"])
    op.create_table(
        "concierge_response_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "intake_id",
            sa.Uuid(),
            sa.ForeignKey("concierge_response_leads.intake_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("dedupe", sa.String(length=64), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.UniqueConstraint("intake_id", "dedupe", name="uq_response_event"),
    )
    op.create_index("ix_response_file_events", "concierge_response_events", ["intake_id", "at"])
    op.create_table(
        "concierge_response_alerts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "intake_id",
            sa.Uuid(),
            sa.ForeignKey("concierge_response_leads.intake_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("phase", sa.Integer(), nullable=False),
        sa.Column("recipient_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column(
            "notification_id", sa.Uuid(), sa.ForeignKey("notifications.id", ondelete="SET NULL")
        ),
        sa.Column("state", sa.String(length=24), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "intake_id", "generation", "phase", "recipient_id", name="uq_response_alert"
        ),
    )
    op.create_index("ix_response_dispatch", "concierge_response_alerts", ["state", "next_at"])


def downgrade():
    op.drop_table("concierge_response_alerts")
    op.drop_table("concierge_response_events")
    op.drop_table("concierge_response_leads")
