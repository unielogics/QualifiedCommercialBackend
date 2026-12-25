"""Personal Super Admin alerts and daily summaries. No subscriptions on upgrade."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "0341_lead_alerts"
down_revision = "0340_audit_bank_cadence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "lead_alert_preferences",
        sa.Column(
            "user_id", UUID(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("new_leads", sa.Boolean(), nullable=False),
        sa.Column("daily_report", sa.Boolean(), nullable=False),
        sa.Column("channel", sa.String(8), nullable=False),
        sa.Column("report_hour", sa.Integer(), nullable=False),
        sa.Column("leads_since", sa.DateTime(timezone=True)),
        sa.Column("reports_since", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "lead_alert_deliveries",
        sa.Column("id", UUID(), primary_key=True),
        sa.Column("user_id", UUID(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("event_key", sa.String(96), nullable=False),
        sa.Column("source_id", UUID()),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("deep_link", sa.String(256), nullable=False),
        sa.Column(
            "notification_id", UUID(), sa.ForeignKey("notifications.id", ondelete="SET NULL")
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("email_state", sa.String(16), nullable=False),
        sa.Column("email_attempts", sa.Integer(), nullable=False),
        sa.Column("email_next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("email_claimed_at", sa.DateTime(timezone=True)),
        sa.Column("emailed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("user_id", "event_key", name="uq_lead_alert_recipient_event"),
    )
    op.create_index(
        "ix_lead_alert_delivery_due",
        "lead_alert_deliveries",
        ["email_state", "email_next_attempt_at"],
    )
    op.create_index(
        "ix_lead_alert_recipient_source", "lead_alert_deliveries", ["user_id", "source_id"]
    )
    op.create_index(
        "ix_lead_alert_recipient_created", "lead_alert_deliveries", ["user_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_table("lead_alert_deliveries")
    op.drop_table("lead_alert_preferences")
