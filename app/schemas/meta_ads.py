"""Staff-only daily ad delivery and QC file-cohort reporting contracts."""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field


class CampaignCostRow(BaseModel):
    campaign: str
    content: str
    ad_ids: list[str]
    spend: float | None
    link_clicks: int | None
    outbound_clicks: int | None
    cost_per_click: float | None
    website_leads: int
    cost_per_lead: float | None
    playbook_signups: int
    application_starts: int
    application_submissions: int
    funding_confirmations: int
    cost_per_submission: float | None
    cost_per_funded: float | None
    cohort_matched: bool


class CampaignCostReport(BaseModel):
    status: Literal[
        "not_connected",
        "configuration_error",
        "pending",
        "authorization",
        "rate_limit",
        "unavailable",
        "stale",
        "incomplete",
        "ready",
    ]
    last_synced_at: datetime | None = None
    timezone: str | None = None
    currency: str | None = None
    date_from: date
    date_to: date
    coverage_from: date | None = None
    coverage_to: date | None = None
    account_spend: float | None = None
    account_link_clicks: int | None = None
    account_outbound_clicks: int | None = None
    account_cost_per_click: float | None = None
    unmapped_spend: float | None = None
    unmapped_ads: int | None = None
    rows: list[CampaignCostRow] = Field(default_factory=list)
