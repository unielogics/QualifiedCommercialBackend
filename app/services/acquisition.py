"""Staff-only acquisition aggregates. One reporting clock and one product per request."""

from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Literal, NamedTuple
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.models.application_profile import ApplicationProfile as Profile
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.schemas.file_overview import FileOverviewPeriod
from app.services.application_funnel import (
    MIN_GROUP,
    FileMilestones,
    Source,
    _hide,
    _outcomes,
    _utc,
    ez_milestones,
    ultraflex_milestones,
)
from app.services.file_overview import reporting_period
from app.services.pilot_campaign_attribution import intake_acquisition
from app.services.ultraflex_offer import _cost, landing_counts
from app.services.ultraflex_offer_spend import DailySpend, complete_totals

Product = Literal["ultraflex", "ez_term", "playbook", "offer"]
Selection = Source | Literal["all"]
Grain = Literal["day", "week", "four_weeks"]

# Use the measured base of each product. Unsupported fields are null even on
# an empty day. An EZ start means first verified save, never a submission.
_MEASURES = {
    "ultraflex": ("starts", "verified", "bank", "owner_ids", "submitted", "reviewed", "funded"),
    "ez_term": ("starts", "verified", "submitted", "reviewed", "funded"),
    "playbook": ("signups", "converted", "submitted", "funded"),
    "offer": ("landing_visits", "apply_clicks", "starts", "submitted", "funded"),
}
_RATIOS = {"starts": "cost_per_start_usd", "submitted": "cost_per_submission_usd", "funded": "cost_per_funded_usd"}
_DAYS = {"day": 1, "week": 7, "four_weeks": 28}
_DAY = timedelta(days=1)


class Metrics(BaseModel):
    starts: int | None = None
    verified: int | None = None
    bank: int | None = None
    owner_ids: int | None = None
    submitted: int | None = None
    reviewed: int | None = None
    funded: int | None = None
    landing_visits: int | None = None
    apply_clicks: int | None = None
    signups: int | None = None
    converted: int | None = None
    spend_usd: float | None = None
    cost_per_start_usd: float | None = None
    cost_per_submission_usd: float | None = None
    cost_per_funded_usd: float | None = None
    hidden: list[str] = Field(default_factory=list)

    def suppress(self, key):
        for field in (key, _RATIOS.get(key)):
            if field and getattr(self, field) is not None:
                setattr(self, field, None)
                self.hidden.append(field)


class Point(BaseModel):
    date_from: date
    date_to: date
    metrics: Metrics


class Row(BaseModel):
    source: Source
    campaign: str | None = None
    content: str | None = None
    campaign_id: str | None = None
    adset_id: str | None = None
    ad_group_id: str | None = None
    ad_id: str | None = None
    metrics: Metrics


class Window(BaseModel):
    period: FileOverviewPeriod
    totals: Metrics
    series: list[Point]
    sources: list[Row]
    campaigns: list[Row]
    ads: list[Row]
    groups_hidden: bool


class AcquisitionReport(BaseModel):
    product: Product
    source: Selection
    minimum: int = MIN_GROUP
    grain: Grain
    generated_at: datetime
    current: Window
    previous: Window | None


def periods(date_from, date_to, compare, requested_grain=None):
    """Inclusive dates, not 24-hour increments. Honor both New York DST transitions."""
    try:
        current = reporting_period(date_from, date_to)
        days = (current.date_to - current.date_from).days + 1
        if days > 366:
            raise HTTPException(422, "Select at most 366 reporting days.")
        grain = "day" if days <= 31 else "week" if days <= 120 else "four_weeks"
        if requested_grain == "week" and 7 <= days <= 120:
            grain = "week"
        if requested_grain and requested_grain != grain:
            raise HTTPException(422, "Choose a chart interval supported by this range.")
        previous = None
        if compare:
            previous = reporting_period(current.date_from - days * _DAY, current.date_from - _DAY)
        combined = reporting_period((previous or current).date_from, current.date_to)
        # The landing join includes a short margin for receipt races.
        if combined.starts_at.year == 1 or combined.ends_before.year == 9999:
            raise OverflowError
        return current, previous, combined, grain
    except OverflowError:
        raise HTTPException(422, "Choose supported reporting dates.") from None


class _Key(NamedTuple):
    source: str
    campaign: str = ""
    content: str = ""
    campaign_id: str = ""
    adset_id: str = ""
    ad_group_id: str = ""
    ad_id: str = ""

    def creative(self):
        return _Key(*self[:3])

    def row(self, metrics):
        return Row(**{k: v or None for k, v in self._asdict().items()}, metrics=metrics)


def _key(source, campaign, content, metadata):
    return _Key(source, campaign or "", content or "",
                *(metadata.get(name) or "" for name in _Key._fields[3:]))


async def _playbook(db, period):
    state = Intake.intake_state
    blueprint = state["blueprint"]
    is_object = (func.json_type(state, "$.blueprint") if db.get_bind().dialect.name == "sqlite"
                 else func.jsonb_typeof(blueprint)) == "object"
    # This file retains its original identity after a type change. Extract only
    # relevant markers, never the blueprint's answers or the full intake.
    query = (select(Intake.created_at, Intake.source_kind, state["signup_attribution"].label("tags"),
                    blueprint["converted_at"].label("converted"),
                    state["client_application_submitted_at"].label("submitted"), _outcomes()[1])
             .select_from(Intake).outerjoin(Profile, Profile.intake_id == Intake.id)
             .where(Intake.created_at >= period.starts_at, Intake.created_at < period.ends_before, is_object))
    async for row in await db.stream(query):
        state = {"blueprint": {"converted_at": row.converted}, "signup_attribution": row.tags,
                 "client_application_submitted_at": row.submitted}
        acquisition = intake_acquisition(SimpleNamespace(source_kind=row.source_kind, intake_state=state))
        # Same receipt rule as intake_milestones, also for untagged files.
        yield FileMilestones(_utc(row.created_at), acquisition, {
            "converted": row.converted, "submitted": row.converted and row.submitted, "funded": row.funded,
        })


def _offer_key(cohort, metadata):
    source, _, campaign, content = cohort
    if source == "unattributed":
        return _Key("unknown")
    if source == "google":
        source = "google_search" if campaign == "ultraflex_search" else "google_pmax"
    return _key(source, campaign, content, metadata)


def _attach_spend(daily, observed, spend: DailySpend, period):
    """Require exact coverage of every day, including zero-visit days.

    Retain all placements until coverage is established. A filter cannot fix a
    pooled-versus-platform mismatch. Never allocate spend to ad identifiers.
    """
    selected = {(day, k): v for (day, k), v in spend.items() if period.date_from <= day <= period.date_to}
    covered = complete_totals(selected, period, observed)
    cohorts = {k for day, k in observed if period.date_from <= day <= period.date_to}
    cohorts.update(k for _, k in selected)
    # Keep the same creative coverage for totals and every plotted interval.
    # A day without visits still needs an explicit spend row, even at zero.
    for cohort in cohorts.difference(covered):
        key = _offer_key(cohort, {})
        for offset in range((period.date_to - period.date_from).days + 1):
            daily[period.date_from + _DAY * offset, key]["missing_spend"] = 1
    for (day, cohort), amount in selected.items():
        if cohort in covered:
            daily[day, _offer_key(cohort, {})]["spend"] += amount


async def _facts(db, product, current, previous, combined, spend):
    daily = defaultdict(Counter)
    if product == "offer":
        observed = set()
        for bucket, values in (await landing_counts(db, combined)).items():
            observed.add((bucket.day, bucket.cohort))
            key = _offer_key(bucket.cohort, dict(bucket.metadata))
            daily[bucket.day, key].update(
                landing_visits=values["landing_visits"], apply_clicks=values["apply_clicks"],
                starts=values["application_starts"], submitted=values["application_submissions"],
                funded=values["funding_confirmations"],
            )
        for period in (current, previous):
            if period:
                _attach_spend(daily, observed, spend, period)
    else:
        zone = ZoneInfo(combined.timezone)
        reader = {"ultraflex": ultraflex_milestones, "ez_term": ez_milestones, "playbook": _playbook}[product]
        async for event in reader(db, combined):
            tags = event.acquisition
            key = _key(tags["source"], tags.get("utm_campaign"), tags.get("utm_content"), tags)
            day = event.started.astimezone(zone).date()
            base, *markers = _MEASURES[product]
            daily[day, key][base] += 1
            daily[day, key].update(field for field in markers if event.reached[field])
    return daily


def _metrics(product, counter):
    keys = _MEASURES[product]
    size = counter[keys[0]]
    metrics = Metrics(**{key: counter[key] for key in keys})
    if "spend" in counter and not counter["missing_spend"]:
        amount = Decimal(counter["spend"])
        metrics.spend_usd = float(amount)
        for denominator, ratio in _RATIOS.items():
            setattr(metrics, ratio, _cost(amount, counter[denominator]))
    for key in keys:
        # More than one canonical file may be associated with a single landing.
        base = counter["starts"] if product == "offer" and key in ("submitted", "funded") else size
        nested = (key == "reviewed" and _hide(counter[key], counter["submitted"])) or (
            product == "playbook" and key == "submitted" and _hide(counter[key], counter["converted"])
        )
        if 0 < size < MIN_GROUP or _hide(counter[key], base) or nested:
            metrics.suppress(key)
    return metrics


def _protect(product, parent, children, *, independent=False):
    """Withhold a complementary cell if subtraction would undo suppression.

    Individual sources are independently selectable. Suppress their pooled
    total instead of masking a source that remains visible behind a filter.
    """
    for name in _MEASURES[product]:
        count = sum(name in row.hidden for row in children)
        # Two individually hidden cells can still sum to fewer than five.
        total = getattr(parent, name)
        residual = (total or 0) - sum(getattr(row, name) or 0 for row in children)
        exposed = count == 1 or 0 < residual < MIN_GROUP
        if independent:
            if exposed:
                parent.suppress(name)
        elif exposed or (not count and name in parent.hidden):
            sibling = next((row for row in children if getattr(row, name)), None)
            if sibling:
                sibling.suppress(name)


def _rollup(product, counters):
    combined = Counter()
    for counter in counters.values():
        combined.update(counter)
    total = _metrics(product, combined)
    children = {key: _metrics(product, counts) for key, counts in counters.items()}
    _protect(product, total, children.values(), independent=True)
    return total, children


def _window(product, source, period, grain, daily):
    base = _MEASURES[product][0]
    width = _DAYS[grain]
    bucket_count = (period.date_to - period.date_from).days // width + 1
    by_source = defaultdict(Counter)
    by_bucket = [defaultdict(Counter) for _ in range(bucket_count)]
    by_campaign = defaultdict(lambda: defaultdict(Counter))
    by_ad = defaultdict(lambda: defaultdict(Counter))
    for (day, key), counts in daily.items():
        if not period.date_from <= day <= period.date_to or source not in ("all", key.source):
            continue
        owner = _Key(key.source)
        by_source[owner].update(counts)
        by_bucket[(day - period.date_from).days // width][owner].update(counts)
        if key.campaign:
            by_campaign[owner][key.creative()].update(counts)
            # Keep missing IDs in the privacy partition. Dropping this slice
            # early could disclose a tiny group by subtraction.
            if counts[base]:
                by_ad[key.creative()][key].update(counts)

    totals, sources = _rollup(product, by_source)
    series = []
    for index, bucket in enumerate(by_bucket):
        day = period.date_from + _DAY * (index * width)
        summary, _ = _rollup(product, bucket)
        series.append(Point(date_from=day, date_to=min(period.date_to, day + (width - 1) * _DAY),
                            metrics=summary))
    _protect(product, totals, [p.metrics for p in series])
    campaigns, ads = {}, {}
    groups_hidden = False
    for owner, children in by_campaign.items():
        rows = {k: _metrics(product, v) for k, v in sorted(children.items())}
        _protect(product, sources[owner], rows.values())
        campaigns.update(rows)
    for creative, children in by_ad.items():
        rows = {k: _metrics(product, v) for k, v in sorted(children.items())}
        _protect(product, campaigns[creative], rows.values())
        for key, row in rows.items():
            if any(key[3:]):
                if base in campaigns[creative].hidden:
                    groups_hidden = True
                else:
                    ads[key] = row

    def visible(rows):
        nonlocal groups_hidden
        result = []
        for key, row in sorted(rows.items()):
            if base in row.hidden:
                groups_hidden = True
            elif getattr(row, base) or row.spend_usd is not None:
                result.append(key.row(row))
        return result

    return Window(period=period, totals=totals, series=series, sources=visible(sources),
                  campaigns=visible(campaigns), ads=visible(ads), groups_hidden=groups_hidden)


async def read_acquisition(db, product, source, current, previous, combined, grain, spend):
    # One bounded projection covers both windows. Later receipts remain on the
    # original file or landing date, so they can update an earlier cohort.
    daily = await _facts(db, product, current, previous, combined, spend)
    return AcquisitionReport(
        product=product, source=source, grain=grain, generated_at=datetime.now(UTC),
        current=_window(product, source, current, grain, daily),
        previous=_window(product, source, previous, grain, daily) if previous else None,
    )
