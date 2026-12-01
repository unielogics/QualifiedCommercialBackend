"""A version-specific coverage decision and, after closing, the funded facility."""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class CoverageClosing(TimestampMixin, Base):
    __tablename__ = "coverage_closings"
    __table_args__ = (
        UniqueConstraint("term_kind", "term_sheet_id", name="uq_coverage_closing_sheet"),
        CheckConstraint(
            "term_kind IN ('application_term_sheet','production_term_sheet')",
            name="ck_coverage_closing_kind",
        ),
        CheckConstraint(
            "status IN ('accepted','declined','scheduled','closed')",
            name="ck_coverage_closing_status",
        ),
        CheckConstraint(
            "first_payment_date IS NULL OR first_payment_date > closing_date",
            name="ck_coverage_closing_dates",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    profile_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("application_profiles.id", ondelete="RESTRICT"), index=True
    )
    term_kind: Mapped[str] = mapped_column(String(32))
    term_sheet_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    term_sheet_version: Mapped[int] = mapped_column(Integer)
    offer_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("application_offer_delivery_items.id", ondelete="RESTRICT")
    )
    decision_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    terms: Mapped[dict] = mapped_column(JSONB)
    payoffs: Mapped[list] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(24))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    closing_date: Mapped[date | None] = mapped_column(Date)
    first_payment_date: Mapped[date | None] = mapped_column(Date)
    creditor_name: Mapped[str | None] = mapped_column(String(180))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    closing_reference: Mapped[str | None] = mapped_column(String(240))
    funding_confirmation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("actual_funding_confirmations.id", ondelete="RESTRICT"), unique=True
    )
    debt_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("dos_debts.id", ondelete="RESTRICT"), unique=True
    )
    refinanced_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("coverage_closings.id", ondelete="RESTRICT")
    )
    refinanced_on: Mapped[date | None] = mapped_column(Date)
    servicing_agreement_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("production_term_sheets.id", ondelete="RESTRICT"), unique=True
    )
    servicing_agreement_version: Mapped[int | None] = mapped_column(Integer)
    servicing_agreement_package_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("production_package_revisions.id", ondelete="RESTRICT")
    )
    servicing_agreement_sha256: Mapped[str | None] = mapped_column(String(64))
