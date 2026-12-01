"""Link working capital inquiries to files and record internal underwriting decisions."""

import sqlalchemy as sa

from alembic import op

revision = "0295_working_capital_reviews"
down_revision = "0294_servicing_contracts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "working_capital_reviews",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "profile_id",
            sa.Uuid(),
            sa.ForeignKey("application_profiles.id", ondelete="SET NULL"),
            unique=True,
        ),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("applicant_data", sa.JSON(), nullable=False),
        sa.Column("consent", sa.JSON(), nullable=False),
        sa.Column("initial_screening", sa.JSON(), nullable=False),
        sa.Column("screening", sa.JSON(), nullable=False),
        sa.Column("verification", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(24), nullable=False, server_default="received"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "status IN ('received','needs_information','outside_guidelines','ready_for_underwriting')",
            name="ck_working_capital_review_status",
        ),
    )
    op.create_index(
        "ix_working_capital_review_queue", "working_capital_reviews", ["created_at", "id"]
    )


def downgrade():
    op.drop_table("working_capital_reviews")
