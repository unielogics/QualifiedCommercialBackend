"""Explicit input boundaries for private partner application staging."""
from datetime import UTC, datetime
from typing import Annotated, ClassVar, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    EmailStr,
    Field,
    field_validator,
    model_validator,
)

from app.schemas.partner_client_authority import AuthorityScope
from app.schemas.phone import RequiredPhone
from app.services.business_profile import BusinessProfileFields

CONSENT_VERSION = "tax-migration-evidence-v1"
CONSENT_TEXT = (
    "I record that an existing client authorization permits the stated document transfer, "
    "processing and application preparation for the named recipient and purpose. For tax "
    "information I have identified the specific externally held use/disclosure consent. "
    "This is preparer-recorded evidence, not a client signature or a certification of legal compliance."
)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class IntendedClient(Input):
    full_name: str = Field(min_length=2, max_length=180)
    email: EmailStr
    phone: RequiredPhone
    business_name: str | None = Field(default=None, max_length=180)


class MigrationAuthority(Input):
    required_scopes: ClassVar[set[str]] = {"upload_financial_documents", "prepare_financial_forms", "view_financial_documents", "submit_to_qc"}
    consent_version: Literal["tax-migration-evidence-v1"]
    purpose: str = Field(min_length=10, max_length=1000)
    recipient: str = Field(min_length=3, max_length=300)
    scopes: list[AuthorityScope] = Field(min_length=1, max_length=4)
    source_reference: str = Field(min_length=5, max_length=1000)
    consent_obtained_at: datetime
    expires_at: datetime | None
    data_categories: list[str] = Field(min_length=1, max_length=20)
    tax_information_included: bool
    tax_consent_reference: str | None = Field(default=None, min_length=5, max_length=1000)
    use_authorized: Literal[True]
    disclosure_authorized: Literal[True]
    attested: Literal[True]
    jurisdiction: str = Field(min_length=2, max_length=100)
    commission_authorized: bool = False
    referral_authorized: bool = False
    referral_recipient_company_ids: list[UUID] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def valid_evidence(self):
        now = datetime.now(UTC)
        if self.consent_obtained_at.tzinfo is None or self.consent_obtained_at > now:
            raise ValueError("Record when the existing client authorization was obtained, with timezone")
        if self.expires_at is not None and (self.expires_at.tzinfo is None or self.expires_at <= now or self.expires_at <= self.consent_obtained_at):
            raise ValueError("Authorization must be current and expiry must include timezone")
        if not self.required_scopes.issubset(self.scopes):
            raise ValueError("The recorded authorization must cover document transfer, processing, viewing and submission")
        if self.tax_information_included and not self.tax_consent_reference:
            raise ValueError("Identify the specific externally held tax-information use/disclosure consent")
        self.scopes = sorted(set(self.scopes))
        if any(not item.strip() for item in self.data_categories):
            raise ValueError("Identify the authorized data categories")
        if self.referral_authorized and not self.referral_recipient_company_ids:
            raise ValueError("Name the exact intended referral firm recipients")
        return self


class ApplicationFields(BusinessProfileFields):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    variant: Literal["dealer", "main_street", "mca_refinance", "real_estate"] = "main_street"
    program_key: str | None = Field(default=None, min_length=1, max_length=120)
    full_name: str | None = Field(default=None, max_length=180)
    email: EmailStr | None = None
    phone: RequiredPhone | None = None
    business_name: str | None = Field(default=None, max_length=180)
    business_ein: str | None = None
    loan_purpose: str | None = Field(default=None, max_length=255)
    requested_amount: float | None = Field(default=None, gt=0, le=999999999999, allow_inf_nan=False)
    intent: str | None = Field(default=None, max_length=64)
    years_in_business: float | None = Field(default=None, ge=0, le=150, allow_inf_nan=False)
    target_property_address: str | None = Field(default=None, max_length=320)
    transaction_type: str | None = Field(default=None, max_length=80)
    estimated_value_or_purchase_price: float | None = Field(default=None, gt=0, le=999999999999, allow_inf_nan=False)
    monthly_rent: float | None = Field(default=None, ge=0, allow_inf_nan=False)


    @field_validator("business_ein", mode="before")
    @classmethod
    def normalize_business_ein(cls, value):
        from app.services.business_ein import normalize_ein

        return normalize_ein(value)


class DraftCreate(Input):
    idempotency_key: UUID
    company_id: UUID | None = None
    client: IntendedClient
    authority: MigrationAuthority
    fields: ApplicationFields = Field(default_factory=ApplicationFields)
    prospect_id: UUID | None = None


def _confirm(value):
    if value is not True:
        raise ValueError("Explicit confirmation is required")
    return value


ExplicitConfirmation = Annotated[Literal[True], BeforeValidator(_confirm)]


class DraftPatch(Input):
    expected_revision: int = Field(ge=1)
    fields: dict = Field(default_factory=dict)
    accepted_suggestions: list[str] = Field(default_factory=list, max_length=40)
    business_ein_confirmed: ExplicitConfirmation | None = None


class DraftFirmHandoff(Input):
    expected_revision: int = Field(ge=1)
    firm_handoff_authorized: ExplicitConfirmation


class DraftBusinessPrefill(Input):
    ein: str
    expected_revision: int = Field(ge=1)
    # Separate from document-transfer authority. This attests that the business
    # EIN was sourced independently and the partner may share it with Middesk.
    authorized: ExplicitConfirmation

    @field_validator("ein", mode="before")
    @classmethod
    def business_ein_only(cls, value):
        from app.services.business_ein import normalize_ein

        normalized = normalize_ein(value)
        if not normalized:
            raise ValueError("Enter a valid nine-digit business EIN")
        return normalized


class DraftBusinessEinRead(BaseModel):
    ein: str | None = None


class FileUpload(Input):
    idempotency_key: UUID
    file_name: str = Field(min_length=1, max_length=255)
    content_type: str = Field(default="application/octet-stream", max_length=180)
    size_bytes: int = Field(gt=0, le=100 * 1024 * 1024)


class SourceReview(Input):
    expected_revision: int = Field(ge=1)
    reviewed_file_ids: list[UUID] = Field(max_length=120)
    excluded_file_ids: list[UUID] = Field(default_factory=list, max_length=120)
    same_client_confirmed: Literal[True]
    non_tax_confirmed: bool = False
    reason: str = Field(min_length=10, max_length=2000)


class DraftSubmit(Input):
    expected_revision: int = Field(ge=1)
    idempotency_key: UUID
    reviewed: Literal[True]
    secure_room_pin: str = Field(pattern=r"^[0-9]{6}$")


class AuthorityRevoke(Input):
    reason: str = Field(min_length=3, max_length=1000)


class ConsentReview(Input):
    expected_version: int = Field(ge=1)
    expected_review_revision: int = Field(default=0, ge=0)
    idempotency_key: UUID
    decision: Literal["approved", "rejected"]
    approved_purposes: list[Literal["commission", "referral"]] = Field(max_length=2)
    jurisdictions: list[str] = Field(min_length=1, max_length=60)
    evidence_refs: list[str] = Field(min_length=1, max_length=20)
    reason: str = Field(min_length=10, max_length=2000)


class ProfileConsent(Input):
    profile_id: UUID
    idempotency_key: UUID
    recipient_company_id: UUID | None = None
    authority: "ClientPurposeAuthority"


class ClientPurposeAuthority(MigrationAuthority):
    """Recipient-specific referral/commission permission need not grant file preparation."""
    required_scopes: ClassVar[set[str]] = set()
    scopes: list[AuthorityScope] = Field(default_factory=list, max_length=4)


ProfileConsent.model_rebuild()
