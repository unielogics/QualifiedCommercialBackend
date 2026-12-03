"""Immutable Coverage Plan illustration versions and retained exact PDF bytes."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0307_coverage_plan_packages"
down_revision = "0306_funding_opportunities"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("bucket_shares", sa.Column("file_delivery_only", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table("coverage_plan_packages",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("profile_id", UUID(as_uuid=True), sa.ForeignKey("application_profiles.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("bucket_id", UUID(as_uuid=True), sa.ForeignKey("buckets.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("bucket_file_id", UUID(as_uuid=True), sa.ForeignKey("bucket_files.id", ondelete="RESTRICT"), nullable=False, unique=True),
        sa.Column("version", sa.Integer(), nullable=False), sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(180), nullable=False), sa.Column("file_name", sa.String(255), nullable=False),
        sa.Column("source_digest", sa.String(64), nullable=False), sa.Column("saved_plan_updated_at", sa.String(100), nullable=False),
        sa.Column("idempotency_key", UUID(as_uuid=True), nullable=False), sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("snapshot", JSONB(), nullable=False), sa.Column("pdf_bytes", sa.LargeBinary(), nullable=False),
        sa.Column("pdf_sha256", sa.String(64), nullable=False), sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("s3_key", sa.String(700), nullable=False), sa.Column("s3_version_id", sa.String(256)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by_user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_by_name", sa.String(160)),
        sa.UniqueConstraint("profile_id", "version", name="uq_coverage_plan_package_version"),
        sa.UniqueConstraint("profile_id", "idempotency_key", name="uq_coverage_plan_package_retry"),
        sa.CheckConstraint("version > 0 AND size_bytes > 0", name="ck_coverage_plan_package_version"))
    op.create_index("ix_coverage_plan_package_profile_created", "coverage_plan_packages", ["profile_id", "created_at"])


def downgrade():
    # Older code treats every active BucketShare as a room invitation. Never
    # broaden an existing exact-PDF grant when rolling back its capability flag.
    op.execute("UPDATE bucket_shares SET status = 'revoked' WHERE file_delivery_only IS TRUE")
    op.drop_table("coverage_plan_packages")
    op.drop_column("bucket_shares", "file_delivery_only")
