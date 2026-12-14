"""Store provider evidence and the one reviewed UCC attempt for a Verify run."""

import sqlalchemy as sa

from alembic import op

revision = "0334_middesk_verify_research"
down_revision = "0333_middesk_verify"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("middesk_verify_runs", sa.Column("research", sa.JSON(), nullable=True))
    op.add_column("middesk_verify_runs", sa.Column("ucc_requested_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "middesk_verify_runs",
        sa.Column("ucc_requested_by_user_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_middesk_verify_ucc_requester", "middesk_verify_runs", "users",
        ["ucc_requested_by_user_id"], ["id"], ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint("fk_middesk_verify_ucc_requester", "middesk_verify_runs", type_="foreignkey")
    op.drop_column("middesk_verify_runs", "ucc_requested_by_user_id")
    op.drop_column("middesk_verify_runs", "ucc_requested_at")
    op.drop_column("middesk_verify_runs", "research")
