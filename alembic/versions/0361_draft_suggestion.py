"""Private, short-lived UltraFlex purpose suggestions. No existing draft changes."""

import sqlalchemy as sa

from alembic import op

revision = "0361_draft_suggestion"
down_revision = "0360_wa_credit"
branch_labels = None
depends_on = None

TABLE = "concierge_draft_suggestions"


def upgrade():
    op.create_table(
        TABLE,
        sa.Column("recipient_key", sa.String(64), primary_key=True),
        sa.Column("event_key", sa.String(64), unique=True),
        sa.Column("contact_binding", sa.String(64)),
        sa.Column("purpose", sa.String(32)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("review_id", sa.Uuid(), unique=True),
        sa.Column("review_binding", sa.String(64)),
        sa.Column("locale", sa.String(2)),
        sa.Column("disclosure", sa.String(32)),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
    )
    op.create_index(f"ix_{TABLE}_expires_at", TABLE, ["expires_at"])


def downgrade():
    if op.get_bind().scalar(sa.select(sa.literal(1)).select_from(sa.table(TABLE)).limit(1)):
        raise RuntimeError("Preserve unexpired reviews and suppression records before rollback.")
    op.drop_table(TABLE)
