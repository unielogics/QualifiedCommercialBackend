"""Messages deliberately shared with the firm on a submitted funding file."""
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class PartnerFileComment(Base):
    __tablename__ = "partner_file_comments"
    __table_args__ = (
        UniqueConstraint("intake_id", "idempotency_key", name="uq_partner_file_comment_retry"),
        Index("ix_partner_file_comment_history", "intake_id", "company_id", "created_at"),
        CheckConstraint("author_kind IN ('qc', 'partner')", name="ck_partner_file_comment_author_kind"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    intake_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("public_underwriting_intakes.id", ondelete="CASCADE"),
        nullable=False,
    )
    company_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("referral_partner_companies.id", ondelete="CASCADE"),
        nullable=False,
    )
    author_user_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"),
    )
    author_name: Mapped[str] = mapped_column(String(160), nullable=False)
    author_kind: Mapped[str] = mapped_column(String(10), nullable=False, server_default="qc")
    body: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
