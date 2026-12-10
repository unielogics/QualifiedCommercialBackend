"""Append-only document send authorizations; no invented historical batches."""

import sqlalchemy as sa

from alembic import op

revision = "0320_quidity_send_batches"
down_revision = "0319_middesk_sandbox_monitoring"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "quidity_document_send_batches",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "submission_id", sa.Uuid(), sa.ForeignKey("quidity_submissions.id"), nullable=False
        ),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("selection_revision", sa.Integer(), nullable=False),
        sa.Column("authorized_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("items", sa.JSON(), nullable=False),
        sa.CheckConstraint(
            "source IN ('staff_documents','initial_application')", name="ck_quidity_batch_source"
        ),
        sa.CheckConstraint("json_array_length(items) > 0", name="ck_quidity_batch_not_empty"),
    )
    for column in ("submission_id", "queued_at"):
        op.create_index(
            "ix_quidity_document_send_batches_" + column, "quidity_document_send_batches", [column]
        )


def downgrade():
    op.drop_table("quidity_document_send_batches")
