"""Validated prospective collection instructions; all automation starts disabled."""

from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class CollectionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    effective_from: date
    timezone: str = Field(default="America/New_York", max_length=64)
    reminders_enabled: bool = False
    email_enabled: bool = True
    sms_enabled: bool = False
    reminder_days_before: list[int] = Field(default_factory=lambda: [1, 3], max_length=12)
    due_day_reminder: bool = True
    overdue_reminder_days: list[int] = Field(default_factory=lambda: [1, 3, 7], max_length=12)
    send_hour_local: int = Field(default=9, ge=8, le=20, strict=True)
    late_after_days: int = Field(default=1, ge=1, le=365, strict=True)
    late_fee_enabled: bool = False
    late_fee_grace_days: int = Field(default=10, ge=1, le=365, strict=True)
    late_fee_type: Literal["flat", "percentage"] = "flat"
    late_fee_flat_cents: int = Field(default=0, ge=0, le=100_000_000, strict=True)
    late_fee_percent: Decimal = Field(default=Decimal(0), ge=0, le=100, decimal_places=4)

    @field_validator("timezone")
    @classmethod
    def real_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Choose an IANA time zone") from exc
        return value

    @field_validator("reminder_days_before", "overdue_reminder_days", mode="before")
    @classmethod
    def day_offsets(cls, value):
        if not isinstance(value, list) or len(value) > 12:
            raise ValueError("Choose up to 12 reminder days")
        if any(type(day) is not int or not 1 <= day <= 365 for day in value):
            raise ValueError("Reminder days must be whole numbers from 1 to 365")
        return sorted(set(value))

    @model_validator(mode="after")
    def active_policy_valid(self):
        if self.reminders_enabled:
            if not (self.email_enabled or self.sms_enabled):
                raise ValueError("Enable email or SMS for payment reminders")
            if not (self.reminder_days_before or self.due_day_reminder or self.overdue_reminder_days):
                raise ValueError("Choose at least one reminder trigger")
        if self.late_fee_enabled:
            if self.late_fee_grace_days < self.late_after_days:
                raise ValueError("The fee grace period cannot precede the late-payment trigger")
            if self.late_fee_type == "flat" and self.late_fee_flat_cents <= 0:
                raise ValueError("Enter a positive flat late fee")
            if self.late_fee_type == "percentage" and self.late_fee_percent <= 0:
                raise ValueError("Enter a positive late-fee percentage")
        return self


class CollectionPolicyWrite(CollectionSettings):
    expected_revision: int = Field(ge=0, strict=True)


class LateFeeWaiver(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def reason_not_blank(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Enter the waiver reason")
        return value


class CollectionNotificationRetry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: UUID
    expected_dispatch_id: UUID
