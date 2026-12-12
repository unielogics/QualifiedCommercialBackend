"""Add protected staged UltraFlex applications."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0323_ultraflex_drafts"
down_revision = "0322_ultraflex_catalog_name"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ultraflex_drafts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("phone", sa.String(10), nullable=False),
        sa.Column("full_name", sa.String(160)),
        sa.Column("locale", sa.String(2), nullable=False),
        sa.Column("revision", sa.Integer(), server_default="1", nullable=False),
        sa.Column("session_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("session_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("email_verified_at", sa.DateTime(timezone=True)),
        sa.Column("sms_verified_at", sa.DateTime(timezone=True)),
        sa.Column("verification", postgresql.JSONB(), nullable=False),
        sa.Column("resume_ticket_hash", sa.String(64), unique=True),
        sa.Column("intake_id", sa.Uuid(), sa.ForeignKey("public_underwriting_intakes.id", ondelete="CASCADE"), unique=True),
        sa.Column("profile_id", sa.Uuid(), sa.ForeignKey("application_profiles.id", ondelete="CASCADE"), unique=True),
        sa.Column("bucket_id", sa.Uuid(), sa.ForeignKey("buckets.id", ondelete="CASCADE")),
        sa.Column("room_link_id", sa.Uuid(), sa.ForeignKey("bucket_upload_links.id", ondelete="SET NULL")),
        sa.Column("pin_configured_at", sa.DateTime(timezone=True)),
        sa.Column("bank_qualified_at", sa.DateTime(timezone=True)),
        sa.Column("submitted_at", sa.DateTime(timezone=True)),
        sa.Column("encrypted_tax_id", sa.LargeBinary()),
        sa.Column("business", postgresql.JSONB(), nullable=False),
        sa.Column("loan", postgresql.JSONB(), nullable=False),
        sa.Column("owners", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_ultraflex_drafts_email", "ultraflex_drafts", ["email"])
    op.create_index("ix_ultraflex_drafts_expires_at", "ultraflex_drafts", ["expires_at"])


def downgrade():
    op.drop_table("ultraflex_drafts")
