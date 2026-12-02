"""Explicit investor grants and loan-specific bucket documents; no inferred grants."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "0305_investor_loan_access"
down_revision = "0304_collection_delivery"
branch_labels = None
depends_on = None


def _actor(name):
    return sa.Column(name, UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"))


def _common():
    return [
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("facility_id", UUID(as_uuid=True), sa.ForeignKey("coverage_closings.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]


def upgrade():
    op.create_table("cp_loan_access", *_common(),
        sa.Column("member_id", UUID(as_uuid=True), sa.ForeignKey("cp_members.id", ondelete="CASCADE"), nullable=False),
        _actor("granted_by_id"), sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        _actor("revoked_by_id"), sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("facility_id", "member_id", name="uq_cp_loan_access_pair"))
    op.create_index("ix_cp_loan_access_facility_id", "cp_loan_access", ["facility_id"])
    op.create_index("ix_cp_loan_access_member_id", "cp_loan_access", ["member_id"])
    op.create_table("cp_loan_files", *_common(),
        sa.Column("bucket_file_id", UUID(as_uuid=True), sa.ForeignKey("bucket_files.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("upload_created", sa.Boolean(), nullable=False, server_default=sa.false()),
        _actor("linked_by_id"), sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        _actor("removed_by_id"), sa.Column("removed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("facility_id", "bucket_file_id", name="uq_cp_loan_file_pair"))
    op.create_index("ix_cp_loan_files_active", "cp_loan_files", ["facility_id", "active"])
    op.create_index("ix_cp_loan_files_bucket_file_id", "cp_loan_files", ["bucket_file_id"])


def downgrade():
    op.drop_table("cp_loan_files")
    op.drop_table("cp_loan_access")
