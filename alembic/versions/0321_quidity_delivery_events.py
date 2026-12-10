"""Safe append-only delivery observations; no historical transport backfill."""

import sqlalchemy as sa

from alembic import op

revision = "0321_quidity_delivery_events"
down_revision = "0320_quidity_send_batches"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "quidity_delivery_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "profile_id", sa.Uuid(), sa.ForeignKey("application_profiles.id"), nullable=False
        ),
        sa.Column(
            "submission_id", sa.Uuid(), sa.ForeignKey("quidity_submissions.id"), nullable=False
        ),
        sa.Column("transfer_id", sa.Uuid(), sa.ForeignKey("quidity_document_transfers.id")),
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_number", sa.Integer()),
        sa.Column("operation", sa.String(32), nullable=False),
        sa.Column("event_type", sa.String(16), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("environment", sa.String(16), nullable=False),
        sa.Column("reference_id", sa.String(64)),
        sa.Column("request_id", sa.String(120)),
        sa.Column("http_status", sa.Integer()),
        sa.Column("outcome", sa.String(24), nullable=False),
        sa.Column("reason", sa.String(48)),
        sa.Column("request_started_at", sa.DateTime(timezone=True)),
        sa.Column("request_finished_at", sa.DateTime(timezone=True)),
        sa.Column("response_received", sa.Boolean(), nullable=False),
        sa.Column("validation_stage", sa.String(32)),
        sa.Column("document_type", sa.String(40)),
        sa.Column("statement_month", sa.String(7)),
        sa.Column("account_last_four", sa.String(4)),
        sa.Column("document_metadata", sa.JSON(), nullable=False),
        sa.UniqueConstraint("attempt_id", "event_type", name="uq_quidity_delivery_attempt_event"),
        sa.CheckConstraint(
            "event_type IN ('started','finished','lease_expired')",
            name="ck_quidity_delivery_event_type",
        ),
        sa.CheckConstraint(
            "operation IN ('create_application','get_application','upload_document')",
            name="ck_quidity_delivery_operation",
        ),
        sa.CheckConstraint(
            "http_status IS NULL OR http_status BETWEEN 100 AND 599",
            name="ck_quidity_delivery_http_status",
        ),
    )
    for column in ("profile_id", "submission_id", "attempt_id", "occurred_at"):
        op.create_index("ix_quidity_delivery_events_" + column, "quidity_delivery_events", [column])


def downgrade():
    op.drop_table("quidity_delivery_events")
