"""Field Desk referrals to applicant-owned applications. No record backfill."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0346_field_desk_handoffs"
down_revision = "0345_ez_term_drafts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "field_desk_handoffs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("prospect_id", sa.Uuid(), sa.ForeignKey("dealer_prospects.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("program_key", sa.String(80), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("goal", sa.String(80), nullable=False),
        sa.Column("locale", sa.String(2), nullable=False),
        sa.Column("campaign", sa.String(120)),
        sa.Column("referral", sa.String(120)),
        sa.Column("request_snapshot", JSONB(), nullable=False),
        sa.Column("intake_id", sa.Uuid(), sa.ForeignKey("public_underwriting_intakes.id", ondelete="RESTRICT"), unique=True),
        sa.Column("linked_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("actor_id", "request_id", name="uq_field_handoff_request"),
        sa.UniqueConstraint("prospect_id", "program_key", name="uq_field_handoff_program"),
    )


def downgrade():
    op.drop_table("field_desk_handoffs")
