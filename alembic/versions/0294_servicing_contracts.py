"""Retain operator-filed executed agreements on the identified loan."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "0294_servicing_contracts"
down_revision = "0293_servicing_payments"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "servicing_contracts",
        sa.Column("id", UUID(), primary_key=True),
        sa.Column(
            "facility_id",
            UUID(),
            sa.ForeignKey("coverage_closings.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "source_file_id",
            UUID(),
            sa.ForeignKey("bucket_files.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("title", sa.String(180), nullable=False),
        sa.Column("executed_on", sa.Date(), nullable=False),
        sa.Column("filed_by_user_id", UUID(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("source_version_id", sa.String(256)),
        sa.Column("document_bytes", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("facility_id", "source_file_id", name="uq_servicing_contract_source"),
    )


def downgrade():
    op.drop_table("servicing_contracts")
