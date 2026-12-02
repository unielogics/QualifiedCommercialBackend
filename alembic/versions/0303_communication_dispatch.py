"""Retain client-message handoffs and prevent duplicate retry delivery."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0303_communication_dispatch"
down_revision = "0302_loan_economics"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "communication_dispatches",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("idempotency_key", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("profile_id", postgresql.UUID(as_uuid=True)),
        sa.Column("facility_id", postgresql.UUID(as_uuid=True)),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("subject_kind", sa.String(40), nullable=False),
        sa.Column("subject_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("retry_of_kind", sa.String(32)),
        sa.Column("retry_of_id", postgresql.UUID(as_uuid=True)),
        sa.Column("body_text", sa.Text()),
        sa.Column("to_phone", sa.String(20)),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("detail", sa.String(500), nullable=False),
        sa.Column("provider_message_id", sa.String(160)),
        sa.Column("sms_message_id", postgresql.UUID(as_uuid=True)),
        sa.Column("email_message_id", postgresql.UUID(as_uuid=True)),
        sa.Column("result_thread_id", postgresql.UUID(as_uuid=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("idempotency_key", name="uq_communication_dispatch_key"),
        sa.UniqueConstraint("retry_of_kind", "retry_of_id", name="uq_communication_dispatch_retry"),
    )
    for name in ("profile_id", "facility_id", "subject_id", "sms_message_id", "email_message_id"):
        op.create_index(f"ix_communication_dispatches_{name}", "communication_dispatches", [name])
    op.add_column("sms_messages", sa.Column("dispatch_id", postgresql.UUID(as_uuid=True)))
    op.create_index("ix_sms_messages_dispatch_id", "sms_messages", ["dispatch_id"])


def downgrade():
    op.drop_index("ix_sms_messages_dispatch_id", table_name="sms_messages")
    op.drop_column("sms_messages", "dispatch_id")
    op.drop_table("communication_dispatches")
