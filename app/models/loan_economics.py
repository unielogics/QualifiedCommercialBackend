"""Prospective fee projections and noncash adjustments for funded facilities."""

import uuid
from datetime import date

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class LoanFeePolicy(TimestampMixin, Base):
    __tablename__ = "loan_fee_policies"
    __table_args__ = (
        UniqueConstraint("facility_id", "revision", name="uq_loan_fee_policy_revision"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("coverage_closings.id", ondelete="RESTRICT"), index=True
    )
    revision: Mapped[int] = mapped_column(Integer)
    effective_from: Mapped[date] = mapped_column(Date)
    rows: Mapped[list] = mapped_column(JSONB)
    reason: Mapped[str] = mapped_column(String(500))
    recorded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )


class ServicingClientCredit(TimestampMixin, Base):
    __tablename__ = "servicing_client_credits"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_servicing_client_credit_retry"),
        CheckConstraint("amount_cents > 0", name="ck_servicing_client_credit_positive"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("coverage_closings.id", ondelete="RESTRICT"), index=True
    )
    installment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("servicing_installments.id", ondelete="RESTRICT"), index=True
    )
    idempotency_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str] = mapped_column(String(500))
    effective_on: Mapped[date] = mapped_column(Date)
    recorded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
