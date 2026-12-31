"""Allowlisted staged fields with the EIN accepted only as an explicit secret field."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import (
    EmailStr,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.schemas.quidity_submission import (
    STATES,
    Business,
    EntityType,
    Purpose,
    StrictModel,
    us_phone,
)
from app.services.business_profile import normalize_website
from app.services.person_names import is_person_name, is_person_name_pair
from app.services.pilot_campaign_attribution import safe_ad_metadata
from app.services.ultraflex_offer_labels import campaign_for_start

Channel = Literal["email", "sms"]
ApplicantRole = Literal["owner", "representative"]
GuideSource = Literal["loan_basics", "application_checklist", "approval_readiness"]
APPLICANT_NAME_PATTERN = r"^\p{L}[\p{L}\p{M} '’\-]*$"
Challenge = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{32}$")]
SixDigits = Annotated[str, StringConstraints(pattern=r"^[0-9]{6}$")]
ContactCode = Annotated[str, StringConstraints(pattern=r"^(?:[0-9]{4}|[0-9]{6})$")]


def known_guide(value: object) -> GuideSource | None:
    # Optional attribution must never block an applicant or persist free text.
    return value if isinstance(value, str) and value in get_args(GuideSource) else None


class DraftAddress(StrictModel):
    line1: str | None = Field(default=None, max_length=100)
    line2: str | None = Field(default=None, max_length=100)
    city: str | None = Field(default=None, max_length=60)
    state: str | None = Field(default=None, max_length=2)
    zip: str | None = Field(default=None, pattern=r"^[0-9]{5}(-[0-9]{4})?$")

    @field_validator("state")
    @classmethod
    def state_code(cls, value):
        if value is not None and value.upper() not in STATES:
            raise ValueError("Use a USPS state code.")
        return value.upper() if value is not None else None


class DraftContact(StrictModel):
    email: EmailStr = Field(max_length=254)
    phone: str = Field(max_length=30)
    full_name: str | None = Field(default=None, max_length=160)

    @field_validator("full_name")
    @classmethod
    def contact_name(cls, value):
        if value and not is_person_name(value):
            raise ValueError("Enter the contact’s personal name.")
        return value

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value):
        return value.casefold()

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, value):
        return us_phone(value)


class DraftBusiness(StrictModel):
    legal_name: str | None = Field(default=None, max_length=240)
    dba_name: str | None = Field(default=None, max_length=240)
    entity_type: EntityType | None = None
    address: DraftAddress | None = None
    start_month: int | None = Field(default=None, ge=1, le=12)
    start_year: int | None = Field(default=None, ge=1800, le=2100)
    formation_date: date | None = None
    phone: str | None = Field(default=None, max_length=30)
    email: EmailStr | None = Field(default=None, max_length=120)
    website: str | None = Field(default=None, max_length=255)
    industry_description: str | None = Field(default=None, max_length=180)
    naics_code: str | None = Field(default=None, pattern=r"^[0-9]{2,6}$")

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, value):
        return us_phone(value) if value else None

    @field_validator("website")
    @classmethod
    def website_url(cls, value):
        website, _ = normalize_website(value)
        return website


class DraftLoan(StrictModel):
    amount_requested: Decimal | None = Field(default=None, ge=0, le=250000, decimal_places=2)
    annual_revenue: Decimal | None = Field(default=None, ge=0, le=50000000, decimal_places=2)
    purpose: Purpose | None = None
    use_of_funds: list[Purpose] | None = Field(default=None, max_length=7)


class DraftOwner(StrictModel):
    id: UUID | None = None
    first_name: str | None = Field(default=None, max_length=40)
    last_name: str | None = Field(default=None, max_length=80)
    email: EmailStr | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=30)
    ownership_percentage: Decimal | None = Field(default=None, gt=0, le=100, decimal_places=2)
    home_address: DraftAddress | None = None

    @model_validator(mode="after")
    def owner_name(self):
        # A partial roster is valid for autosave. Missing names cannot be used
        # for an invitation or count as a completed ownership milestone.
        if self.first_name and self.last_name:
            valid = is_person_name_pair(self.first_name, self.last_name)
        else:
            partial = self.first_name or self.last_name
            valid = not partial or is_person_name(partial)
        if not valid:
            raise ValueError("Enter the owner’s personal name.")
        return self

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, value):
        return us_phone(value) if value else None


class QuickStart(StrictModel):
    """An initial point of contact, never an assertion of ownership or authorization."""
    business_name: str | None = Field(default=None, min_length=2, max_length=180)
    owner_draft: bool = Field(default=False, strict=True)
    first_name: str = Field(min_length=1, max_length=40, pattern=APPLICANT_NAME_PATTERN)
    last_name: str = Field(min_length=1, max_length=80, pattern=APPLICANT_NAME_PATTERN)

    @field_validator("first_name", "last_name", "business_name")
    @classmethod
    def normalize_words(cls, value):
        return " ".join(value.split()) if value else value

    @model_validator(mode="after")
    def personal_contact(self):
        if not is_person_name_pair(self.first_name, self.last_name):
            raise ValueError("Enter a personal contact name.")
        if self.owner_draft:
            if "business_name" in self.model_fields_set:
                raise ValueError("Review the business name after verifying your contact details.")
        elif not self.business_name or not any(char.isalnum() for char in self.business_name):
            raise ValueError("Enter the business name.")
        return self


class StartDraft(StrictModel):
    source_path: str | None = Field(default=None, max_length=256)
    guide_source: GuideSource | None = None
    guide_search_handoff: bool = Field(default=False, strict=True)
    guide_search_content: Literal["core_en", "core_es"] | None = None
    guide_ad_metadata: dict[str, str] = Field(default_factory=dict)
    amount_requested: int | None = Field(default=None, strict=True, ge=50000, le=250000, multiple_of=1000)
    contact: DraftContact
    quick_start: QuickStart | None = None
    locale: Literal["en", "es"] = "en"
    applicant_role: ApplicantRole | None = None
    privacy_acknowledged: Literal[True]
    verification_flow: Literal["sms_first"] | None = None
    application_flow: Literal["banking_first"] | None = None
    campaign_attribution: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def validated_search_handoff(cls, data):
        if not isinstance(data, dict):
            return data
        # Check raw presence before malformed campaigns are normalized away.
        # Invalid optional hints must never block or reclassify a valid direct start.
        valid = (
            data.get("guide_search_handoff") is True
            and data.get("guide_search_content", "core_en") in ("core_en", "core_es")
            and data.get("privacy_acknowledged") is True
            and data.get("application_flow") == "banking_first"
            and data.get("verification_flow") == "sms_first"
            and "campaign_attribution" not in data
            and known_guide(data.get("guide_source")) is not None
            and (data.get("locale"), data.get("source_path")) in (
                ("en", "/ultraflex"), ("es", "/es/ultraflex"),
            )
        )
        if "guide_search_content" in data and not valid:
            data = {**data, "guide_search_content": None}
        if "guide_ad_metadata" in data:
            metadata = safe_ad_metadata(data["guide_ad_metadata"], "google") if valid else {}
            data = {**data, "guide_ad_metadata": metadata}
        if "guide_search_handoff" in data:
            data = {**data, "guide_search_handoff": valid}
        return campaign_for_start(data)

    @field_validator("guide_source", mode="before")
    @classmethod
    def guide_label(cls, value):
        return known_guide(value)

    @model_validator(mode="after")
    def identifiable_contact(self):
        if self.quick_start and (
            self.application_flow != "banking_first" or self.verification_flow != "sms_first"
            or self.quick_start.owner_draft != (self.amount_requested is None)
        ):
            raise ValueError("Use the protected start and include an amount only for a regular quick start.")
        if self.application_flow == "banking_first":
            if self.applicant_role is not None or self.contact.full_name:
                raise ValueError("Confirm the applicant’s name and role after banking.")
            return self
        if not self.contact.full_name or len(self.contact.full_name) < 2:
            raise ValueError("Add your full name, email, and phone to start an application.")
        return self


class DraftApplicant(StrictModel):
    first_name: str = Field(min_length=1, max_length=40, pattern=APPLICANT_NAME_PATTERN)
    last_name: str = Field(min_length=1, max_length=80, pattern=APPLICANT_NAME_PATTERN)
    role: ApplicantRole
    confirm_contact: Literal[True]

    @field_validator("first_name", "last_name")
    @classmethod
    def normalize_name(cls, value):
        return " ".join(value.split())

    @model_validator(mode="after")
    def applicant_name(self):
        if not is_person_name_pair(self.first_name, self.last_name):
            raise ValueError("Enter the applicant’s first and last names.")
        return self


class SaveDraft(StrictModel):
    revision: int = Field(ge=1)
    applicant: DraftApplicant | None = None
    applicant_role: ApplicantRole | None = None
    contact: DraftContact | None = None
    business: DraftBusiness | None = None
    business_confirmed: Literal[True] | None = None
    prefill_id: UUID | None = None
    loan: DraftLoan | None = None
    owners: list[DraftOwner] | None = Field(default=None, max_length=25)
    tax_id: SecretStr | None = Field(default=None, min_length=9, max_length=10)

    @field_validator("tax_id")
    @classmethod
    def normalize_tax_id(cls, value):
        return Business.ein(value) if value is not None else None

    @model_validator(mode="after")
    def valid_draft_changes(self):
        if self.business_confirmed and self.business is None:
            raise ValueError("Include the business details you confirmed.")
        ids = [owner.id for owner in self.owners or [] if owner.id is not None]
        if len(ids) != len(set(ids)):
            raise ValueError("Each owner must have a unique row.")
        return self


class SendVerification(StrictModel):
    channel: Channel
    code_length: Literal[4] | None = None

    @model_validator(mode="after")
    def sms_only(self):
        if self.code_length is not None and self.channel != "sms":
            raise ValueError("Only mobile verification supports a four-digit code.")
        return self


class ConfirmVerification(StrictModel):
    channel: Channel
    challenge: Challenge
    code: ContactCode = Field(repr=False)

    @model_validator(mode="after")
    def email_code_length(self):
        if self.channel == "email" and len(self.code) != 6:
            raise ValueError("Enter the six-digit email code.")
        return self


class SetPin(StrictModel):
    pin: SecretStr = Field(min_length=6, max_length=6)


class ResumeDraft(StrictModel):
    email: EmailStr = Field(max_length=254)


class ConfirmResume(StrictModel):
    challenge: Challenge
    code: SixDigits = Field(repr=False)
    pin: SecretStr | None = Field(default=None, min_length=6, max_length=6)
