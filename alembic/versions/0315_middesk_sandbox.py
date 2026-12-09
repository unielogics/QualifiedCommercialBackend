"""Manual synthetic Middesk sandbox runs and authenticated event receipts."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0315_middesk_sandbox"
down_revision = "0314_blueprint_reports"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "middesk_sandbox_runs",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "profile_id",
            UUID(as_uuid=True),
            sa.ForeignKey("application_profiles.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "requested_by_user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("request_id", UUID(as_uuid=True), nullable=False),
        sa.Column("fixture", sa.String(32), nullable=False),
        sa.Column("include_ein", sa.Boolean(), nullable=False),
        sa.Column("external_id", sa.String(80), nullable=False),
        sa.Column("provider_business_id", sa.String(80)),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("submission_uncertain", sa.Boolean(), nullable=False),
        sa.Column("findings", JSONB(), nullable=False),
        sa.Column("error", sa.String(500)),
        sa.Column("provider_updated_at", sa.DateTime(timezone=True)),
        sa.Column("refresh_generation", sa.Integer(), nullable=False),
        sa.Column("refreshed_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("profile_id", "request_id", name="uq_middesk_sandbox_request"),
        sa.UniqueConstraint("external_id", name="uq_middesk_sandbox_external"),
        sa.UniqueConstraint("provider_business_id", name="uq_middesk_sandbox_business"),
        sa.CheckConstraint(
            "fixture IN ('corporation','ein_mismatch')", name="ck_middesk_sandbox_fixture"
        ),
        sa.CheckConstraint(
            "status IN ('submitting','pending','completed','needs_review','failed')",
            name="ck_middesk_sandbox_status",
        ),
    )
    op.create_index(
        "ix_middesk_sandbox_profile_created", "middesk_sandbox_runs", ["profile_id", "created_at"]
    )
    op.create_table(
        "middesk_sandbox_events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("event_id", sa.String(100), nullable=False),
        sa.Column("event_type", sa.String(40), nullable=False),
        sa.Column("provider_business_id", sa.String(80), nullable=False),
        sa.Column("external_id", sa.String(80)),
        sa.Column("payload_sha256", sa.String(64), nullable=False),
        sa.Column(
            "run_id",
            UUID(as_uuid=True),
            sa.ForeignKey("middesk_sandbox_runs.id", ondelete="RESTRICT"),
        ),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
        sa.Column("error", sa.String(500)),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("event_id", name="uq_middesk_sandbox_event"),
        sa.CheckConstraint(
            "status IN ('pending','processing','processed','ignored','failed')",
            name="ck_middesk_sandbox_event_status",
        ),
    )
    op.create_index(
        "ix_middesk_sandbox_event_pending", "middesk_sandbox_events", ["status", "retry_at"]
    )


def downgrade():
    op.drop_table("middesk_sandbox_events")
    op.drop_table("middesk_sandbox_runs")
