"""Explicit investor visibility and documents for one closed facility."""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class CpLoanAccess(TimestampMixin, Base):
    __tablename__ = "cp_loan_access"
    __table_args__ = (UniqueConstraint("facility_id", "member_id", name="uq_cp_loan_access_pair"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    facility_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("coverage_closings.id", ondelete="RESTRICT"), index=True)
    member_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("cp_members.id", ondelete="CASCADE"), index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    granted_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CpLoanFile(TimestampMixin, Base):
    __tablename__ = "cp_loan_files"
    __table_args__ = (
        UniqueConstraint("facility_id", "bucket_file_id", name="uq_cp_loan_file_pair"),
        Index("ix_cp_loan_files_active", "facility_id", "active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    facility_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("coverage_closings.id", ondelete="RESTRICT"))
    bucket_file_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bucket_files.id", ondelete="RESTRICT"), index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Persist the intended loan before upload completion; another loan cannot claim this retry.
    upload_created: Mapped[bool] = mapped_column(Boolean, default=False)
    linked_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    removed_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
