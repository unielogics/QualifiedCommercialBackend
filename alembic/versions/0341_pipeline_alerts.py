"""One durable staff alert per website milestone, and one daily review digest."""

import sqlalchemy as sa

from alembic import op

revision = "0341_pipeline_alerts"
down_revision = "0340_audit_bank_cadence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "working_capital_alerts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("review_id", sa.Uuid(), sa.ForeignKey("working_capital_reviews.id", ondelete="CASCADE")),
        sa.Column("intake_id", sa.Uuid(), sa.ForeignKey("public_underwriting_intakes.id", ondelete="CASCADE")),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("reminder_date", sa.Date()),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True)),
        sa.Column("acknowledged_by_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("notified_at", sa.DateTime(timezone=True)),
        sa.Column("email_state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("email_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("email_next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("emailed_at", sa.DateTime(timezone=True)),
        sa.Column("email_claimed_at", sa.DateTime(timezone=True)),
        sa.Column("email_error", sa.String(500)),
        sa.UniqueConstraint("review_id", name="uq_working_capital_alert_review"),
        sa.UniqueConstraint("intake_id", "kind", name="uq_working_capital_alert_intake_kind"),
        sa.UniqueConstraint("reminder_date", name="uq_working_capital_alert_date"),
        sa.CheckConstraint(
            "(kind = 'received' AND review_id IS NOT NULL AND intake_id IS NULL AND reminder_date IS NULL) OR "
            "(kind IN ('playbook_signup','playbook_completed') AND review_id IS NULL AND intake_id IS NOT NULL "
            "AND reminder_date IS NULL) OR "
            "(kind = 'reminder' AND review_id IS NULL AND intake_id IS NULL AND reminder_date IS NOT NULL)",
            name="ck_working_capital_alert_kind",
        ),
    )
    op.create_index("ix_working_capital_alert_due", "working_capital_alerts",
                    ["email_state", "email_next_attempt_at", "created_at"])


def downgrade() -> None:
    op.drop_table("working_capital_alerts")
