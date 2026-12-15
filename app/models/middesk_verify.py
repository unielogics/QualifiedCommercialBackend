"""Production Verify receipts kept separate from synthetic research."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class MiddeskVerifyAccess(Base):
    """Per-file production access. Neither side of a grant can be reassigned."""

    __tablename__ = "middesk_verify_access"
    __table_args__ = (UniqueConstraint("intake_id", name="uq_middesk_verify_access_intake"),)

    profile_id: Mapped[UUID] = mapped_column(
        Uuid(), ForeignKey("application_profiles.id", ondelete="RESTRICT"), primary_key=True
    )
    intake_id: Mapped[UUID] = mapped_column(
        Uuid(), ForeignKey("public_underwriting_intakes.id", ondelete="RESTRICT"), nullable=False
    )
    enabled_by_user_id: Mapped[UUID] = mapped_column(
        Uuid(), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    enabled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MiddeskVerifyRun(TimestampMixin, Base):
    __tablename__ = "middesk_verify_runs"
    __table_args__ = (
        UniqueConstraint("profile_id", name="uq_middesk_verify_profile"),
        UniqueConstraint("provider_business_id", name="uq_middesk_verify_business"),
        CheckConstraint(
            "status IN ('submitting','pending','complete','needs_review','failed','submission_unconfirmed')",
            name="ck_middesk_verify_status",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(), primary_key=True)
    profile_id: Mapped[UUID] = mapped_column(
        Uuid(), ForeignKey("application_profiles.id", ondelete="RESTRICT"), nullable=False
    )
    requested_by_user_id: Mapped[UUID] = mapped_column(
        Uuid(), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    request_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    reviewed_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_business_id: Mapped[UUID | None] = mapped_column(Uuid())
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    sync_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sync_failures: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    provider_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    findings: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    research: Mapped[dict | None] = mapped_column(JSON)
    ucc_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ucc_requested_by_user_id: Mapped[UUID | None] = mapped_column(
        Uuid(), ForeignKey("users.id", name="fk_middesk_verify_ucc_requester", ondelete="RESTRICT")
    )


class MiddeskVerifyEvent(Base):
    """One-way delivery fingerprints only. No webhook business data is retained."""

    __tablename__ = "middesk_verify_events"

    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
