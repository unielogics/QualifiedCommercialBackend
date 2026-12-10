"""Sandbox-only research receipts; never part of financial or lending state."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def stamp() -> datetime:
    return datetime.now(UTC)


class MiddeskSandboxRun(Base):
    __tablename__ = "middesk_sandbox_runs"
    __table_args__ = (
        UniqueConstraint("profile_id", "request_id", name="uq_middesk_sandbox_request"),
        UniqueConstraint("external_id", name="uq_middesk_sandbox_external"),
        UniqueConstraint("provider_business_id", name="uq_middesk_sandbox_business"),
        CheckConstraint(
            "fixture IN ('corporation','ein_mismatch')", name="ck_middesk_sandbox_fixture"
        ),
        CheckConstraint(
            "status IN ('submitting','pending','completed','needs_review','failed')",
            name="ck_middesk_sandbox_status",
        ),
        Index("ix_middesk_sandbox_profile_created", "profile_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    profile_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("application_profiles.id", ondelete="RESTRICT"),
        nullable=False,
    )
    requested_by_user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    request_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    reviewed_search_digest: Mapped[str | None] = mapped_column(String(64))
    monitoring_baseline: Mapped[list | None] = mapped_column(JSONB)
    fixture: Mapped[str] = mapped_column(String(32), nullable=False)
    include_ein: Mapped[bool] = mapped_column(Boolean, nullable=False)
    external_id: Mapped[str] = mapped_column(String(80), nullable=False)
    provider_business_id: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="submitting")
    submission_uncertain: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    findings: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    error: Mapped[str | None] = mapped_column(String(500))
    provider_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refresh_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=stamp
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=stamp
    )


class MiddeskSandboxEvent(Base):
    __tablename__ = "middesk_sandbox_events"
    __table_args__ = (
        UniqueConstraint("event_id", name="uq_middesk_sandbox_event"),
        CheckConstraint(
            "status IN ('pending','processing','processed','ignored','failed')",
            name="ck_middesk_sandbox_event_status",
        ),
        Index("ix_middesk_sandbox_event_pending", "status", "retry_at"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    event_id: Mapped[str] = mapped_column(String(100), nullable=False)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    provider_business_id: Mapped[str] = mapped_column(String(80), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(80))
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("middesk_sandbox_runs.id", ondelete="RESTRICT")
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(String(500))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=stamp
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MiddeskSandboxMonitor(Base):
    __tablename__ = "middesk_sandbox_monitors"
    __table_args__ = (Index("ix_middesk_sandbox_monitors_due", "enabled", "next_check_at"),)

    profile_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("application_profiles.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    run_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("middesk_sandbox_runs.id", ondelete="RESTRICT"), nullable=False
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    anchor_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MiddeskSandboxCheck(Base):
    __tablename__ = "middesk_sandbox_checks"
    __table_args__ = (
        CheckConstraint(
            "trigger IN ('manual','scheduled')", name="ck_middesk_sandbox_check_trigger"
        ),
        CheckConstraint(
            "status IN ('baseline','changed','unchanged','failed')",
            name="ck_middesk_sandbox_check_status",
        ),
        Index("ix_middesk_sandbox_checks_history", "run_id", "checked_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("middesk_sandbox_runs.id", ondelete="RESTRICT"), nullable=False
    )
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    provider_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    snapshot: Mapped[list | None] = mapped_column(JSONB)
    changes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    error: Mapped[str | None] = mapped_column(String(200))
