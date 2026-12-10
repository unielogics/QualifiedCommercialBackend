"""Staff-only submitted information; protected owner identity remains masked."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.quidity_submission import Address


class HistoryModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class SubmittedBusiness(HistoryModel):
    legal_name: str
    dba_name: str | None = None
    tax_id_masked: str | None
    tax_id_provided: bool
    entity_type: str
    start_month: int | None = None
    start_year: int | None = None
    address: Address
    phone: str
    phone_type: str
    email: str


class SubmittedContact(HistoryModel):
    first_name: str
    last_name: str
    phone: str


class SubmittedLoan(HistoryModel):
    amount_requested: float
    annual_revenue: float
    purpose: str
    average_daily_balance: str | None = None
    comments: str | None = None


class SubmittedOwner(HistoryModel):
    first_name: str
    last_name: str
    ownership_percentage: float
    email: str
    phone: str
    ssn_masked: str | None
    ssn_provided: bool
    date_of_birth_provided: bool
    home_address_provided: bool


class SubmittedValues(HistoryModel):
    business: SubmittedBusiness
    contact: SubmittedContact
    loan: SubmittedLoan
    owners: list[SubmittedOwner]


class SubmittedApplicationRead(HistoryModel):
    available: bool
    reference_id: str
    environment: Literal["sandbox", "live"]
    submitted_at: datetime | None
    values: SubmittedValues | None = None
    # Differences describe the two sources, never a chronological edit event.
    different_fields: list[str] = Field(default_factory=list)
    compared_fields: list[str] = Field(default_factory=list)
    current_values: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    comparison_unavailable_fields: list[str] = Field(default_factory=list)
    review_fields: list[str] = Field(default_factory=list)
