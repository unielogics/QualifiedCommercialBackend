"""Immutable revisions of a file's internal multi-loan planning worksheet."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class FinancingPlanRevision(Base):
    __tablename__ = "financing_plan_revisions"
    __table_args__ = (CheckConstraint("revision > 0", name="ck_financing_plan_revision"),)

    profile_id: Mapped[UUID] = mapped_column(
        ForeignKey("application_profiles.id", ondelete="RESTRICT"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    recorded_by: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    snapshot: Mapped[dict] = mapped_column(JSON)
