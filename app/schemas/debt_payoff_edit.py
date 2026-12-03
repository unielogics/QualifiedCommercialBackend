"""A reviewed closing quote is separate from the stated debt balance."""
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.financial_cockpit import FinancialCockpitRead


class PayoffSourceRead(BaseModel):
    id: UUID
    file_name: str
    content_type: str
    created_at: str


class DebtPayoffRead(BaseModel):
    profile_id: UUID
    row_id: UUID
    lender: str
    currency: str | None
    balance: float | None
    balance_as_of: date | None
    payoff_amount: float | None
    usable_payoff_amount: float | None
    quoted_on: date | None
    good_through: date | None
    source_file_id: UUID | None
    source_file_name: str | None
    note: str | None
    payoff_requires_review: bool
    payoff_review_reason: str | None
    payoff_source: Literal["manual", "pdf", "existing"] | None
    reviewed_at: str | None
    reviewed_by: str | None
    can_edit: bool
    unavailable_reason: str | None
    today: date
    earliest: date
    source_digest: str
    family_id: UUID | None
    current_version_id: UUID | None
    draft_revision: int | None
    source_files: list[PayoffSourceRead]


class DebtPayoffWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    payoff_amount: Decimal | None = Field(ge=0, le=1_000_000_000, max_digits=12, decimal_places=2)
    quoted_on: date | None = None
    good_through: date | None = None
    source_file_id: UUID | None = None
    note: str | None = Field(default=None, max_length=1000)
    expected_payoff_amount: Decimal | None = Field(ge=0, le=1_000_000_000, max_digits=12, decimal_places=2)
    expected_source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_version_id: UUID | None
    expected_draft_revision: int | None = Field(ge=0)
    idempotency_key: UUID

    @model_validator(mode="after")
    def quote_fields(self):
        if self.payoff_amount is None and any((self.quoted_on, self.good_through, self.source_file_id)):
            raise ValueError("Clear the quote dates and PDF when removing a payoff amount.")
        if self.quoted_on and self.good_through and self.good_through < self.quoted_on:
            raise ValueError("The quote good-through date cannot precede its as-of date.")
        return self


class DebtPayoffSaved(BaseModel):
    profile_id: UUID
    row_id: UUID
    payoff_amount: float | None
    quoted_on: date | None
    good_through: date | None
    source_file_id: UUID | None
    saved_version_id: UUID
    version_number: int
    replayed: bool = False
    cockpit: FinancialCockpitRead
