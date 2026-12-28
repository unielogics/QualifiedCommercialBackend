from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class PaymentPolicyWrite(BaseModel):
    expected_version: int = Field(ge=0)
    allocation_order: list[Literal["fees", "interest", "principal"]]
    overdue_first: bool = True
    extra_principal_method: Literal["keep_payment", "recast"]
    agreement_reference: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def complete_order(self):
        if len(self.allocation_order) != 3 or set(self.allocation_order) != {
            "fees",
            "interest",
            "principal",
        }:
            raise ValueError("Choose each allocation component exactly once")
        if not self.agreement_reference.strip():
            raise ValueError("Identify the agreement supporting this policy")
        return self


class PaymentEstimate(BaseModel):
    amount_cents: int = Field(gt=0, strict=True)
    received_on: date
    extra_to_principal: bool = False
