"""Short-lived lookup reuse and immutable UltraFlex Smart Populate observations."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import JSON, DateTime, ForeignKey, LargeBinary, String, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class MiddeskPrefillSnapshot(Base):
    __tablename__ = "middesk_prefill_snapshots"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    ein_fingerprint: Mapped[str] = mapped_column(String(64))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    suggestions: Mapped[dict[str, Any]] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    encrypted_body: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)


class MiddeskPrefillCacheEntry(Base):
    __tablename__ = "middesk_prefill_cache"

    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    result: Mapped[dict[str, Any]] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    snapshot_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("middesk_prefill_snapshots.id", ondelete="SET NULL"), index=True
    )
