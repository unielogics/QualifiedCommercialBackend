"""Preserve an executed production agreement for each distinct facility."""

import sqlalchemy as sa

from alembic import op

revision = "0297_facility_agreements"
down_revision = "0296_quidity_working_capital"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_index("uq_production_packages_profile_stage_live", table_name="production_packages")
    op.create_index(
        "uq_production_packages_profile_stage_live", "production_packages", ["profile_id", "stage"],
        unique=True, postgresql_where=sa.text("stage = 1 OR status NOT IN ('void', 'executed')"),
    )
    op.create_index(
        "uq_production_final_per_sheet", "production_packages", ["term_sheet_id"],
        unique=True, postgresql_where=sa.text("stage = 2 AND status <> 'void'"),
    )


def downgrade():
    op.drop_index("uq_production_final_per_sheet", table_name="production_packages")
    op.drop_index("uq_production_packages_profile_stage_live", table_name="production_packages")
    op.create_index(
        "uq_production_packages_profile_stage_live", "production_packages", ["profile_id", "stage"],
        unique=True, postgresql_where=sa.text("stage = 1 OR status <> 'void'"),
    )
