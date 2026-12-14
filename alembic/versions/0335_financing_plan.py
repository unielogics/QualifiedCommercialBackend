"""Store internal financing plan revisions separately from issued client offers."""

import sqlalchemy as sa

from alembic import op

revision = "0335_financing_plan"
down_revision = "0334_middesk_verify_research"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "financing_plan_revisions",
        sa.Column("profile_id", sa.Uuid(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, autoincrement=False),
        sa.Column("recorded_by", sa.Uuid(), nullable=False),
        sa.Column(
            "recorded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("profile_id", "revision"),
        sa.ForeignKeyConstraint(["profile_id"], ["application_profiles.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["recorded_by"], ["users.id"], ondelete="RESTRICT"),
        sa.CheckConstraint("revision > 0", name="ck_financing_plan_revision"),
    )


def downgrade() -> None:
    op.drop_table("financing_plan_revisions")
