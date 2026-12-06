"""Exact tax campaign shares, reviewed closing evidence and opt-in local referrals."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0312_tax_partner_network"
down_revision = "0311_tax_partner_applications"
branch_labels = None
depends_on = None


def uid(name, target=None, **kw):
    return sa.Column(name, UUID(as_uuid=True), *([sa.ForeignKey(target, ondelete="RESTRICT")] if target else []), **kw)


def upgrade():
    op.alter_column("partner_ledger_entries", "created_by_user_id", existing_type=UUID(as_uuid=True), nullable=True)
    for table in ("partner_compensation_agreements", "partner_file_compensation_versions"):
        op.add_column(table, sa.Column("share_numerator", sa.Integer()))
        op.add_column(table, sa.Column("share_denominator", sa.Integer()))
        op.create_check_constraint(f"ck_{table}_ratio", table,
            "(method = 'ratio' AND share_numerator IS NOT NULL AND share_denominator IS NOT NULL AND share_numerator >= 0 AND share_denominator > 0 AND share_numerator <= share_denominator AND basis = 'qc_origination_fee' AND value = 0) OR (method IS DISTINCT FROM 'ratio' AND share_numerator IS NULL AND share_denominator IS NULL)")
    op.add_column("partner_compensation_agreements", sa.Column("campaign_key", sa.String(64)))
    op.create_table("tax_partner_offer_versions", uid("id", primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False, unique=True), sa.Column("share_numerator", sa.Integer(), nullable=False),
        sa.Column("share_denominator", sa.Integer(), nullable=False), sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False), uid("created_by_user_id", "users.id", nullable=False),
        sa.Column("reason", sa.Text(), nullable=False))
    op.create_table("tax_partner_referral_profiles", uid("company_id", "referral_partner_companies.id", primary_key=True),
        sa.Column("record_version", sa.Integer(), nullable=False), sa.Column("opted_in", sa.Boolean(), nullable=False),
        *[sa.Column(name, JSONB(), nullable=False) for name in ("service_states", "service_cities", "service_zips", "specialties", "credentials")],
        sa.Column("availability", sa.String(24), nullable=False),
        *[sa.Column(name, sa.Boolean(), nullable=False) for name in ("professional_status_confirmed", "compensation_rules_confirmed", "independent_engagement_confirmed")],
        sa.Column("review_status", sa.String(24), nullable=False), sa.Column("compensation_eligible", sa.Boolean(), nullable=False),
        sa.Column("compensation_review_signature", sa.String(64)),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)), sa.Column("reviewed_by_user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("tax_partner_referral_cases", uid("id", primary_key=True),
        uid("intake_id", "public_underwriting_intakes.id", nullable=False), uid("target_company_id", "referral_partner_companies.id", nullable=False),
        sa.Column("status", sa.String(24), nullable=False), sa.Column("reason_kind", sa.String(32), nullable=False),
        sa.Column("summary", sa.String(1000), nullable=False), sa.Column("service_state", sa.String(2), nullable=False),
        sa.Column("service_city", sa.String(100)), sa.Column("service_zip", sa.String(5)), sa.Column("record_version", sa.Integer(), nullable=False),
        sa.Column("consent_snapshot", JSONB(), nullable=False), sa.Column("outcome", sa.String(32)),
        uid("created_by_user_id", "users.id", nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False), uid("idempotency_key", nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.UniqueConstraint("created_by_user_id", "idempotency_key", name="uq_tax_referral_case_retry"))
    for column in ("intake_id", "target_company_id"):
        op.create_index(f"ix_tax_partner_referral_cases_{column}", "tax_partner_referral_cases", [column])
    op.create_table("tax_partner_action_receipts", uid("id", primary_key=True), uid("target_id", nullable=False), uid("idempotency_key", nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False), sa.Column("result", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False), sa.UniqueConstraint("target_id", "idempotency_key", name="uq_tax_partner_action_retry"))
    op.create_table("tax_partner_closing_evidence", uid("id", primary_key=True), uid("intake_id", "public_underwriting_intakes.id", nullable=False),
        uid("funding_confirmation_id", "actual_funding_confirmations.id", nullable=False), sa.Column("funding_version", sa.Integer(), nullable=False),
        uid("fee_obligation_id", "fee_obligations.id", nullable=False), sa.Column("obligation_version", sa.Integer(), nullable=False),
        sa.Column("verified_closing_on", sa.Date(), nullable=False), uid("evidence_file_id", "bucket_files.id", nullable=False),
        sa.Column("evidence_hash", sa.String(64), nullable=False), sa.Column("source_fingerprint", sa.String(64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False), uid("reviewed_by_user_id", "users.id", nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False), uid("idempotency_key", nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False), sa.UniqueConstraint("intake_id", "idempotency_key", name="uq_tax_partner_closing_retry"))
    op.create_index("ix_tax_partner_closing_evidence_intake_id", "tax_partner_closing_evidence", ["intake_id"])
    op.create_table("tax_partner_accrual_states", uid("intake_id", "public_underwriting_intakes.id", primary_key=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False), sa.Column("status", sa.String(24), nullable=False))
    op.create_index("ix_tax_partner_accrual_states_checked_at", "tax_partner_accrual_states", ["checked_at"])


def downgrade():
    op.drop_table("tax_partner_accrual_states")
    # Retain nullable actors: recorded system history must not be falsified or
    # deleted merely to make the old actor constraint fit after a downgrade.
    for table in ("tax_partner_closing_evidence", "tax_partner_action_receipts", "tax_partner_referral_cases", "tax_partner_referral_profiles", "tax_partner_offer_versions"):
        op.drop_table(table)
    op.drop_column("partner_compensation_agreements", "campaign_key")
    for table in ("partner_compensation_agreements", "partner_file_compensation_versions"):
        op.drop_constraint(f"ck_{table}_ratio", table)
        op.drop_column(table, "share_denominator")
        op.drop_column(table, "share_numerator")
