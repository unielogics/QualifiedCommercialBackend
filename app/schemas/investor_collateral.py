"""Staff-disclosed security offered for this file, separate from asset ownership."""
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Amount = Annotated[Decimal, Field(ge=0, le=999_999_999_999, decimal_places=2)]


class CollateralAddress(BaseModel):
    model_config = ConfigDict(extra="forbid")
    street: str = Field(default="", max_length=300)
    city: str = Field(default="", max_length=120)
    state: str = Field(default="", max_length=80)
    postal_code: str = Field(default="", max_length=20)

    @field_validator("street", "city", "state", "postal_code")
    @classmethod
    def trim(cls, value):
        return value.strip()


class CollateralProperty(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    address: CollateralAddress
    owner_name: str | None = Field(default=None, max_length=180)
    property_type: str | None = Field(default=None, max_length=80)
    estimated_value: Amount | None = None
    existing_liens_total: Amount | None = None
    available_lien_amount: Amount | None = None
    proposed_pledge_amount: Amount | None = None
    proposed_lien_position: int | None = Field(default=None, ge=1, le=10)
    valuation_date: date | None = None
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    notes: str | None = Field(default=None, max_length=2000)
    source_file_ids: list[UUID] = Field(default_factory=list, max_length=20)
    real_estate_property_id: UUID | None = None

    @field_validator("source_file_ids")
    @classmethod
    def distinct_sources(cls, value):
        return list(dict.fromkeys(value))


class CollateralAsset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    asset_type: Literal["equipment", "vehicle", "inventory", "receivables", "cash", "securities",
                        "business", "jewelry", "bank_account", "other"]
    description: str = Field(min_length=1, max_length=300)
    owner_name: str | None = Field(default=None, max_length=180)
    estimated_value: Amount | None = None
    existing_liens_total: Amount | None = None
    available_lien_amount: Amount | None = None
    proposed_pledge_amount: Amount | None = None
    proposed_lien_position: int | None = Field(default=None, ge=1, le=10)
    valuation_date: date | None = None
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    notes: str | None = Field(default=None, max_length=2000)
    source_file_ids: list[UUID] = Field(default_factory=list, max_length=20)

    @field_validator("description")
    @classmethod
    def description_required(cls, value):
        if not value.strip():
            raise ValueError("Describe the proposed asset")
        return value.strip()

    @field_validator("source_file_ids")
    @classmethod
    def distinct_sources(cls, value):
        return list(dict.fromkeys(value))


class CollateralPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)
    enabled: bool
    properties: list[CollateralProperty] = Field(default_factory=list, max_length=100)
    assets: list[CollateralAsset] = Field(default_factory=list, max_length=100)
    removed_row_ids: list[UUID] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def validate_properties(self):
        rows = [*self.properties, *self.assets]
        if len({row.id for row in rows}) != len(rows):
            raise ValueError("Collateral requires distinct row IDs")
        if set(self.removed_row_ids).intersection(row.id for row in rows):
            raise ValueError("A collateral row cannot be saved and removed in the same edit")
        if self.enabled and not rows:
            raise ValueError("Add a property or asset before including collateral")
        if self.enabled and any(not all((row.address.street, row.address.city, row.address.state, row.address.postal_code)) for row in self.properties):
            raise ValueError("Enter the complete property address, including city, state and postal code")
        return self


class CollateralLineMetrics(BaseModel):
    net_equity: Decimal | None
    advance_pct: Decimal | None


class CollateralCurrencyTotals(CollateralLineMetrics):
    row_count: int
    estimated_value: Decimal | None
    existing_liens_total: Decimal | None
    available_lien_amount: Decimal | None
    proposed_pledge_amount: Decimal | None


class CollateralLedger(BaseModel):
    rows: dict[str, CollateralLineMetrics] = Field(default_factory=dict)
    totals: dict[str, CollateralCurrencyTotals] = Field(default_factory=dict)
    loan_to_value_pct: Decimal | None = None


class CollateralRead(BaseModel):
    profile_id: UUID
    enabled: bool = False
    properties: list[CollateralProperty] = Field(default_factory=list)
    assets: list[CollateralAsset] = Field(default_factory=list)
    revision: int = 0
    updated_at: datetime | None = None
    updated_by_user_id: UUID | None = None
    can_edit: bool = False
    property_options: list[dict] = Field(default_factory=list)
    source_file_options: list[dict] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    ledger: CollateralLedger = Field(default_factory=CollateralLedger)
