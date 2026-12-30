"""Default-private exact-version customer loan documents."""

import sqlalchemy as sa

from alembic import op

revision = "0356_customer_doc_release"
down_revision = "0355_transfer_instructions"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "loan_customer_document_releases",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "facility_id",
            sa.Uuid(),
            sa.ForeignKey("coverage_closings.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("document_key", sa.String(100), nullable=False),
        sa.Column("source_version", sa.String(64), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("shared", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("reviewed_by_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "facility_id", "document_key", name="uq_loan_customer_document_release"
        ),
    )
    op.create_index(
        "ix_loan_customer_document_releases_facility_id",
        "loan_customer_document_releases",
        ["facility_id"],
    )


def downgrade():
    op.drop_index(
        "ix_loan_customer_document_releases_facility_id",
        table_name="loan_customer_document_releases",
    )
    op.drop_table("loan_customer_document_releases")
