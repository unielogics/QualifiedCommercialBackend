"""Versioned, explicit term-program calculation configuration."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0313_blueprint_program_analysis"
down_revision = "0312_tax_partner_network"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("funding_program_commercial_terms", sa.Column("analysis_config", JSONB(), nullable=True))


def downgrade():
    op.drop_column("funding_program_commercial_terms", "analysis_config")
