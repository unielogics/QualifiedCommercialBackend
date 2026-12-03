from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, EmailStr, Field, field_validator


class CoveragePlanPackageGenerate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_source_digest: str = Field(pattern=r"^[0-9a-f]{64}$", validation_alias=AliasChoices("expected_source_digest", "expected_current_snapshot_sha256"))
    expected_saved_plan_updated_at: str = Field(min_length=1, max_length=100)
    idempotency_key: UUID


class CoveragePlanPackageRead(BaseModel):
    id: UUID
    profile_id: UUID
    bucket_id: UUID
    bucket_file_id: UUID
    version: int
    title: str
    file_name: str
    created_at: datetime
    created_by_name: str | None = None
    pdf_sha256: str
    size_bytes: int
    source_digest: str
    saved_plan_updated_at: str
    is_latest: bool
    source_status: Literal["current", "stale", "unavailable"]
    download_available: bool
    share_available: bool
    replayed: bool = False


class CoveragePlanPackageList(BaseModel):
    profile_id: UUID
    bucket_id: UUID | None = None
    current_source_digest: str | None = None
    saved_plan_updated_at: str | None = None
    can_generate: bool
    unavailable_reason: str | None = None
    items: list[CoveragePlanPackageRead]


class CoveragePlanPackageDetail(CoveragePlanPackageRead):
    snapshot: dict[str, Any]


class CoveragePlanPackageShare(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient_name: str = Field(min_length=1, max_length=180)
    recipient_email: EmailStr | None = None
    can_download: bool = True
    ttl_days: int = Field(default=7, ge=1, le=30, strict=True)

    @field_validator("recipient_email", mode="before")
    @classmethod
    def empty_email(cls, value):
        return None if value == "" else value

    @field_validator("recipient_name")
    @classmethod
    def nonblank_name(cls, value):
        if not value.strip():
            raise ValueError("Enter a recipient name")
        return value.strip()


class CoveragePlanPackageShareRead(BaseModel):
    id: UUID
    url: str
    passcode: str
    expires_at: datetime
    package_id: UUID
    version: int
    bucket_file_id: UUID
    can_download: bool
