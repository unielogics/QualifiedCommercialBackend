"""Record which side authored a partner file communication."""

import sqlalchemy as sa

from alembic import op

revision = "0330_partner_comment_authors"
down_revision = "0329_middesk_prefill_cache_ttl"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "partner_file_comments",
        sa.Column("author_kind", sa.String(10), nullable=False, server_default="qc"),
    )
    op.create_check_constraint(
        "ck_partner_file_comment_author_kind", "partner_file_comments", "author_kind IN ('qc', 'partner')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_partner_file_comment_author_kind", "partner_file_comments", type_="check")
    op.drop_column("partner_file_comments", "author_kind")
