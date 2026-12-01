"""Archive internal collateral and cost schedules with each immutable terms version."""

import sqlalchemy as sa

from alembic import op

revision = "0300_term_ledger_documents"
down_revision = "0299_small_business_programs"
branch_labels = None
depends_on = None

TABLES = ("application_term_sheets", "production_term_sheets")


def upgrade():
    for table in TABLES:
        op.add_column(table, sa.Column("collateral_schedule_pdf", sa.LargeBinary(), nullable=True))
        op.add_column(
            table, sa.Column("investment_closing_costs_pdf", sa.LargeBinary(), nullable=True)
        )


def downgrade():
    for table in TABLES:
        op.drop_column(table, "investment_closing_costs_pdf")
        op.drop_column(table, "collateral_schedule_pdf")
