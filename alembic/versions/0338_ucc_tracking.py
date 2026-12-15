"""Track UCC links separately from Verify receipts and set a per-program filing expectation."""

import sqlalchemy as sa

from alembic import op

revision = "0338_ucc_tracking"
down_revision = "0337_middesk_verify_sync"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("funding_program_catalog", sa.Column("new_loan_ucc", sa.Boolean(), nullable=True))
    op.create_table(
        "middesk_ucc_revisions",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("filing_key", sa.String(64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, autoincrement=False),
        sa.Column("recorded_by", sa.Uuid(), nullable=False),
        sa.Column(
            "recorded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("run_id", "filing_key", "revision"),
        sa.ForeignKeyConstraint(["run_id"], ["middesk_verify_runs.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["recorded_by"], ["users.id"], ondelete="RESTRICT"),
        sa.CheckConstraint("revision > 0", name="ck_middesk_ucc_revision"),
    )


def downgrade() -> None:
    op.drop_table("middesk_ucc_revisions")
    op.drop_column("funding_program_catalog", "new_loan_ucc")
