"""Public UltraFlex application in progress, before lender submission."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Integer, LargeBinary, String, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models._mixins import TimestampMixin
from app.models.middesk_prefill_cache import MiddeskPrefillSnapshot


class UltraFlexDraft(TimestampMixin, Base):
    __tablename__ = "ultraflex_drafts"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(254), index=True)
    phone: Mapped[str] = mapped_column(String(10))
    full_name: Mapped[str | None] = mapped_column(String(160))
    locale: Mapped[str] = mapped_column(String(2))
    applicant_role: Mapped[str | None] = mapped_column(String(14))
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")

    session_hash: Mapped[str] = mapped_column(String(64), unique=True)
    session_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sms_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verification: Mapped[dict] = mapped_column(JSONB, default=dict)
    resume_ticket_hash: Mapped[str | None] = mapped_column(String(64), unique=True)

    intake_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("public_underwriting_intakes.id", ondelete="CASCADE"), unique=True
    )
    profile_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("application_profiles.id", ondelete="CASCADE"), unique=True
    )
    bucket_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("buckets.id", ondelete="CASCADE"))
    room_link_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("bucket_upload_links.id", ondelete="SET NULL")
    )
    pin_configured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bank_qualified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    encrypted_tax_id: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    middesk_prefill_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("middesk_prefill_snapshots.id", ondelete="RESTRICT"), index=True
    )
    middesk_prefill: Mapped[MiddeskPrefillSnapshot | None] = relationship(lazy="selectin")
    business: Mapped[dict] = mapped_column(JSONB, default=dict)
    loan: Mapped[dict] = mapped_column(JSONB, default=dict)
    owners: Mapped[list[dict]] = mapped_column(JSONB, default=list)
