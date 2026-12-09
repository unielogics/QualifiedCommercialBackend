"""Durable blueprint versions and delivery ledger."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0314_blueprint_reports"
down_revision = "0313_blueprint_program_analysis"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "blueprint_snapshots",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "intake_id",
            UUID(as_uuid=True),
            sa.ForeignKey("public_underwriting_intakes.id"),
            nullable=False,
        ),
        sa.Column(
            "profile_id",
            UUID(as_uuid=True),
            sa.ForeignKey("application_profiles.id"),
            nullable=False,
        ),
        sa.Column("input_fingerprint", sa.String(64), nullable=False),
        sa.Column("report", JSONB(), nullable=False),
        sa.Column("contact", JSONB(), nullable=False),
        sa.Column("locale", sa.String(2), nullable=False),
        sa.Column("pdf_status", sa.String(24), nullable=False),
        sa.Column("pdf_file_id", UUID(as_uuid=True), sa.ForeignKey("bucket_files.id")),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("error", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("intake_id", "input_fingerprint", name="uq_blueprint_snapshot_input"),
    )
    op.create_index("ix_blueprint_snapshots_intake_id", "blueprint_snapshots", ["intake_id"])
    op.create_index("ix_blueprint_snapshots_pdf_status", "blueprint_snapshots", ["pdf_status"])
    op.create_table(
        "blueprint_deliveries",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "intake_id",
            UUID(as_uuid=True),
            sa.ForeignKey("public_underwriting_intakes.id"),
            nullable=False,
        ),
        sa.Column(
            "snapshot_id",
            UUID(as_uuid=True),
            sa.ForeignKey("blueprint_snapshots.id"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(80), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("recipient_name", sa.String(180), nullable=False),
        sa.Column("recipient_email", sa.String(320), nullable=False),
        sa.Column("share_id", UUID(as_uuid=True), sa.ForeignKey("bucket_shares.id")),
        sa.Column("encrypted_pin", sa.Text()),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("message_send_id", UUID(as_uuid=True), sa.ForeignKey("message_sends.id")),
        sa.Column("error", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("intake_id", "idempotency_key", name="uq_blueprint_delivery_retry"),
    )
    op.create_index("ix_blueprint_deliveries_intake_id", "blueprint_deliveries", ["intake_id"])
    op.create_index("ix_blueprint_deliveries_status", "blueprint_deliveries", ["status"])


def downgrade():
    op.drop_table("blueprint_deliveries")
    op.drop_table("blueprint_snapshots")
