"""Durable, non-customer spending controls for WhatsApp inference."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class WhatsAppCreditAllocation(Base):
    __tablename__ = "whatsapp_credit_allocations"
    __table_args__ = (
        CheckConstraint(
            "daily_limit_micros > 0 AND total_limit_micros >= daily_limit_micros "
            "AND max_remaining_micros >= 0 AND prepaid_remaining_micros >= 0 "
            "AND prepaid_baseline_micros >= prepaid_remaining_micros",
            name="ck_wa_credit_bounds",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    policy_hash: Mapped[str] = mapped_column(String(64))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    max_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), unique=True)
    top_up_id: Mapped[UUID | None] = mapped_column(Uuid, unique=True)
    daily_limit_micros: Mapped[int] = mapped_column(BigInteger)
    total_limit_micros: Mapped[int] = mapped_column(BigInteger)
    max_remaining_micros: Mapped[int] = mapped_column(BigInteger)
    prepaid_baseline_micros: Mapped[int] = mapped_column(BigInteger)
    prepaid_remaining_micros: Mapped[int] = mapped_column(BigInteger)
    max_warned: Mapped[bool] = mapped_column(default=False)
    prepaid_warned: Mapped[bool] = mapped_column(default=False)
    notice_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stopped: Mapped[bool] = mapped_column(default=False)


class WhatsAppCreditAttempt(Base):
    """A keyed event reference is unique across allocation and grant boundaries."""

    __tablename__ = "whatsapp_credit_attempts"
    __table_args__ = (
        CheckConstraint("amount_micros BETWEEN 0 AND 10000", name="ck_wa_credit_attempt_cost"),
        Index("ix_wa_credit_allocation", "allocation_id", "status"),
        Index("ix_wa_credit_day", "reserved_at"),
    )

    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    allocation_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("whatsapp_credit_allocations.id", ondelete="RESTRICT")
    )
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24))
    amount_micros: Mapped[int]
