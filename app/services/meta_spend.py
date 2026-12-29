"""Independent Meta account totals. No advertising writes, QC attribution or borrower joins."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal, Self
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import SessionLocal
from app.models.meta_spend import MetaSpendCache

NY = ZoneInfo("America/New_York")
log = logging.getLogger(__name__)
ID = r"^[1-9][0-9]{0,19}$"
Number = Annotated[int, Field(strict=True, ge=0, le=9_007_199_254_740_991)]
ErrorCode = Literal["authorization", "rate_limit", "unavailable", "invalid_response"]
ERRORS = {"authorization", "rate_limit", "unavailable", "invalid_response"}


def _check(condition):
    if not condition:
        raise ValueError("Inconsistent account delivery")


class Campaign(BaseModel):
    model_config = ConfigDict(extra="forbid")
    campaign_id: str | None = Field(default=None, pattern=ID)
    label: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9 -]{0,71}$")
    spend_cents: Number


class Day(BaseModel):
    model_config = ConfigDict(extra="forbid")
    day: date
    spend_cents: Number


class SpendReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["reported", "verified_csv", "meta_api", "ads_manager"]
    ads_manager_from: date | None = Field(default=None, exclude_if=lambda value: value is None)
    date_from: date
    date_to: date
    recorded_at: AwareDatetime
    spend_cents: Number
    clicks: Number | None = None
    impressions: Number | None = None
    campaigns: list[Campaign] = Field(max_length=5000)
    days: list[Day] = Field(default_factory=list, max_length=366)

    @model_validator(mode="after")
    def reconciled(self) -> Self:
        _check(0 <= (self.date_to - self.date_from).days < 366)
        if self.source == "ads_manager":
            _check(self.ads_manager_from is not None and self.date_from <= self.ads_manager_from <= self.date_to)
            _check(len(self.days) == (self.date_to - self.date_from).days + 1)
        else:
            _check(self.ads_manager_from is None)
        _check(self.date_to < self.recorded_at.astimezone(NY).date())
        _check(self.spend_cents == sum(c.spend_cents for c in self.campaigns))
        if self.source == "reported":
            _check(not self.days and self.clicks is None and self.impressions is None)
            _check(self.campaigns and all(c.label and not c.campaign_id for c in self.campaigns))
            _check(len({c.label for c in self.campaigns}) == len(self.campaigns))
        else:
            _check(all(c.campaign_id and not c.label for c in self.campaigns))
            _check(len({c.campaign_id for c in self.campaigns}) == len(self.campaigns))
            _check(self.spend_cents == sum(d.spend_cents for d in self.days))
            _check([d.day for d in self.days] == sorted({d.day for d in self.days}))
            _check(all(self.date_from <= d.day <= self.date_to for d in self.days))
            if self.source == "meta_api":
                _check(self.clicks is not None and self.impressions is not None)
        return self


class MetaReport(BaseModel):
    automation: Literal["unconfigured", "scheduled", "attention"]
    last_attempt_at: AwareDatetime | None
    error: ErrorCode | None
    report: SpendReport | None


def aggregate(*, source, start: date, end: date, rows: list[dict], now: datetime) -> SpendReport:
    """Only independently controlled ad-days enter here. Never fill gaps or infer destinations."""
    _check(source in ("verified_csv", "meta_api") and len(rows) <= 100_000)
    days, campaigns = defaultdict(int), defaultdict(int)
    seen, groups, ads = set(), {}, {}
    totals = {"clicks": 0, "impressions": 0}
    for row in rows:
        key, group, ad = (row[k] for k in ("campaign_id", "adset_id", "ad_id"))
        _check(all(isinstance(i, str) and re.fullmatch(ID, i) for i in (key, group, ad)))
        _check(groups.setdefault(group, key) == key and ads.setdefault(ad, group) == group)
        day, cost = row["day"], row["spend_cents"]
        _check(type(day) is date and start <= day <= end and (day, ad) not in seen)
        seen.add((day, ad))
        _check(type(cost) is int and cost >= 0)
        campaigns[key] += cost
        days[day] += cost
        for field in totals:
            n = row[field]
            if n is None and source == "verified_csv":
                totals[field] = None
                continue
            _check(type(n) is int and n >= 0)
            if totals[field] is not None:
                totals[field] += n
    return SpendReport(
        source=source, date_from=start, date_to=end, recorded_at=now, spend_cents=sum(days.values()),
        campaigns=[Campaign(campaign_id=k, spend_cents=v) for k, v in sorted(campaigns.items())],
        days=[Day(day=k, spend_cents=v) for k, v in sorted(days.items())],
        **totals,
    )


def _ready(settings) -> bool:
    return bool(
        getattr(settings, "meta_ads_enabled", False)
        and re.fullmatch(ID, settings.meta_ads_account_id)
        and re.fullmatch(r"v[1-9][0-9]\.0", settings.meta_ads_api_version)
        and settings.meta_ads_access_token.get_secret_value().strip()
    )


def _utc(value: datetime | None) -> datetime | None:
    # SQLite drops timezone metadata in tests. Production stores UTC instants.
    return value.replace(tzinfo=UTC) if value and not value.tzinfo else value


async def _lock(db: AsyncSession, account: str) -> MetaSpendCache:
    _check(bool(re.fullmatch(ID, account)))
    row = await db.scalar(select(MetaSpendCache).where(MetaSpendCache.id == 1).with_for_update())
    if row is None:
        row = MetaSpendCache(id=1, account_id=account)
        db.add(row)
        await db.flush()
    _check(row.account_id == account)
    return row


async def save_import(db: AsyncSession, account_id: str, report: SpendReport) -> bool:
    """Operator-only import. Idempotent and insert-only except a matching evidence upgrade."""
    _check(report.source in ("reported", "verified_csv"))
    expected = get_settings().meta_ads_account_id
    _check(not expected or expected == account_id)
    row = await _lock(db, account_id)
    if row.imported:
        old = SpendReport.model_validate(row.imported)
        if old.model_dump(exclude={"recorded_at"}) == report.model_dump(exclude={"recorded_at"}):
            return False
        _check(old.source == "reported" and report.source == "verified_csv")
        _check((old.date_from, old.date_to, old.spend_cents) ==
               (report.date_from, report.date_to, report.spend_cents))
        _check(sorted(c.spend_cents for c in old.campaigns) == sorted(c.spend_cents for c in report.campaigns))
    row.imported = report.model_dump(mode="json")
    await db.flush()
    return True


def _snapshot(cached, *, automatic: bool) -> SpendReport:
    report = SpendReport.model_validate(cached)
    _check(report.source != "ads_manager")
    _check((report.source == "meta_api") == automatic)
    if automatic:
        _check(report.date_to - report.date_from == timedelta(days=89))
    return report


async def read_meta(db: AsyncSession, settings) -> MetaReport:
    row = await db.get(MetaSpendCache, 1)
    account = getattr(settings, "meta_ads_account_id", "")
    ready = _ready(settings)
    if row and account and account != row.account_id:
        return MetaReport(automation="attention", error="invalid_response", last_attempt_at=None, report=None)
    linked = bool(row and account == row.account_id)
    recent = _utc(row.attempted_at) if linked else None
    error = row.error if linked and row.error in ERRORS else None
    if getattr(settings, "meta_ads_enabled", False) and not ready:
        error = "authorization"
    now = datetime.now(UTC)
    if ready and recent and row.attempt_id and now - recent > timedelta(minutes=10):
        error = error or "unavailable"
    reports = []
    if row:
        for automatic, cached in ((True, row.synced if linked else None), (False, row.imported)):
            if cached is None:
                continue
            try:
                report = _snapshot(cached, automatic=automatic)
                if ready and automatic and now - report.recorded_at > timedelta(hours=28):
                    error = error or "unavailable"
                reports.append(report)
                if report.source == "verified_csv":
                    from app.services.meta_ads_manager import extend_report

                    extended = await extend_report(db, row.account_id, report, now)
                    if extended:
                        reports.append(extended)
            except ValueError:
                error = "invalid_response"
    return MetaReport(
        automation="attention" if error else "scheduled" if ready else "unconfigured",
        error=error, last_attempt_at=recent,
        report=max(reports, key=lambda item: item.date_to, default=None),
    )


async def _claim(account: str, now: datetime, end: date) -> str | None:
    async with SessionLocal.begin() as db:
        row = await _lock(db, account)
        if row.synced is not None:
            try:
                if _snapshot(row.synced, automatic=True).date_to == end:
                    return None
            except ValueError:
                pass  # A corrupt snapshot must not block a reconciled replacement.
        recent = _utc(row.attempted_at)
        if recent and now - recent < timedelta(hours=4):
            return None
        row.attempt_id = uuid4().hex
        row.attempted_at = now
        return row.attempt_id


async def _sync(settings, now: datetime):
    from app.services.meta_delivery_reader import MetaAdsError, fetch_delivery

    end = now.astimezone(NY).date() - timedelta(days=1)
    start = end - timedelta(days=89)
    account = settings.meta_ads_account_id
    attempt = await _claim(account, now, end)
    if not attempt:
        return
    values = {"attempt_id": None}
    try:
        async with asyncio.timeout(240):
            rows = await fetch_delivery(
                account_id=account, token=settings.meta_ads_access_token.get_secret_value(),
                version=settings.meta_ads_api_version, start=start, end=end,
            )
        report = aggregate(source="meta_api", start=start, end=end, rows=rows, now=now)
        values.update(error=None, synced=report.model_dump(mode="json"))
    except MetaAdsError as exc:
        values["error"] = exc.code if exc.code in ERRORS else "unavailable"
    except (ValueError, KeyError, TypeError):
        values["error"] = "invalid_response"
    except Exception:
        values["error"] = "unavailable"
    async with SessionLocal.begin() as db:
        await db.execute(update(MetaSpendCache).where(
            MetaSpendCache.id == 1, MetaSpendCache.account_id == account,
            MetaSpendCache.attempt_id == attempt,
        ).values(**values))


async def refresh_meta() -> None:
    """One automatic pull per closed New York day. A failed pull never displaces the last good one."""
    try:
        settings = get_settings()
        if _ready(settings):
            await _sync(settings, datetime.now(UTC))
    except IntegrityError:
        log.warning("Meta reporting claim collision")
    except Exception:
        log.warning("Meta reporting unavailable. Cached totals retained.")
