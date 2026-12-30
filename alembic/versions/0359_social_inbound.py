"""Company-scoped social receipts, suppression and one-time portal links. No backfill."""

import sqlalchemy as sa

from alembic import op

revision = "0359_social_inbound"
down_revision = "0358_google_spend"
branch_labels = None
depends_on = None


def _file(*, primary=False):
    return sa.Column(
        "intake_id",
        sa.Uuid(),
        sa.ForeignKey(
            "concierge_conversations.intake_id", ondelete="CASCADE" if primary else "SET NULL"
        ),
        primary_key=primary,
        nullable=not primary,
    )


def upgrade():
    op.create_table(
        "concierge_social_principals",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("channel", sa.String(12), nullable=False),
        _file(),
        sa.Column("linked_at", sa.DateTime(timezone=True)),
        sa.Column("suppressed", sa.Boolean(), nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("last_reply_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("intake_id", "channel", name="uq_social_file_channel"),
    )
    op.create_table(
        "concierge_social_receipts",
        sa.Column("reference", sa.String(64), primary_key=True),
        sa.Column("principal_key", sa.String(64), nullable=False),
        sa.Column("channel", sa.String(12), nullable=False),
        sa.Column("occurred", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("intent", sa.String(16), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        _file(),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("action", sa.String(20)),
    )
    op.create_index("ix_social_principal", "concierge_social_receipts", ["principal_key"])
    op.create_index("ix_social_work", "concierge_social_receipts", ["state", "received_at"])
    op.create_index("ix_social_file", "concierge_social_receipts", ["intake_id"])
    op.create_table(
        "concierge_social_pairings",
        _file(primary=True),
        sa.Column("channel", sa.String(12), primary_key=True),
        sa.Column("code_digest", sa.String(64), unique=True),
        sa.Column("binding", sa.String(64), nullable=False),
        sa.Column("locale", sa.String(2), nullable=False),
        sa.Column("disclosure", sa.String(32), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
    )


def downgrade():
    tables = (
        "concierge_social_pairings",
        "concierge_social_receipts",
        "concierge_social_principals",
    )
    for table in tables:
        if op.get_bind().execute(sa.select(1).select_from(sa.table(table)).limit(1)).first():
            raise RuntimeError(
                "Preserve social consent, opt-outs and replay protection on rollback."
            )
    for table in tables:
        op.drop_table(table)
