"""Separate Audit activity and bank statement schedules without starting a pull."""

import sqlalchemy as sa

from alembic import op

revision = "0340_audit_bank_cadence"
down_revision = "0339_connection_events"
branch_labels = None
depends_on = None

_TABLE = "dos_plaid_items"
_CLOCKS = ("last_activity_at", "next_activity_at", "next_statement_at", "sync_claim_until")


def upgrade() -> None:
    for table in (_TABLE, "application_plaid_items"):
        op.add_column(table, sa.Column("statements_through", sa.Date(), nullable=True))
    op.add_column(
        _TABLE, sa.Column("refresh_cadence", sa.String(16), nullable=False, server_default="monthly")
    )
    op.create_check_constraint(
        "ck_dos_plaid_refresh_cadence", _TABLE,
        "refresh_cadence IN ('daily','every_3_days','every_5_days','weekly','biweekly','monthly')",
    )
    for name in _CLOCKS:
        op.add_column(_TABLE, sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    # Retain the exact scheduled date, including pauses and any pending downloads.
    op.execute("""
        UPDATE dos_plaid_items
        SET next_activity_at = CASE WHEN plaid_products ? 'assets' THEN next_refresh_at END,
            next_statement_at = CASE WHEN plaid_products ? 'statements' THEN next_refresh_at END
        WHERE next_refresh_at IS NOT NULL AND status IN ('active', 'error')
    """)


def downgrade() -> None:
    for table in (_TABLE, "application_plaid_items"):
        op.drop_column(table, "statements_through")
    op.drop_constraint("ck_dos_plaid_refresh_cadence", _TABLE, type_="check")
    for name in (*_CLOCKS, "refresh_cadence"):
        op.drop_column(_TABLE, name)
