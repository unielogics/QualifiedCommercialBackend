"""An optional private EZ Term worksheet, not an intake or submission."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Integer, LargeBinary, String, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class EzTermDraft(TimestampMixin, Base):
    __tablename__ = "ez_term_drafts"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    email_key: Mapped[str | None] = mapped_column(String(64), unique=True)
    verification: Mapped[dict] = mapped_column(JSONB, default=dict)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    session_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    session_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    encrypted_answers: Mapped[bytes | None] = mapped_column(LargeBinary)
    saved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    intake_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("public_underwriting_intakes.id", ondelete="SET NULL"), unique=True
    )

    @property
    def email(self) -> str | None:
        # The shared verification helper only needs a stable binding for its HMAC.
        return self.email_key
