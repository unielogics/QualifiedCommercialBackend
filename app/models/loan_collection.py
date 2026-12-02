"""Per-facility collection settings and durable assessment/delivery records."""

import uuid
from datetime import date, datetime

from sqlalchemy import BigInteger, Date, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class LoanCollectionPolicy(TimestampMixin, Base):
    __tablename__ = "loan_collection_policies"

    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("coverage_closings.id", ondelete="RESTRICT"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(Integer, default=1)
    settings: Mapped[dict] = mapped_column(JSONB, default=dict)
    updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )


class LoanLateFee(TimestampMixin, Base):
    __tablename__ = "loan_late_fees"
    __table_args__ = (UniqueConstraint("installment_id", name="uq_loan_late_fee_installment"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("coverage_closings.id", ondelete="RESTRICT"), index=True
    )
    installment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("servicing_installments.id", ondelete="RESTRICT")
    )
    policy_revision: Mapped[int] = mapped_column(Integer)
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    basis_cents: Mapped[int] = mapped_column(BigInteger)
    assessed_on: Mapped[date] = mapped_column(Date)
    policy_snapshot: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(24), default="assessed")
    waived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    waived_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    waiver_reason: Mapped[str | None] = mapped_column(String(500))


class LoanCollectionNotification(TimestampMixin, Base):
    __tablename__ = "loan_collection_notifications"
    __table_args__ = (
        UniqueConstraint("installment_id", "kind", "channel", name="uq_loan_collection_notice"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("coverage_closings.id", ondelete="RESTRICT"), index=True
    )
    installment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("servicing_installments.id", ondelete="RESTRICT")
    )
    policy_revision: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(40))
    channel: Mapped[str] = mapped_column(String(8))
    scheduled_on: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(24), default="claimed")
    detail: Mapped[str | None] = mapped_column(String(500))
    dispatch_key: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    delivery_snapshot: Mapped[dict | None] = mapped_column(JSONB)
    message_send_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("message_sends.id", ondelete="SET NULL")
    )
