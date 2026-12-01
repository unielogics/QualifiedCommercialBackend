"""The day each debt balance was stated, and where each file's debts stand now.

A debt schedule is a photograph: the balance on a row is true on the day it was
written down. `dos_debts.balance_as_of` is that day. From here on the row
stamps it whenever the balance changes (see `DealerDebt` in
app/dealer_os/models.py); for the rows already on file it is taken from the
row's last change, which is the latest day the balance can have been written
and so the cautious reading: a later day means fewer payments are assumed.

`debt_paydown_snapshots` holds one row per file with its debts carried forward
to the day of the weekly run (services/debt_outlook.py). It is a reading that
can be worked out again at any time, so it carries no retention guard.

Revision ID: 0290_debt_balance_as_of
Revises: 0289_internal_note_ai_context
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0290_debt_balance_as_of"
down_revision = "0289_internal_note_ai_context"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("dos_debts", sa.Column("balance_as_of", sa.Date(), nullable=True))
    op.execute(
        """
        UPDATE dos_debts
           SET balance_as_of = (COALESCE(updated_at, created_at) AT TIME ZONE 'America/New_York')::date
         WHERE balance IS NOT NULL
           AND balance_as_of IS NULL
        """
    )
    op.create_table(
        "debt_paydown_snapshots",
        sa.Column(
            "profile_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("application_profiles.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("ready_since", sa.Date(), nullable=True),
        sa.Column("computed_on", sa.Date(), nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("debts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tracked", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("as_of_earliest", sa.Date(), nullable=True),
        sa.Column("stated_total", sa.Numeric(14, 2), nullable=True),
        sa.Column("estimated_total", sa.Numeric(14, 2), nullable=True),
        sa.Column("paid_since", sa.Numeric(14, 2), nullable=True),
        sa.Column("monthly_stated", sa.Numeric(14, 2), nullable=True),
        sa.Column("monthly_freed", sa.Numeric(14, 2), nullable=True),
        sa.Column("headline", sa.Text(), nullable=True),
        sa.Column("signals", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.create_index("ix_debt_paydown_snapshots_status", "debt_paydown_snapshots", ["status"])


def downgrade() -> None:
    op.drop_index("ix_debt_paydown_snapshots_status", table_name="debt_paydown_snapshots")
    op.drop_table("debt_paydown_snapshots")
    op.drop_column("dos_debts", "balance_as_of")
