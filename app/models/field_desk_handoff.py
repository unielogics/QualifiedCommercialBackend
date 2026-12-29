"""A referral from the existing prospect pipeline, never an applicant credential."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Index, Numeric, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class FieldDeskHandoff(TimestampMixin, Base):
    __tablename__ = "field_desk_handoffs"
    __table_args__ = (
        UniqueConstraint("actor_id", "request_id", name="uq_field_handoff_request"),
        Index("uq_field_handoff_pending", "prospect_id", "program_key", unique=True,
              postgresql_where=text("intake_id IS NULL"), sqlite_where=text("intake_id IS NULL")),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    request_id: Mapped[UUID]
    prospect_id: Mapped[UUID] = mapped_column(ForeignKey("dealer_prospects.id", ondelete="RESTRICT"))
    program_key: Mapped[str] = mapped_column(String(80))
    amount: Mapped[float] = mapped_column(Numeric(14, 2))
    goal: Mapped[str] = mapped_column(String(80))
    locale: Mapped[str] = mapped_column(String(2), default="en")
    campaign: Mapped[str | None] = mapped_column(String(120))
    referral: Mapped[str | None] = mapped_column(String(120))
    request_snapshot: Mapped[dict] = mapped_column(JSONB)
    intake_id: Mapped[UUID | None] = mapped_column(ForeignKey("public_underwriting_intakes.id", ondelete="RESTRICT"), unique=True)
    linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
