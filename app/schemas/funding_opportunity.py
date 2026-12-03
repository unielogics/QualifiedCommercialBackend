from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

FundingOpportunityStatus = Literal["opportunity", "improving", "needs_review", "watch", "unavailable", "pending", "error", "inactive"]


class FundingOpportunitySummary(BaseModel):
    profile_id: UUID
    revision: int = 0
    state: FundingOpportunityStatus
    label: str
    reason: str
    as_of: datetime | None = None
    is_new: bool = False
    reviewed_at: datetime | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)
    changes: list[dict[str, Any]] = Field(default_factory=list)


class FundingOpportunityReceipt(BaseModel):
    id: UUID
    revision: int
    state: FundingOpportunityStatus
    label: str
    reason: str
    evaluated_at: datetime
    input_signature: str
    metrics: dict[str, Any] = Field(default_factory=dict)
    changes: list[dict[str, Any]] = Field(default_factory=list)
    reasons: list[Any] = Field(default_factory=list)
    supported_programs: list[dict[str, Any]] = Field(default_factory=list)
    reviewed_at: datetime | None = None


class FundingOpportunityDetail(BaseModel):
    summary: FundingOpportunitySummary
    current: FundingOpportunityReceipt | None = None
    history: list[FundingOpportunityReceipt] = Field(default_factory=list)


class FundingOpportunityReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1, strict=True)
