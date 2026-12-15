"""Operator-facing contracts for the limited production business Verify pilot."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.schemas.middesk_verify_research import (
    ProductSelection,
    SearchProduct,
    SearchRead,
    VerifyResearchDetails,
    VerifyUccRead,
)
from app.services.business_profile import clean_address

ADDRESS_FIELDS = {
    "address_line1": "business_street",
    "city": "business_city",
    "state": "business_state",
    "postal_code": "business_zip",
}

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180, pattern=r"^[^\x00-\x1f\x7f]+$")]
Street = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255, pattern=r"^[^\x00-\x1f\x7f]+$")]
City = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f]+$")]
State = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
ZipCode = Annotated[str, StringConstraints(pattern=r"^[0-9]{5}(?:-[0-9]{4})?$")]

VerifyStatus = Literal[
    "submitting", "pending", "complete", "needs_review", "failed", "submission_unconfirmed"
]
VerifyBlock = Literal[
    "pilot_file_required", "production_disabled", "credential_required", "business_identity_required"
]


class VerifyAddressDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address_line1: Street | None = None
    city: City | None = None
    state: State | None = None
    postal_code: ZipCode | None = None

    @field_validator(*ADDRESS_FIELDS)
    @classmethod
    def normalize_address_field(cls, value, info):
        return clean_address(ADDRESS_FIELDS[info.field_name], value)


class VerifyAddress(VerifyAddressDefaults):
    address_line1: Street
    city: City
    state: State
    postal_code: ZipCode


class VerifyBusiness(BaseModel):
    model_config = ConfigDict(extra="forbid")

    legal_name: ShortText
    address: VerifyAddress


class VerifyIdentity(BaseModel):
    legal_name: ShortText | None = None
    address: VerifyAddress | None = None
    address_defaults: dict[str, str] | None = None


class VerifyRequest(ProductSelection):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    confirmed: bool = Field(strict=True)
    business: VerifyBusiness
    identity_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class VerifyFinding(BaseModel):
    category: Literal["name", "address", "registration"]
    status: Literal["match", "review", "no_match"]
    label: str


class VerifySyncRead(BaseModel):
    state: Literal["pending", "retrying", "complete", "attention"]
    last_synced_at: datetime | None
    next_sync_at: datetime | None


class VerifyRunRead(BaseModel):
    sync: VerifySyncRead | None = None
    id: UUID
    provider_business_id: UUID | None = None
    status: VerifyStatus
    findings: list[VerifyFinding]
    report_available: bool
    details: VerifyResearchDetails | None = None
    ucc: VerifyUccRead | None = None
    products: list[SearchRead] = Field(default_factory=list)
    suggested_products: list[SearchProduct] = Field(default_factory=list)
    business_address_saved: bool | None = None
    business_name_saved: bool | None = None
    created_at: datetime
    updated_at: datetime


class VerifyAccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intake_id: UUID
    confirmed: bool = Field(strict=True)


VerifyRestriction = Literal["configuration", "dealer", "sandbox_history", "relinked", "archived"]


class VerifyActivation(BaseModel):
    reason: VerifyRestriction | None = Field(default=None, exclude_if=lambda value: value is None)
    state: Literal["can_enable", "admin_required", "intake_required", "restricted"]
    intake_id: UUID | None = None


class VerifyRead(BaseModel):
    intake_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    activation: VerifyActivation | None = Field(default=None, exclude_if=lambda value: value is None)
    enabled: bool = False
    products_enabled: bool = False
    block_reason: VerifyBlock | None = None
    business: VerifyIdentity | None = None
    identity_revision: str | None = None
    run: VerifyRunRead | None = None