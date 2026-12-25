"""Validate the approved ad destinations independently of the rest of QC startup."""

from datetime import date
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from app.config import Settings
from app.services.pilot_campaign_attribution import safe_pilot_tags

AdId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,31}$")]


class AdMapping(BaseModel):
    """Inclusive ad-account dates, explicitly tied to the verified destination."""

    model_config = ConfigDict(extra="forbid", strict=True)
    account_id: AdId
    ad_id: AdId
    date_from: date
    date_to: date | None = None
    source: str
    medium: str
    campaign: str
    content: str

    @model_validator(mode="after")
    def validate_destination(self) -> Self:
        tags = {
            "utm_source": self.source,
            "utm_medium": self.medium,
            "utm_campaign": self.campaign,
            "utm_content": self.content,
        }
        if not safe_pilot_tags(tags, campaign=self.campaign):
            raise ValueError("Unknown campaign tags")
        if self.date_to is not None and self.date_from > self.date_to:
            raise ValueError("Invalid mapping interval")
        return self


_mappings = TypeAdapter(list[AdMapping])
_id = TypeAdapter(AdId)
_version = TypeAdapter(Annotated[str, Field(pattern=r"^v[1-9][0-9]\.0$")])


def configuration(settings: Settings) -> list[AdMapping]:
    """Reject ambiguous intervals. No matching by name or ad text."""
    _id.validate_python(settings.meta_ads_account_id)
    _version.validate_python(settings.meta_ads_api_version)
    token = settings.meta_ads_access_token.get_secret_value()
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise ValueError("Missing or invalid Meta credential")
    windows = _mappings.validate_json(settings.meta_ads_mappings)
    last: dict[str, date] = {}
    for item in sorted(windows, key=lambda m: m.date_from):
        if item.account_id != settings.meta_ads_account_id:
            raise ValueError("Ad mapping belongs to another account")
        if item.ad_id in last and item.date_from <= last[item.ad_id]:
            raise ValueError("Overlapping ad intervals")
        last[item.ad_id] = item.date_to or date.max
    return windows
