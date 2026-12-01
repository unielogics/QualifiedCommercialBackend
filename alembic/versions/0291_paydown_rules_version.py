"""Which rules each debt paydown reading was made under.

The thresholds and the wording of a reading live in code
(`debt_paydown.RULES_VERSION`). A reading made before a release that changes
them would keep the old signals until the weekly run, up to seven days later.
With the version on the row, the knock made shortly after start takes the
readings again when they are from older rules. Rows already on file are
version 1.

Revision ID: 0291_paydown_rules_version
Revises: 0290_debt_balance_as_of
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0291_paydown_rules_version"
down_revision = "0290_debt_balance_as_of"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "debt_paydown_snapshots",
        sa.Column("rules_version", sa.Integer(), nullable=False, server_default="1"),
    )


def downgrade() -> None:
    op.drop_column("debt_paydown_snapshots", "rules_version")
