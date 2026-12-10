"""Bind new Middesk sandbox orders to their reviewed synthetic search."""

import sqlalchemy as sa

from alembic import op

revision = "0317_middesk_reviewed_search"
down_revision = "0316_quidity_submissions"
branch_labels = None
depends_on = None


def upgrade():
    # Historical reports retain their original receipts and nullable review digest.
    op.add_column("middesk_sandbox_runs", sa.Column("reviewed_search_digest", sa.String(64)))


def downgrade():
    op.drop_column("middesk_sandbox_runs", "reviewed_search_digest")
