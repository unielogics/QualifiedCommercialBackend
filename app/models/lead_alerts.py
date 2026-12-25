"""Opt-in staff notices. Only internal event keys, safe copy and delivery state."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class LeadAlertPreference(Base):
    __tablename__ = "lead_alert_preferences"

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    new_leads: Mapped[bool] = mapped_column(default=False)
    daily_report: Mapped[bool] = mapped_column(default=False)
    channel: Mapped[str] = mapped_column(String(8), default="both")
    report_hour: Mapped[int] = mapped_column(default=18)
    leads_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reports_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LeadAlertDelivery(Base):
    __tablename__ = "lead_alert_deliveries"
    __table_args__ = (
        UniqueConstraint("user_id", "event_key", name="uq_lead_alert_recipient_event"),
        Index("ix_lead_alert_recipient_source", "user_id", "source_id"),
        Index("ix_lead_alert_delivery_due", "email_state", "email_next_attempt_at"),
        Index("ix_lead_alert_recipient_created", "user_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    event_key: Mapped[str] = mapped_column(String(96))
    source_id: Mapped[UUID | None]
    kind: Mapped[str] = mapped_column(String(8))
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    deep_link: Mapped[str] = mapped_column(String(256))
    notification_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("notifications.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    email_state: Mapped[str] = mapped_column(String(16), default="off")
    email_attempts: Mapped[int] = mapped_column(default=0)
    email_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    email_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    emailed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
