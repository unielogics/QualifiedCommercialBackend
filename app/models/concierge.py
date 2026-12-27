"""Application assistance only. No phone copies, raw prompts, documents or message history."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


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
