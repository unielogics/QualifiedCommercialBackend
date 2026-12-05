"""Auditable authority evidence for a partner's work on one client file."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class PartnerClientAuthority(Base):
    __tablename__ = "partner_client_authorities"
    __table_args__ = (
        UniqueConstraint("profile_id", "idempotency_key", name="uq_partner_client_authority_retry"),
        Index("ix_partner_client_authority_profile", "profile_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    profile_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("application_profiles.id", ondelete="RESTRICT"), nullable=False)
    partner_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    partner_company_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="SET NULL"))
    partner_name: Mapped[str] = mapped_column(String(180), nullable=False)
    partner_company_name: Mapped[str | None] = mapped_column(String(240))
    source: Mapped[str] = mapped_column(String(40), nullable=False)
    scopes: Mapped[list] = mapped_column(JSONB, nullable=False)
    purpose: Mapped[str] = mapped_column(String(1000), nullable=False)
    recipient: Mapped[str] = mapped_column(String(300), nullable=False)
    source_reference: Mapped[str | None] = mapped_column(String(1000))
    evidence_file_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="SET NULL"))
    evidence_content_hash: Mapped[str | None] = mapped_column(String(64))
    identity_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    authorization_text: Mapped[str] = mapped_column(Text, nullable=False)
    recorded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    recorded_by_role: Mapped[str | None] = mapped_column(String(50))
    acknowledged_name: Mapped[str | None] = mapped_column(String(160))
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    request_ip: Mapped[str | None] = mapped_column(String(80))
    request_user_agent: Mapped[str | None] = mapped_column(String(700))
    parent_authority_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("partner_client_authorities.id", ondelete="RESTRICT"))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    revocation_reason: Mapped[str | None] = mapped_column(String(1000))
    revocation_evidence: Mapped[dict | None] = mapped_column(JSONB)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
