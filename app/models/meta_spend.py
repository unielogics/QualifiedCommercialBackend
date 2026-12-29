"""Singleton for the internal Meta spend report. No customer or provider secrets."""

from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class MetaSpendCache(Base):
    __tablename__ = "meta_spend_cache"
    __table_args__ = (CheckConstraint("id = 1", name="ck_meta_spend_singleton"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    account_id: Mapped[str] = mapped_column(String(20), nullable=False)
    imported: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    synced: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_id: Mapped[str | None] = mapped_column(String(32))
    error: Mapped[str | None] = mapped_column(String(32))
