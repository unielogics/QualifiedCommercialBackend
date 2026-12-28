"""Explicit customer Loans capability and facility scope; no automatic enrollment."""

import sqlalchemy as sa

from alembic import op

revision = "0348_loan_portal_access"
down_revision = "0347_field_desk_handoffs"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint("ck_user_product_access_product", "user_product_access", type_="check")
    op.create_check_constraint(
        "ck_user_product_access_product",
        "user_product_access",
        "product IN ('funding', 'audit', 'loans')",
    )
    op.create_table(
        "user_loan_access",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "facility_id",
            sa.Uuid(),
            sa.ForeignKey("coverage_closings.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("granted_by_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("revoked_by_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("reason", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("user_id", "facility_id", name="uq_user_loan_access_user_facility"),
    )
    op.create_index("ix_user_loan_access_user_enabled", "user_loan_access", ["user_id", "enabled"])
    op.create_index("ix_user_loan_access_facility_id", "user_loan_access", ["facility_id"])


def downgrade():
    # Access history and payment/report dependencies must survive release rollback.
    # Disable the feature flag instead of deleting grants or customer evidence.
    raise RuntimeError("Loan portal access is retained. Roll back using loan_portal_enabled=false.")
