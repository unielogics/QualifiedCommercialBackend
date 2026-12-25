"""The recipient is always the authenticated operator."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictBool


class LeadAlertUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    new_leads: StrictBool
    daily_report: StrictBool
    channel: Literal["bell", "email", "both"]
    report_hour: Literal[8, 18]


class LeadAlertRead(LeadAlertUpdate):
    email_configured: bool
    destination: str | None
    last_alert_at: datetime | None
    last_report_at: datetime | None
    email_status: Literal[
        "off", "unconfigured", "pending", "sent", "failed", "unconfirmed", "ready"
    ]
