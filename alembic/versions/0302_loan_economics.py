"""Add prospective fee projections and auditable noncash client credits."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0302_loan_economics"
down_revision = "0301_loan_collection"
branch_labels = None
depends_on = None


def upgrade():
    def stamps():
        return [
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        ]

    op.create_table(
        "loan_fee_policies",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "facility_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("coverage_closings.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("rows", postgresql.JSONB(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column(
            "recorded_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
        ),
        *stamps(),
        sa.UniqueConstraint("facility_id", "revision", name="uq_loan_fee_policy_revision"),
    )
    op.create_index("ix_loan_fee_policies_facility_id", "loan_fee_policies", ["facility_id"])
    op.create_table(
        "servicing_client_credits",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "facility_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("coverage_closings.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "installment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("servicing_installments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("idempotency_key", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("effective_on", sa.Date(), nullable=False),
        sa.Column(
            "recorded_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
        ),
        *stamps(),
        sa.UniqueConstraint("idempotency_key", name="uq_servicing_client_credit_retry"),
        sa.CheckConstraint("amount_cents > 0", name="ck_servicing_client_credit_positive"),
    )
    op.create_index(
        "ix_servicing_client_credits_facility_id", "servicing_client_credits", ["facility_id"]
    )
    op.create_index(
        "ix_servicing_client_credits_installment_id", "servicing_client_credits", ["installment_id"]
    )


def downgrade():
    op.drop_table("servicing_client_credits")
    op.drop_table("loan_fee_policies")
