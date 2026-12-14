"""Keep explicit Super Admin preparations separate from partner-owned drafts."""

import sqlalchemy as sa

from alembic import op

revision = "0331_staff_cockpit_drafts"
down_revision = "0330_partner_comment_authors"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tax_partner_application_drafts",
        sa.Column("staff_cockpit", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "tax_partner_application_drafts",
        sa.Column("handed_off_to_firm_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM tax_partner_application_drafts
            WHERE staff_cockpit AND handed_off_to_firm_at IS NULL
          ) THEN
            RAISE EXCEPTION 'Resolve private staff drafts before downgrading partner draft access';
          END IF;
        END; $$
    """)
    op.drop_column("tax_partner_application_drafts", "handed_off_to_firm_at")
    op.drop_column("tax_partner_application_drafts", "staff_cockpit")
