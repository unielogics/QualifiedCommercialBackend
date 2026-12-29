"""Encrypted, loan-specific instructions for customer-initiated bank transfers."""

import sqlalchemy as sa

from alembic import op

revision = "0355_transfer_instructions"
down_revision = "0354_meta_ads_manager_days"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "loan_transfer_instructions",
        sa.Column(
            "facility_id", sa.Uuid(), sa.ForeignKey("coverage_closings.id"), primary_key=True
        ),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("reporting_enabled", sa.Boolean(), nullable=False),
        sa.Column("wire_available", sa.Boolean(), nullable=False),
        sa.Column("ach_available", sa.Boolean(), nullable=False),
        sa.Column("encrypted_content", sa.LargeBinary()),
        sa.Column("updated_by", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.add_column(
        "loan_wire_reports",
        sa.Column("transfer_method", sa.String(8), nullable=False, server_default="wire"),
    )
    op.create_check_constraint(
        "ck_loan_report_method", "loan_wire_reports", "transfer_method IN ('wire', 'ach')"
    )


def downgrade():
    op.drop_constraint("ck_loan_report_method", "loan_wire_reports", type_="check")
    op.drop_column("loan_wire_reports", "transfer_method")
    op.drop_table("loan_transfer_instructions")
