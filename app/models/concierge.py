"""Application assistance only. No phone copies, raw prompts, documents or message history."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Index, LargeBinary, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class DraftSuggestion(Base):
    """Short-lived, recipient-scoped draft choice. No chat, token or contact value."""

    __tablename__ = "concierge_draft_suggestions"

    recipient_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_key: Mapped[str | None] = mapped_column(String(64), unique=True)
    contact_binding: Mapped[str | None] = mapped_column(String(64))
    purpose: Mapped[str | None] = mapped_column(String(32))
    encrypted_details: Mapped[bytes | None] = mapped_column(LargeBinary)
    pilot_draft_id: Mapped[UUID | None] = mapped_column(Uuid)
    pilot_opt_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pilot_revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pilot_reserved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    review_id: Mapped[UUID | None] = mapped_column(Uuid, unique=True)
    review_binding: Mapped[str | None] = mapped_column(String(64))
    locale: Mapped[str | None] = mapped_column(String(2))
    disclosure: Mapped[str | None] = mapped_column(String(32))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Conversation(Base):
    __tablename__ = "concierge_conversations"
    __table_args__ = (
        Index("ix_concierge_due", "due_at"),
        Index("ix_concierge_idle", "idle_at"),
        Index("ix_concierge_recipient", "recipient_key"),
    )

    intake_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("public_underwriting_intakes.id", ondelete="CASCADE"), primary_key=True
    )
    recipient_key: Mapped[str] = mapped_column(String(64))
    program: Mapped[str] = mapped_column(String(32))
    locale: Mapped[str] = mapped_column(String(2))
    version: Mapped[int] = mapped_column(default=0)
    sms: Mapped[bool] = mapped_column(default=False)
    whatsapp: Mapped[bool] = mapped_column(default=False)
    owner_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))
    handoff: Mapped[bool] = mapped_column(default=False)
    escalated: Mapped[bool] = mapped_column(default=False)
    callback_requested: Mapped[bool] = mapped_column(default=False)
    inactive: Mapped[bool] = mapped_column(default=False)
    ai_assisted: Mapped[bool] = mapped_column(default=False)
    suggestion: Mapped[str | None] = mapped_column(String(640))
    intent: Mapped[str] = mapped_column(String(24), default="next")
    status: Mapped[str] = mapped_column(String(24), default="draft")
    last_action: Mapped[str] = mapped_column(String(32))
    last_action_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    idle_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reply_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    callback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duplicates: Mapped[int] = mapped_column(default=0)
    __mapper_args__ = {"version_id_col": version, "version_id_generator": False}


class Event(Base):
    """Immutable action and consent snapshot with mutable outbox/receipt columns."""

    __tablename__ = "concierge_events"
    __table_args__ = (
        UniqueConstraint("intake_id", "dedupe"),
        UniqueConstraint("provider", "receipt"),
        Index("ix_concierge_history", "intake_id", "at"),
        Index("ix_concierge_queue", "state", "next_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    intake_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("concierge_conversations.intake_id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(String(32))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))
    dedupe: Mapped[str] = mapped_column(String(80))
    locale: Mapped[str] = mapped_column(String(2))
    disclosure: Mapped[str | None] = mapped_column(String(32))
    sms: Mapped[bool]
    whatsapp: Mapped[bool]
    state: Mapped[str] = mapped_column(String(24), default="recorded")
    channel: Mapped[str | None] = mapped_column(String(12))
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(default=0)
    provider: Mapped[str | None] = mapped_column(String(24))
    receipt: Mapped[str | None] = mapped_column(String(64))
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ResponseLead(Base):
    """One current internal response clock per canonical QC file. Never a consent grant."""

    __tablename__ = "concierge_response_leads"
    __table_args__ = (
        Index("ix_response_open", "status", "started_at"),
        Index("ix_response_wake", "next_at"),
    )
    intake_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("public_underwriting_intakes.id", ondelete="CASCADE"), primary_key=True
    )
    generation: Mapped[int] = mapped_column(default=1)
    version: Mapped[int] = mapped_column(default=0)
    source: Mapped[str] = mapped_column(String(40))
    kind: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="open")
    phase: Mapped[int] = mapped_column(default=0)
    mode: Mapped[str] = mapped_column(String(16), default="review")
    assistant_status: Mapped[str] = mapped_column(String(16), default="blocked")
    assistant_event_id: Mapped[UUID | None] = mapped_column(Uuid)
    assistant_eligible_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assistant_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assistant_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assistant_delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    callback_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    callback_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    owner_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_event: Mapped[str] = mapped_column(String(32))
    last_event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __mapper_args__ = {"version_id_col": version, "version_id_generator": False}


class ResponseEvent(Base):
    __tablename__ = "concierge_response_events"
    __table_args__ = (
        UniqueConstraint("intake_id", "dedupe", name="uq_response_event"),
        Index("ix_response_file_events", "intake_id", "at"),
    )
    id: Mapped[UUID] = mapped_column(Uuid, default=uuid4, primary_key=True)
    intake_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("concierge_response_leads.intake_id", ondelete="CASCADE")
    )
    generation: Mapped[int]
    kind: Mapped[str] = mapped_column(String(32))
    dedupe: Mapped[str] = mapped_column(String(64))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))


class ResponseAlert(Base):
    """Staff notification delivery, independent of applicant outreach and human SLAs."""

    __tablename__ = "concierge_response_alerts"
    __table_args__ = (
        UniqueConstraint(
            "intake_id", "generation", "phase", "recipient_id", name="uq_response_alert"
        ),
        Index("ix_response_dispatch", "state", "next_at"),
    )
    id: Mapped[UUID] = mapped_column(Uuid, default=uuid4, primary_key=True)
    intake_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("concierge_response_leads.intake_id", ondelete="CASCADE")
    )
    generation: Mapped[int]
    phase: Mapped[int]
    recipient_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE")
    )
    notification_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("notifications.id", ondelete="SET NULL")
    )
    state: Mapped[str] = mapped_column(String(24))
    attempts: Mapped[int] = mapped_column(default=0)
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ClaudeCycle(Base):
    """Only measured costs, reservations and notification state for the authorized grant."""

    __tablename__ = "concierge_claude_cycles"
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    opening_micros: Mapped[int]
    used_micros: Mapped[int] = mapped_column(default=0)
    held_micros: Mapped[int] = mapped_column(default=0)
    stop_reason: Mapped[str | None] = mapped_column(String(32))
    pause_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notice_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notices: Mapped[str] = mapped_column(String(128), default="")
    pending: Mapped[str] = mapped_column(String(128), default="")


class ClaudeAttempt(Base):
    """One inference per durable event. Never store a prompt, model response, or recipient."""

    __tablename__ = "concierge_claude_attempts"
    __table_args__ = (Index("ix_claude_recover", "status", "started_at"),)
    event_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("concierge_events.id", ondelete="CASCADE"), primary_key=True
    )
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24))


class SocialPrincipal(Base):
    """Keyed channel, company asset and sender identity. No provider identifiers."""

    __tablename__ = "concierge_social_principals"
    __table_args__ = (
        UniqueConstraint("intake_id", "channel", name="uq_social_file_channel"),
    )
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    channel: Mapped[str] = mapped_column(String(12))
    intake_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("concierge_conversations.intake_id", ondelete="SET NULL")
    )
    linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    suppressed: Mapped[bool] = mapped_column(default=False)
    paused: Mapped[bool] = mapped_column(default=False)
    last_reply_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SocialReceipt(Base):
    """Deduplication survives removal of a file or an account association."""

    __tablename__ = "concierge_social_receipts"
    __table_args__ = (
        Index("ix_social_principal", "principal_key"),
        Index("ix_social_work", "state", "received_at"),
        Index("ix_social_file", "intake_id"),
    )
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    principal_key: Mapped[str] = mapped_column(String(64))
    channel: Mapped[str] = mapped_column(String(12))
    occurred: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    intent: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(24))
    intake_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("concierge_conversations.intake_id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    action: Mapped[str | None] = mapped_column(String(20))


class SocialPairing(Base):
    """Latest explicit grant per file and channel. Prior changes remain in Event."""

    __tablename__ = "concierge_social_pairings"
    intake_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("concierge_conversations.intake_id", ondelete="CASCADE"), primary_key=True
    )
    channel: Mapped[str] = mapped_column(String(12), primary_key=True)
    code_digest: Mapped[str | None] = mapped_column(String(64), unique=True)
    binding: Mapped[str] = mapped_column(String(64))
    locale: Mapped[str] = mapped_column(String(2))
    disclosure: Mapped[str] = mapped_column(String(32))
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
