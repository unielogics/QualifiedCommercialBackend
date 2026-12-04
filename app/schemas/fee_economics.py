"""Private, source-bound closing fee projections and narrow pricing edits."""
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class FeePricingValue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    row_id: UUID | None = None
    method: Literal["fixed", "percent"]
    value: Decimal | None = Field(default=None, ge=0, le=999_999_999_999, decimal_places=4, allow_inf_nan=False)

    @field_validator("value", mode="before")
    @classmethod
    def not_boolean(cls, value):
        if isinstance(value, bool):
            raise ValueError("Enter a numeric fee amount or rate")
        return value

    @model_validator(mode="after")
    def precision(self):
        if self.value is not None and self.method == "fixed" and self.value != self.value.quantize(Decimal(".01")):
            raise ValueError("Flat fees support two decimal places")
        if self.value is not None and self.method == "percent" and self.value > 100:
            raise ValueError("Percentage cannot exceed 100")
        return self


class FeePricingPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_budget_revision: int = Field(ge=0)
    origination: FeePricingValue | None = None
    consulting: FeePricingValue | None = None

    @model_validator(mode="after")
    def has_change(self):
        if self.origination is None and self.consulting is None:
            raise ValueError("Choose at least one fee to update")
        return self


class FeePricingControl(BaseModel):
    row_id: str | None
    method: Literal["fixed", "percent"]
    value: float | None
    editable: bool
    origin: str | None = None
    source_ref: str | None = None


class FeeEconomicsRow(BaseModel):
    id: str
    label: str
    category: Literal["origination", "consulting"]
    method: Literal["fixed", "percent"]
    value: float | None
    basis: str
    amount: float | None
    enabled: bool
    payer: str
    recipient_role: str
    applicability: str
    applies: bool | None


class FeeEconomics(BaseModel):
    source: Literal["deal_budget", "legacy"]
    budget_revision: int
    currency: str | None
    amount_basis: Literal["accepted_amount", "proposal_amount", "requested_amount", "unavailable"]
    basis_amount: float | None
    pricing_loan_amount: float | None = None
    origination_amount: float | None
    consulting_amount: float | None
    total_amount: float | None
    known_subtotal: float
    complete: bool
    rows: list[FeeEconomicsRow]
    origination_pricing: FeePricingControl | None
    consulting_pricing: FeePricingControl | None


class FeePricingRead(BaseModel):
    fee_economics: FeeEconomics
    default_origination_percent: float
    default_program_key: str | None
    qc_fee_cap_percent: float | None
