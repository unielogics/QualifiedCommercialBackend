"""Versioned servicing allocations; these records never authorize a bank debit."""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin

DOCUMENT = JSON().with_variant(JSONB(), "postgresql")


class LoanPaymentPolicy(TimestampMixin, Base):
    __tablename__ = "loan_payment_policies"
    __table_args__ = (
        UniqueConstraint("facility_id", "version", name="uq_loan_payment_policy_version"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("coverage_closings.id", ondelete="RESTRICT"), index=True
    )
    version: Mapped[int] = mapped_column(Integer)
    settings: Mapped[dict] = mapped_column(DOCUMENT)
    terms_sha256: Mapped[str] = mapped_column(String(64))
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )


class LoanPortalPayment(TimestampMixin, Base):
    __tablename__ = "loan_portal_payments"
    __table_args__ = (
        UniqueConstraint("report_id", name="uq_loan_portal_payment_report"),
        UniqueConstraint("duplicate_key", name="uq_loan_portal_payment_duplicate"),
        UniqueConstraint("source_kind", "source_id", name="uq_loan_portal_payment_source"),
        CheckConstraint(
            "amount_cents > 0 AND unapplied_cents >= 0 AND unapplied_cents <= amount_cents",
            name="ck_loan_portal_payment_amount",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("coverage_closings.id", ondelete="RESTRICT"), index=True
    )
    report_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    duplicate_key: Mapped[str] = mapped_column(String(64))
    source_kind: Mapped[str] = mapped_column(String(24), default="wire")
    source_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    unapplied_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    received_on: Mapped[date] = mapped_column(Date)
    reference: Mapped[str] = mapped_column(String(200))
    extra_to_principal: Mapped[bool] = mapped_column(default=False)
    status: Mapped[str] = mapped_column(String(24), default="unapplied")
    policy_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("loan_payment_policies.id", ondelete="RESTRICT")
    )
    recorded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    reversal_reason: Mapped[str | None] = mapped_column(Text)


class LoanPaymentAllocation(TimestampMixin, Base):
    __tablename__ = "loan_payment_allocations"
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_loan_payment_allocation_amount"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    payment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("loan_portal_payments.id", ondelete="RESTRICT"), index=True
    )
    policy_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("loan_payment_policies.id", ondelete="RESTRICT")
    )
    installment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("servicing_installments.id", ondelete="RESTRICT"), index=True
    )
    component: Mapped[str] = mapped_column(String(24))
    amount_cents: Mapped[int] = mapped_column(BigInteger)


class LoanScheduleRevision(TimestampMixin, Base):
    __tablename__ = "loan_schedule_revisions"
    __table_args__ = (
        UniqueConstraint("facility_id", "version", name="uq_loan_schedule_revision_version"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("coverage_closings.id", ondelete="RESTRICT"), index=True
    )
    payment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("loan_portal_payments.id", ondelete="RESTRICT")
    )
    version: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(100))
    before_schedule: Mapped[list] = mapped_column(DOCUMENT)
    after_schedule: Mapped[list] = mapped_column(DOCUMENT)
    policy_snapshot: Mapped[dict] = mapped_column(DOCUMENT)


class ServicingDebitHold(TimestampMixin, Base):
    __tablename__ = "servicing_debit_holds"
    __table_args__ = (
        UniqueConstraint("report_id", "installment_id", name="uq_servicing_debit_hold_report"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("coverage_closings.id", ondelete="RESTRICT"), index=True
    )
    installment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("servicing_installments.id", ondelete="RESTRICT"), index=True
    )
    report_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    status: Mapped[str] = mapped_column(String(24), default="active")
    reason: Mapped[str] = mapped_column(Text, default="Customer wire report awaiting review")
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    resolved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    resolution: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
