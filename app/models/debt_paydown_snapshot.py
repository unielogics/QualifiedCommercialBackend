"""Where a file's debts stood the last time they were carried forward.

One row per file, rewritten in place by the weekly run
(`services/debt_outlook.sweep`). It is a reading, not a record: every figure
here can be worked out again from the debt schedule, so nothing reads it as
the truth about a debt. It exists so the desk can list the files whose
paydowns stand out without carrying every schedule forward on each page load,
and so a file can say since when it has stood out (`ready_since`).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class DebtPaydownSnapshot(Base):
    __tablename__ = "debt_paydown_snapshots"
    __table_args__ = (Index("ix_debt_paydown_snapshots_status", "status"),)

    profile_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("application_profiles.id", ondelete="CASCADE"), primary_key=True
    )
    #: ready | soon | watch | unknown (services/debt_paydown.py).
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    #: The first day of the current unbroken run of `ready`; null otherwise.
    ready_since: Mapped[date | None] = mapped_column(Date)
    #: The rules the reading was made under (`debt_paydown.RULES_VERSION`, 0291).
    rules_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    #: The day the estimate is for.
    computed_on: Mapped[date] = mapped_column(Date, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    debts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    tracked: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    as_of_earliest: Mapped[date | None] = mapped_column(Date)
    stated_total: Mapped[float | None] = mapped_column(Numeric(14, 2))
    estimated_total: Mapped[float | None] = mapped_column(Numeric(14, 2))
    paid_since: Mapped[float | None] = mapped_column(Numeric(14, 2))
    monthly_stated: Mapped[float | None] = mapped_column(Numeric(14, 2))
    monthly_freed: Mapped[float | None] = mapped_column(Numeric(14, 2))
    headline: Mapped[str | None] = mapped_column(Text)
    signals: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
