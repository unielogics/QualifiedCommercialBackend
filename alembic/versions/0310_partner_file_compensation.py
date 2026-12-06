"""Versioned per-file partner pricing and immutable applied ledger terms."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0310_partner_file_compensation"
down_revision = "0309_partner_client_authority"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("partner_file_compensation_versions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("intake_id", UUID(as_uuid=True), sa.ForeignKey("public_underwriting_intakes.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("company_id", UUID(as_uuid=True), sa.ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("program_key", sa.String(100), nullable=False), sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(24), nullable=False), sa.Column("method", sa.String(12)),
        sa.Column("basis", sa.String(32)), sa.Column("value", sa.Numeric(16, 4)),
        sa.Column("require_qc_collected", sa.Boolean()), sa.Column("source_context", JSONB(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_by_user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("idempotency_key", UUID(as_uuid=True), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.UniqueConstraint("intake_id", "version", name="uq_partner_file_compensation_version"),
        sa.UniqueConstraint("intake_id", "idempotency_key", name="uq_partner_file_compensation_retry"))
    op.create_index("ix_partner_file_compensation_versions_intake_id", "partner_file_compensation_versions", ["intake_id"])
    op.add_column("partner_ledger_entries", sa.Column("compensation_snapshot", JSONB()))


def downgrade():
    op.drop_column("partner_ledger_entries", "compensation_snapshot")
    op.drop_table("partner_file_compensation_versions")
