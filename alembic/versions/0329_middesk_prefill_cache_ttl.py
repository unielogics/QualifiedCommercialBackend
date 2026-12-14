"""Extend fresh Middesk matches from seven to thirty days."""

from alembic import op

revision = "0329_middesk_prefill_cache_ttl"
down_revision = "0328_middesk_prefill_cache"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Preserve the original lookup time and avoid reviving expired matches.
    op.execute(
        """
        UPDATE middesk_prefill_cache
        SET expires_at = expires_at + INTERVAL '552 hours'
        WHERE expires_at > CURRENT_TIMESTAMP AND result ->> 'status' = 'matched'
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE middesk_prefill_cache
        SET expires_at = expires_at - INTERVAL '552 hours'
        WHERE expires_at > CURRENT_TIMESTAMP AND result ->> 'status' = 'matched'
        """
    )
