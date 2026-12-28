"""Versioned loan allocations and report-owned debit holds."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0349_loan_portal_payments"
down_revision = "0348_loan_portal_access"
branch_labels = None
depends_on = None


def identity():
    return [
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def reference(name, target, nullable=False, ondelete="RESTRICT"):
    return sa.Column(name, sa.Uuid(), sa.ForeignKey(target, ondelete=ondelete), nullable=nullable)


def actor(name):
    return reference(name, "users.id", True, "SET NULL")


def upgrade():
    op.create_table(
        "loan_payment_policies",
        *identity(),
        reference("facility_id", "coverage_closings.id"),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("settings", JSONB(), nullable=False),
        sa.Column("terms_sha256", sa.String(64), nullable=False),
        actor("created_by_user_id"),
        sa.UniqueConstraint("facility_id", "version", name="uq_loan_payment_policy_version"),
    )
    op.create_table(
        "loan_portal_payments",
        *identity(),
        reference("facility_id", "coverage_closings.id"),
        sa.Column("report_id", sa.Uuid(), nullable=False),
        sa.Column("duplicate_key", sa.String(64), nullable=False),
        sa.Column("source_kind", sa.String(24), nullable=False),
        sa.Column("source_id", sa.Uuid()),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("unapplied_cents", sa.BigInteger(), nullable=False),
        sa.Column("received_on", sa.Date(), nullable=False),
        sa.Column("reference", sa.String(200), nullable=False),
        sa.Column("extra_to_principal", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        reference("policy_id", "loan_payment_policies.id", True),
        actor("recorded_by_user_id"),
        sa.Column("reversed_at", sa.DateTime(timezone=True)),
        actor("reversed_by_user_id"),
        sa.Column("reversal_reason", sa.Text()),
        sa.UniqueConstraint("report_id", name="uq_loan_portal_payment_report"),
        sa.UniqueConstraint("duplicate_key", name="uq_loan_portal_payment_duplicate"),
        sa.UniqueConstraint("source_kind", "source_id", name="uq_loan_portal_payment_source"),
        sa.CheckConstraint(
            "amount_cents > 0 AND unapplied_cents >= 0 AND unapplied_cents <= amount_cents",
            name="ck_loan_portal_payment_amount",
        ),
    )
    op.create_table(
        "loan_payment_allocations",
        *identity(),
        reference("payment_id", "loan_portal_payments.id"),
        reference("policy_id", "loan_payment_policies.id", True),
        reference("installment_id", "servicing_installments.id"),
        sa.Column("component", sa.String(24), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("amount_cents > 0", name="ck_loan_payment_allocation_amount"),
    )
    op.create_table(
        "loan_schedule_revisions",
        *identity(),
        reference("facility_id", "coverage_closings.id"),
        reference("payment_id", "loan_portal_payments.id"),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(100), nullable=False),
        sa.Column("before_schedule", JSONB(), nullable=False),
        sa.Column("after_schedule", JSONB(), nullable=False),
        sa.Column("policy_snapshot", JSONB(), nullable=False),
        sa.UniqueConstraint("facility_id", "version", name="uq_loan_schedule_revision_version"),
    )
    op.create_table(
        "servicing_debit_holds",
        *identity(),
        reference("facility_id", "coverage_closings.id"),
        reference("installment_id", "servicing_installments.id"),
        sa.Column("report_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        actor("created_by_user_id"),
        actor("resolved_by_user_id"),
        sa.Column("resolution", sa.Text()),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("report_id", "installment_id", name="uq_servicing_debit_hold_report"),
    )
    for table, columns in {
        "loan_payment_policies": ("facility_id",),
        "loan_portal_payments": ("facility_id",),
        "loan_payment_allocations": ("payment_id", "installment_id"),
        "loan_schedule_revisions": ("facility_id",),
        "servicing_debit_holds": ("facility_id", "installment_id", "report_id"),
    }.items():
        for column in columns:
            op.create_index(f"ix_{table}_{column}", table, [column])


def downgrade():
    for table in (
        "servicing_debit_holds",
        "loan_schedule_revisions",
        "loan_payment_allocations",
        "loan_portal_payments",
        "loan_payment_policies",
    ):
        op.drop_table(table)
