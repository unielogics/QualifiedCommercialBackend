"""Firm referral operations and separate agreement-based manual partner payables."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0308_partner_workspace"
down_revision = "0307_coverage_plan_packages"
branch_labels = None
depends_on = None


def ref(name, table, *, nullable=True, primary_key=False, ondelete="RESTRICT"):
    return sa.Column(name, UUID(as_uuid=True), sa.ForeignKey(table + ".id", ondelete=ondelete), nullable=nullable, primary_key=primary_key)


def identifier():
    return sa.Column("id", UUID(as_uuid=True), primary_key=True)


def stamps():
    return [sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())]


def upgrade():
    op.create_table("partner_file_links",
        ref("intake_id", "public_underwriting_intakes", nullable=False, primary_key=True),
        ref("company_id", "referral_partner_companies", nullable=False),
        ref("origin_company_id", "referral_partner_companies", nullable=False),
        ref("origin_user_id", "users", ondelete="SET NULL"),
        sa.Column("origin_kind", sa.String(32), nullable=False), ref("assigned_user_id", "users", ondelete="SET NULL"),
        sa.Column("collaborator_ids", JSONB(), nullable=False), sa.Column("follow_up_on", sa.Date()),
        sa.Column("archived_at", sa.DateTime(timezone=True)), sa.Column("record_version", sa.Integer(), nullable=False), *stamps())
    op.create_index("ix_partner_file_links_company_id", "partner_file_links", ["company_id"])
    op.create_index("ix_partner_file_links_assigned_user_id", "partner_file_links", ["assigned_user_id"])
    op.create_index("ix_partner_file_links_follow_up_on", "partner_file_links", ["follow_up_on"])
    op.create_table("partner_prospects", identifier(), ref("company_id", "referral_partner_companies", nullable=False),
        ref("origin_user_id", "users", nullable=False), ref("assigned_user_id", "users", nullable=False),
        sa.Column("business_name", sa.String(255), nullable=False), sa.Column("contact_name", sa.String(180), nullable=False),
        sa.Column("email", sa.String(320)), sa.Column("phone", sa.String(48)), sa.Column("program_key", sa.String(100)),
        sa.Column("status", sa.String(24), nullable=False), sa.Column("follow_up_on", sa.Date()),
        sa.Column("archived_at", sa.DateTime(timezone=True)), ref("converted_intake_id", "public_underwriting_intakes"),
        sa.Column("record_version", sa.Integer(), nullable=False), sa.Column("idempotency_key", UUID(as_uuid=True), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False), *stamps(),
        sa.UniqueConstraint("company_id", "idempotency_key", name="uq_partner_prospect_retry"),
        sa.UniqueConstraint("converted_intake_id"))
    op.create_index("ix_partner_prospects_company_id", "partner_prospects", ["company_id"])
    op.create_index("ix_partner_prospects_follow_up_on", "partner_prospects", ["follow_up_on"])
    op.create_table("partner_compensation_agreements", identifier(), ref("company_id", "referral_partner_companies", nullable=False),
        sa.Column("program_key", sa.String(100), nullable=False), ref("signed_document_file_id", "bucket_files", nullable=False),
        sa.Column("signed_document_hash", sa.String(64), nullable=False), sa.Column("signed_document_name", sa.String(255), nullable=False),
        sa.Column("signed_on", sa.Date(), nullable=False), sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date()), sa.Column("method", sa.String(12), nullable=False),
        sa.Column("basis", sa.String(32), nullable=False), sa.Column("value", sa.Numeric(16, 4), nullable=False),
        sa.Column("require_qc_collected", sa.Boolean(), nullable=False), sa.Column("status", sa.String(24), nullable=False),
        ref("approved_by_user_id", "users", nullable=False), sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False), *stamps())
    op.create_index("ix_partner_compensation_agreements_company_id", "partner_compensation_agreements", ["company_id"])
    op.create_index("ix_partner_compensation_agreements_program_key", "partner_compensation_agreements", ["program_key"])
    op.create_index("uq_partner_compensation_approved", "partner_compensation_agreements", ["company_id", "program_key"],
        unique=True, postgresql_where=sa.text("status = 'approved'"))
    op.create_table("partner_payables", identifier(), ref("intake_id", "public_underwriting_intakes", nullable=False),
        ref("agreement_id", "partner_compensation_agreements", nullable=False),
        ref("beneficiary_company_id", "referral_partner_companies", nullable=False),
        ref("origin_company_id", "referral_partner_companies", nullable=False), ref("origin_user_id", "users", ondelete="SET NULL"),
        sa.Column("projected_cents", sa.BigInteger()), sa.Column("basis_snapshot", JSONB(), nullable=False),
        sa.Column("record_version", sa.Integer(), nullable=False), *stamps(),
        sa.UniqueConstraint("intake_id", "agreement_id", name="uq_partner_payable_basis"))
    op.create_index("ix_partner_payables_intake_id", "partner_payables", ["intake_id"])
    op.create_index("ix_partner_payables_beneficiary_company_id", "partner_payables", ["beneficiary_company_id"])
    op.create_table("partner_ledger_entries", identifier(), ref("payable_id", "partner_payables", nullable=False),
        sa.Column("kind", sa.String(24), nullable=False), sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("occurred_on", sa.Date(), nullable=False), sa.Column("reference", sa.String(180)),
        sa.Column("reason", sa.Text(), nullable=False), sa.Column("idempotency_key", UUID(as_uuid=True), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False), ref("created_by_user_id", "users", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("payable_id", "idempotency_key", name="uq_partner_ledger_retry"),
        sa.CheckConstraint("amount_cents >= 0", name="ck_partner_ledger_nonnegative"))
    op.create_index("ix_partner_ledger_entries_payable_id", "partner_ledger_entries", ["payable_id"])
    op.create_table("partner_workspace_audits", identifier(), ref("company_id", "referral_partner_companies", nullable=False),
        ref("actor_user_id", "users", ondelete="SET NULL"), sa.Column("action", sa.String(64), nullable=False),
        sa.Column("target_id", UUID(as_uuid=True), nullable=False), sa.Column("before", JSONB(), nullable=False),
        sa.Column("after", JSONB(), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_partner_workspace_audits_company_id", "partner_workspace_audits", ["company_id"])
    op.create_table("partner_firm_vaults", ref("company_id", "referral_partner_companies", nullable=False, primary_key=True),
        ref("bucket_id", "buckets", nullable=False), *stamps(), sa.UniqueConstraint("bucket_id"))
    op.create_table("partner_collection_bindings", identifier(), ref("intake_id", "public_underwriting_intakes", nullable=False),
        ref("company_id", "referral_partner_companies", nullable=False), ref("funding_confirmation_id", "actual_funding_confirmations", nullable=False),
        sa.Column("funding_version", sa.Integer(), nullable=False), ref("fee_obligation_id", "fee_obligations", nullable=False),
        sa.Column("obligation_version", sa.Integer(), nullable=False), sa.Column("source_fingerprint", sa.String(64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False), sa.Column("idempotency_key", UUID(as_uuid=True), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False), ref("approved_by_user_id", "users", nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("intake_id", "idempotency_key", name="uq_partner_collection_binding_retry"))
    op.create_index("ix_partner_collection_bindings_intake_id", "partner_collection_bindings", ["intake_id"])
    # Freeze only existing recorded company/individual links. No matching by
    # client name, email or phone, and no consent/compensation is inferred.
    op.execute("""INSERT INTO partner_file_links
        (intake_id, company_id, origin_company_id, origin_user_id, origin_kind,
         assigned_user_id, collaborator_ids, record_version, created_at, updated_at)
        SELECT i.id, c.id, c.id, COALESCE(i.source_user_id,i.broker_id), 'legacy_adopted',
               i.broker_id, '[]'::jsonb, 1, now(), now()
        FROM public_underwriting_intakes i LEFT JOIN users u ON u.id=i.broker_id
        JOIN referral_partner_companies c ON c.id=COALESCE(i.referral_partner_company_id,u.referral_partner_company_id)
        WHERE c.kind='referral_partner'
        ON CONFLICT (intake_id) DO NOTHING""")


def downgrade():
    for name in ("partner_collection_bindings", "partner_firm_vaults", "partner_workspace_audits", "partner_ledger_entries", "partner_payables",
            "partner_compensation_agreements", "partner_prospects", "partner_file_links"):
        op.drop_table(name)
