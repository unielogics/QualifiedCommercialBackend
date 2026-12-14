"""The small, non-lending public merchant application contract."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.schemas.phone import RequiredPhone
from app.services import business_profile


class MerchantApplicationFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)

    full_name: str = Field(min_length=2, max_length=180)
    business_name: str = Field(min_length=2, max_length=180)
    industry: str = Field(min_length=2, max_length=160)
    email: EmailStr = Field(max_length=320)
    phone: RequiredPhone
    business_status: Literal["existing", "new"]
    report_basis: Literal["annual", "monthly"] | None = None
    business_website: str | None = Field(default=None, max_length=255)
    years_in_business: float | None = Field(default=None, ge=0, le=150)
    monthly_volume: float | None = Field(default=None, ge=0, le=1e13)
    pos_software_or_terminals: str | None = Field(default=None, max_length=180)
    pos_software_name: str | None = Field(default=None, max_length=180)
    number_of_terminals: int | None = Field(default=None, ge=0, le=100000, strict=True)
    terminal_brand_model: str | None = Field(default=None, max_length=180)
    consent: Literal[True]
    email_marketing_consent: bool = Field(default=False, strict=True)
    locale: Literal["en", "es"] = "en"
    source: str | None = Field(default=None, max_length=160)
    page: str | None = Field(default=None, max_length=160)
    campaign: str | None = Field(default=None, max_length=160)
    cta: str | None = Field(default=None, max_length=160)

    @field_validator("business_website", mode="before")
    @classmethod
    def website(cls, value):
        if value in (None, ""):
            return None
        website, _ = business_profile.normalize_website(value)
        return website

    @model_validator(mode="after")
    def report_choice(self):
        if self.business_status == "existing" and self.report_basis is None:
            raise ValueError("Choose a prior-year report or the latest two monthly reports.")
        if self.business_status == "new" and self.report_basis is not None:
            raise ValueError("A new business does not need processing reports.")
        return self


class MerchantApplicationStart(MerchantApplicationFields):
    idempotency_key: UUID


class MerchantReportCoverage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_id: UUID
    periods: list[str] = Field(min_length=1, max_length=2)


class MerchantApplicationSubmit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    report_coverage: list[MerchantReportCoverage] = Field(default_factory=list, max_length=24)
    coverage_confirmed: bool = Field(default=False, strict=True)
