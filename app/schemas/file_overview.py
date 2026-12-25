"""Current Files metrics for the full pipeline and a selected creation-date cohort."""
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field


class FileOverviewPeriod(BaseModel):
    date_from: date
    date_to: date
    timezone: str
    starts_at: datetime
    ends_before: datetime


class FileOverviewCounts(BaseModel):
    total: int = 0
    active: int = 0
    approved: int = 0
    denied: int = 0
    archived: int = 0
    funded: int = 0
    closed: int = 0


class FileOverviewRequests(BaseModel):
    average_amount: float | None = None
    total_amount: float = 0
    known_count: int = 0
    unknown_count: int = 0
    excluded_currency_count: int = 0
    currency: Literal["USD"] = "USD"


class FileOverviewEarnings(BaseModel):
    total_amount: float | None = 0
    known_subtotal: float = 0
    known_count: int = 0
    unknown_count: int = 0
    excluded_currency_count: int = 0
    open_file_count: int = 0
    currency: Literal["USD"] = "USD"


class FileOverviewMissing(BaseModel):
    total: int = 0
    files_with_missing: int = 0
    open_file_count: int = 0


class _CampaignCounts(BaseModel):
    playbook_signups: int = 0
    playbook_converted: int = 0
    application_starts: int = 0
    application_submissions: int = 0
    funding_confirmations: int = 0


class FileOverviewCampaign(_CampaignCounts):
    source: Literal["meta"] = "meta"
    medium: Literal["paid_social"] = "paid_social"
    campaign: str
    content: str


class FileOverviewGoogleCampaign(_CampaignCounts):
    source: Literal["google"]
    medium: Literal["cpc"]
    campaign: Literal["ultraflex_pmax"]
    content: Literal["asset_en"]
    tagged_files: int = Field(ge=0)


class FileOverviewGoogleSearchCampaign(_CampaignCounts):
    source: Literal["google"]
    medium: Literal["cpc"]
    campaign: Literal["ultraflex_search"]
    content: Literal["core_en"]
    tagged_files: int = Field(ge=0)


class FileOverviewRead(BaseModel):
    period: FileOverviewPeriod
    files: FileOverviewCounts
    requested_loan: FileOverviewRequests
    pipeline_earnings: FileOverviewEarnings
    potential_earnings: FileOverviewEarnings
    missing_items: FileOverviewMissing
    paid_campaigns: list[FileOverviewCampaign] = Field(default_factory=list)
    # Older clients validate every paid_campaigns row as a Meta tuple.
    google_campaigns: list[FileOverviewGoogleCampaign] = Field(default_factory=list)
    # Existing dashboards require every google_campaigns row to be Performance Max.
    google_search_campaigns: list[FileOverviewGoogleSearchCampaign] = Field(default_factory=list)
