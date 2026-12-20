"""Durable, provider-credential-free bank lifecycle events and delivery state."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class ConnectionEvent(TimestampMixin, Base):
    __tablename__ = "connection_events"
    __table_args__ = (
        CheckConstraint("owner_kind IN ('application','dealer')", name="ck_connection_events_owner"),
        CheckConstraint(
            "event_type IN ('connected','disconnected','reconnect_required','reconnected','paused','resumed','revoked')",
            name="ck_connection_events_type",
        ),
        Index("ix_connection_events_owner", "owner_kind", "owner_id", "created_at"),
        Index("ix_connection_events_item", "item_id", "created_at"),
        Index("ix_connection_events_notify", "created_at", postgresql_where=text("notified_at IS NULL")),
        Index("ix_connection_events_email", "email_state", "email_next_attempt_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # These internal IDs may reference either product. Removal of a link must
    # not cascade away the receipt that reports its disconnection.
    owner_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    institution_name: Mapped[str | None] = mapped_column(String(160))
    reason: Mapped[str | None] = mapped_column(String(48))
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    email_state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    email_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    email_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    emailed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    email_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    email_error: Mapped[str | None] = mapped_column(String(500))
