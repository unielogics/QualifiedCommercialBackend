"""Represent an independently reviewed executed loan agreement as a schedule source."""

import sqlalchemy as sa

from alembic import op

revision = "0298_filed_ach_agreements"
down_revision = "0297_facility_agreements"
branch_labels = None
depends_on = None

TABLE = "private_funding_payment_plans"
PRODUCTION = (
    "production_term_sheet_id",
    "production_term_sheet_version",
    "production_package_id",
    "agreement_executed_at",
)


def upgrade():
    op.alter_column("ach_mandates", "authorization_text_version", existing_type=sa.String(32), type_=sa.String(64))
    op.add_column("servicing_contracts", sa.Column("ach_reviewed_at", sa.DateTime(timezone=True)))
    op.create_index(
        "uq_servicing_verified_contract_sha",
        "servicing_contracts",
        ["sha256"],
        unique=True,
        postgresql_where=sa.text("ach_reviewed_at IS NOT NULL"),
    )
    op.add_column(
        TABLE,
        sa.Column(
            "filed_contract_id",
            sa.Uuid(),
            sa.ForeignKey("servicing_contracts.id", ondelete="RESTRICT"),
        ),
    )
    for name in PRODUCTION:
        op.alter_column(TABLE, name, nullable=True)
    op.create_check_constraint(
        "ck_private_plan_agreement_source",
        TABLE,
        "(filed_contract_id IS NULL AND production_term_sheet_id IS NOT NULL AND production_term_sheet_version IS NOT NULL "
        "AND production_package_id IS NOT NULL AND agreement_executed_at IS NOT NULL) OR "
        "(filed_contract_id IS NOT NULL AND servicing_facility_id IS NOT NULL AND production_term_sheet_id IS NULL "
        "AND production_term_sheet_version IS NULL AND production_package_id IS NULL AND production_package_revision_id IS NULL)",
    )


def downgrade():
    op.alter_column("ach_mandates", "authorization_text_version", existing_type=sa.String(64), type_=sa.String(32))
    # Restoring NOT NULL fails transactionally if any filed-agreement mandate has been retained.
    for name in PRODUCTION:
        op.alter_column(TABLE, name, nullable=False)
    op.drop_constraint("ck_private_plan_agreement_source", TABLE)
    op.drop_column(TABLE, "filed_contract_id")
    op.drop_index("uq_servicing_verified_contract_sha", table_name="servicing_contracts")
    op.drop_column("servicing_contracts", "ach_reviewed_at")
