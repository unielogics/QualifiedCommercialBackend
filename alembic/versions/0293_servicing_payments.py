"""Tie fixed ACH and evidenced manual payments to the closed loan's schedule."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "0293_servicing_payments"
down_revision = "0292_coverage_closings"
branch_labels = None
depends_on = None


def timestamps():
    return [
        sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
        for name in ("created_at", "updated_at")
    ]


def upgrade():
    op.add_column(
        "coverage_closings",
        sa.Column(
            "funding_confirmation_id",
            UUID(),
            sa.ForeignKey("actual_funding_confirmations.id", ondelete="RESTRICT"),
        ),
    )
    op.create_unique_constraint(
        "uq_closing_funding_confirmation", "coverage_closings", ["funding_confirmation_id"]
    )
    table = "private_funding_payment_plans"
    op.add_column(
        table,
        sa.Column(
            "servicing_facility_id",
            UUID(),
            sa.ForeignKey("coverage_closings.id", ondelete="RESTRICT"),
        ),
    )
    op.drop_index("uq_private_payment_plans_active_profile", table_name=table)
    op.create_index(
        "uq_private_payment_plans_active_profile",
        table,
        ["application_profile_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active' AND servicing_facility_id IS NULL"),
    )
    op.create_index(
        "uq_private_payment_plans_active_facility",
        table,
        ["servicing_facility_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active' AND servicing_facility_id IS NOT NULL"),
    )
    op.add_column(
        "coverage_closings",
        sa.Column(
            "refinanced_by_id", UUID(), sa.ForeignKey("coverage_closings.id", ondelete="RESTRICT")
        ),
    )
    op.add_column("coverage_closings", sa.Column("refinanced_on", sa.Date()))
    op.add_column(
        "coverage_closings",
        sa.Column(
            "servicing_agreement_id",
            UUID(),
            sa.ForeignKey("production_term_sheets.id", ondelete="RESTRICT"),
        ),
    )
    op.create_unique_constraint(
        "uq_coverage_servicing_agreement", "coverage_closings", ["servicing_agreement_id"]
    )
    op.add_column("coverage_closings", sa.Column("servicing_agreement_version", sa.Integer()))
    op.add_column(
        "coverage_closings",
        sa.Column(
            "servicing_agreement_package_revision_id",
            UUID(),
            sa.ForeignKey("production_package_revisions.id", ondelete="RESTRICT"),
        ),
    )
    op.add_column("coverage_closings", sa.Column("servicing_agreement_sha256", sa.String(64)))
    op.create_table(
        "servicing_installments",
        sa.Column("id", UUID(), primary_key=True),
        sa.Column(
            "facility_id",
            UUID(),
            sa.ForeignKey("coverage_closings.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("principal_cents", sa.BigInteger()),
        sa.UniqueConstraint("facility_id", "sequence", name="uq_servicing_installment_sequence"),
        sa.CheckConstraint("amount_cents >= 0 AND sequence > 0", name="ck_servicing_installment"),
        sa.CheckConstraint(
            "principal_cents IS NULL OR principal_cents BETWEEN 0 AND amount_cents",
            name="ck_servicing_installment_principal",
        ),
        *timestamps(),
    )
    op.create_index("ix_servicing_installments_due_date", "servicing_installments", ["due_date"])
    op.create_table(
        "servicing_manual_payments",
        sa.Column("id", UUID(), primary_key=True),
        sa.Column(
            "installment_id",
            UUID(),
            sa.ForeignKey("servicing_installments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("idempotency_key", UUID(), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("received_on", sa.Date(), nullable=False),
        sa.Column("reference", sa.String(200), nullable=False),
        sa.Column(
            "pdf_bucket_file_id",
            UUID(),
            sa.ForeignKey("bucket_files.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("pdf_sha256", sa.String(64), nullable=False),
        sa.Column("pdf_version_id", sa.String(256)),
        sa.Column("recorded_by_user_id", UUID(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.UniqueConstraint("idempotency_key", name="uq_servicing_manual_retry"),
        sa.CheckConstraint("amount_cents > 0", name="ck_servicing_manual_amount"),
        *timestamps(),
    )
    op.create_index(
        "ix_servicing_manual_payments_installment_id",
        "servicing_manual_payments",
        ["installment_id"],
    )
    op.add_column(
        "payment_installments",
        sa.Column(
            "servicing_installment_id",
            UUID(),
            sa.ForeignKey("servicing_installments.id", ondelete="RESTRICT"),
        ),
    )
    op.create_index(
        "ix_payment_installments_servicing_installment_id",
        "payment_installments",
        ["servicing_installment_id"],
    )


def downgrade():
    op.drop_column("coverage_closings", "funding_confirmation_id")
    table = "private_funding_payment_plans"
    op.drop_index("uq_private_payment_plans_active_facility", table_name=table)
    op.drop_index("uq_private_payment_plans_active_profile", table_name=table)
    # A downgrade with concurrent active facilities must stop rather than cancel collections.
    op.create_index(
        "uq_private_payment_plans_active_profile",
        table,
        ["application_profile_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.drop_column(table, "servicing_facility_id")
    op.drop_column("payment_installments", "servicing_installment_id")
    op.drop_table("servicing_manual_payments")
    op.drop_table("servicing_installments")
    for column in (
        "servicing_agreement_sha256",
        "servicing_agreement_package_revision_id",
        "servicing_agreement_version",
        "servicing_agreement_id",
    ):
        op.drop_column("coverage_closings", column)
    op.drop_column("coverage_closings", "refinanced_on")
    op.drop_column("coverage_closings", "refinanced_by_id")
