"""Internal underwriting review and its associated application file."""

from uuid import UUID

from sqlalchemy import JSON, ForeignKey, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class WorkingCapitalReview(TimestampMixin, Base):
    __tablename__ = "working_capital_reviews"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    profile_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("application_profiles.id", ondelete="SET NULL"), unique=True
    )
    request_hash: Mapped[str] = mapped_column(String(64))
    applicant_data: Mapped[dict] = mapped_column(JSON)
    consent: Mapped[dict] = mapped_column(JSON)
    initial_screening: Mapped[dict] = mapped_column(JSON)
    screening: Mapped[dict] = mapped_column(JSON)
    verification: Mapped[dict] = mapped_column(JSON, default=dict)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(24), default="received")
