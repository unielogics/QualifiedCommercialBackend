"""Only account reporting metadata and ad-day metrics. No credentials or contact IDs."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, DateTime, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class MetaAdsSync(Base):
    __tablename__ = "meta_ads_sync"

    account_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    timezone: Mapped[str | None] = mapped_column(String(128))
    currency: Mapped[str | None] = mapped_column(String(3))
    coverage_from: Mapped[date | None]
    coverage_to: Mapped[date | None]
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(24))


class MetaAdDelivery(Base):
    __tablename__ = "meta_ad_delivery"

    account_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    day: Mapped[date] = mapped_column(primary_key=True)
    ad_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    spend: Mapped[Decimal] = mapped_column(Numeric(22, 6))
    link_clicks: Mapped[int | None] = mapped_column(BigInteger)
    outbound_clicks: Mapped[int | None] = mapped_column(BigInteger)
