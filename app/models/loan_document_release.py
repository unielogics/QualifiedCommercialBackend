"""Explicit customer release of one immutable loan document version."""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class LoanCustomerDocumentRelease(TimestampMixin, Base):
    __tablename__ = "loan_customer_document_releases"
    __table_args__ = (
        UniqueConstraint("facility_id", "document_key", name="uq_loan_customer_document_release"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("coverage_closings.id", ondelete="RESTRICT"), index=True
    )
    document_key: Mapped[str] = mapped_column(String(100))
    source_version: Mapped[str] = mapped_column(String(64))
    source_sha256: Mapped[str] = mapped_column(String(64))
    shared: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    reviewed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
