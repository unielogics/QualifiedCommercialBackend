"""Servicing reports, private evidence and customer correspondence.

A report is never a ledger entry. Evidence follows the ServicingContract
pattern, with bounded, deferred originals committed atomically with the report.
"""

from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class LoanTransferInstructions(Base):
    """Published per-loan revisions. Never copied into payment or email metadata."""

    __tablename__ = "loan_transfer_instructions"
    facility_id: Mapped[UUID] = mapped_column(ForeignKey("coverage_closings.id"), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    reporting_enabled: Mapped[bool] = mapped_column(Boolean)
    wire_available: Mapped[bool] = mapped_column(Boolean)
    ach_available: Mapped[bool] = mapped_column(Boolean)
    encrypted_content: Mapped[bytes | None] = mapped_column(deferred=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_by: Mapped[UUID] = mapped_column(ForeignKey("users.id"))


class LoanWireReport(Base):
    __tablename__ = "loan_wire_reports"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_loan_wire_submission"),
        UniqueConstraint("bank_key", name="uq_loan_wire_bank"),
        CheckConstraint("transfer_method IN ('wire', 'ach')", name="ck_loan_report_method"),
        CheckConstraint("amount_cents > 0 AND (received_cents IS NULL OR received_cents > 0)"),
        CheckConstraint(
            "status IN ('pending','needs_info','declined','duplicate','unapplied','confirmed','reversed')"
        ),
        Index("ix_loan_wire_queue", "facility_id", "status", "submitted_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    facility_id: Mapped[UUID] = mapped_column(ForeignKey("coverage_closings.id"))
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    idempotency_key: Mapped[UUID]
    transfer_method: Mapped[str] = mapped_column(String(8), default="wire", server_default="wire")
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    sent_on: Mapped[date]
    reference: Mapped[str] = mapped_column(String(200))
    extra_to_principal: Mapped[bool]
    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    status: Mapped[str] = mapped_column(String(20), default="pending")
    revision: Mapped[int] = mapped_column(default=1)
    note: Mapped[str | None] = mapped_column(Text)
    received_on: Mapped[date | None]
    received_cents: Mapped[int | None] = mapped_column(BigInteger)
    bank_reference: Mapped[str | None] = mapped_column(String(200))
    bank_key: Mapped[str | None] = mapped_column(String(64))
    payment_id: Mapped[UUID | None] = mapped_column(unique=True)
    duplicate_of_id: Mapped[UUID | None] = mapped_column(ForeignKey("loan_wire_reports.id"))


class LoanWireFile(Base):
    __tablename__ = "loan_wire_files"
    __table_args__ = (
        UniqueConstraint("report_id", "kind", name="uq_loan_wire_file_kind"),
        CheckConstraint("kind IN ('proof', 'staff')"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    report_id: Mapped[UUID] = mapped_column(ForeignKey("loan_wire_reports.id"))
    uploader_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    kind: Mapped[str] = mapped_column(String(12))
    name: Mapped[str] = mapped_column(String(200))
    media_type: Mapped[str] = mapped_column(String(32))
    sha256: Mapped[str] = mapped_column(String(64))
    content: Mapped[bytes] = mapped_column(deferred=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LoanWireReview(Base):
    __tablename__ = "loan_wire_reviews"
    __table_args__ = (UniqueConstraint("actor_id", "request_key", name="uq_loan_wire_review"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    report_id: Mapped[UUID] = mapped_column(ForeignKey("loan_wire_reports.id"), index=True)
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    request_key: Mapped[UUID]
    fingerprint: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(20))
    result: Mapped[str] = mapped_column(String(20))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LoanReminderPreference(Base):
    __tablename__ = "loan_reminder_preferences"
    facility_id: Mapped[UUID] = mapped_column(ForeignKey("coverage_closings.id"), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    email: Mapped[bool]
    sms: Mapped[bool]
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class LoanSupportMessage(Base):
    __tablename__ = "loan_support_messages"
    __table_args__ = (Index("ix_loan_support_thread", "facility_id", "customer_id", "sent_at"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    facility_id: Mapped[UUID] = mapped_column(ForeignKey("coverage_closings.id"))
    customer_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    sender_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    body: Mapped[str] = mapped_column(Text)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
