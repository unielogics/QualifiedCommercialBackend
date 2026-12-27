from typing import Annotated, Literal
from uuid import UUID

from pydantic import UUID4, BaseModel, ConfigDict, EmailStr, Field, StrictBool, field_validator

from app.schemas.phone import RequiredPhone
from app.services.person_names import is_person_name

ActivityFlag = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,79}$")]


class ReviewFacts(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)

    requested_amount: float | None = Field(default=None, gt=0, le=1e13)
    state: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    industry_id: str | None = Field(default=None, max_length=80)
    sic_code: str | None = Field(default=None, pattern=r"^[0-9]{4}$")
    naics_code: str | None = Field(default=None, pattern=r"^[0-9]{6}$")
    industry_description: str | None = Field(default=None, max_length=240)
    annual_revenue: float | None = Field(default=None, ge=0, le=1e13)
    monthly_revenue: float | None = Field(default=None, ge=0, le=1e13)
    years_in_business: float | None = Field(default=None, ge=0, le=200)
    average_daily_balance: float | None = Field(default=None, ge=-1e13, le=1e13)
    credit_score: int | None = Field(default=None, ge=300, le=850)
    guarantor_ownership_pct: float | None = Field(default=None, ge=0, le=100)
    guarantor_count: int | None = Field(default=None, ge=0, le=100)
    competitor_payoff_positions: int | None = Field(default=None, ge=0, le=100)
    net_proceeds_pct: float | None = Field(default=None, ge=0, le=100)
    average_monthly_nsfs: float | None = Field(default=None, ge=0, le=1000)
    negative_days: int | None = Field(default=None, ge=0, le=3660)
    business_activity_flags: list[ActivityFlag] = Field(default_factory=list, max_length=100)


class ReviewRequest(ReviewFacts):
    source_path: str | None = Field(default=None, max_length=256, exclude=True)
    idempotency_key: UUID4
    full_name: str = Field(min_length=2, max_length=160)
    business_name: str = Field(min_length=2, max_length=180)
    email: EmailStr
    phone: RequiredPhone
    industry_id: str = Field(default="other", max_length=80)
    annual_revenue: float = Field(ge=0, le=1e13)
    monthly_revenue: float = Field(ge=0, le=1e13)
    years_in_business: float = Field(ge=0, le=200)
    average_daily_balance: float = Field(ge=-1e13, le=1e13)
    locale: Literal["en", "es"] = "en"
    email_consent: Literal[True]
    sms_consent: StrictBool = False

    @field_validator("full_name")
    @classmethod
    def contact_name(cls, value):
        if not is_person_name(value):
            raise ValueError("Enter the contact’s personal name.")
        return value


class FromProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: UUID


class Verification(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    facts: ReviewFacts
    note: str = Field(min_length=5, max_length=1200)
    exception_reviewed: StrictBool = False
    disposition: Literal["needs_information", "outside_guidelines", "ready_for_underwriting"] = (
        "needs_information"
    )
    expected_revision: int = Field(ge=0)


class PricingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    payment_frequency: Literal["weekly", "monthly"]
    enhanced: StrictBool
    term_months: int | None = Field(default=None, gt=0, le=1000)
    payoff_day: int | None = Field(default=None, ge=1, le=365000)
    gross_amount: float | None = Field(default=None, gt=0, le=1e13)
    remaining_interest: float | None = Field(default=None, ge=0, le=1e13)
