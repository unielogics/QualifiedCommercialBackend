from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MiddeskBlockReason = Literal[
    "pilot_file_required", "sandbox_disabled", "test_key_required", "webhook_signing_required"
]
BUSINESS_NAMES = ("Corporation", "LLC", "Partnership", "Monitoring Registration.Updated")
ADDRESS_FIELDS = ("address_line1", "city", "state", "postal_code")
ADDRESSES = tuple(
    (street, "New York", "NY", "10013")
    for street in ("223 Grand St.", "123 Grand St.", "423 Grand St.")
)
EINS = (
    ("111111111", "Existing synthetic EIN"),
    ("110000099", "Synthetic EIN mismatch"),
    ("111222333", "Synthetic EIN initially unknown"),
    ("123456789", "Synthetic EIN not found"),
)


class MiddeskSearchAddress(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, revalidate_instances="always")
    address_line1: str
    city: str
    state: str
    postal_code: str

    @model_validator(mode="after")
    def catalogue_address(self):
        if tuple(getattr(self, field) for field in ADDRESS_FIELDS) not in ADDRESSES:
            raise ValueError("Select a complete synthetic address from the review options.")
        return self


class MiddeskReviewedSearch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, revalidate_instances="always")
    business_name: str
    address: MiddeskSearchAddress
    ein: str | None

    @field_validator("business_name")
    @classmethod
    def catalogue_name(cls, value):
        if value not in BUSINESS_NAMES:
            raise ValueError("Select a synthetic business name from the review options.")
        return value

    @field_validator("ein")
    @classmethod
    def catalogue_ein(cls, value):
        if value is not None and value not in {ein for ein, _label in EINS}:
            raise ValueError("Select a synthetic EIN from the review options.")
        return value


class MiddeskEinOption(BaseModel):
    value: str
    label: str


class MiddeskReviewDefaults(BaseModel):
    corporation: MiddeskReviewedSearch
    ein_mismatch: MiddeskReviewedSearch


class MiddeskReviewOptions(BaseModel):
    business_names: list[str]
    addresses: list[MiddeskSearchAddress]
    eins: list[MiddeskEinOption]
    defaults: MiddeskReviewDefaults


def sandbox_review_options() -> MiddeskReviewOptions:
    address = MiddeskSearchAddress(**dict(zip(ADDRESS_FIELDS, ADDRESSES[0], strict=True)))
    return MiddeskReviewOptions(
        business_names=list(BUSINESS_NAMES),
        addresses=[
            MiddeskSearchAddress(**dict(zip(ADDRESS_FIELDS, values, strict=True)))
            for values in ADDRESSES
        ],
        eins=[MiddeskEinOption(value=value, label=label) for value, label in EINS],
        defaults=MiddeskReviewDefaults(
            corporation=MiddeskReviewedSearch(business_name="Corporation", address=address, ein="111111111"),
            ein_mismatch=MiddeskReviewedSearch(business_name="Corporation", address=address, ein="110000099"),
        ),
    )


class MiddeskRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fixture: Literal["corporation", "ein_mismatch"]
    include_ein: bool = Field(default=True, strict=True)
    request_id: UUID
    reviewed_search: MiddeskReviewedSearch

    @model_validator(mode="after")
    def reviewed_ein_choice(self):
        if self.include_ein != (self.reviewed_search.ein is not None):
            raise ValueError("The reviewed EIN must match whether the EIN check is selected.")
        return self


class MiddeskFinding(BaseModel):
    key: str
    label: str
    status: Literal["passed", "needs_review", "failed", "pending"]
    detail: str | None = None


class MiddeskRunRead(BaseModel):
    id: UUID
    fixture: Literal["corporation", "ein_mismatch"]
    include_ein: bool
    status: Literal["submitting", "pending", "completed", "needs_review", "failed"]
    blocks_new_run: bool = False
    report_available: bool = False
    created_at: datetime
    updated_at: datetime
    findings: list[MiddeskFinding] = Field(default_factory=list)
    error: str | None = None


class MiddeskMonitoringTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID


class MiddeskMonitoringUpdate(MiddeskMonitoringTarget):
    enabled: bool = Field(strict=True)


class MiddeskMonitoringValue(BaseModel):
    status: Literal["passed", "needs_review", "failed", "pending", "observed"]
    detail: str | None = None


class MiddeskMonitoringChange(BaseModel):
    key: str
    label: str
    before: MiddeskMonitoringValue | None
    after: MiddeskMonitoringValue | None


class MiddeskMonitoringCheck(BaseModel):
    id: UUID
    checked_at: datetime
    trigger: Literal["manual", "scheduled"]
    status: Literal["baseline", "changed", "unchanged", "failed"]
    changes: list[MiddeskMonitoringChange]
    error: str | None


class MiddeskMonitoringRead(BaseModel):
    configured: bool = False
    enabled: bool = False
    run_id: UUID
    last_run_at: datetime
    last_checked_at: datetime | None = None
    last_successful_check_at: datetime | None = None
    next_check_at: datetime | None = None
    check_in_progress: bool = False
    can_check: bool = True
    checks: list[MiddeskMonitoringCheck] = Field(default_factory=list)


class MiddeskRead(BaseModel):
    enabled: bool
    visible: bool = False
    disabled_reason: str | None = None
    block_reason: MiddeskBlockReason | None = None
    review_options: MiddeskReviewOptions | None = None
    runs: list[MiddeskRunRead] = Field(default_factory=list)
    monitoring: MiddeskMonitoringRead | None = None
