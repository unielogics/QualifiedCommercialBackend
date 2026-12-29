"""Operator-reviewed Ads Manager days, isolated from the original CSV and API cache."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.meta_spend import MetaAdsManagerDay, MetaSpendCache
from app.services.meta_spend import ID, NY, Campaign, Day, Number, SpendReport, _check, _utc


class CampaignControl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    campaign_id: str = Field(pattern=ID)
    spend_cents: Number
    ad_sum_cents: Number
    ad_row_count: Number
    ad_spend_missing_count: Number
    clicks_all: Number | None
    impressions: Number | None

    @model_validator(mode="after")
    def reconciled(self) -> Self:
        # Sum only visible ad amounts. A dash can never explain a cost difference.
        _check(0 < self.ad_row_count <= 25_000)
        _check(self.ad_spend_missing_count <= self.ad_row_count)
        _check(self.ad_sum_cents == self.spend_cents)
        if self.ad_spend_missing_count == self.ad_row_count:
            _check(self.spend_cents == 0)
        return self


class AdsManagerInput(BaseModel):
    """Campaign-level values only. The private capture must check each ad identity."""

    model_config = ConfigDict(extra="forbid")
    source: ClassVar[str] = "ads_manager"
    account_id: str = Field(pattern=ID)
    day: date
    timezone: Literal["America/New_York"]
    currency: Literal["USD"]
    observed_at_utc: datetime
    account_spend_cents: Number
    ad_row_count: Number
    campaigns: list[CampaignControl] = Field(min_length=1, max_length=5_000)

    @field_validator("day", mode="before")
    @classmethod
    def iso_day(cls, value: object) -> date:
        _check(isinstance(value, str) and bool(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)))
        return date.fromisoformat(value)

    @field_validator("observed_at_utc", mode="before")
    @classmethod
    def timestamp(cls, value: object) -> datetime:
        _check(
            isinstance(value, str)
            and bool(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value))
        )
        return datetime.fromisoformat(value)

    @model_validator(mode="after")
    def reconciled(self) -> Self:
        _check(self.day < self.observed_at_utc.astimezone(NY).date())
        _check(len({c.campaign_id for c in self.campaigns}) == len(self.campaigns))
        _check(sum(c.ad_row_count for c in self.campaigns) == self.ad_row_count <= 25_000)
        _check(sum(c.spend_cents for c in self.campaigns) == self.account_spend_cents)
        for metric in ("clicks_all", "impressions"):
            _check(sum(getattr(c, metric) or 0 for c in self.campaigns) <= 9_007_199_254_740_991)
        self.campaigns.sort(key=lambda item: item.campaign_id)
        return self


def _evidence(row: MetaAdsManagerDay, now: datetime) -> AdsManagerInput:
    evidence = AdsManagerInput.model_validate(row.evidence)
    _check(evidence.account_id == row.account_id and evidence.day == row.day)
    _check(evidence.observed_at_utc <= _utc(row.recorded_at) <= now)
    return evidence


def _compose(base: SpendReport, extension: list[MetaAdsManagerDay], now: datetime) -> SpendReport:
    """Retain at most 366 days. Never prorate CSV campaign totals across a partial period."""
    _check(
        base.source == "verified_csv" and len(base.days) == (base.date_to - base.date_from).days + 1
    )
    _check(1 <= len(extension) <= 366)
    start, end = extension[0].day, extension[-1].day
    _check(start > base.date_to and (end - start).days + 1 == len(extension))
    _check(start == base.date_to + timedelta(days=1) or len(extension) == 366)
    include_base = (end - base.date_from).days < 366
    days = list(base.days) if include_base else []
    costs = defaultdict(int)
    if include_base:
        for campaign in base.campaigns:
            costs[campaign.campaign_id] = campaign.spend_cents
    clicks = base.clicks if include_base else 0
    impressions = base.impressions if include_base else 0
    for row in extension:
        item = _evidence(row, now)
        days.append(Day(day=item.day, spend_cents=item.account_spend_cents))
        for control in item.campaigns:
            costs[control.campaign_id] += control.spend_cents
            if clicks is None or control.clicks_all is None:
                clicks = None
            else:
                clicks += control.clicks_all
            if impressions is None or control.impressions is None:
                impressions = None
            else:
                impressions += control.impressions
    return SpendReport(
        source="ads_manager",
        ads_manager_from=start,
        date_from=days[0].day,
        date_to=end,
        recorded_at=_utc(extension[-1].recorded_at),
        spend_cents=sum(costs.values()),
        days=days,
        clicks=clicks,
        impressions=impressions,
        campaigns=[Campaign(campaign_id=k, spend_cents=v) for k, v in sorted(costs.items())],
    )


async def _recent(db: AsyncSession, account: str) -> list[MetaAdsManagerDay]:
    rows = await db.scalars(
        select(MetaAdsManagerDay)
        .where(MetaAdsManagerDay.account_id == account)
        .order_by(MetaAdsManagerDay.day.desc())
        .limit(366)
    )
    return list(reversed(rows.all()))


async def extend_report(
    db: AsyncSession, account: str, base: SpendReport, now: datetime
) -> SpendReport | None:
    rows = await _recent(db, account)
    return _compose(base, rows, now) if rows else None


async def save_day(db: AsyncSession, *, account_id: str, report: AdsManagerInput) -> bool:
    """Serialize against the API's account lock. Never create or alter the original cache."""
    settings = get_settings()
    _check(not settings.meta_ads_enabled)
    _check(not settings.meta_ads_account_id or account_id == settings.meta_ads_account_id)
    _check(report.account_id == account_id)
    cache = await db.scalar(select(MetaSpendCache).where(MetaSpendCache.id == 1).with_for_update())
    _check(cache is not None and cache.account_id == account_id and cache.imported is not None)
    _check(cache.synced is None and cache.attempt_id is None)
    base = SpendReport.model_validate(cache.imported)
    _check(base.source == "verified_csv")
    now = datetime.now(UTC)
    _check(report.observed_at_utc <= now)
    previous = await db.get(MetaAdsManagerDay, (account_id, report.day))
    if previous:
        old = _evidence(previous, now)
        _check(
            old.model_dump(exclude={"observed_at_utc"})
            == report.model_dump(exclude={"observed_at_utc"})
        )
        return False
    recent = await _recent(db, account_id)
    last = recent[-1].day if recent else base.date_to
    _check(report.day == last + timedelta(days=1))
    row = MetaAdsManagerDay(
        account_id=account_id,
        day=report.day,
        recorded_at=now,
        evidence=report.model_dump(mode="json"),
    )
    # Validate the exact next dashboard response before committing a new immutable row.
    _compose(base, [*recent[-365:], row], now)
    db.add(row)
    await db.flush()
    return True
