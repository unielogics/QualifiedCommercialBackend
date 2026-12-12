"""Store individual UltraFlex owner authorizations and encrypted identity input."""

import sqlalchemy as sa

from alembic import op

revision = "0324_ultraflex_owner_consent"
down_revision = "0323_ultraflex_drafts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ultraflex_owner_authorizations",
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("ultraflex_drafts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("owner_id", sa.Uuid(), primary_key=True),
        sa.Column("owner_fingerprint", sa.String(64), nullable=False),
        sa.Column("token_hash", sa.String(64), unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consent_version", sa.String(64)),
        sa.Column("consented_at", sa.DateTime(timezone=True)),
        sa.Column("encrypted_identity", sa.LargeBinary()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade():
    op.drop_table("ultraflex_owner_authorizations")
