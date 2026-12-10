"""Durable partner submission; sensitive application snapshots are ciphertext only."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class QuiditySubmission(TimestampMixin, Base):
    __tablename__ = "quidity_submissions"
    __table_args__ = (
        UniqueConstraint("profile_id", "environment", name="uq_quidity_profile_environment"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    profile_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("application_profiles.id"), index=True
    )
    environment: Mapped[str] = mapped_column(String(16))
    external_reference_id: Mapped[str] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)
    payload_hash: Mapped[str] = mapped_column(String(64))
    encrypted_payload: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    consent: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(24), index=True, default="queued")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_token: Mapped[UUID | None] = mapped_column(Uuid)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    reference_id: Mapped[str | None] = mapped_column(String(64))
    request_id: Mapped[str | None] = mapped_column(String(120))
    provider_status: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(String(300))
    readiness: Mapped[dict] = mapped_column(JSON, default=dict)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    provider_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_refresh_error: Mapped[str | None] = mapped_column(String(300))


class QuidityDocumentManifest(TimestampMixin, Base):
    """Selection can be saved before an application has a provider reference."""

    __tablename__ = "quidity_document_manifests"
    __table_args__ = (
        UniqueConstraint(
            "profile_id", "environment", name="uq_quidity_manifest_profile_environment"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    profile_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("application_profiles.id"), index=True
    )
    environment: Mapped[str] = mapped_column(String(16))
    selection: Mapped[dict] = mapped_column(JSON, default=dict)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    inventory_hash: Mapped[str | None] = mapped_column(String(64))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class QuidityDocumentTransfer(TimestampMixin, Base):
    """One immutable provider upload per exact content, with no unsafe POST replay."""

    __tablename__ = "quidity_document_transfers"
    __table_args__ = (
        UniqueConstraint("submission_id", "content_hash", name="uq_quidity_document_content"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    submission_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("quidity_submissions.id"), index=True
    )
    file_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("bucket_files.id"), index=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    source_version_id: Mapped[str | None] = mapped_column(String(256))
    source_stamp: Mapped[str] = mapped_column(String(32))
    document_type: Mapped[str] = mapped_column(String(40))
    statement_month: Mapped[str | None] = mapped_column(String(7))
    account_key: Mapped[str | None] = mapped_column(String(32))
    account_last_four: Mapped[str | None] = mapped_column(String(4))
    file_name: Mapped[str] = mapped_column(String(150))
    content_type: Mapped[str] = mapped_column(String(80))
    size_bytes: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(24), default="queued", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    claim_token: Mapped[UUID | None] = mapped_column(Uuid)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    request_id: Mapped[str | None] = mapped_column(String(120))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(String(300))
    receipt: Mapped[dict] = mapped_column(JSON, default=dict)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class QuidityDocumentSendBatch(Base):
    """Append-only authorization and selected-source summary, never an attempt log."""

    __tablename__ = "quidity_document_send_batches"
    __table_args__ = (
        CheckConstraint(
            "source IN ('staff_documents','initial_application')", name="ck_quidity_batch_source"
        ),
        CheckConstraint("json_array_length(items) > 0", name="ck_quidity_batch_not_empty"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    submission_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("quidity_submissions.id"), index=True
    )
    actor_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))
    source: Mapped[str] = mapped_column(String(32))
    selection_revision: Mapped[int] = mapped_column(Integer)
    authorized_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    items: Mapped[list] = mapped_column(JSON)
