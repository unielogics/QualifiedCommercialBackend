"""Freeze collection notice intent and link each shared delivery attempt."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0304_collection_delivery"
down_revision = "0303_communication_dispatch"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("loan_collection_notifications", sa.Column("dispatch_key", postgresql.UUID(as_uuid=True)))
    op.create_index("ix_loan_collection_notifications_dispatch_key", "loan_collection_notifications", ["dispatch_key"])
    op.add_column("loan_collection_notifications", sa.Column("delivery_snapshot", postgresql.JSONB()))
    op.add_column("communication_dispatches", sa.Column("message_send_id", postgresql.UUID(as_uuid=True)))
    op.create_foreign_key("fk_communication_dispatch_message_send", "communication_dispatches", "message_sends",
        ["message_send_id"], ["id"], ondelete="SET NULL")
    op.create_index("ix_communication_dispatches_message_send_id", "communication_dispatches", ["message_send_id"])


def downgrade():
    op.drop_index("ix_communication_dispatches_message_send_id", table_name="communication_dispatches")
    op.drop_constraint("fk_communication_dispatch_message_send", "communication_dispatches", type_="foreignkey")
    op.drop_column("communication_dispatches", "message_send_id")
    op.drop_column("loan_collection_notifications", "delivery_snapshot")
    op.drop_index("ix_loan_collection_notifications_dispatch_key", table_name="loan_collection_notifications")
    op.drop_column("loan_collection_notifications", "dispatch_key")
