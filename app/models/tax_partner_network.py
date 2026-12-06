"""Reviewed tax-campaign source evidence and opt-in, permission-bound referrals."""
import uuid
from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class TaxPartnerOfferVersion(Base):
    __tablename__ = "tax_partner_offer_versions"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    version: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    share_numerator: Mapped[int] = mapped_column(Integer, nullable=False)
    share_denominator: Mapped[int] = mapped_column(Integer, nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)


class TaxPartnerReferralProfile(Base):
    __tablename__ = "tax_partner_referral_profiles"
    company_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), primary_key=True)
    record_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    opted_in: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    service_states: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    service_cities: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    service_zips: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    specialties: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    credentials: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    availability: Mapped[str] = mapped_column(String(24), nullable=False, default="unavailable")
    professional_status_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    compensation_rules_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    independent_engagement_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    review_status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    compensation_eligible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    compensation_review_signature: Mapped[str | None] = mapped_column(String(64))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TaxPartnerReferralCase(Base):
    __tablename__ = "tax_partner_referral_cases"
    __table_args__ = (UniqueConstraint("created_by_user_id", "idempotency_key", name="uq_tax_referral_case_retry"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    intake_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("public_underwriting_intakes.id", ondelete="RESTRICT"), nullable=False, index=True)
    target_company_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    reason_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    summary: Mapped[str] = mapped_column(String(1000), nullable=False)
    service_state: Mapped[str] = mapped_column(String(2), nullable=False)
    service_city: Mapped[str | None] = mapped_column(String(100))
    service_zip: Mapped[str | None] = mapped_column(String(5))
    record_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    consent_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    outcome: Mapped[str | None] = mapped_column(String(32))
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)


class TaxPartnerActionReceipt(Base):
    __tablename__ = "tax_partner_action_receipts"
    __table_args__ = (UniqueConstraint("target_id", "idempotency_key", name="uq_tax_partner_action_retry"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    target_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    result: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TaxPartnerClosingEvidence(Base):
    __tablename__ = "tax_partner_closing_evidence"
    __table_args__ = (UniqueConstraint("intake_id", "idempotency_key", name="uq_tax_partner_closing_retry"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    intake_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("public_underwriting_intakes.id", ondelete="RESTRICT"), nullable=False, index=True)
    funding_confirmation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("actual_funding_confirmations.id", ondelete="RESTRICT"), nullable=False)
    funding_version: Mapped[int] = mapped_column(Integer, nullable=False)
    fee_obligation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("fee_obligations.id", ondelete="RESTRICT"), nullable=False)
    obligation_version: Mapped[int] = mapped_column(Integer, nullable=False)
    verified_closing_on: Mapped[date] = mapped_column(Date, nullable=False)
    evidence_file_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bucket_files.id", ondelete="RESTRICT"), nullable=False)
    evidence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    reviewed_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)


class TaxPartnerAccrualState(Base):
    """Fair bounded recovery cursor, never a money or eligibility authority."""
    __tablename__ = "tax_partner_accrual_states"
    intake_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("public_underwriting_intakes.id", ondelete="RESTRICT"), primary_key=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
