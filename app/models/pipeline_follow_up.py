"""One bounded client email sequence per intake, independent from staff alerts."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Index, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class PipelineFollowUp(TimestampMixin, Base):
    __tablename__ = "pipeline_follow_ups"
    __table_args__ = (
        Index("ix_pipeline_follow_up_due", "status", "next_at"),
        Index("ix_pipeline_follow_up_address", "address_key", "created_at"),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    intake_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("public_underwriting_intakes.id", ondelete="CASCADE"), unique=True
    )
    address_key: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(200))
    opted_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_count: Mapped[int] = mapped_column(default=0, server_default="0")
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    last_message_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("message_sends.id", ondelete="SET NULL")
    )
