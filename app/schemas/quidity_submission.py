"""Quidity's two-year application contract. Identifiers are never serialized by accident."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

EntityType = Literal["sole_proprietorship", "partnership", "corporation", "llc"]
Purpose = Literal[
    "purchase_inventory",
    "equipment_technology",
    "marketing_campaign",
    "expansion",
    "debt_consolidation_refinance",
    "reduce_accounts_payable",
    "cash_crunch",
]
Balance = Literal["under_2500", "2500_to_6499", "6500_to_34999", "35000_to_49999", "over_50000"]
STATES = set(
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY AS GU MP PR VI".split()
)


class SafeValidationRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request):
            try:
                return await original(request)
            except RequestValidationError as exc:
                # FastAPI's default response includes rejected input, including SSNs.
                return JSONResponse(
                    status_code=422,
                    headers={"Cache-Control": "no-store"},
                    content={
                        "detail": [
                            {"loc": list(e["loc"]), "type": e["type"], "msg": e["msg"]}
                            for e in exc.errors()
                        ]
                    },
                )

        return handler


class StrictModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, hide_input_in_errors=True
    )


def us_phone(value: str) -> str:
    if not re.fullmatch(r"[0-9+().\s-]+", value):
        raise ValueError("Use a ten-digit US phone number.")
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    if len(digits) != 10:
        raise ValueError("Use a ten-digit US phone number.")
    return digits


class Address(StrictModel):
    line1: str = Field(min_length=1, max_length=100)
    line2: str | None = Field(default=None, max_length=100)
    city: str = Field(min_length=1, max_length=60)
    state: str
    zip: str = Field(pattern=r"^[0-9]{5}(-[0-9]{4})?$")

    @field_validator("state")
    @classmethod
    def state_code(cls, value):
        value = value.upper()
        if value not in STATES:
            raise ValueError("Use a USPS state code.")
        return value


class Business(StrictModel):
    legal_name: str = Field(min_length=1, max_length=50)
    dba_name: str | None = Field(default=None, max_length=50)
    tax_id: SecretStr
    entity_type: EntityType
    start_month: int | None = Field(default=None, ge=1, le=12)
    start_year: int | None = Field(default=None, ge=1800, le=2100)
    address: Address
    phone: str
    phone_type: Literal["mobile", "primary"] = "mobile"
    email: Annotated[EmailStr, Field(max_length=120)]

    @field_validator("tax_id")
    @classmethod
    def ein(cls, value):
        raw = value.get_secret_value()
        if not re.fullmatch(r"[0-9]{9}|[0-9]{2}-[0-9]{7}", raw):
            raise ValueError("Use a nine-digit EIN.")
        return SecretStr(raw.replace("-", ""))

    @field_validator("phone")
    @classmethod
    def phone_number(cls, value):
        return us_phone(value)


class Contact(StrictModel):
    first_name: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z][A-Za-z '\-]*$")
    last_name: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z][A-Za-z '\-]*$")
    phone: str

    @field_validator("phone")
    @classmethod
    def phone_number(cls, value):
        return us_phone(value)


class Loan(StrictModel):
    amount_requested: Decimal = Field(ge=5001, le=250000, max_digits=11, decimal_places=2)
    annual_revenue: Decimal = Field(ge=10000, le=50000000, max_digits=12, decimal_places=2)
    purpose: Purpose
    average_daily_balance: Balance | None = None
    comments: str | None = Field(default=None, max_length=1000)


class Owner(StrictModel):
    first_name: str = Field(min_length=1, max_length=40)
    last_name: str = Field(min_length=1, max_length=80)
    ownership_percentage: Decimal = Field(gt=0, le=100, max_digits=5, decimal_places=2)
    date_of_birth: date
    ssn: SecretStr
    email: Annotated[EmailStr, Field(max_length=120)]
    phone: str
    home_address: Address

    @field_validator("date_of_birth")
    @classmethod
    def adult(cls, value):
        today = date.today()
        age = today.year - value.year - ((today.month, today.day) < (value.month, value.day))
        if age < 18 or age > 125:
            raise ValueError("Each owner must be at least 18 years old with a valid birth date.")
        return value

    @field_validator("ssn")
    @classmethod
    def ssn_digits(cls, value):
        raw = value.get_secret_value()
        if not re.fullmatch(r"[0-9]{9}|[0-9]{3}-[0-9]{2}-[0-9]{4}", raw):
            raise ValueError("Use a nine-digit Social Security number.")
        return SecretStr(raw.replace("-", ""))

    @field_validator("phone")
    @classmethod
    def phone_number(cls, value):
        return us_phone(value)


class QuidityApplication(StrictModel):
    business: Business
    contact: Contact
    loan: Loan
    owners: list[Owner] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def ownership(self):
        if not 50 <= sum(o.ownership_percentage for o in self.owners) <= 100:
            raise ValueError("Combined owner percentage must be between 50 and 100.")
        ssns = [o.ssn.get_secret_value() for o in self.owners]
        if len(set(ssns)) != len(ssns):
            raise ValueError("Enter each owner once.")
        return self

    def wire(self) -> dict:
        result = self.model_dump(mode="json", exclude_none=True)
        result["business"]["tax_id"] = self.business.tax_id.get_secret_value()
        result["loan"]["amount_requested"] = float(self.loan.amount_requested)
        result["loan"]["annual_revenue"] = float(self.loan.annual_revenue)
        for data, owner in zip(result["owners"], self.owners, strict=True):
            data["ssn"] = owner.ssn.get_secret_value()
            data["ownership_percentage"] = float(owner.ownership_percentage)
        return result


class ManualSubmission(StrictModel):
    application: QuidityApplication | None = None
    consent: Literal[True] | None = None

    @model_validator(mode="after")
    def authorization(self):
        if self.application is not None and self.consent is not True:
            raise ValueError(
                "Confirm authorization to submit the application and owners' information to Quidity."
            )
        return self
