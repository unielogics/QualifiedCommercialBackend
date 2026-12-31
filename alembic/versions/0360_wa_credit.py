"""Opt-in WhatsApp allocations and one inference hold per keyed event."""

import sqlalchemy as sa

from alembic import op

revision = "0360_wa_credit"
down_revision = "0359_social_inbound"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "whatsapp_credit_allocations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("policy_hash", sa.String(64), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("max_expires_at", sa.DateTime(timezone=True), unique=True),
        sa.Column("top_up_id", sa.Uuid(), unique=True),
        sa.Column("daily_limit_micros", sa.BigInteger(), nullable=False),
        sa.Column("total_limit_micros", sa.BigInteger(), nullable=False),
        sa.Column("max_remaining_micros", sa.BigInteger(), nullable=False),
        sa.Column("prepaid_baseline_micros", sa.BigInteger(), nullable=False),
        sa.Column("prepaid_remaining_micros", sa.BigInteger(), nullable=False),
        sa.Column("max_warned", sa.Boolean(), nullable=False),
        sa.Column("prepaid_warned", sa.Boolean(), nullable=False),
        sa.Column("notice_retry_at", sa.DateTime(timezone=True)),
        sa.Column("paused_until", sa.DateTime(timezone=True)),
        sa.Column("stopped", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "daily_limit_micros > 0 AND total_limit_micros >= daily_limit_micros "
            "AND max_remaining_micros >= 0 AND prepaid_remaining_micros >= 0 "
            "AND prepaid_baseline_micros >= prepaid_remaining_micros",
            name="ck_wa_credit_bounds",
        ),
    )
    op.create_table(
        "whatsapp_credit_attempts",
        sa.Column("reference", sa.String(64), primary_key=True),
        sa.Column(
            "allocation_id",
            sa.Uuid(),
            sa.ForeignKey("whatsapp_credit_allocations.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("dispatched_at", sa.DateTime(timezone=True)),
        sa.Column("settled_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("amount_micros", sa.Integer(), nullable=False),
        sa.CheckConstraint("amount_micros BETWEEN 0 AND 10000", name="ck_wa_credit_attempt_cost"),
    )
    op.create_index(
        "ix_wa_credit_allocation", "whatsapp_credit_attempts", ["allocation_id", "status"]
    )
    op.create_index("ix_wa_credit_day", "whatsapp_credit_attempts", ["reserved_at"])


def downgrade():
    # Application rollback can leave these isolated tables in place. Never
    # discard a spent authorization, outstanding hold or replay boundary.
    if op.get_bind().scalar(sa.text("SELECT 1 FROM whatsapp_credit_allocations LIMIT 1")):
        raise RuntimeError("Retain the WhatsApp spending ledger during application rollback.")
    op.drop_table("whatsapp_credit_attempts")
    op.drop_table("whatsapp_credit_allocations")
