"""Opaque, revision-bound document selection; no storage locations or identifiers."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

DocumentType = Literal[
    "bank_statement",
    "bank_statement_mtd",
    "drivers_license",
    "voided_check",
    "tax_return",
    "financial_statement",
    "business_license",
    "lease_agreement",
    "mortgage_statement",
    "landlord_reference",
    "payoff_letter",
    "signed_application",
    "other",
]


class DocumentSelectionItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    document_type: DocumentType
    statement_month: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")


class DocumentSelectionWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)
    items: list[DocumentSelectionItem] = Field(default_factory=list, max_length=100)


class DocumentSend(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)
