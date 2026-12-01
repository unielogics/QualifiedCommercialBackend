"""An executed copy filed by an operator against a specific funded facility."""

import uuid
from datetime import date

from sqlalchemy import Date, ForeignKey, LargeBinary, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._mixins import TimestampMixin


class ServicingContract(TimestampMixin, Base):
    __tablename__ = "servicing_contracts"
    __table_args__ = (
        UniqueConstraint("facility_id", "source_file_id", name="uq_servicing_contract_source"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("coverage_closings.id", ondelete="RESTRICT")
    )
    source_file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bucket_files.id", ondelete="RESTRICT")
    )
    title: Mapped[str] = mapped_column(String(180))
    executed_on: Mapped[date] = mapped_column(Date)
    filed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    sha256: Mapped[str] = mapped_column(String(64))
    source_version_id: Mapped[str | None] = mapped_column(String(256))
    # Retain the exact signed copy even if the source bucket is unversioned.
    document_bytes: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
