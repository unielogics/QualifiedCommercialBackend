"""Rename the two-year small-business program in the current catalog."""

import sqlalchemy as sa

from alembic import op

revision = "0322_ultraflex_catalog_name"
down_revision = "0321_quidity_delivery_events"
branch_labels = None
depends_on = None

catalog = sa.table(
    "funding_program_catalog",
    sa.column("program_key", sa.String),
    sa.column("name", sa.String),
)


def upgrade():
    name = op.inline_literal("UltraFlex Term Loan")
    op.execute(
        catalog.update()
        .where(
            catalog.c.program_key == op.inline_literal("small_business_fast_working_capital"),
            catalog.c.name != name,
        )
        .values(name=name)
    )


def downgrade():
    # A schema rollback should not overwrite the current catalog label.
    pass
