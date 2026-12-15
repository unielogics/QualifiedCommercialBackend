"""Append-only desk decisions, separate from the provider's refreshed evidence."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class MiddeskUccRevision(Base):
    __tablename__ = "middesk_ucc_revisions"
    __table_args__ = (CheckConstraint("revision > 0", name="ck_middesk_ucc_revision"),)

    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("middesk_verify_runs.id", ondelete="RESTRICT"), primary_key=True
    )
    filing_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    recorded_by: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    snapshot: Mapped[dict] = mapped_column(JSON)
