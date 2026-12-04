"""Staff-authored file requests, sharing the normal evidence/collection lifecycle."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

FINANCIAL_FORM_TYPES = {
    "profit_and_loss": "p_and_l", "p_and_l": "p_and_l", "balance_sheet": "balance_sheet",
    "debt_schedule": "debt_schedule", "real_estate_schedule": "real_estate_schedule",
    "operating_plan": "operating_plan",
}


class FileRequestItem(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    document_type: str = Field(default="other", min_length=1, max_length=80)
    name: str = Field(min_length=2, max_length=180)
    quantity: int = Field(default=1, ge=1, le=100)
    unit: Literal["files", "months", "years"] = "files"
    subject: str = Field(default="business", min_length=1, max_length=160)
    period: str = Field(default="current", min_length=1, max_length=160)
    instructions: str = Field(default="", max_length=2000)
    collection_mode: Literal["form", "document"] | None = None

    @model_validator(mode="after")
    def bounded_period(self):
        maximum = {"files": 100, "months": 60, "years": 10}[self.unit]
        if self.quantity > maximum:
            raise ValueError(f"Request at most {maximum} {self.unit}")
        if self.collection_mode == "form":
            if self.document_type in {"pfs", "personal_financial_statement"}:
                raise ValueError("Use the owner-specific personal financial statement request/share action")
            if self.document_type not in FINANCIAL_FORM_TYPES:
                raise ValueError("This document type has no supported online financial form")
            if self.quantity != 1 or self.unit != "files":
                raise ValueError("An online financial form request must collect one form (quantity 1, unit files)")
        return self

    @property
    def online_form_kind(self) -> str | None:
        if self.collection_mode == "document":
            return None
        if self.collection_mode == "form":
            return FINANCIAL_FORM_TYPES[self.document_type]
        # Older callers retain their existing request behavior.
        if self.document_type in {"operating_plan", "real_estate_schedule"} and self.quantity == 1 and self.unit == "files":
            return self.document_type
        return None


class FileRequestBatchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    items: list[FileRequestItem] = Field(min_length=1, max_length=30)
    notify: bool = True


class FileRequestRetry(BaseModel):
    retry_id: UUID
