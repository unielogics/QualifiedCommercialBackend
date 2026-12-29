"""Isolated aggregate Meta reporting. No changes to intake, funding or staff access."""

import sqlalchemy as sa

from alembic import op

revision = "0351_meta_spend"
down_revision = "0350_loan_wire_reports"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "meta_spend_cache",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("account_id", sa.String(20), nullable=False),
        sa.Column("imported", sa.JSON(), nullable=True),
        sa.Column("synced", sa.JSON(), nullable=True),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempt_id", sa.String(32), nullable=True),
        sa.Column("error", sa.String(32), nullable=True),
        sa.CheckConstraint("id = 1", name="ck_meta_spend_singleton"),
    )


def downgrade():
    op.drop_table("meta_spend_cache")
