"""Staff-only UCC reconciliation. No order or provider fields may be written."""

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Tracking(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    revision: int = Field(strict=True, ge=0)
    debt_ids: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(max_length=200)
    release_status: Literal["review", "retain", "planned", "requested", "confirmed"]
    release_evidence: str | None = Field(max_length=500)
    mca_override: Literal["auto", "yes", "no"]


class UccTrackingWrite(_Tracking):
    run_id: UUID

    @model_validator(mode="after")
    def validate_tracking(self) -> Self:
        if len(set(self.debt_ids)) != len(self.debt_ids):
            raise ValueError("Link each debt only once to this filing.")
        if self.release_status == "confirmed" and not self.release_evidence:
            raise ValueError("Reference the termination or other release evidence to confirm.")
        if self.release_evidence and "\x00" in self.release_evidence:
            raise ValueError("Remove invalid characters from the release reference.")
        return self


class UccTrackedFiling(_Tracking):
    filing_key: str | None
    filing_number: str | None
    state: str | None
    filing_date: str | None
    status: str | None
    secured_parties: list[str]
    current: bool
    mca_signal: Literal["confirmed", "possible", "excluded", "unknown"]
    mca_reason: str | None
    updated_at: datetime | None


class UccDebt(BaseModel):
    id: str
    lender: str
    balance: float | None
    payoff: float | None
    monthly: float | None
    is_mca: bool
    planned_payoff: bool


class UccPlannedLoan(BaseModel):
    id: UUID
    name: str
    program_key: str | None
    new_loan_ucc: bool | None


class UccTrackingRead(BaseModel):
    run_id: UUID | None
    debts: list[UccDebt]
    filings: list[UccTrackedFiling]
    planned_loans: list[UccPlannedLoan]
