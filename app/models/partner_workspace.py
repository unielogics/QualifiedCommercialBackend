"""Firm-scoped referral operations and a separate, manual partner payable ledger."""
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class PartnerFileLink(TimestampMixin, Base):
    __tablename__ = "partner_file_links"
    intake_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("public_underwriting_intakes.id", ondelete="RESTRICT"), primary_key=True)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), nullable=False, index=True)
    origin_company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), nullable=False)
    origin_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    origin_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="partner_created")
    assigned_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), index=True)
    collaborator_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    follow_up_on: Mapped[date | None] = mapped_column(Date, index=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    record_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class PartnerProspect(TimestampMixin, Base):
    __tablename__ = "partner_prospects"
    __table_args__ = (UniqueConstraint("company_id", "idempotency_key", name="uq_partner_prospect_retry"),)
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), nullable=False, index=True)
    origin_user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    assigned_user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    business_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    contact_name: Mapped[str] = mapped_column(String(180), nullable=False, default="")
    email: Mapped[str | None] = mapped_column(String(320))
    phone: Mapped[str | None] = mapped_column(String(48))
    program_key: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="prospect")
    follow_up_on: Mapped[date | None] = mapped_column(Date, index=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    converted_intake_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("public_underwriting_intakes.id", ondelete="RESTRICT"), unique=True)
    record_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)


class PartnerCompensationAgreement(TimestampMixin, Base):
    __tablename__ = "partner_compensation_agreements"
    __table_args__ = (Index("uq_partner_compensation_approved", "company_id", "program_key", unique=True,
        postgresql_where=text("status = 'approved'"), sqlite_where=text("status = 'approved'")),)
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), nullable=False, index=True)
    program_key: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    signed_document_file_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="RESTRICT"), nullable=False)
    signed_document_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    signed_document_name: Mapped[str] = mapped_column(String(255), nullable=False)
    signed_on: Mapped[date] = mapped_column(Date, nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date)
    method: Mapped[str] = mapped_column(String(12), nullable=False)
    basis: Mapped[str] = mapped_column(String(32), nullable=False)
    value: Mapped[Decimal] = mapped_column(Numeric(16, 4), nullable=False)
    campaign_key: Mapped[str | None] = mapped_column(String(64))
    share_numerator: Mapped[int | None] = mapped_column(Integer)
    share_denominator: Mapped[int | None] = mapped_column(Integer)
    require_qc_collected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="approved")
    approved_by_user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)


class PartnerPayable(TimestampMixin, Base):
    __tablename__ = "partner_payables"
    __table_args__ = (UniqueConstraint("intake_id", "agreement_id", name="uq_partner_payable_basis"),)
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    intake_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("public_underwriting_intakes.id", ondelete="RESTRICT"), nullable=False, index=True)
    agreement_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("partner_compensation_agreements.id", ondelete="RESTRICT"), nullable=False)
    beneficiary_company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), nullable=False, index=True)
    origin_company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), nullable=False)
    origin_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    projected_cents: Mapped[int | None] = mapped_column(BigInteger)
    basis_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    record_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class PartnerLedgerEntry(Base):
    __tablename__ = "partner_ledger_entries"
    __table_args__ = (UniqueConstraint("payable_id", "idempotency_key", name="uq_partner_ledger_retry"),
        CheckConstraint("amount_cents >= 0", name="ck_partner_ledger_nonnegative"))
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    payable_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("partner_payables.id", ondelete="RESTRICT"), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    occurred_on: Mapped[date] = mapped_column(Date, nullable=False)
    reference: Mapped[str | None] = mapped_column(String(180))
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    compensation_snapshot: Mapped[dict | None] = mapped_column(JSONB)


class PartnerFileCompensationVersion(Base):
    """Append-only staff pricing instructions, separate from money already earned."""
    __tablename__ = "partner_file_compensation_versions"
    __table_args__ = (UniqueConstraint("intake_id", "version", name="uq_partner_file_compensation_version"),
        UniqueConstraint("intake_id", "idempotency_key", name="uq_partner_file_compensation_retry"))
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    intake_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("public_underwriting_intakes.id", ondelete="RESTRICT"), nullable=False, index=True)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), nullable=False)
    program_key: Mapped[str] = mapped_column(String(100), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    mode: Mapped[str] = mapped_column(String(24), nullable=False)
    method: Mapped[str | None] = mapped_column(String(12))
    basis: Mapped[str | None] = mapped_column(String(32))
    value: Mapped[Decimal | None] = mapped_column(Numeric(16, 4))
    share_numerator: Mapped[int | None] = mapped_column(Integer)
    share_denominator: Mapped[int | None] = mapped_column(Integer)
    require_qc_collected: Mapped[bool | None] = mapped_column(Boolean)
    source_context: Mapped[dict] = mapped_column(JSONB, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)


class PartnerWorkspaceAudit(Base):
    __tablename__ = "partner_workspace_audits"
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), nullable=False, index=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    before: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    after: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PartnerFirmVault(TimestampMixin, Base):
    __tablename__ = "partner_firm_vaults"
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), primary_key=True)
    bucket_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="RESTRICT"), nullable=False, unique=True)


class PartnerCollectionBinding(Base):
    __tablename__ = "partner_collection_bindings"
    __table_args__ = (UniqueConstraint("intake_id", "idempotency_key", name="uq_partner_collection_binding_retry"),)
    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    intake_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("public_underwriting_intakes.id", ondelete="RESTRICT"), nullable=False, index=True)
    company_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), nullable=False)
    funding_confirmation_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("actual_funding_confirmations.id", ondelete="RESTRICT"), nullable=False)
    funding_version: Mapped[int] = mapped_column(Integer, nullable=False)
    fee_obligation_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("fee_obligations.id", ondelete="RESTRICT"), nullable=False)
    obligation_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_by_user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
