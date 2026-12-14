"""Record production Middesk Verify pilot orders separately from Sandbox."""

import sqlalchemy as sa

from alembic import op

revision = "0333_middesk_verify"
down_revision = "0332_middesk_source_snapshots"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "middesk_verify_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("profile_id", sa.Uuid(), nullable=False),
        sa.Column("requested_by_user_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("reviewed_digest", sa.String(64), nullable=False),
        sa.Column("provider_business_id", sa.Uuid()),
        sa.Column("provider_updated_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("findings", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("profile_id", name="uq_middesk_verify_profile"),
        sa.UniqueConstraint("provider_business_id", name="uq_middesk_verify_business"),
        sa.ForeignKeyConstraint(["profile_id"], ["application_profiles.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["requested_by_user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.CheckConstraint(
            "status IN ('submitting','pending','complete','needs_review','failed','submission_unconfirmed')",
            name="ck_middesk_verify_status",
        ),
    )


def downgrade() -> None:
    op.drop_table("middesk_verify_runs")