"""Strict inputs: partners cannot configure, accrue or pay their own compensation."""
from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class MemberInvite(Input):
    name: str = Field(min_length=2, max_length=180)
    email: EmailStr
    phone: str | None = Field(default=None, max_length=40)
    send_invitation: Literal[True]


class MemberPatch(Input):
    active: Literal[False]
    handoff_user_id: UUID | None = None


class LeadPatch(Input):
    expected_version: int = Field(ge=1)
    contact_name: str | None = Field(default=None, min_length=2, max_length=180)
    business_name: str | None = Field(default=None, min_length=1, max_length=255)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, min_length=7, max_length=48)
    follow_up_on: date | None = None
    archived: bool | None = None
    assigned_user_id: UUID | None = None
    collaborator_ids: list[UUID] | None = Field(default=None, max_length=30)
    reason: str = Field(min_length=3, max_length=1000)


class ProspectCreate(Input):
    idempotency_key: UUID
    business_name: str = Field(default="", max_length=255)
    contact_name: str = Field(default="", max_length=180)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=48)
    program_key: str | None = Field(default=None, max_length=100)
    follow_up_on: date | None = None
    assigned_user_id: UUID | None = None

    @model_validator(mode="after")
    def meaningful(self):
        if not any((self.business_name, self.contact_name, self.email, self.phone)):
            raise ValueError("Enter a business, contact, email or phone for the prospect")
        return self


class ProspectPatch(Input):
    expected_version: int = Field(ge=1)
    business_name: str | None = Field(default=None, max_length=255)
    contact_name: str | None = Field(default=None, max_length=180)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=48)
    program_key: str | None = Field(default=None, max_length=100)
    follow_up_on: date | None = None
    assigned_user_id: UUID | None = None
    status: Literal["prospect", "contacted", "ready"] | None = None
    archived: bool | None = None


class AgreementCreate(Input):
    company_id: UUID
    program_key: str = Field(min_length=1, max_length=100)
    signed_document_file_id: UUID
    expected_content_hash: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    signed_on: date
    effective_from: date
    effective_to: date | None = None
    method: Literal["fixed", "percent", "ratio"]
    basis: Literal["flat", "funded_principal", "qc_collected_fees", "qc_origination_fee"]
    value: Decimal = Field(ge=0, le=100000000)
    campaign_key: Literal["tax-season-2027"] | None = None
    share_numerator: int | None = Field(default=None, ge=0, le=1000000)
    share_denominator: int | None = Field(default=None, ge=1, le=1000000)
    require_qc_collected: bool = True
    eligibility_confirmed: Literal[True]
    signed_agreement_reviewed: Literal[True]
    reason: str = Field(min_length=5, max_length=2000)

    @field_validator("value", mode="before")
    @classmethod
    def numeric(cls, value):
        if isinstance(value, bool):
            raise ValueError("Enter a finite compensation amount")
        return value

    @model_validator(mode="after")
    def terms(self):
        if self.method == "ratio":
            if (self.campaign_key != "tax-season-2027" or self.basis != "qc_origination_fee" or self.value != 0
                    or self.share_numerator is None or self.share_denominator is None
                    or self.share_numerator > self.share_denominator or self.require_qc_collected):
                raise ValueError("Tax campaign ratio uses exact origination-only share, zero percentage field and no QC-collection gate")
        elif self.campaign_key or self.share_numerator is not None or self.share_denominator is not None or self.basis == "qc_origination_fee":
            raise ValueError("Campaign share fields require ratio pricing")
        if not self.value.is_finite() or self.method == "percent" and self.value > 100:
            raise ValueError("Enter a finite percentage from 0 to 100")
        if self.method != "ratio" and (self.method == "fixed") != (self.basis == "flat"):
            raise ValueError("Fixed compensation uses flat basis; percentage uses a stated financial basis")
        if self.method == "fixed" and self.value != self.value.quantize(Decimal("0.01")):
            raise ValueError("Fixed compensation uses cents")
        if self.method == "percent" and self.value != self.value.quantize(Decimal("0.0001")):
            raise ValueError("Percentage compensation supports at most four decimal places")
        if self.effective_to and self.effective_to < self.effective_from:
            raise ValueError("Agreement end precedes its start")
        return self


class Reconcile(Input):
    idempotency_key: UUID
    reason: str = Field(min_length=5, max_length=1000)
    apply_current_terms: bool = False
    expected_terms_version: int | None = Field(default=None, ge=0)
    expected_terms_context: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def explicit_amendment(self):
        if self.apply_current_terms and (self.expected_terms_version is None or self.expected_terms_context is None):
            raise ValueError("Review the current file terms version and context before applying an amendment")
        return self


class FileCompensationPreview(Input):
    expected_context: str = Field(pattern=r"^[a-f0-9]{64}$")
    mode: Literal["file_override", "firm_default"]
    program_key: str = Field(min_length=1, max_length=100)
    method: Literal["fixed", "percent", "ratio"] | None = None
    basis: Literal["flat", "funded_principal", "qc_collected_fees", "qc_origination_fee"] | None = None
    value: Decimal | None = Field(default=None, ge=0, le=100000000)
    share_numerator: int | None = Field(default=None, ge=0, le=1000000)
    share_denominator: int | None = Field(default=None, ge=1, le=1000000)
    require_qc_collected: bool | None = None

    @field_validator("value", mode="before")
    @classmethod
    def numeric(cls, value):
        if isinstance(value, bool):
            raise ValueError("Enter a finite compensation amount")
        return value

    @model_validator(mode="after")
    def terms(self):
        if self.mode == "firm_default":
            if any(value is not None for value in (self.method, self.basis, self.value, self.require_qc_collected, self.share_numerator, self.share_denominator)):
                raise ValueError("Restore firm defaults without overriding their pricing fields")
            return self
        if None in (self.method, self.basis, self.value, self.require_qc_collected):
            raise ValueError("Specify the method, value, financial basis and collection condition")
        if not self.value.is_finite() or self.method == "percent" and self.value > 100:
            raise ValueError("Enter a finite percentage from 0 to 100")
        if self.method == "ratio":
            if (self.basis != "qc_origination_fee" or self.value != 0 or self.share_numerator is None
                    or self.share_denominator is None or self.share_numerator > self.share_denominator or self.require_qc_collected):
                raise ValueError("Ratio pricing uses an exact origination-only fraction and no collection gate")
        elif self.share_numerator is not None or self.share_denominator is not None or self.basis == "qc_origination_fee":
            raise ValueError("Share fields require ratio pricing")
        if self.method != "ratio" and (self.method == "fixed") != (self.basis == "flat"):
            raise ValueError("Fixed compensation uses flat basis; percentage uses a financial basis")
        precision = Decimal("0.01") if self.method == "fixed" else Decimal("0.0001")
        if self.value != self.value.quantize(precision):
            raise ValueError("Use cents for flat amounts and at most four decimals for percentages")
        return self


class FileCompensationWrite(FileCompensationPreview):
    expected_version: int = Field(ge=0)
    idempotency_key: UUID
    reason: str = Field(min_length=5, max_length=2000)


class CollectionBindingCreate(Input):
    funding_confirmation_id: UUID
    expected_funding_version: int = Field(ge=1)
    fee_obligation_id: UUID
    expected_obligation_version: int = Field(ge=1)
    idempotency_key: UUID
    eligibility_confirmed: Literal[True]
    reason: str = Field(min_length=5, max_length=2000)


class Settlement(Input):
    expected_version: int = Field(ge=1)
    idempotency_key: UUID
    kind: Literal["payment", "payment_reversal", "earning_reversal"]
    amount_cents: int = Field(gt=0, le=10000000000)
    occurred_on: date
    reference: str = Field(min_length=2, max_length=180)
    reason: str = Field(min_length=5, max_length=1000)


class LeadRead(BaseModel):
    id: UUID
    intake_id: UUID
    bucket_id: UUID
    profile_id: UUID | None = None
    client_id: UUID | None = None
    company_id: UUID
    origin_company_id: UUID
    origin_user_id: UUID | None = None
    assigned_user_id: UUID | None = None
    assignee_name: str | None = None
    collaborator_ids: list[UUID] = Field(default_factory=list)
    contact_name: str
    full_name: str
    business_name: str | None = None
    email: str
    phone: str | None = None
    program_keys: list[str] = Field(default_factory=list)
    status: str
    follow_up_on: date | None = None
    archived: bool
    expected_version: int
    created_at: datetime
    updated_at: datetime


class ProspectRead(BaseModel):
    id: UUID
    company_id: UUID
    origin_user_id: UUID
    assigned_user_id: UUID
    business_name: str
    contact_name: str
    email: str | None = None
    phone: str | None = None
    program_key: str | None = None
    status: str
    follow_up_on: date | None = None
    archived: bool
    converted_intake_id: UUID | None = None
    expected_version: int
    created_at: datetime
    updated_at: datetime
