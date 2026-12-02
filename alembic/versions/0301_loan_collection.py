"""Persist inactive-by-default per-loan collection policies and their audit records."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0301_loan_collection"
down_revision = "0300_term_ledger_documents"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "loan_collection_policies",
        sa.Column("facility_id", sa.UUID(), sa.ForeignKey("coverage_closings.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("settings", postgresql.JSONB(), nullable=False),
        sa.Column("updated_by_user_id", sa.UUID(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_table(
        "loan_late_fees",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("facility_id", sa.UUID(), sa.ForeignKey("coverage_closings.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("installment_id", sa.UUID(), sa.ForeignKey("servicing_installments.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("basis_cents", sa.BigInteger(), nullable=False),
        sa.Column("assessed_on", sa.Date(), nullable=False),
        sa.Column("policy_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("waived_at", sa.DateTime(timezone=True)),
        sa.Column("waived_by_user_id", sa.UUID(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("waiver_reason", sa.String(500)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("installment_id", name="uq_loan_late_fee_installment"),
        sa.CheckConstraint("amount_cents > 0 AND basis_cents > 0", name="ck_loan_late_fee_amount"),
        sa.CheckConstraint("status IN ('assessed','waived')", name="ck_loan_late_fee_status"),
    )
    op.create_index("ix_loan_late_fees_facility_id", "loan_late_fees", ["facility_id"])
    op.create_table(
        "loan_collection_notifications",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("facility_id", sa.UUID(), sa.ForeignKey("coverage_closings.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("installment_id", sa.UUID(), sa.ForeignKey("servicing_installments.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("channel", sa.String(8), nullable=False),
        sa.Column("scheduled_on", sa.Date(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("detail", sa.String(500)),
        sa.Column("message_send_id", sa.UUID(), sa.ForeignKey("message_sends.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("installment_id", "kind", "channel", name="uq_loan_collection_notice"),
        sa.CheckConstraint("channel IN ('email','sms')", name="ck_loan_collection_channel"),
    )
    op.create_index("ix_loan_collection_notifications_facility_id", "loan_collection_notifications", ["facility_id"])


def downgrade():
    op.drop_table("loan_collection_notifications")
    op.drop_table("loan_late_fees")
    op.drop_table("loan_collection_policies")
