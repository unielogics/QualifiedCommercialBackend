"""Private, optional EZ Term drafts. No intake backfill."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0345_ez_term_drafts"
down_revision = "0344_uf_concierge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ez_term_drafts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("email_key", sa.String(64), unique=True),
        sa.Column("verification", JSONB(), nullable=False),
        sa.Column("email_verified_at", sa.DateTime(timezone=True)),
        sa.Column("session_hash", sa.String(64), unique=True),
        sa.Column("session_expires_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("encrypted_answers", sa.LargeBinary()),
        sa.Column("saved_at", sa.DateTime(timezone=True)),
        sa.Column("submitted_at", sa.DateTime(timezone=True)),
        sa.Column(
            "intake_id", sa.Uuid(),
            sa.ForeignKey("public_underwriting_intakes.id", ondelete="SET NULL"), unique=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_ez_term_drafts_expires_at", "ez_term_drafts", ["expires_at"])
    op.create_index("ix_ez_term_drafts_saved_at", "ez_term_drafts", ["saved_at"])


def downgrade() -> None:
    op.drop_table("ez_term_drafts")
