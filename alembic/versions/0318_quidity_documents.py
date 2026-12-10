"""Versioned Quidity document manifest and conservative upload ledger."""

import sqlalchemy as sa

from alembic import op

revision = "0318_quidity_documents"
down_revision = "0317_middesk_reviewed_search"
branch_labels = None
depends_on = None


def upgrade():
    for name, kind, default in (("provider_snapshot", sa.JSON(), "{}"),):
        op.add_column(
            "quidity_submissions", sa.Column(name, kind, nullable=False, server_default=default)
        )
    for name, kind in (
        ("provider_checked_at", sa.DateTime(timezone=True)),
        ("provider_last_checked_at", sa.DateTime(timezone=True)),
        ("provider_refresh_error", sa.String(300)),
    ):
        op.add_column("quidity_submissions", sa.Column(name, kind))
    op.create_table(
        "quidity_document_manifests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "profile_id", sa.Uuid(), sa.ForeignKey("application_profiles.id"), nullable=False
        ),
        sa.Column("environment", sa.String(16), nullable=False),
        sa.Column("selection", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("inventory_hash", sa.String(64)),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint(
            "profile_id", "environment", name="uq_quidity_manifest_profile_environment"
        ),
    )
    for column in ("profile_id", "checked_at"):
        op.create_index(
            "ix_quidity_document_manifests_" + column, "quidity_document_manifests", [column]
        )
    op.create_table(
        "quidity_document_transfers",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "submission_id", sa.Uuid(), sa.ForeignKey("quidity_submissions.id"), nullable=False
        ),
        sa.Column("file_id", sa.Uuid(), sa.ForeignKey("bucket_files.id"), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("source_version_id", sa.String(256)),
        sa.Column("source_stamp", sa.String(32), nullable=False),
        sa.Column("document_type", sa.String(40), nullable=False),
        sa.Column("statement_month", sa.String(7)),
        sa.Column("account_key", sa.String(32)),
        sa.Column("account_last_four", sa.String(4)),
        sa.Column("file_name", sa.String(150), nullable=False),
        sa.Column("content_type", sa.String(80), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("claim_token", sa.Uuid()),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("request_id", sa.String(120)),
        sa.Column("error_code", sa.String(64)),
        sa.Column("error", sa.String(300)),
        sa.Column("receipt", sa.JSON(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("submission_id", "content_hash", name="uq_quidity_document_content"),
    )
    for column in ("submission_id", "file_id", "status", "next_attempt_at"):
        op.create_index(
            "ix_quidity_document_transfers_" + column, "quidity_document_transfers", [column]
        )


def downgrade():
    op.drop_table("quidity_document_transfers")
    op.drop_table("quidity_document_manifests")
    for name in (
        "provider_snapshot",
        "provider_checked_at",
        "provider_last_checked_at",
        "provider_refresh_error",
    ):
        op.drop_column("quidity_submissions", name)
