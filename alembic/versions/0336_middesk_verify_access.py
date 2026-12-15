"""Bind manual production Verify access to a single file and intake."""

import sqlalchemy as sa

from alembic import op

revision = "0336_middesk_verify_access"
down_revision = "0335_financing_plan"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "middesk_verify_access",
        sa.Column("profile_id", sa.Uuid(), nullable=False),
        sa.Column("intake_id", sa.Uuid(), nullable=False),
        sa.Column("enabled_by_user_id", sa.Uuid(), nullable=False),
        sa.Column("enabled_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("profile_id"),
        sa.UniqueConstraint("intake_id", name="uq_middesk_verify_access_intake"),
        sa.ForeignKeyConstraint(["profile_id"], ["application_profiles.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["intake_id"], ["public_underwriting_intakes.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["enabled_by_user_id"], ["users.id"], ondelete="RESTRICT"),
    )


def downgrade() -> None:
    op.drop_table("middesk_verify_access")
