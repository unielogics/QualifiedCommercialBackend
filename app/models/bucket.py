from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app import request_context
from app.db import Base
from app.models._mixins import TimestampMixin
from app.retention import (
    BUCKET_EVIDENCE_RETENTION_CLASS,
    BUCKET_RETENTION_CLASS,
    ProtectedRecordDeletionError,
    default_deadline,
    physical_deletion_prohibited,
    retention_state,
)

# A protected compliance artifact without an expiry is an incomplete record,
# not an unprotected one.  Keeping this vocabulary next to the enforcement
# primitive makes every deletion path fail closed in the same way.
PROTECTED_RETENTION_CLASSES = frozenset(
    {
        "ach_authorization_proof",
        "ach_debit_notice",
        "payment_agreement",
    }
)

if TYPE_CHECKING:
    from app.models.user import User


bucket_share_files = Table(
    "bucket_share_files",
    Base.metadata,
    Column("share_id", PG_UUID(as_uuid=True), ForeignKey("bucket_shares.id", ondelete="CASCADE"), primary_key=True),
    Column("file_id", PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="CASCADE"), primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)


bucket_vendor_access_files = Table(
    "bucket_vendor_access_files",
    Base.metadata,
    Column("vendor_access_id", PG_UUID(as_uuid=True), ForeignKey("bucket_vendor_access.id", ondelete="CASCADE"), primary_key=True),
    Column("file_id", PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="CASCADE"), primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)


bucket_public_share_files = Table(
    "bucket_public_share_files",
    Base.metadata,
    Column("public_share_id", PG_UUID(as_uuid=True), ForeignKey("bucket_public_shares.id", ondelete="CASCADE"), primary_key=True),
    Column("file_id", PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="CASCADE"), primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)


class Bucket(TimestampMixin, Base):
    __tablename__ = "buckets"
    __table_args__ = (
        CheckConstraint(
            "name_sync_mode IN ('linked','custom')",
            name="ck_buckets_name_sync_mode",
        ),
        # One vocabulary for what kind of room this is. Free text here once held
        # a partner's name as a "type"; operator_files derives the vertical from
        # these values, so each keeps its substring (main_street, mca, dealer).
        CheckConstraint(
            "bucket_type IS NULL OR bucket_type IN ("
            "'general','loan_file','underwriting','application_profile',"
            "'dealer_ai_intake','main_street_intake','real_estate_ai_intake',"
            "'mca_refinance_intake','commercial_foreclosure_rescue','business_capital_referral')",
            name="ck_buckets_bucket_type",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(180), nullable=False)
    bucket_type: Mapped[str | None] = mapped_column(String(80), nullable=True)
    client_name: Mapped[str | None] = mapped_column(String(180), nullable=True)
    purpose: Mapped[str | None] = mapped_column(String(255), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_context: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(40), nullable=False, default="collecting_documents")
    name_sync_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="custom", server_default="custom"
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retention_class: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=BUCKET_RETENTION_CLASS,
        server_default=BUCKET_RETENTION_CLASS,
    )
    protected_until: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=default_deadline,
    )
    legal_hold: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    @property
    def retention_state(self) -> str:
        return retention_state(
            protected_until=self.protected_until,
            legal_hold=self.legal_hold,
        )

    def is_physical_deletion_prohibited(
        self,
        *,
        at: datetime | None = None,
        governed_purge: bool = False,
    ) -> bool:
        return physical_deletion_prohibited(
            protected_until=self.protected_until,
            legal_hold=self.legal_hold,
            at=at,
            governed_purge=governed_purge,
        )

    created_by: Mapped[User | None] = relationship(foreign_keys=[created_by_id])
    requested_documents: Mapped[list[BucketRequestedDocument]] = relationship(
        back_populates="bucket", cascade="all, delete-orphan"
    )
    files: Mapped[list[BucketFile]] = relationship(
        back_populates="bucket", cascade="all, delete-orphan"
    )
    file_annotations: Mapped[list[BucketFileAnnotation]] = relationship(
        back_populates="bucket", cascade="all, delete-orphan"
    )
    upload_links: Mapped[list[BucketUploadLink]] = relationship(
        back_populates="bucket", cascade="all, delete-orphan"
    )
    shares: Mapped[list[BucketShare]] = relationship(
        back_populates="bucket", cascade="all, delete-orphan"
    )
    vendor_access: Mapped[list[BucketVendorAccess]] = relationship(
        back_populates="bucket", cascade="all, delete-orphan"
    )
    public_shares: Mapped[list[BucketPublicShare]] = relationship(
        back_populates="bucket", cascade="all, delete-orphan"
    )
    notes: Mapped[list[BucketNote]] = relationship(
        back_populates="bucket", cascade="all, delete-orphan"
    )
    activity: Mapped[list[BucketActivityLog]] = relationship(
        back_populates="bucket", cascade="all, delete-orphan"
    )
    ai_reviews: Mapped[list[BucketAIReview]] = relationship(
        back_populates="bucket", cascade="all, delete-orphan"
    )
    ai_messages: Mapped[list[BucketAIMessage]] = relationship(
        back_populates="bucket", cascade="all, delete-orphan"
    )
    ai_action_items: Mapped[list[BucketAIActionItem]] = relationship(
        back_populates="bucket", cascade="all, delete-orphan"
    )
    ai_chat_actions: Mapped[list[BucketAIChatAction]] = relationship(
        back_populates="bucket", cascade="all, delete-orphan"
    )


class BucketDocumentTemplate(TimestampMixin, Base):
    __tablename__ = "bucket_document_templates"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(180), nullable=False, unique=True)
    category: Mapped[str | None] = mapped_column(String(100), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    allow_multiple_files: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")


class BucketRequestedDocument(TimestampMixin, Base):
    __tablename__ = "bucket_requested_documents"
    __table_args__ = (
        Index(
            "uq_bucket_requested_documents_supporting_group",
            "bucket_id",
            unique=True,
            postgresql_where=text("requirement_key = 'supporting_documents'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    template_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_document_templates.id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(180), nullable=False)
    category: Mapped[str | None] = mapped_column(String(100), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    allow_multiple_files: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="requested", server_default="requested")
    # A closed ask is no longer owed. The reason names what closed it (today:
    # the bucket's archive) so a restore can reopen exactly that set.
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    is_custom: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Generic e-sign extension (credit-authorization forms, and any future
    # "have the client sign X" requested document) — reuses the SAME
    # upload-driven satisfaction mechanism: the rendered signature certificate
    # is stored as a normal BucketFile linked via requested_document_id, so
    # signing a document is, mechanically, uploading a file. No new
    # satisfaction/status-flip logic is needed.
    requires_signature: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # "credit_authorization" drives the identity-fields form shown alongside
    # the signature pad (mirrors CreditPullRequest); "custom" is any other
    # admin-requested signed form with no extra fields collected.
    signature_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # An admin-uploaded blank-form BucketFile shown to the client for context
    # (e.g. a dealer-specific disclosure) — falls back to
    # signature_document_text (a stored default, e.g. the real-estate FCRA
    # disclosure) when no template is attached.
    template_file_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="SET NULL"), nullable=True
    )
    signature_document_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    requirement_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    requirement_source: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    bucket: Mapped[Bucket] = relationship(back_populates="requested_documents")
    template: Mapped[BucketDocumentTemplate | None] = relationship()
    template_file: Mapped[BucketFile | None] = relationship(foreign_keys=[template_file_id])
    files: Mapped[list[BucketFile]] = relationship(
        back_populates="requested_document", foreign_keys="BucketFile.requested_document_id"
    )
    signatures: Mapped[list[BucketDocumentSignature]] = relationship(
        back_populates="requested_document", cascade="all, delete-orphan"
    )


class BucketUploadLink(TimestampMixin, Base):
    __tablename__ = "bucket_upload_links"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token: Mapped[str] = mapped_column(String(96), nullable=False, unique=True, index=True)
    recipient_name: Mapped[str] = mapped_column(String(180), nullable=False)
    recipient_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Takeover window: while this is in the future a human is answering the
    # borrower in the client thread, so the AI stays out of it.
    ai_paused_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    allow_notes: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    allow_multiple_sessions: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    can_use_ai_chat: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    can_view_ai_tasks: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    passcode_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    encrypted_passcode: Mapped[str | None] = mapped_column(Text, nullable=True)
    passcode_encryption_provider: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # Set when the client replaced the generated PIN with one of their own.
    # Null means the room should still offer that on entry.
    passcode_set_by_client_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active", server_default="active")
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    bucket: Mapped[Bucket] = relationship(back_populates="upload_links")


class BucketFile(TimestampMixin, Base):
    __tablename__ = "bucket_files"
    __table_args__ = (
        UniqueConstraint("document_family_id", "document_version_number", name="uq_bucket_document_version"),
        Index("ix_bucket_document_family", "document_family_id"),
        Index("uq_bucket_upload_retry", "bucket_id", "upload_idempotency_key", unique=True, postgresql_where=text("upload_idempotency_key IS NOT NULL")),
        Index("ix_bucket_files_retention", "retention_class", "protected_until"),
        Index("ix_bucket_files_source_entity", "source_entity_type", "source_entity_id"),
        Index(
            "uq_bucket_files_protected_source_ref",
            "source_entity_type",
            "source_entity_id",
            "retention_class",
            "source_immutable_ref",
            unique=True,
            postgresql_where=text(
                "source_entity_type IS NOT NULL "
                "AND source_entity_id IS NOT NULL "
                "AND retention_class IS NOT NULL "
                "AND source_immutable_ref IS NOT NULL"
            ),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_family_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, default=uuid.uuid4)
    document_version_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    is_current_document_version: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    document_version_status: Mapped[str] = mapped_column(String(24), nullable=False, default="current", server_default="current")
    supersedes_file_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    duplicate_of_file_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    upload_idempotency_key: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    #: How this document got here, decided by the route rather than the request
    #: body. See services/provenance.py. Null on rows written before the trail
    #: existed, which reads as "not recorded".
    source_kind: Mapped[str | None] = mapped_column(String(24), nullable=True, index=True)
    source_detail: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Compliance artifacts remain ordinary bucket files for preview/download,
    # but these fields let every deletion path enforce the same retention
    # policy.  ``source_entity_id`` intentionally has no foreign key: proof of
    # authorization must remain reproducible even when its workflow record is
    # later archived or removed under a different retention policy.
    retention_class: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=BUCKET_EVIDENCE_RETENTION_CLASS,
        server_default=BUCKET_EVIDENCE_RETENTION_CLASS,
    )
    protected_until: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=default_deadline,
    )
    legal_hold: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    source_entity_type: Mapped[str | None] = mapped_column(String(48), nullable=True)
    source_entity_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    source_immutable_ref: Mapped[str | None] = mapped_column(String(160), nullable=True)
    #: Set whenever a signed-in user of ours put it here. uploaded_by_name is a
    #: display string the client's own browser can supply; this one cannot be.
    uploaded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    @property
    def source_label(self) -> str:
        """One readable line for the operator. Serialised on the file reads."""
        from app.services import provenance

        return provenance.describe_document(self)

    def is_deletion_prohibited(
        self,
        *,
        at: datetime | None = None,
        governed_purge: bool = False,
    ) -> bool:
        """Return whether physical deletion is currently forbidden.

        This model-level primitive keeps time comparison policy in one place;
        storage purge and hard-delete paths must call it before removing the
        row or its S3 object. A legal hold has no expiry. Naive legacy
        timestamps are treated as UTC.
        """

        if not governed_purge:
            return True
        if self.legal_hold:
            return True
        if (
            self.retention_class in PROTECTED_RETENTION_CLASSES
            and self.protected_until is None
        ):
            return True
        if self.protected_until is None:
            return False
        protected_until = self.protected_until
        if protected_until.tzinfo is None:
            protected_until = protected_until.replace(tzinfo=UTC)
        checked_at = at or datetime.now(UTC)
        if checked_at.tzinfo is None:
            checked_at = checked_at.replace(tzinfo=UTC)
        return protected_until > checked_at

    def is_soft_deletion_prohibited(self, *, at: datetime | None = None) -> bool:
        """Protect immutable compliance proof while allowing recoverable trash.

        Ordinary evidence remains physically protected, but an operator may
        move it to Deleted files because that action retains both row and
        object bytes. Existing ACH/agreement rules remain stronger.
        """

        if self.legal_hold:
            return True
        return (
            self.retention_class in PROTECTED_RETENTION_CLASSES
            and self.is_deletion_prohibited(at=at, governed_purge=True)
        )

    @property
    def retention_state(self) -> str:
        return retention_state(
            protected_until=self.protected_until,
            legal_hold=self.legal_hold,
        )

    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    requested_document_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_requested_documents.id", ondelete="SET NULL"), nullable=True
    )
    upload_link_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_upload_links.id", ondelete="SET NULL"), nullable=True
    )
    application_plaid_item_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("application_plaid_items.id", ondelete="SET NULL"), nullable=True
    )
    plaid_statement_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    statement_period: Mapped[str | None] = mapped_column(String(7), nullable=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    s3_key: Mapped[str] = mapped_column(String(700), nullable=False)
    # S3 object version captured from PutObject/HeadObject.  Protected proof
    # downloads bind to this version so enabling bucket versioning cannot make
    # a later object version silently replace the evidence that was signed.
    s3_version_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    content_type: Mapped[str] = mapped_column(String(160), nullable=False, default="application/octet-stream")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    uploaded_by_name: Mapped[str | None] = mapped_column(String(180), nullable=True)
    uploaded_by_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="uploaded", server_default="uploaded")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    delete_storage_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    parent_zip_file_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="SET NULL"), nullable=True, index=True
    )
    zip_entry_path: Mapped[str | None] = mapped_column(String(700), nullable=True)
    extraction_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    extraction_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # SHA-256 of the last-fetched S3 object bytes; compared against
    # bucket_file_analyses.content_hash to detect an unchanged file and reuse
    # its cached AI analysis without re-spending tokens.
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    bucket: Mapped[Bucket] = relationship(back_populates="files")
    requested_document: Mapped[BucketRequestedDocument | None] = relationship(
        back_populates="files", foreign_keys=[requested_document_id]
    )
    upload_link: Mapped[BucketUploadLink | None] = relationship()
    parent_zip_file: Mapped[BucketFile | None] = relationship(remote_side=[id], back_populates="extracted_files")
    extracted_files: Mapped[list[BucketFile]] = relationship(back_populates="parent_zip_file")
    shares: Mapped[list[BucketShare]] = relationship(
        secondary=bucket_share_files,
        back_populates="files",
    )
    vendor_access: Mapped[list[BucketVendorAccess]] = relationship(
        secondary=bucket_vendor_access_files,
        back_populates="files",
    )
    public_shares: Mapped[list[BucketPublicShare]] = relationship(
        secondary=bucket_public_share_files,
        back_populates="files",
    )
    annotations: Mapped[list[BucketFileAnnotation]] = relationship(back_populates="file", cascade="all, delete-orphan")
    analyses: Mapped[list[BucketFileAnalysis]] = relationship(back_populates="file", cascade="all, delete-orphan")


class BucketDocumentSignature(TimestampMixin, Base):
    """A client's e-signature on a requested document (generic — used for the
    credit-authorization form and any future "have the client sign X" need).
    Mirrors PaymentAuthorization's typed-name + canvas-signature + rendered
    certificate pattern, minus the Stripe fields (this flow never touches
    billing). The rendered certificate is stored as a normal BucketFile
    (via result_file_id) that ALSO satisfies the BucketRequestedDocument via
    the existing upload-driven _recalculate_requested_document_status — signing
    a document is, mechanically, uploading a file."""

    __tablename__ = "bucket_document_signatures"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    requested_document_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_requested_documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The rendered certificate PDF, stored as a normal BucketFile on the same
    # bucket (requested_document_id set on that row too — this is what flips
    # the checklist item to "uploaded").
    result_file_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="SET NULL"), nullable=True
    )
    document_version: Mapped[str] = mapped_column(String(32), nullable=False)
    document_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    typed_name: Mapped[str] = mapped_column(String(160), nullable=False)
    esign_consent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    signature_s3_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    signature_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    certificate_s3_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    certificate_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Only populated when the parent requested-document's signature_kind is
    # "credit_authorization" — the applicant's own identifying info for the
    # bureau pull (mirrors CreditPullRequest). SSN is deliberately NOT a field
    # here; it is never persisted, only forwarded live at pull time.
    applicant_data: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    signed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    requested_document: Mapped[BucketRequestedDocument] = relationship(
        back_populates="signatures", foreign_keys=[requested_document_id]
    )
    result_file: Mapped[BucketFile | None] = relationship(foreign_keys=[result_file_id])


class BucketFileAnnotation(TimestampMixin, Base):
    __tablename__ = "bucket_file_annotations"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    file_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="CASCADE"), nullable=False, index=True
    )
    share_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_shares.id", ondelete="SET NULL"), nullable=True, index=True
    )
    vendor_access_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_vendor_access.id", ondelete="SET NULL"), nullable=True, index=True
    )
    page_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    x: Mapped[float] = mapped_column(Float, nullable=False)
    y: Mapped[float] = mapped_column(Float, nullable=False)
    width: Mapped[float] = mapped_column(Float, nullable=False)
    height: Mapped[float] = mapped_column(Float, nullable=False)
    comment: Mapped[str] = mapped_column(Text, nullable=False)
    author_name: Mapped[str] = mapped_column(String(180), nullable=False)
    author_role: Mapped[str] = mapped_column(String(40), nullable=False)

    bucket: Mapped[Bucket] = relationship(back_populates="file_annotations")
    file: Mapped[BucketFile] = relationship(back_populates="annotations")
    share: Mapped[BucketShare | None] = relationship()
    vendor_access: Mapped[BucketVendorAccess | None] = relationship()


class BucketShare(TimestampMixin, Base):
    __tablename__ = "bucket_shares"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token: Mapped[str] = mapped_column(String(96), nullable=False, unique=True, index=True)
    recipient_name: Mapped[str] = mapped_column(String(180), nullable=False)
    recipient_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    passcode_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    file_delivery_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    can_preview: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    can_download: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    can_add_notes: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    can_upload: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    can_see_internal_notes: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    can_use_ai_chat: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    can_view_ai_summary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    can_view_ai_tasks: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    can_propose_tasks: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active", server_default="active")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    view_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    download_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    bucket: Mapped[Bucket] = relationship(back_populates="shares")
    files: Mapped[list[BucketFile]] = relationship(
        secondary=bucket_share_files,
        back_populates="shares",
    )


class BucketVendorAccess(TimestampMixin, Base):
    __tablename__ = "bucket_vendor_access"
    __table_args__ = (
        UniqueConstraint("bucket_id", "vendor_user_id", name="uq_bucket_vendor_access_bucket_user"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    vendor_user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active", server_default="active")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    file_scope: Mapped[str] = mapped_column(String(24), nullable=False, default="all_active", server_default="all_active")
    can_preview: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    can_download: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    can_add_notes: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    can_see_internal_notes: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    can_use_ai_chat: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    can_view_ai_summary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    can_view_ai_tasks: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    can_propose_tasks: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    view_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    download_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    bucket: Mapped[Bucket] = relationship(back_populates="vendor_access")
    vendor: Mapped[User] = relationship(foreign_keys=[vendor_user_id])
    files: Mapped[list[BucketFile]] = relationship(
        secondary=bucket_vendor_access_files,
        back_populates="vendor_access",
    )


class BucketPublicShare(TimestampMixin, Base):
    """A share link that requires neither login nor an access code — just the
    token itself, optionally expiring. Used by the admin to hand files to
    external banks/lenders with zero friction. Deliberately minimal
    (preview/download only) compared to BucketShare's richer capability set."""

    __tablename__ = "bucket_public_shares"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token: Mapped[str] = mapped_column(String(96), nullable=False, unique=True, index=True)
    recipient_name: Mapped[str | None] = mapped_column(String(180), nullable=True)
    can_preview: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    can_download: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active", server_default="active")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    view_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    download_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    bucket: Mapped[Bucket] = relationship(back_populates="public_shares")
    files: Mapped[list[BucketFile]] = relationship(
        secondary=bucket_public_share_files,
        back_populates="public_shares",
    )


class BucketNote(TimestampMixin, Base):
    __tablename__ = "bucket_notes"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    share_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_shares.id", ondelete="SET NULL"), nullable=True
    )
    vendor_access_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_vendor_access.id", ondelete="SET NULL"), nullable=True
    )
    author_name: Mapped[str] = mapped_column(String(180), nullable=False)
    author_role: Mapped[str] = mapped_column(String(40), nullable=False)
    visibility: Mapped[str] = mapped_column(String(24), nullable=False, default="admin", server_default="admin")
    channel: Mapped[str] = mapped_column(String(16), nullable=False, default="partner", server_default="partner")
    include_in_ai_context: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    content: Mapped[str] = mapped_column(Text, nullable=False)

    bucket: Mapped[Bucket] = relationship(back_populates="notes")
    share: Mapped[BucketShare | None] = relationship()
    vendor_access: Mapped[BucketVendorAccess | None] = relationship()


class BucketActivityLog(Base):
    __tablename__ = "bucket_activity_logs"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    actor_name: Mapped[str | None] = mapped_column(String(180), nullable=True)
    actor_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    actor_role: Mapped[str | None] = mapped_column(String(40), nullable=True)
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    target_type: Mapped[str | None] = mapped_column(String(60), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(80), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The request or scheduler tick this happened in (alembic 0194). The
    # messages it caused carry the same id, which is what turns "which user
    # activity triggered what" into a join instead of a guess.
    #
    # Filled by a column default rather than by the writers: this table has
    # five of them and the next one has not been written yet. A default cannot
    # be forgotten. Nothing bound (a script, a test) simply leaves it NULL.
    request_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True, default=lambda: request_context.request_id() or None
    )

    bucket: Mapped[Bucket] = relationship(back_populates="activity")
    actor_user: Mapped[User | None] = relationship(foreign_keys=[actor_user_id])


class BucketAIReview(Base):
    __tablename__ = "bucket_ai_reviews"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    requested_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="queued", server_default="queued")
    context_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    file_ids: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Live, pollable progress for the run-review UI: {stage, label, percent,
    # files_total, files_done}. Updated + committed at each step so a separate
    # progress request sees honest, real-time state.
    progress: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model: Mapped[str | None] = mapped_column(String(160), nullable=True)
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    bucket: Mapped[Bucket] = relationship(back_populates="ai_reviews")
    requested_by: Mapped[User | None] = relationship(foreign_keys=[requested_by_user_id])


class BucketFileAnalysis(TimestampMixin, Base):
    """Durable, reusable per-file AI analysis. One row per
    (file, content_hash, analysis_version) so a file's bytes are sent to the
    model at most ONCE per version — every surface (buckets, leads, admin, chat,
    whole-bucket review) reads this instead of re-analyzing the file."""

    __tablename__ = "bucket_file_analyses"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bucket_file_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Denormalized so all per-file analyses for a bucket are queryable without
    # joining through bucket_files.
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    analysis_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model: Mapped[str | None] = mapped_column(String(160), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending", server_default="pending")
    skip_reason: Mapped[str | None] = mapped_column(String(48), nullable=True)
    skip_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    classification: Mapped[str | None] = mapped_column(String(48), nullable=True)
    # Ingestion/usability is independent from fit for a particular requirement.
    usability_status: Mapped[str] = mapped_column(String(32), nullable=False, default="processing", server_default="processing")
    detected_content_type: Mapped[str | None] = mapped_column(String(160), nullable=True)
    document_type_candidates: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    evidence_claims: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    confidence: Mapped[str | None] = mapped_column(String(8), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    analysis: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    analyzed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    file: Mapped[BucketFile] = relationship(back_populates="analyses")
    bucket: Mapped[Bucket] = relationship()

    __table_args__ = (
        UniqueConstraint("bucket_file_id", "content_hash", "analysis_version", name="uq_file_analysis_hash_version"),
    )


class BucketAIMessage(Base):
    __tablename__ = "bucket_ai_messages"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    upload_link_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_upload_links.id", ondelete="SET NULL"), nullable=True, index=True
    )
    share_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_shares.id", ondelete="SET NULL"), nullable=True, index=True
    )
    vendor_access_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_vendor_access.id", ondelete="SET NULL"), nullable=True, index=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    audience: Mapped[str] = mapped_column(String(24), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    # Who typed this row: "operator" for a human replying on behalf of the desk,
    # "client" for the borrower, None on legacy rows. Neither author_name nor
    # user_id can carry this — a signed-in borrower also has a user_id.
    sender_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    author_name: Mapped[str | None] = mapped_column(String(180), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    proposed_context_patch: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    bucket: Mapped[Bucket] = relationship(back_populates="ai_messages")
    upload_link: Mapped[BucketUploadLink | None] = relationship()
    share: Mapped[BucketShare | None] = relationship()
    vendor_access: Mapped[BucketVendorAccess | None] = relationship()
    user: Mapped[User | None] = relationship(foreign_keys=[user_id])


class BucketAIChatAction(TimestampMixin, Base):
    """Server-authored client action attached to an assistant message."""

    __tablename__ = "bucket_ai_chat_actions"
    __table_args__ = (
        Index("ix_bucket_ai_chat_actions_message", "source_message_id", "created_at"),
        Index("ix_bucket_ai_chat_actions_profile_status", "profile_id", "status"),
        CheckConstraint(
            "action_type IN ('upload_own','complete_now','download_template','email_template','open_worksheet')",
            name="ck_bucket_ai_chat_action_type",
        ),
        CheckConstraint(
            "status IN ('available','executed','failed','expired','disabled')",
            name="ck_bucket_ai_chat_action_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False
    )
    profile_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("application_profiles.id", ondelete="CASCADE"), nullable=False
    )
    source_message_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_ai_messages.id", ondelete="CASCADE"), nullable=False
    )
    upload_link_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_upload_links.id", ondelete="CASCADE")
    )
    requested_document_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_requested_documents.id", ondelete="SET NULL")
    )
    requirement_key: Mapped[str] = mapped_column(String(120), nullable=False)
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)
    template_kind: Mapped[str | None] = mapped_column(String(40))
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="available", server_default="available")
    recipient_email: Mapped[str | None] = mapped_column(String(320))
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict | None] = mapped_column(JSONB)

    bucket: Mapped[Bucket] = relationship(back_populates="ai_chat_actions")


class BucketAIActionItem(Base):
    __tablename__ = "bucket_ai_action_items"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bucket_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("buckets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_message_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_ai_messages.id", ondelete="SET NULL"), nullable=True
    )
    upload_link_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_upload_links.id", ondelete="SET NULL"), nullable=True, index=True
    )
    share_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_shares.id", ondelete="SET NULL"), nullable=True, index=True
    )
    vendor_access_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_vendor_access.id", ondelete="SET NULL"), nullable=True, index=True
    )
    file_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_files.id", ondelete="SET NULL"), nullable=True, index=True
    )
    requested_document_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bucket_requested_documents.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="proposed", server_default="proposed")
    route: Mapped[str] = mapped_column(String(24), nullable=False, default="admin", server_default="admin")
    title: Mapped[str] = mapped_column(String(220), nullable=False)
    instructions: Mapped[str] = mapped_column(Text, nullable=False)
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(24), nullable=False, default="ai", server_default="ai")
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set with status "closed": a suggestion nobody answered before its file
    # was lost, denied, withdrawn or archived. The reason names what closed it,
    # so the file coming back reopens exactly these (services/ai_suggestion_closure).
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    bucket: Mapped[Bucket] = relationship(back_populates="ai_action_items")
    source_message: Mapped[BucketAIMessage | None] = relationship()
    upload_link: Mapped[BucketUploadLink | None] = relationship()
    share: Mapped[BucketShare | None] = relationship()
    vendor_access: Mapped[BucketVendorAccess | None] = relationship()
    file: Mapped[BucketFile | None] = relationship()
    requested_document: Mapped[BucketRequestedDocument | None] = relationship()
    created_by_user: Mapped[User | None] = relationship(foreign_keys=[created_by_user_id])
    approved_by_user: Mapped[User | None] = relationship(foreign_keys=[approved_by_user_id])


@event.listens_for(Bucket, "before_delete")
def _guard_bucket_physical_delete(_mapper, _connection, target: Bucket) -> None:
    if target.is_physical_deletion_prohibited():
        raise ProtectedRecordDeletionError(
            "Bucket is inside its minimum retention period; archive it instead"
        )


@event.listens_for(BucketFile, "before_delete")
def _guard_bucket_file_physical_delete(_mapper, _connection, target: BucketFile) -> None:
    if target.is_deletion_prohibited():
        raise ProtectedRecordDeletionError(
            "Bucket evidence is inside its minimum retention period; soft-delete it instead"
        )
