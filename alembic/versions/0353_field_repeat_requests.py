"""Allow another verified application without duplicating a CRM opportunity."""

import sqlalchemy as sa

from alembic import op

revision = "0353_field_repeat_requests"
down_revision = "0352_meta_spend"
branch_labels = None
depends_on = None

TABLE = "field_desk_handoffs"
COLUMNS = ["prospect_id", "program_key"]


def upgrade():
    op.create_index(
        "uq_field_handoff_pending",
        TABLE,
        COLUMNS,
        unique=True,
        postgresql_where=sa.text("intake_id IS NULL"),
    )
    op.drop_constraint("uq_field_handoff_program", TABLE, type_="unique")


def downgrade():
    # Fail atomically if repeat history exists. Never discard a customer's application.
    op.create_unique_constraint("uq_field_handoff_program", TABLE, COLUMNS)
    op.drop_index("uq_field_handoff_pending", table_name=TABLE)
