from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class MiddeskRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fixture: Literal["corporation", "ein_mismatch"]
    include_ein: bool = Field(default=True, strict=True)
    request_id: UUID


class MiddeskFinding(BaseModel):
    key: str
    label: str
    status: Literal["passed", "needs_review", "failed", "pending"]
    detail: str | None = None


class MiddeskRunRead(BaseModel):
    id: UUID
    fixture: Literal["corporation", "ein_mismatch"]
    include_ein: bool
    status: Literal["submitting", "pending", "completed", "needs_review", "failed"]
    blocks_new_run: bool = False
    report_available: bool = False
    created_at: datetime
    updated_at: datetime
    findings: list[MiddeskFinding] = Field(default_factory=list)
    error: str | None = None


class MiddeskRead(BaseModel):
    enabled: bool
    visible: bool = False
    disabled_reason: str | None = None
    runs: list[MiddeskRunRead] = Field(default_factory=list)
