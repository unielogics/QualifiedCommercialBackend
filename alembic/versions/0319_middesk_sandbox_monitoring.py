"""Add an opt-in monthly sandbox report comparison and immutable history."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0319_middesk_sandbox_monitoring"
down_revision = "0318_quidity_documents"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("middesk_sandbox_runs", sa.Column("monitoring_baseline", postgresql.JSONB))
    op.create_table(
        "middesk_sandbox_monitors",
        sa.Column(
            "profile_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("application_profiles.id", ondelete="RESTRICT"), primary_key=True,
        ),
        sa.Column(
            "run_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("middesk_sandbox_runs.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("anchor_at", sa.DateTime(timezone=True)),
        sa.Column("next_check_at", sa.DateTime(timezone=True)),
        sa.Column("lease_id", postgresql.UUID(as_uuid=True)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_middesk_sandbox_monitors_due", "middesk_sandbox_monitors",
        ["enabled", "next_check_at"],
    )
    op.create_table(
        "middesk_sandbox_checks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "run_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("middesk_sandbox_runs.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column("trigger", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("provider_updated_at", sa.DateTime(timezone=True)),
        sa.Column("snapshot", postgresql.JSONB),
        sa.Column("changes", postgresql.JSONB, nullable=False),
        sa.Column("error", sa.String(200)),
        sa.CheckConstraint(
            "trigger IN ('manual','scheduled')", name="ck_middesk_sandbox_check_trigger",
        ),
        sa.CheckConstraint(
            "status IN ('baseline','changed','unchanged','failed')",
            name="ck_middesk_sandbox_check_status",
        ),
    )
    op.create_index(
        "ix_middesk_sandbox_checks_history", "middesk_sandbox_checks",
        ["run_id", "checked_at", "id"],
    )


def downgrade():
    op.drop_index("ix_middesk_sandbox_checks_history", table_name="middesk_sandbox_checks")
    op.drop_table("middesk_sandbox_checks")
    op.drop_index("ix_middesk_sandbox_monitors_due", table_name="middesk_sandbox_monitors")
    op.drop_table("middesk_sandbox_monitors")
    op.drop_column("middesk_sandbox_runs", "monitoring_baseline")
