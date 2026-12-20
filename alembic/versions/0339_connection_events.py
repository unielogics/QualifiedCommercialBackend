"""Record future Plaid connection transitions and their notification delivery."""

import sqlalchemy as sa

from alembic import op

revision = "0339_connection_events"
down_revision = "0338_ucc_tracking"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Deliberately do not seed from existing links. Connecting before this
    # deployment is not a new event.
    op.create_table(
        "connection_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("owner_kind", sa.String(16), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column("environment", sa.String(16), nullable=False),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("institution_name", sa.String(160)),
        sa.Column("reason", sa.String(48)),
        sa.Column("notified_at", sa.DateTime(timezone=True)),
        sa.Column("email_state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("email_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("email_next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("emailed_at", sa.DateTime(timezone=True)),
        sa.Column("email_claimed_at", sa.DateTime(timezone=True)),
        sa.Column("email_error", sa.String(500)),
        sa.CheckConstraint("owner_kind IN ('application','dealer')", name="ck_connection_events_owner"),
        sa.CheckConstraint(
            "event_type IN ('connected','disconnected','reconnect_required','reconnected','paused','resumed','revoked')",
            name="ck_connection_events_type",
        ),
    )
    op.create_index("ix_connection_events_owner", "connection_events", ["owner_kind", "owner_id", "created_at"])
    op.create_index("ix_connection_events_item", "connection_events", ["item_id", "created_at"])
    op.create_index(
        "ix_connection_events_notify", "connection_events", ["created_at"],
        postgresql_where=sa.text("notified_at IS NULL"),
    )
    op.create_index(
        "ix_connection_events_email", "connection_events", ["email_state", "email_next_attempt_at", "created_at"]
    )


def downgrade() -> None:
    op.drop_table("connection_events")
