"""Encrypted, durable Quidity application delivery ledger."""

import sqlalchemy as sa

from alembic import op

revision = "0316_quidity_submissions"
down_revision = "0315_middesk_sandbox"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "quidity_submissions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "profile_id", sa.Uuid(), sa.ForeignKey("application_profiles.id"), nullable=False
        ),
        sa.Column("environment", sa.String(16), nullable=False),
        sa.Column("external_reference_id", sa.String(64), nullable=False),
        sa.Column("idempotency_key", sa.String(64), nullable=False, unique=True),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("encrypted_payload", sa.LargeBinary(), nullable=False),
        sa.Column("consent", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("claim_token", sa.Uuid()),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("reference_id", sa.String(64)),
        sa.Column("request_id", sa.String(120)),
        sa.Column("provider_status", sa.String(64)),
        sa.Column("error_code", sa.String(64)),
        sa.Column("error", sa.String(300)),
        sa.Column("readiness", sa.JSON(), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("profile_id", "environment", name="uq_quidity_profile_environment"),
    )
    for column in ("profile_id", "status", "next_attempt_at"):
        op.create_index("ix_quidity_submissions_" + column, "quidity_submissions", [column])


def downgrade():
    op.drop_table("quidity_submissions")
