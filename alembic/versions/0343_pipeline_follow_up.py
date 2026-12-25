"""File-specific customer follow-up. No enrollment or outbound mail on migration."""

import sqlalchemy as sa

from alembic import op

revision = "0343_pipeline_follow_up"
down_revision = "0342_pipeline_alerts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pipeline_follow_ups",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "intake_id",
            sa.Uuid(),
            sa.ForeignKey("public_underwriting_intakes.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("address_key", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(200)),
        sa.Column("opted_out_at", sa.DateTime(timezone=True)),
        sa.Column("next_at", sa.DateTime(timezone=True)),
        sa.Column("sent_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "last_message_id", sa.Uuid(), sa.ForeignKey("message_sends.id", ondelete="SET NULL")
        ),
    )
    op.create_index("ix_pipeline_follow_up_due", "pipeline_follow_ups", ["status", "next_at"])
    op.create_index(
        "ix_pipeline_follow_up_address", "pipeline_follow_ups", ["address_key", "created_at"]
    )


def downgrade() -> None:
    op.drop_table("pipeline_follow_ups")
