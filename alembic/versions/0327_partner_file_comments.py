"""Store comments explicitly published to a partner firm on a submitted file."""

import sqlalchemy as sa

from alembic import op

revision = "0327_partner_file_comments"
down_revision = "0325_ultraflex_applicant_role"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "partner_file_comments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("intake_id", sa.Uuid(), sa.ForeignKey("public_underwriting_intakes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("company_id", sa.Uuid(), sa.ForeignKey("referral_partner_companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("author_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("author_name", sa.String(160), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("intake_id", "idempotency_key", name="uq_partner_file_comment_retry"),
    )
    op.create_index(
        "ix_partner_file_comment_history", "partner_file_comments", ["intake_id", "company_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_partner_file_comment_history", table_name="partner_file_comments")
    op.drop_table("partner_file_comments")
