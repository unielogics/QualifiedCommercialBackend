"""Save who is filling out an UltraFlex application."""

import sqlalchemy as sa

from alembic import op

revision = "0325_ultraflex_applicant_role"
down_revision = "0324_ultraflex_owner_consent"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ultraflex_drafts", sa.Column("applicant_role", sa.String(14), nullable=True))


def downgrade():
    op.drop_column("ultraflex_drafts", "applicant_role")
