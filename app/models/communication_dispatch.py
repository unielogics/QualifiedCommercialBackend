"""Durable, scoped handoffs and one-child retry lineage for client messages."""

import uuid

from sqlalchemy import ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class CommunicationDispatch(TimestampMixin, Base):
    __tablename__ = "communication_dispatches"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_communication_dispatch_key"),
        UniqueConstraint("retry_of_kind", "retry_of_id", name="uq_communication_dispatch_retry"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    channel: Mapped[str] = mapped_column(String(16))
    profile_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    facility_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    subject_kind: Mapped[str] = mapped_column(String(40))
    subject_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    retry_of_kind: Mapped[str | None] = mapped_column(String(32))
    retry_of_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    body_text: Mapped[str | None] = mapped_column(Text)
    to_phone: Mapped[str | None] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(24), default="sending")
    detail: Mapped[str] = mapped_column(String(500), default="")
    provider_message_id: Mapped[str | None] = mapped_column(String(160))
    sms_message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    email_message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    message_send_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("message_sends.id", ondelete="SET NULL"), index=True
    )
    result_thread_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
