"""Per-file client authority evidence; never backfill or infer consent."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0309_partner_client_authority"
down_revision = "0308_partner_workspace"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("partner_client_authorities",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("profile_id", UUID(as_uuid=True), sa.ForeignKey("application_profiles.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("partner_user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("partner_company_id", UUID(as_uuid=True), sa.ForeignKey("referral_partner_companies.id", ondelete="SET NULL")),
        sa.Column("partner_name", sa.String(180), nullable=False), sa.Column("partner_company_name", sa.String(240)),
        sa.Column("source", sa.String(40), nullable=False), sa.Column("scopes", JSONB(), nullable=False),
        sa.Column("purpose", sa.String(1000), nullable=False), sa.Column("recipient", sa.String(300), nullable=False),
        sa.Column("source_reference", sa.String(1000)),
        sa.Column("evidence_file_id", UUID(as_uuid=True), sa.ForeignKey("bucket_files.id", ondelete="SET NULL")),
        sa.Column("evidence_content_hash", sa.String(64)), sa.Column("identity_digest", sa.String(64), nullable=False),
        sa.Column("authorization_text", sa.Text(), nullable=False),
        sa.Column("recorded_by_user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("recorded_by_role", sa.String(50)), sa.Column("acknowledged_name", sa.String(160)),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True)), sa.Column("request_ip", sa.String(80)),
        sa.Column("request_user_agent", sa.String(700)),
        sa.Column("parent_authority_id", UUID(as_uuid=True), sa.ForeignKey("partner_client_authorities.id", ondelete="RESTRICT")),
        sa.Column("expires_at", sa.DateTime(timezone=True)), sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_by_user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("revocation_reason", sa.String(1000)), sa.Column("idempotency_key", UUID(as_uuid=True), nullable=False),
        sa.Column("revocation_evidence", JSONB()),
        sa.Column("request_fingerprint", sa.String(64), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("profile_id", "idempotency_key", name="uq_partner_client_authority_retry"))
    op.create_index("ix_partner_client_authority_profile", "partner_client_authorities", ["profile_id", "created_at"])


def downgrade():
    op.drop_table("partner_client_authorities")
