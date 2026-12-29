"""Optional anonymous public measurements, independent of the immutable audit log."""

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import JSON, DateTime, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class SearchWindow(Base):
    """Temporary deduplication only. No identity, campaign, device or file fields."""

    __tablename__ = "ultraflex_search_windows"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    started: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bucket: Mapped[UUID | None] = mapped_column(Uuid)
    stages: Mapped[int]


class SearchDay(Base):
    """One counter per day and approved combination of public campaign dimensions."""

    __tablename__ = "ultraflex_search_days"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    day: Mapped[date] = mapped_column(index=True)
    labels: Mapped[dict] = mapped_column(JSON)
    visits: Mapped[int]
    apply: Mapped[int]
    amount: Mapped[int]
    init: Mapped[int]
    contact: Mapped[int]
