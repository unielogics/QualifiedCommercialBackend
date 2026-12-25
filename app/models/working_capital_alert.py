"""Admin notification receipts. No applicant details or email content stored here."""
from __future__ import annotations

from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models._mixins import TimestampMixin
from app.models.working_capital_review import WorkingCapitalReview


class WorkingCapitalAlert(TimestampMixin, Base):
    __tablename__ = "working_capital_alerts"
    __table_args__ = (
        UniqueConstraint("review_id", name="uq_working_capital_alert_review"),
        UniqueConstraint("intake_id", "kind", name="uq_working_capital_alert_intake_kind"),
        UniqueConstraint("reminder_date", name="uq_working_capital_alert_date"),
        CheckConstraint(
            "(kind = 'received' AND review_id IS NOT NULL AND intake_id IS NULL AND reminder_date IS NULL) OR "
            "(kind IN ('playbook_signup','playbook_completed') AND review_id IS NULL AND intake_id IS NOT NULL "
            "AND reminder_date IS NULL) OR "
            "(kind = 'reminder' AND review_id IS NULL AND intake_id IS NULL AND reminder_date IS NOT NULL)",
            name="ck_working_capital_alert_kind",
        ),
        Index("ix_working_capital_alert_due", "email_state", "email_next_attempt_at", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    review_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("working_capital_reviews.id", ondelete="CASCADE")
    )
    review: Mapped[WorkingCapitalReview | None] = relationship()
    intake_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("public_underwriting_intakes.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(String(24))
    reminder_date: Mapped[date | None] = mapped_column(Date)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    acknowledged_by_user_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    email_state: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    email_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    email_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    emailed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    email_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    email_error: Mapped[str | None] = mapped_column(String(500))
