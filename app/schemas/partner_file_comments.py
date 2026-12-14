from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PartnerFileCommentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    author_name: str
    author_kind: Literal["qc", "partner"]
    body: str
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def timestamp_in_utc(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class PartnerFileThread(BaseModel):
    items: list[PartnerFileCommentRead]


class PartnerFileCommentHistory(PartnerFileThread):
    company_id: UUID
    company_name: str


class PartnerFileNoteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    idempotency_key: UUID
    body: str = Field(min_length=1, max_length=4000)


class PartnerFileCommentCreate(PartnerFileNoteCreate):
    expected_company_id: UUID
