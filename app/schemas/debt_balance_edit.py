"""One explicitly saved obligation balance, never a bulk financial-plan write."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.financial_cockpit import FinancialCockpitRead


class DebtBalanceRead(BaseModel):
    profile_id: UUID
    row_id: UUID
    lender: str
    balance: float | None
    currency: str | None = None
    balance_as_of: date | None
    originated_on: date | None
    today: date
    earliest: date
    can_edit: bool
    unavailable_reason: str | None
    source_digest: str
    family_id: UUID | None
    current_version_id: UUID | None
    draft_revision: int | None
    estimate: dict[str, Any]
    estimated_payoff_low: float | None
    estimated_payoff_high: float | None


class DebtBalanceWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    balance: Decimal = Field(ge=0, le=1_000_000_000, max_digits=12, decimal_places=2)
    balance_as_of: date
    expected_balance: Decimal | None = Field(ge=0, le=1_000_000_000, max_digits=12, decimal_places=2)
    expected_balance_as_of: date | None
    expected_source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_version_id: UUID | None
    expected_draft_revision: int | None = Field(ge=0)
    idempotency_key: UUID


class DebtBalanceSaved(BaseModel):
    profile_id: UUID
    row_id: UUID
    balance: float
    balance_as_of: date
    saved_version_id: UUID
    version_number: int
    replayed: bool = False
    cockpit: FinancialCockpitRead
