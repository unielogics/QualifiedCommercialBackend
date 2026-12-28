"""Only the direct EZ Term review fields, never an authorization or credit identifier."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.services.person_names import is_person_name


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Mailbox(Strict):
    email: Annotated[EmailStr, Field(max_length=254)]

    @field_validator("email", mode="before")
    @classmethod
    def no_display_name(cls, value):
        if not isinstance(value, str) or any(char in value for char in "<>\r\n"):
            raise ValueError("Enter an email address.")
        return value.strip()


class RequestCode(Mailbox):
    locale: Literal["en", "es"]
    send_code: Literal[True]


class ConfirmCode(Mailbox):
    code: str = Field(pattern=r"^[0-9]{6}$")


class BrowserScope(Strict):
    scope: str = Field(pattern=r"^[a-f0-9]{64}$")


class Version(BrowserScope):
    revision: int = Field(ge=0, strict=True)


class Contact(Mailbox):
    full_name: str = Field(max_length=120)
    business_name: str = Field(max_length=160)
    phone: str = Field(max_length=32)

    @field_validator("full_name")
    @classmethod
    def personal_name(cls, value):
        if value and not is_person_name(value):
            raise ValueError("Enter the contact's personal name.")
        return value


class Activity(Strict):
    description: str = Field(max_length=180)
    sic: str = Field(max_length=4)
    naics: str = Field(max_length=6)
    industryId: str | None = Field(default=None, max_length=80)


NumberText = Annotated[str, Field(max_length=32, pattern=r"^[\d+.,eE-]*$")]


class Metrics(Strict):
    annual_revenue: NumberText
    monthly_revenue: NumberText
    years_in_business: NumberText
    average_daily_balance: NumberText
    credit_score: NumberText


class Answers(Strict):
    step: int = Field(ge=1, le=4, strict=True)
    amount: NumberText
    state: str = Field(max_length=2)
    activity: Activity
    metrics: Metrics
    payoffs: NumberText
    netProceeds: NumberText
    contact: Contact


class Save(Version):
    answers: Answers
