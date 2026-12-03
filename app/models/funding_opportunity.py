"""Advisory queue/current projection and append-only financial evaluations."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

STATES = ("opportunity", "improving", "needs_review", "watch", "unavailable", "pending", "error", "inactive")


class FundingOpportunityState(Base):
    __tablename__ = "funding_opportunity_states"
    __table_args__ = (
        CheckConstraint("state IN ('opportunity','improving','needs_review','watch','unavailable','pending','error','inactive')", name="ck_funding_opportunity_state"),
        CheckConstraint("revision >= 0 AND completed_generation >= 0 AND requested_generation >= completed_generation", name="ck_funding_opportunity_generation"),
        Index("ix_funding_opportunity_queue", "state", "requested_at"),
        Index("ix_funding_opportunity_pending", "requested_at", "profile_id",
              postgresql_where=text("requested_generation > completed_generation")),
    )

    profile_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("application_profiles.id", ondelete="CASCADE"), primary_key=True)
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", server_default="pending")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    requested_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    completed_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    input_signature: Mapped[str | None] = mapped_column(String(64))
    policy_signature: Mapped[str | None] = mapped_column(String(64))
    last_event_key: Mapped[str | None] = mapped_column(String(160))
    pending_reason: Mapped[str | None] = mapped_column(String(80))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), server_default=text("now()"))
    evaluated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    current_data: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    new_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_alert_signature: Mapped[str | None] = mapped_column(String(64))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))


class FundingOpportunityEvaluation(Base):
    __tablename__ = "funding_opportunity_evaluations"
    __table_args__ = (
        UniqueConstraint("profile_id", "revision", name="uq_funding_opportunity_revision"),
        CheckConstraint("revision > 0 AND generation > 0", name="ck_funding_opportunity_evaluation_revision"),
        Index("ix_funding_opportunity_history", "profile_id", "evaluated_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    profile_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("application_profiles.id", ondelete="CASCADE"), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    input_signature: Mapped[str] = mapped_column(String(64), nullable=False)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    evaluation: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # An acknowledgement may be appended to a receipt; its evaluated inputs
    # and result are never rewritten by a later source change or review.
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
