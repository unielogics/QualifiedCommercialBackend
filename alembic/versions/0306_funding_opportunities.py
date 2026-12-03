"""Advisory funding opportunity queue and immutable evaluations; silent baseline."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0306_funding_opportunities"
down_revision = "0305_investor_loan_access"
branch_labels = None
depends_on = None


def _actor():
    return sa.Column("reviewed_by_user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"))


def upgrade():
    op.create_table("funding_opportunity_states",
        sa.Column("profile_id", UUID(as_uuid=True), sa.ForeignKey("application_profiles.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("state", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("requested_generation", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("completed_generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("input_signature", sa.String(64)), sa.Column("policy_signature", sa.String(64)), sa.Column("last_event_key", sa.String(160)),
        sa.Column("pending_reason", sa.String(80)),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("evaluated_at", sa.DateTime(timezone=True)), sa.Column("retry_at", sa.DateTime(timezone=True)),
        sa.Column("failure_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("current_data", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("new_since", sa.DateTime(timezone=True)), sa.Column("last_alerted_at", sa.DateTime(timezone=True)),
        sa.Column("last_alert_signature", sa.String(64)), sa.Column("reviewed_at", sa.DateTime(timezone=True)), _actor(),
        sa.CheckConstraint("state IN ('opportunity','improving','needs_review','watch','unavailable','pending','error','inactive')", name="ck_funding_opportunity_state"),
        sa.CheckConstraint("revision >= 0 AND completed_generation >= 0 AND requested_generation >= completed_generation", name="ck_funding_opportunity_generation"))
    op.create_index("ix_funding_opportunity_queue", "funding_opportunity_states", ["state", "requested_at"])
    op.create_index("ix_funding_opportunity_pending", "funding_opportunity_states", ["requested_at", "profile_id"],
                    postgresql_where=sa.text("requested_generation > completed_generation"))
    op.create_table("funding_opportunity_evaluations",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("profile_id", UUID(as_uuid=True), sa.ForeignKey("application_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False), sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("input_signature", sa.String(64), nullable=False),
        sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evaluation", JSONB(), nullable=False), sa.Column("reviewed_at", sa.DateTime(timezone=True)), _actor(),
        sa.UniqueConstraint("profile_id", "revision", name="uq_funding_opportunity_revision"),
        sa.CheckConstraint("revision > 0 AND generation > 0", name="ck_funding_opportunity_evaluation_revision"))
    op.create_index("ix_funding_opportunity_history", "funding_opportunity_evaluations", ["profile_id", "evaluated_at"])


def downgrade():
    op.drop_table("funding_opportunity_evaluations")
    op.drop_table("funding_opportunity_states")
