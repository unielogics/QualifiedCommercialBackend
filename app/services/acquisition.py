"""Staff-only acquisition aggregates. One reporting clock and one product per request."""

from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import batched
from types import SimpleNamespace
from typing import Literal, NamedTuple
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.models.application_profile import ApplicationProfile as Profile
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.schemas.file_overview import FileOverviewPeriod
from app.services.acquisition_spend import Snapshot, match_snapshot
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
from app.services.financial_reporting import profile_financials
from app.services.pilot_campaign_attribution import _PLACEMENTS, intake_acquisition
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


class FinancialMetrics(Metrics):
    impressions: int | None
    ad_clicks: int | None
    cpc_usd: float | None
    funded_volume_usd: float | None
    earned_fees_usd: float | None
    collected_fees_usd: float | None
    collected_roas: float | None

    def suppress(self, key):
        super().suppress(key)
        if key == "collected_fees_usd":
            super().suppress("collected_roas")
        if key == "funded":
            for name in (*_LEDGER, "collected_roas"):
                super().suppress(name)


_LEDGER = {
    "funded_volume_usd": "principal_cents",
    "earned_fees_usd": "earned_cents",
    "collected_fees_usd": "collected_cents",
}
_EXTRA = FinancialMetrics.model_fields.keys() - Metrics.model_fields.keys()


class Point(BaseModel):
    date_from: date
    date_to: date
    metrics: FinancialMetrics | Metrics


class Row(BaseModel):
    source: Source
    campaign: str | None = None
    content: str | None = None
    campaign_id: str | None = None
    adset_id: str | None = None
    ad_group_id: str | None = None
    ad_id: str | None = None
    metrics: FinancialMetrics | Metrics


class Window(BaseModel):
    period: FileOverviewPeriod
    totals: FinancialMetrics | Metrics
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


class DeliveryInfo(BaseModel):
    origin: Literal["reviewed_snapshot", "legacy_offer", "invalid", "unconfigured", "not_applicable"]
    source_as_of: dict[Source, datetime]


class FinancialAcquisition(AcquisitionReport):
    delivery: DeliveryInfo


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
    query = (select(Profile.id.label("profile_id"), Intake.created_at, Intake.source_kind, state["signup_attribution"].label("tags"),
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
        }, profile_id=row.profile_id)


def _offer_key(cohort, metadata, *, split=False):
    source, _, campaign, content = cohort
    if source == "unattributed":
        return _Key("unknown")
    if source == "google":
        source = "google_search" if campaign == "ultraflex_search" else "google_pmax"
    if split and source == "meta":
        source = _PLACEMENTS.get(metadata.get("site_source"), source)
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


async def _attach_outcomes(db, daily, assignments, as_of):
    # Each confirmed profile contributes to just one original cohort. In case
    # of competing attributions, never choose a winner or duplicate receipts.
    outcomes = await profile_financials(db, assignments, as_of=as_of)
    for profile_id, result in outcomes.items():
        slot = assignments[profile_id]
        if slot is None or not result.funded:
            continue
        counter = daily[slot]
        for field, attr in _LEDGER.items():
            value = getattr(result, attr)
            if value is not None:
                counter[field] += value
                counter[field + "_observed"] += 1
                counter[field + "_positive"] += int(value > 0)


def _attach_delivery(daily, product, snapshot, current, previous):
    # Match *before* filtering and before a delivery-only row is introduced.
    observed = list(daily)
    for day, key in observed:
        if not key.campaign:
            daily[day, key]["unmatched"] = 1
    for period in (current, previous):
        if not period:
            continue
        matches = match_snapshot(snapshot, product, period, observed)
        for (day, placement), delivery in matches.items():
            counter = daily[day, _Key(*placement)]
            if delivery.spend is None:
                counter["missing_spend"] = 1
            else:
                counter.update(spend=delivery.spend, impressions=delivery.impressions, ad_clicks=delivery.clicks)


async def _facts(db, product, current, previous, combined, spend, snapshot, as_of):
    daily = defaultdict(Counter)
    assignments = {}

    def assign(profile_id, slot):
        if profile_id is not None:
            assignments[profile_id] = None if profile_id in assignments else slot

    if product == "offer":
        observed = set()
        split = snapshot is not None and snapshot.status == "ready"
        funded_files = {} if snapshot is not None else None
        for bucket, values in (await landing_counts(db, combined, funded_files=funded_files)).items():
            observed.add((bucket.day, bucket.cohort))
            key = _offer_key(bucket.cohort, dict(bucket.metadata), split=split)
            daily[bucket.day, key].update(
                landing_visits=values["landing_visits"], apply_clicks=values["apply_clicks"],
                starts=values["application_starts"], submitted=values["application_submissions"],
                funded=values["funding_confirmations"],
            )
        if funded_files:
            for ids in batched(funded_files, 500):
                stmt = select(Profile.id, Profile.intake_id).where(Profile.intake_id.in_(ids))
                for profile_id, file_id in await db.execute(stmt):
                    landing = funded_files[file_id]
                    key = _offer_key(landing.cohort, dict(landing.metadata), split=split)
                    assign(profile_id, (landing.day, key))
        if snapshot is None or spend:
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
            if snapshot is not None and event.reached["funded"]:
                assign(event.profile_id, (day, key))
    if snapshot is not None:
        await _attach_outcomes(db, daily, assignments, as_of)
        if snapshot.status == "ready":
            _attach_delivery(daily, product, snapshot, current, previous)
    return daily


def _financials(metrics, counter):
    funded = counter["funded"]
    for field in _LEDGER:
        if not funded or counter[field + "_observed"] != funded:
            continue
        # Neither disclose a small number of payments nor its complement.
        if _hide(counter[field + "_positive"], funded):
            metrics.hidden.append(field)
            if field == "collected_fees_usd":
                metrics.hidden.append("collected_roas")
        else:
            setattr(metrics, field, counter[field] / 100)
    if metrics.spend_usd is not None and "ad_clicks" in counter:
        metrics.ad_clicks = counter["ad_clicks"]
        metrics.impressions = counter["impressions"]
        metrics.cpc_usd = _cost(counter["spend"], metrics.ad_clicks)
    if metrics.spend_usd and metrics.collected_fees_usd is not None and not counter["unmatched"]:
        metrics.collected_roas = _cost(Decimal(counter["collected_fees_usd"]), counter["spend"] * 100)


def _metrics(product, counter, financials=False):
    keys = _MEASURES[product]
    size = counter[keys[0]]
    values = {key: counter[key] for key in keys}
    metrics = FinancialMetrics(**values, **dict.fromkeys(_EXTRA)) if financials else Metrics(**values)
    if "spend" in counter and not counter["missing_spend"]:
        amount = Decimal(counter["spend"])
        metrics.spend_usd = float(amount)
        for denominator, ratio in _RATIOS.items():
            if not counter["unmatched"]:
                setattr(metrics, ratio, _cost(amount, counter[denominator]))
    if financials:
        _financials(metrics, counter)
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
    if isinstance(parent, FinancialMetrics):
        for name in _LEDGER:
            masked = any(name in child.hidden for child in children)
            if independent and masked:
                parent.suppress(name)
            elif not independent and (masked or name in parent.hidden):
                # Remove a positive sibling so neither a hidden payment nor
                # its complement can be inferred from the visible dollars.
                sibling = next((row for row in children if getattr(row, name)), None)
                if sibling:
                    sibling.suppress(name)


def _rollup(product, counters, financials):
    combined = Counter()
    for counter in counters.values():
        combined.update(counter)
    total = _metrics(product, combined, financials)
    children = {key: _metrics(product, counts, financials) for key, counts in counters.items()}
    _protect(product, total, children.values(), independent=True)
    return total, children


def _window(product, source, period, grain, daily, financials=False):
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
            if counts[base] or ("ad_clicks" in counts and any(key[3:])):
                by_ad[key.creative()][key].update(counts)

    totals, sources = _rollup(product, by_source, financials)
    series = []
    for index, bucket in enumerate(by_bucket):
        day = period.date_from + _DAY * (index * width)
        summary, _ = _rollup(product, bucket, financials)
        series.append(Point(date_from=day, date_to=min(period.date_to, day + (width - 1) * _DAY),
                            metrics=summary))
    _protect(product, totals, [p.metrics for p in series])
    campaigns, ads = {}, {}
    groups_hidden = False
    for owner, children in by_campaign.items():
        rows = {k: _metrics(product, v, financials) for k, v in sorted(children.items())}
        _protect(product, sources[owner], rows.values())
        campaigns.update(rows)
    for creative, children in by_ad.items():
        rows = {k: _metrics(product, v, financials) for k, v in sorted(children.items())}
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


async def read_acquisition(db, product, source, current, previous, combined, grain, spend,
                           snapshot: Snapshot | None = None):
    # One bounded projection covers both windows. Later receipts remain on the
    # original file or landing date, so they can update an earlier cohort.
    as_of = datetime.now(UTC)
    if snapshot is not None and spend:
        # The old offer export predates the as-of field. The upgraded view
        # can only consider finished days, even with that fallback.
        today = as_of.astimezone(ZoneInfo(combined.timezone)).date()
        spend = {slot: value for slot, value in spend.items() if slot[0] < today}
    daily = await _facts(db, product, current, previous, combined, spend, snapshot, as_of)
    enabled = snapshot is not None
    values = dict(
        product=product, source=source, grain=grain, generated_at=as_of,
        current=_window(product, source, current, grain, daily, enabled),
        previous=_window(product, source, previous, grain, daily, enabled) if previous else None,
    )
    if snapshot is None:
        return AcquisitionReport(**values)
    origin = "reviewed_snapshot" if snapshot.status == "ready" else snapshot.status
    if product == "ez_term":
        origin = "not_applicable"
    elif spend:
        origin = "legacy_offer"
    return FinancialAcquisition(**values, delivery=DeliveryInfo(origin=origin, source_as_of=snapshot.source_as_of))
