"""One private, reviewed Google Ads report, independent of provider accounts and Meta."""

from datetime import date, datetime

from sqlalchemy import JSON, CheckConstraint, Date, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class GoogleSpendCache(Base):
    __tablename__ = "google_spend_cache"
    __table_args__ = (CheckConstraint("id = 1", name="ck_google_spend_singleton"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    account_id: Mapped[str] = mapped_column(String(10))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_through: Mapped[date] = mapped_column(Date)
    evidence: Mapped[dict] = mapped_column(JSON)
