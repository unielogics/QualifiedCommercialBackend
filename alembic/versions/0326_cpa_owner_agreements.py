"""Bind new accounting-firm agreements to the approved owner."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0326_cpa_owner_agreements"
down_revision = "0325_ultraflex_applicant_role"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("professional_partner_applications", sa.Column(
        "owner_agreement_required", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))
    op.add_column("contract_agreements", sa.Column(
        "signed_by_user_id", postgresql.UUID(as_uuid=True), nullable=True,
    ))
    op.create_foreign_key(
        "fk_contract_agreements_signed_by_user_id", "contract_agreements", "users",
        ["signed_by_user_id"], ["id"], ondelete="SET NULL",
    )
    op.add_column("contract_agreements", sa.Column(
        "professional_partner_application_id", postgresql.UUID(as_uuid=True), nullable=True,
    ))
    op.create_foreign_key(
        "fk_contract_agreements_professional_application", "contract_agreements",
        "professional_partner_applications", ["professional_partner_application_id"], ["id"], ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("fk_contract_agreements_professional_application", "contract_agreements", type_="foreignkey")
    op.drop_column("contract_agreements", "professional_partner_application_id")
    op.drop_constraint("fk_contract_agreements_signed_by_user_id", "contract_agreements", type_="foreignkey")
    op.drop_column("contract_agreements", "signed_by_user_id")
    op.drop_column("professional_partner_applications", "owner_agreement_required")
