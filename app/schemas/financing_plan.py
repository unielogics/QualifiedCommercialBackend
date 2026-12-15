"""Strict inputs for a file's internal loan scenarios and tracking notes."""

from datetime import date, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

MAX_LOANS = 24
Money = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=0, le=1e10)]
Percent = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=0, le=100)]
Revision = Annotated[int, Field(strict=True, ge=0)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class FinancingLoan(_Model):
    id: UUID
    name: str = Field(min_length=1, max_length=100)
    funder: str = Field(max_length=150)
    program_key: str | None = Field(max_length=160)
    included: bool = Field(strict=True)
    amount_mode: Literal["built", "typed"]
    amount: Money
    funds: Money
    fee_pct: float = Field(strict=True, allow_inf_nan=False, ge=0, le=99)
    closing_costs: Money
    reserve_pct: Percent
    fee_basis: Literal["loan", "payoffs"]
    rate_pct: Percent
    term_months: int = Field(strict=True, ge=1, le=480)
    io_months: int = Field(strict=True, ge=0, le=480)
    extra_monthly: Money
    structure: Literal["amortizing", "simple_interest", "interest_only"]
    frequency: Literal["monthly", "weekly", "daily"]
    start_month: int = Field(strict=True, ge=1, le=120)
    takeout_id: UUID | None
    stackable: bool = Field(strict=True)
    linked_ids: list[UUID] = Field(max_length=MAX_LOANS - 1)
    debt_ids: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(max_length=200)
    collateral: list[Label] = Field(max_length=100)

    @model_validator(mode="after")
    def valid_terms(self) -> Self:
        if self.io_months > self.term_months:
            raise ValueError("Interest-only months cannot exceed the loan term.")
        if self.included and self.amount_mode == "typed" and not self.amount:
            raise ValueError(f"{self.name} needs a loan amount before it can be included.")
        if len(set(self.debt_ids)) != len(self.debt_ids):
            raise ValueError(f"{self.name} cannot pay off the same debt twice.")
        if self.id in self.linked_ids or len(set(self.linked_ids)) != len(self.linked_ids):
            raise ValueError("Link each loan only once and never to itself.")
        return self


class AddBack(_Model):
    label: Label
    amount: Money


class FinancingPlan(_Model):
    loans: list[FinancingLoan] = Field(max_length=MAX_LOANS)
    basis: Literal["documented", "working", "reviewed"]
    funding_date: date | None
    add_backs: list[AddBack] = Field(max_length=20)
    income_override: (
        Annotated[float, Field(strict=True, allow_inf_nan=False, ge=-1e10, le=1e10)] | None
    )
    override_note: str = Field(max_length=2000)

    @model_validator(mode="after")
    def explain_override(self) -> Self:
        if self.income_override is not None and not self.override_note:
            raise ValueError("Explain the income override before saving the financing plan.")
        return self


class Condition(_Model):
    label: Label
    cleared: bool = Field(strict=True)


class LoanDecision(_Model):
    desk: Literal["pending", "approved", "exception", "declined"]
    lender: Literal["pending", "submitted", "prequalified", "conditional", "approved", "declined"]
    conditions: list[Condition] = Field(max_length=100)
    client: Literal["pending", "sent", "accepted", "declined"]
    response_basis: Literal["signed", "external", "partner"]
    processing_offer: bool = Field(strict=True)
    closing: Literal["pending", "scheduled", "funded", "lost"]
    closing_date: date | None
    consulting_fee: Money
    ach_authorized: bool = Field(strict=True)
    note: str = Field(max_length=2000)


class FinancingPlanWrite(_Model):
    expected_revision: Revision
    plan: FinancingPlan


class FinancingDecisionWrite(_Model):
    loan_id: UUID
    version: int = Field(strict=True, ge=1)
    decision: LoanDecision


class FinancingDecisionsWrite(_Model):
    expected_revision: Revision
    updates: list[FinancingDecisionWrite] = Field(min_length=1, max_length=MAX_LOANS)


class ServicedLoan(_Model):
    id: UUID
    name: str
    principal: float | None
    closed_on: date | None
    status: str


class SavedPayoff(BaseModel):
    """Stable underwriting inputs from an obligation, excluding daily estimates."""

    lender: str
    monthly: float | None
    balance: float | None
    payoff: float | None
    payoff_requires_review: bool = False
    in_debt_service: bool = False


class FinancingRecord(_Model):
    profile_id: UUID
    revision: int
    plan: FinancingPlan | None
    versions: dict[UUID, int]
    decisions: dict[UUID, LoanDecision]
    payoffs: dict[str, SavedPayoff]
    updated_at: datetime | None
    servicing: list[ServicedLoan]
    new_loan_ucc_by_program: dict[str, bool] = Field(default_factory=dict)


class FinancingHistoryEntry(_Model):
    revision: int
    version: int
    recorded_at: datetime
    loan: FinancingLoan
    decision: LoanDecision | None


class FinancingLoanHistory(_Model):
    profile_id: UUID
    loan_id: UUID
    entries: list[FinancingHistoryEntry]
