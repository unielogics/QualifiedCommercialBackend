"""Private, authorized staging before a partner submits a real application."""
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    false,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class TaxPartnerApplicationDraft(Base):
    __tablename__ = "tax_partner_application_drafts"
    __table_args__ = (UniqueConstraint("company_id", "idempotency_key", name="uq_tax_application_create"),
        Index("ix_tax_application_pending", "prefill_status", "updated_at"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), nullable=False, index=True)
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    source_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft")
    staff_cockpit: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    handed_off_to_firm_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    client: Mapped[dict] = mapped_column(JSONB, nullable=False)
    fields: Mapped[dict] = mapped_column(JSONB, nullable=False)
    field_sources: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    prefill_status: Mapped[str] = mapped_column(String(20), nullable=False, default="idle")
    suggestions: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    warnings: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    review: Mapped[dict | None] = mapped_column(JSONB)
    job_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    job_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    job_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    submit_key: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    submit_fingerprint: Mapped[str | None] = mapped_column(String(64))
    submission: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TaxPartnerConsent(Base):
    """Versioned evidence, never an inferred client signature or tax certification."""
    __tablename__ = "tax_partner_consents"
    __table_args__ = (UniqueConstraint("draft_id", "version", name="uq_tax_application_consent_version"),
        UniqueConstraint("profile_id", "version", name="uq_tax_profile_consent_version"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    draft_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("tax_partner_application_drafts.id", ondelete="RESTRICT"), index=True)
    company_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="RESTRICT"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(40), nullable=False, default="partner_recorded")
    snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    identity_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    profile_identity_digest: Mapped[str | None] = mapped_column(String(64))
    recorded_by_user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    recorded_by_role: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revocation_reason: Mapped[str | None] = mapped_column(String(1000))
    intake_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("public_underwriting_intakes.id", ondelete="RESTRICT"), index=True)
    profile_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("application_profiles.id", ondelete="RESTRICT"), index=True)


class TaxPartnerStagedFile(Base):
    __tablename__ = "tax_partner_staged_files"
    __table_args__ = (UniqueConstraint("draft_id", "idempotency_key", name="uq_tax_application_upload"),
        UniqueConstraint("parent_file_id", "entry_path", name="uq_tax_application_zip_entry"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    draft_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tax_partner_application_drafts.id", ondelete="RESTRICT"), nullable=False, index=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(180), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    s3_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    original_upload_key: Mapped[str | None] = mapped_column(String(1024))
    s3_version_id: Mapped[str | None] = mapped_column(String(256))
    content_hash: Mapped[str | None] = mapped_column(String(64))
    upload_status: Mapped[str] = mapped_column(String(20), nullable=False, default="uploading")
    analysis_status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    analysis: Mapped[dict | None] = mapped_column(JSONB)
    parent_file_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("tax_partner_staged_files.id", ondelete="RESTRICT"))
    entry_path: Mapped[str | None] = mapped_column(String(700))
    idempotency_key: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    uploaded_by_user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    excluded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    promoted_file_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="RESTRICT"))
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TaxPartnerApplicationEvent(Base):
    __tablename__ = "tax_partner_application_events"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    draft_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("tax_partner_application_drafts.id", ondelete="RESTRICT"), index=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(50), nullable=False)
    details: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
