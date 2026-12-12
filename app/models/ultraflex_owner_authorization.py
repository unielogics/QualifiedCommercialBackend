"""A limited identity grant for one owner of one staged application."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, LargeBinary, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class UltraFlexOwnerAuthorization(TimestampMixin, Base):
    __tablename__ = "ultraflex_owner_authorizations"

    draft_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("ultraflex_drafts.id", ondelete="CASCADE"), primary_key=True)
    owner_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    owner_fingerprint: Mapped[str] = mapped_column(String(64))
    token_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consent_version: Mapped[str | None] = mapped_column(String(64))
    consented_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    encrypted_identity: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
