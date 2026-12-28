"""QC-only landing cohorts, independent of the existing file-creation reports."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import batched
from typing import Literal
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from pydantic import BaseModel, computed_field
from sqlalchemy import String, and_, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile
from app.models.payments import ActualFundingConfirmation
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.schemas.file_overview import FileOverviewPeriod
from app.services.pilot_campaign_attribution import safe_ad_metadata
from app.services.ultraflex_offer_labels import FIELDS, PLACEMENTS, offer_labels
from app.services.ultraflex_offer_spend import Cohort, DailySpend, complete_totals

VISIT = "ultraflex.offer_visit"
APPLY_CLICK = "ultraflex.offer_apply_click"
WINDOW = timedelta(minutes=30)
RACE = timedelta(minutes=5)
DIRECT = ("unattributed", "", "", "")


class OfferRow(BaseModel):
    source: Literal["meta", "facebook", "instagram", "google", "unattributed"]
    medium: str
    campaign: str
    content: str
    landing_visits: int
    apply_clicks: int
    application_starts: int
    application_submissions: int
    bank_prequalified_submissions: int | None
    funding_confirmations: int
    spend_usd: float | None
    cost_per_application_start_usd: float | None
    cost_per_submission_usd: float | None
    cost_per_bank_prequalified_submission_usd: float | None
    cost_per_funded_usd: float | None

    @computed_field(
        json_schema_extra={"deprecated": True},
        description="Legacy wire alias of cost_per_application_start_usd. No qualification implied.",
    )
    @property
    def cost_per_lead_usd(self) -> float | None:
        return self.cost_per_application_start_usd


class OfferReport(BaseModel):
    period: FileOverviewPeriod
    rows: list[OfferRow]


async def record_visit(db: AsyncSession, key: UUID, locale: str, tags: dict[str, str]) -> None:
    # The existing activity primary key makes concurrent POSTs idempotent. Never
    # update the first labels, language or receipt time on retries or refresh.
    await db.execute(
        insert(Activity.__table__)
        .values(
            id=key,
            kind=VISIT,
            actor_label="ultraflex_public",
            summary="Viewed the public UltraFlex offer",
            request_id=None,
            payload={"locale": locale, "labels": tags},
        )
        .on_conflict_do_nothing(index_elements=[Activity.id])
    )


def _click_key(visit: UUID) -> UUID:
    # One distinct primary key per visit, even if both CTAs are used. This
    # also lets us find clicks without storing the nonce or a payload.
    return uuid5(visit, APPLY_CLICK)


async def record_apply_click(db: AsyncSession, visit: UUID) -> None:
    # A navigation can deliver the click before the visit POST finishes.
    # Never create/update a visit, file or attribution from this request.
    await db.execute(
        insert(Activity.__table__)
        .values(
            id=_click_key(visit),
            kind=APPLY_CLICK,
            actor_label="ultraflex_public",
            summary="Clicked Apply now on the public UltraFlex offer",
            request_id=None,
        )
        .on_conflict_do_nothing(index_elements=[Activity.id])
    )


def _cohort(tags: object) -> Cohort | None:
    if tags == {}:
        return DIRECT
    if not isinstance(tags, dict) or offer_labels(tags) != tags:
        return None
    return tags["utm_source"], tags["utm_medium"], tags["utm_campaign"], tags["utm_content"]


def _matches(key: Cohort, stored: dict, landing: dict) -> bool:
    # The private placement is preserved in addition to the aggregate label
    # used by existing staff views. Never infer a platform from a referrer.
    tags = {name: stored[name] for name in FIELDS if name in stored}
    if "offer_source" in stored:
        if tags.get("utm_source") != "meta" or stored["offer_source"] not in PLACEMENTS:
            return False
        tags["utm_source"] = stored["offer_source"]
    # The public ad identifiers are hints only. They never establish a link
    # without a matching receipt or alter the historical four-field grouping.
    return _cohort(tags) == key and stored.get("ad_metadata", {}) == safe_ad_metadata(
        landing, key[0]
    )


def _query(period: FileOverviewPeriod, *, sqlite: bool = False):
    # Read only receipts, initial attribution and server-owned stage markers.
    # Only a profile explicitly owned by this original file can fund it.
    state = Intake.intake_state
    signup = state["signup_attribution"]
    staged = state["experience_mode"].as_string() == "ultraflex_staged"
    application = state["ultraflex_application"]
    # The staged submit handler runs the bank screen again before writing
    # this state. Read only a tri-state marker, never the financial evidence.
    # A later release from a manual queue must not rewrite the original stage.
    # Compare JSON literals directly. PostgreSQL can coerce strings such as
    # "false" and numbers to booleans, or abort a whole report on bad text.
    # SQLite's JSON extraction collapses false and 0, so read its type name.
    manual = (
        func.json_type(state, "$.ultraflex_application.manual_review")
        if sqlite
        else cast(application["manual_review"], String)
    )
    outcome = application["bank_outcome"].as_string()
    status = application["evidence"]["assessment"]["status"].as_string()
    prequalified = case(
        (or_(manual == "true", application["release"]["at"].as_string().is_not(None)), False),
        (
            and_(staged, manual == "false", outcome == "prequalified", status == "pass"),
            True,
        ),
        else_=None,
    )
    # The legacy route creates no file before receipt. Its one canonical
    # receipt is the first provable start and also the submission.
    legacy = and_(
        state["experience_mode"].as_string().is_(None),
        state["source"].as_string() == "small_business_loans",
        state["small_business_request_hash"].as_string() != "",
    )
    funded = (
        select(ActualFundingConfirmation.id)
        .select_from(ApplicationProfile)
        .join(
            ActualFundingConfirmation,
            ActualFundingConfirmation.application_profile_id == ApplicationProfile.id,
        )
        .where(
            ApplicationProfile.intake_id == Intake.id,
            ActualFundingConfirmation.superseded_at.is_(None),
            ActualFundingConfirmation.actual_funded_amount > 0,
        )
        .correlate(Intake)
        .exists()
    )
    return (
        select(
            Activity.id.label("visit"),
            Activity.occurred_at.label("landed"),
            Activity.payload.label("receipt"),
            Intake.id.label("file"),
            Intake.created_at.label("started"),
            signup.label("attribution"),
            legacy.label("legacy_receipt"),
            application["submitted_at"].as_string().label("submitted"),
            prequalified.label("bank_prequalified"),
            funded.label("funded"),
        )
        .select_from(Activity)
        .outerjoin(
            Intake,
            and_(
                signup["offer_visit_ref"].as_string()
                == func.replace(cast(Activity.id, String), "-", ""),
                Intake.created_at >= period.starts_at - RACE,
                Intake.created_at < period.ends_before + WINDOW,
                or_(staged, legacy),
                state["blueprint"].as_string().is_(None),
            ),
        )
        .where(
            Activity.kind == VISIT,
            Activity.occurred_at >= period.starts_at,
            Activity.occurred_at < period.ends_before,
        )
    )


def _cost(total: Decimal | None, count: int) -> float | None:
    if total is None or count == 0:
        return None
    return float((total / count).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class Landing:
    day: date
    cohort: Cohort
    metadata: tuple[tuple[str, str], ...]


async def landing_counts(db: AsyncSession, period: FileOverviewPeriod, *, funded_files=None) -> dict[Landing, Counter]:
    """Visit-date facts shared with the cockpit. Identifiers stay exact strings."""
    zone = ZoneInfo(period.timezone)
    counts = defaultdict(Counter)
    landings = {}
    files = set()
    query = _query(period, sqlite=db.get_bind().dialect.name == "sqlite")
    data = await db.stream(query.execution_options(yield_per=500))
    async for row in data:
        key = _cohort(row.receipt.get("labels")) if isinstance(row.receipt, dict) else None
        if key is None:
            continue
        landed = row.landed.replace(tzinfo=row.landed.tzinfo or UTC)
        click_key = _click_key(row.visit)
        if click_key not in landings:
            metadata = safe_ad_metadata(row.receipt["labels"], key[0])
            bucket = Landing(landed.astimezone(zone).date(), key, tuple(metadata.items()))
            landings[click_key] = bucket, landed
            counts[bucket]["landing_visits"] += 1
        bucket = landings[click_key][0]
        if not row.file or row.file in files or not isinstance(row.attribution, dict):
            continue
        elapsed = row.started.replace(tzinfo=row.started.tzinfo or UTC) - landed
        if not (-RACE <= elapsed < WINDOW) or not _matches(
            key, row.attribution, row.receipt["labels"]
        ):
            continue
        files.add(row.file)
        if funded_files is not None and row.funded:
            funded_files[row.file] = bucket
        counts[bucket]["application_starts"] += 1
        if row.legacy_receipt or row.submitted:
            counts[bucket]["application_submissions"] += 1
            if row.legacy_receipt or row.bank_prequalified is None:
                counts[bucket]["missing_bank_stage"] += 1
            elif row.bank_prequalified:
                counts[bucket]["bank_prequalified_submissions"] += 1
        counts[bucket]["funding_confirmations"] += int(row.funded)

    # Look up only the selected visits' click keys. No join to an application
    # is required and multiple files from the same visit cannot multiply clicks.
    for batch in batched(landings, 500):
        clicks = await db.execute(
            select(Activity.id, Activity.occurred_at).where(
                Activity.kind == APPLY_CLICK, Activity.id.in_(batch)
            )
        )
        for click_key, clicked in clicks:
            bucket, landed = landings[click_key]
            elapsed = clicked.replace(tzinfo=clicked.tzinfo or UTC) - landed
            if -RACE <= elapsed < WINDOW:
                counts[bucket]["apply_clicks"] += 1
    return counts


async def read_report(
    db: AsyncSession, period: FileOverviewPeriod, spend: DailySpend
) -> OfferReport:
    counts = defaultdict(Counter)
    observed = set()
    for bucket, values in (await landing_counts(db, period)).items():
        observed.add((bucket.day, bucket.cohort))
        counts[bucket.cohort].update(values)

    costs = complete_totals(spend, period, observed)
    rows = []
    for key in sorted(counts.keys() | costs.keys()):
        source, medium, campaign, content = key
        metric = counts[key]
        total = costs.get(key)
        prequalified = (
            None if metric["missing_bank_stage"] else metric["bank_prequalified_submissions"]
        )
        rows.append(
            OfferRow(
                source=source,
                medium=medium,
                campaign=campaign,
                content=content,
                landing_visits=metric["landing_visits"],
                apply_clicks=metric["apply_clicks"],
                application_starts=metric["application_starts"],
                application_submissions=metric["application_submissions"],
                bank_prequalified_submissions=prequalified,
                funding_confirmations=metric["funding_confirmations"],
                spend_usd=float(total) if total is not None else None,
                cost_per_application_start_usd=_cost(total, metric["application_starts"]),
                cost_per_submission_usd=_cost(total, metric["application_submissions"]),
                cost_per_bank_prequalified_submission_usd=_cost(total, prequalified or 0),
                cost_per_funded_usd=_cost(total, metric["funding_confirmations"]),
            )
        )
    return OfferReport(period=period, rows=rows)
