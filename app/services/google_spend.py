"""First-party account delivery from reviewed native reports. No provider requests."""

import csv
import re
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.google_spend import GoogleSpendCache
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.services import acquisition
from app.services.acquisition_spend import HEADER, Snapshot, parse_snapshot
from app.services.application_funnel import _first, _staged_query, _utc
from app.services.pilot_campaign_attribution import google_search_file, intake_acquisition
from app.services.ultraflex_offer import _cost

NY = ZoneInfo("America/New_York")
ONE_DAY = timedelta(days=1)
Number = Annotated[int, Field(strict=True, ge=0, le=9_007_199_254_740_991)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def _require(ok):
    if not ok:
        raise ValueError("Invalid Google report.")


class Measures(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spend_cents: Number
    clicks: Number
    impressions: Number

    def totals(self):
        return {field: getattr(self, field) for field in Measures.model_fields}


def _sum(rows) -> Measures:
    totals = Counter()
    for item in rows:
        totals.update(item.totals())
    return Measures(**totals)


class Day(Measures):
    day: date

    @field_validator("day", mode="before")
    @classmethod
    def iso(cls, value):
        if isinstance(value, str):
            _require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value))
            return date.fromisoformat(value)
        _require(type(value) is date)
        return value


class Mapping(Measures):
    # A reviewed campaign can support one language, never an inferred ad allocation.
    content: Literal["core_en", "core_es"]
    campaign_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")


class EvidenceDay(Day):
    search: Measures
    pmax: Measures
    mapped: list[Mapping] = Field(max_length=500)

    @model_validator(mode="after")
    def reconcile(self) -> Self:
        _require(_sum([self.search, self.pmax]).totals() == self.totals())
        if self.mapped:
            _require(_sum(self.mapped) == self.search)
            _require(len({row.campaign_id for row in self.mapped}) == len(self.mapped))
            self.mapped.sort(key=lambda row: row.campaign_id)
        return self

    def public(self):
        return Day(day=self.day, **self.totals())


class GoogleInput(Measures):
    """The overall controls include any open day. No cost calculation will use it."""

    account_id: str = Field(pattern=r"^[0-9]{10}$")
    timezone: Literal["America/New_York"]
    currency: Literal["USD"]
    observed_at_utc: datetime
    campaign_sha256: Digest
    ad_sha256: Digest
    days: list[EvidenceDay] = Field(min_length=1, max_length=367)

    @field_validator("observed_at_utc", mode="before")
    @classmethod
    def utc_stamp(cls, value):
        _require(
            isinstance(value, str)
            and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value)
        )
        return datetime.fromisoformat(value)

    @property
    def closed(self):
        return (
            self.days[:-1]
            if self.days[-1].day == self.observed_at_utc.astimezone(NY).date()
            else self.days
        )

    @model_validator(mode="after")
    def reconcile(self) -> Self:
        _require(int(self.account_id) > 0 and self.campaign_sha256 != self.ad_sha256)
        _require(self.observed_at_utc <= datetime.now(UTC))
        _require(1 <= len(self.closed) <= 366)
        _require(self.closed[-1].day == self.observed_at_utc.astimezone(NY).date() - ONE_DAY)
        _require(_sum(self.days).totals() == self.totals())
        mappings = set()
        for i, day in enumerate(self.days):
            _require(day.day == self.days[0].day + ONE_DAY * i)
            if day.mapped:
                mappings.add(tuple((row.campaign_id, row.content) for row in day.mapped))
        _require(len(mappings) <= 1)
        return self

    def snapshot(self) -> Snapshot:
        """Use the acquisition reader's canonical validation and coverage logic.

        All rows refer to one native observation. Provisional and unmapped days
        supply no rows. A missing date invalidates the affected comparison window.
        """
        stream = StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(HEADER)
        stamp = self.observed_at_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        mapped = False
        for day in self.closed:
            for row in day.mapped:
                mapped = True
                writer.writerow(
                    (
                        stamp,
                        day.day.isoformat(),
                        self.timezone,
                        self.currency,
                        "ultraflex",
                        "ultraflex_direct",
                        "google",
                        "cpc",
                        "ultraflex_search",
                        row.content,
                        row.campaign_id,
                        "",
                        "",
                        "",
                        f"{Decimal(row.spend_cents) / 100:.2f}",
                        row.clicks,
                        row.impressions,
                    )
                )
        return parse_snapshot(stream.getvalue()) if mapped else Snapshot("unconfigured")


class SearchCost(BaseModel):
    spend_cents: Number
    verified: Number | None
    cost_per_verified_usd: float | None


class PublicReport(Measures):
    source: Literal["google_ads"] = "google_ads"
    observed_at_utc: datetime
    date_from: date
    date_to: date
    days: list[Day]
    provisional: Day | None
    search_delivery: Measures
    pmax_delivery: Measures
    search: SearchCost | None


class GoogleReport(BaseModel):
    status: Literal["ready", "unconfigured", "invalid"]
    report: PublicReport | None = None


def _input(row: GoogleSpendCache) -> GoogleInput:
    data = GoogleInput.model_validate(row.evidence)
    _require(data.account_id == row.account_id and data.closed[-1].day == row.closed_through)
    _require(_utc(row.observed_at) == data.observed_at_utc)
    return data


async def save(db: AsyncSession, data: GoogleInput) -> bool:
    """Serialize even the first write. Older observations never replace newer evidence."""
    data = GoogleInput.model_validate(data.model_dump(mode="json"))
    data.snapshot()
    values = dict(
        account_id=data.account_id,
        observed_at=data.observed_at_utc,
        closed_through=data.closed[-1].day,
        evidence=data.model_dump(mode="json"),
    )
    created = await db.scalar(
        insert(GoogleSpendCache)
        .values(id=1, **values)
        .on_conflict_do_nothing(index_elements=[GoogleSpendCache.id])
        .returning(GoogleSpendCache.id)
    )
    if created is not None:
        return True
    row = await db.scalar(
        select(GoogleSpendCache)
        .where(GoogleSpendCache.id == 1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    old = _input(row)
    if old == data:
        return False
    _require(old.account_id == data.account_id and old.observed_at_utc < data.observed_at_utc)
    _require(data.days[0].day <= old.days[0].day and data.days[-1].day >= old.days[-1].day)
    _require(data.closed[-1].day >= old.closed[-1].day)
    # Do not re-date the same two source artifacts or let changed numbers claim an
    # unchanged pair of originals. A corrected export carries its own evidence.
    _require((old.campaign_sha256, old.ad_sha256) != (data.campaign_sha256, data.ad_sha256))
    for key, value in values.items():
        setattr(row, key, value)
    await db.flush()
    return True


async def google_snapshot(db: AsyncSession) -> Snapshot:
    row = await db.get(GoogleSpendCache, 1)
    if row is None:
        return Snapshot("unconfigured")
    try:
        return _input(row).snapshot()
    except (ValueError, OverflowError):
        return Snapshot("invalid")


async def _search_cost(db, data, snapshot, cents):
    """Same original start-date cohort and suppression as the Search drillthrough.

    Only project timestamps and campaign metadata, without applications, bank
    evidence, private answers or any fee / credit / provider joins.
    """
    if snapshot.status != "ready" or not all(day.mapped for day in data.closed):
        return None
    period, _, _, grain = acquisition.periods(data.days[0].day, data.closed[-1].day, False)
    stmt = _staged_query(period, sqlite=db.get_bind().dialect.name == "sqlite")
    cols = stmt.selected_columns
    stmt = stmt.with_only_columns(
        cols.started, cols.source_kind, cols.tags, cols.sms_verified_at, cols.email_verified_at
    ).where(google_search_file(Intake.intake_state))
    daily = defaultdict(Counter)
    async for row in await db.stream(stmt):
        tags = intake_acquisition(
            SimpleNamespace(
                source_kind=row.source_kind,
                intake_state={
                    "experience_mode": "ultraflex_staged",
                    "signup_attribution": row.tags,
                },
            )
        )
        if tags["source"] != "google_search":
            continue
        key = acquisition._key("google_search", tags["utm_campaign"], tags["utm_content"], tags)
        counts = daily[_utc(row.started).astimezone(NY).date(), key]
        counts["starts"] += 1
        if _first(row.sms_verified_at, row.email_verified_at):
            counts["verified"] += 1
    acquisition._attach_delivery(daily, "ultraflex", snapshot, period, None)
    summary = acquisition._window("ultraflex", "google_search", period, grain, daily, True).totals
    if summary.spend_usd is None or Decimal(str(summary.spend_usd)) * 100 != cents:
        return None
    return SearchCost(
        spend_cents=cents,
        verified=summary.verified,
        cost_per_verified_usd=_cost(Decimal(cents) / 100, summary.verified)
        if summary.verified
        else None,
    )


async def read_google(db: AsyncSession, *, configured: bool) -> GoogleReport:
    row = await db.get(GoogleSpendCache, 1)
    if row is None:
        return GoogleReport(status="unconfigured")
    try:
        data = _input(row)
        snapshot = data.snapshot()
    except (ValueError, OverflowError):
        return GoogleReport(status="invalid")
    closed = data.closed
    search = _sum(d.search for d in closed)
    cost = None if configured else await _search_cost(db, data, snapshot, search.spend_cents)
    report = PublicReport(
        observed_at_utc=data.observed_at_utc,
        date_from=closed[0].day,
        date_to=closed[-1].day,
        days=[d.public() for d in closed],
        **_sum(closed).totals(),
        provisional=data.days[-1].public() if len(data.days) > len(closed) else None,
        search_delivery=search,
        pmax_delivery=_sum(d.pmax for d in closed),
        search=cost,
    )
    return GoogleReport(status="ready", report=report)
