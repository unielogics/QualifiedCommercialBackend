"""Read-only costs for the account's unfiltered, tagged QC file-creation cohort."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, date
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.schemas.file_overview import FileOverviewCampaign, FileOverviewPeriod
from app.schemas.meta_ads import CampaignCostRow
from app.services import file_economics_projection, file_overview, pilot_campaign_attribution

type Creative = tuple[str, str]

# Owner lookups expand each intake ID twice. Bound both SQL bind counts and response memory.
_BATCH_SIZE = 2_000
_CENT = Decimal("0.01")


def cost(spend: Decimal | None, count: int | None) -> Decimal | None:
    if spend is None or not count:
        return None
    value = spend / count
    # Preserve positive fractions of a cent so the UI can distinguish them from actual zero.
    return value if value < _CENT else value.quantize(_CENT, rounding=ROUND_HALF_UP)


def click_total(values: Iterable[int | None]) -> int | None:
    total = 0
    for value in values:
        if value is None:
            return None
        total += value
    return total


async def calculate(
    db: AsyncSession, *, period: FileOverviewPeriod, deliveries, mappings
) -> tuple[list[CampaignCostRow], float, int]:
    """Pool ad delivery by creative before joining to files, never by contact or ad ID.

    The caller supplies one account, currency and timezone, one delivery per ad/day
    and verified, non-overlapping mapping windows with inclusive end dates.
    """
    windows = defaultdict(list)
    for mapping in mappings:
        windows[mapping.ad_id].append(mapping)

    by_creative = defaultdict(list)
    unmapped_spend = Decimal(0)
    unmapped_ids = set()
    for delivery in deliveries:
        if not period.date_from <= delivery.day <= period.date_to:
            continue
        for window in windows.get(delivery.ad_id, ()):
            if window.date_from <= delivery.day and (
                window.date_to is None or delivery.day <= window.date_to
            ):
                by_creative[window.campaign, window.content].append(delivery)
                break
        else:
            unmapped_spend += delivery.spend
            unmapped_ids.add(delivery.ad_id)

    # One row per intake. No directory filters, all-dates pipeline or financial projections.
    source = Intake.intake_state["signup_attribution"]
    stmt = select(Intake.id, Intake.bucket_id, Intake.created_at, Intake.intake_state).where(
        Intake.created_at >= period.starts_at,
        Intake.created_at < period.ends_before,
        source["utm_source"].as_string() == "meta",
        source["utm_medium"].as_string() == "paid_social",
    )
    zone = ZoneInfo(period.timezone)
    leads: Counter[Creative] = Counter()
    lead_days: dict[Creative, set[date]] = defaultdict(set)
    milestones: dict[Creative, FileOverviewCampaign] = {}
    stream = await db.stream(stmt.execution_options(yield_per=_BATCH_SIZE))
    try:
        async for batch in stream.partitions(_BATCH_SIZE):
            tagged = []
            for intake in batch:
                tags = pilot_campaign_attribution.intake_pilot_tags(intake.intake_state)
                if not tags:
                    continue
                key = tags["utm_campaign"], tags["utm_content"]
                stamp = intake.created_at
                if stamp.tzinfo is None:  # SQLite reloads UTC timestamps without tzinfo.
                    stamp = stamp.replace(tzinfo=UTC)
                lead_days[key].add(stamp.astimezone(zone).date())
                leads[key] += 1
                tagged.append(intake)

            owners = await file_economics_projection.intake_owners(db, tagged)
            for item in await file_overview.campaign_overview(db, tagged, owners):
                key = item.campaign, item.content
                if key not in milestones:
                    milestones[key] = item
                    continue
                total = milestones[key]
                total.playbook_signups += item.playbook_signups
                total.playbook_converted += item.playbook_converted
                total.application_starts += item.application_starts
                total.application_submissions += item.application_submissions
                total.funding_confirmations += item.funding_confirmations
    finally:
        await stream.close()

    rows = []
    for key in sorted(by_creative.keys() | leads.keys()):
        campaign, content = key
        ads = by_creative.get(key, [])
        outcomes = milestones.get(key) or FileOverviewCampaign(campaign=campaign, content=content)
        spend = sum((row.spend for row in ads), Decimal(0)) if ads else None
        link_clicks = click_total(row.link_clicks for row in ads) if ads else None
        outbound = click_total(row.outbound_clicks for row in ads) if ads else None
        # Retain known delivery and CPC. Never divide partial spend by a full QC cohort.
        matched = bool(ads) and lead_days[key].issubset({row.day for row in ads})
        cohort_spend = spend if matched else None
        rows.append(
            CampaignCostRow(
                campaign=campaign,
                content=content,
                ad_ids=sorted({row.ad_id for row in ads}),
                spend=spend,
                link_clicks=link_clicks,
                outbound_clicks=outbound,
                cost_per_click=cost(spend, link_clicks),
                website_leads=leads[key],
                cost_per_lead=cost(cohort_spend, leads[key]),
                playbook_signups=outcomes.playbook_signups,
                application_starts=outcomes.application_starts,
                application_submissions=outcomes.application_submissions,
                funding_confirmations=outcomes.funding_confirmations,
                cost_per_submission=cost(cohort_spend, outcomes.application_submissions),
                cost_per_funded=cost(cohort_spend, outcomes.funding_confirmations),
                cohort_matched=matched,
            )
        )
    return rows, float(unmapped_spend), len(unmapped_ids)
