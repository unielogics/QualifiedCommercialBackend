"""Read-only Files metrics: all-dates open pipeline and creation-date overview."""
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import load_only, selectinload

from app.models.bucket import Bucket, BucketAIReview, BucketRequestedDocument
from app.models.payments import ActualFundingConfirmation
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.schemas.file_overview import (
    FileOverviewCampaign,
    FileOverviewCounts,
    FileOverviewEarnings,
    FileOverviewGoogleCampaign,
    FileOverviewGoogleSearchCampaign,
    FileOverviewMissing,
    FileOverviewPeriod,
    FileOverviewRead,
    FileOverviewRequests,
)
from app.services import file_economics_projection as projections
from app.services import (
    funding_requests,
    intake_lifecycle,
    locked_file_requests,
    pilot_campaign_attribution,
)
from app.services.bucket_requests import is_open_request
from app.services.deal_budget import money, number


def reporting_period(date_from=None, date_to=None, timezone="America/New_York", *, now=None):
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise HTTPException(422, "Choose a valid IANA reporting timezone") from None
    today = (now or datetime.now(UTC)).astimezone(zone).date()
    date_to = date_to or today
    date_from = date_from or date_to.replace(day=1)
    if date_from > date_to or date_to == date.max:
        raise HTTPException(422, "Reporting start must be on or before the inclusive end date")
    return FileOverviewPeriod(date_from=date_from, date_to=date_to, timezone=timezone,
        starts_at=datetime.combine(date_from, time.min, zone).astimezone(UTC),
        ends_before=datetime.combine(date_to + timedelta(days=1), time.min, zone).astimezone(UTC))


def lifecycle(intake, *, profile=None, funded=False):
    status = getattr(profile, "underwriting_status", None)
    state, reason = intake_lifecycle.intake_workspace_state(
        bucket_archived_at=intake.bucket.archived_at, intake_status=intake.status,
        outcome_status=intake.outcome_status, foreclosure_status=intake.foreclosure_rescue_status,
        underwriting_status=status)
    if state == "archived":
        return "archived"
    if funded:
        return "funded"
    if state == "closed":
        return "denied" if reason in {"denied", "disqualified", "declined"} else "closed"
    if status == "approved" or profile is None and intake.status == "approved":
        return "approved"
    return "active"


def requested_currency(intake, profile, corrected):
    """Native funding requests are USD; an explicit request currency overrides it.

    Fee budgets and imported financial statements are different amounts and
    cannot establish the currency of the client's funding request.
    """
    state = getattr(profile, "current_funding_request", None) if corrected else (intake.intake_state or {}).get("current_funding_request")
    if isinstance(state, dict) and "currency" in state:
        value = state["currency"]
        return value.strip().upper() if isinstance(value, str) and value.strip() else None
    return "USD"


async def load_cohort(db, *, period=None, q=None, variant_filter=None, partner_user_id=None,
        probability_status=None, opportunity_filter="all", acquisition_source=None, ad_id=None):
    # Resolve these shared predicates at call time, preserving the directory's
    # canonical lifecycle and search behavior without loading its UI row payload.
    import app.routers.dealer_ai_intake as core
    intake_columns = [Intake.id, Intake.bucket_id, Intake.variant, Intake.status, Intake.outcome_status,
        Intake.foreclosure_rescue_status, Intake.intake_state, Intake.requested_loan_amount, Intake.created_at]
    bucket_columns = [Bucket.id, Bucket.archived_at]
    review_options = []
    if probability_status and probability_status != "all":
        intake_columns += [Intake.loan_purpose, Intake.latest_review_id, Intake.result_snapshot]
        bucket_columns += [Bucket.bucket_type, Bucket.ai_context]
        review_options = [selectinload(Intake.latest_review).load_only(BucketAIReview.id, BucketAIReview.result, BucketAIReview.context_snapshot)]
    stmt = select(Intake, core._staff_file_funded_clause().label("funded")).join(Bucket, Intake.bucket_id == Bucket.id).options(
        load_only(*intake_columns), selectinload(Intake.bucket).load_only(*bucket_columns), *review_options).order_by(Intake.updated_at.desc(), Intake.id)
    if period is not None:
        stmt = stmt.where(Intake.created_at >= period.starts_at, Intake.created_at < period.ends_before)
    if partner_user_id is not None:
        stmt = stmt.where(Intake.broker_id == partner_user_id)
    if variant_filter and variant_filter != "all":
        variant = core.DEALER_VARIANT if variant_filter == "dealer" else core.FUNDING_VARIANT if variant_filter == "real_estate" else variant_filter
        stmt = stmt.where(Intake.variant == variant)
    if acquisition_source or ad_id:
        stmt = stmt.where(pilot_campaign_attribution.acquisition_filter(Intake, source=acquisition_source, ad_id=ad_id))
    if q and q.strip():
        stmt = stmt.where(core._intake_search_clause(q))
    rows = (await db.execute(stmt)).all()
    if probability_status and probability_status != "all":
        rows = [row for row in rows if str(core._lead_result(row[0]).get("probability_status") or "") == probability_status]
    summaries = {}
    if opportunity_filter != "all":
        from app.services.funding_opportunity_projection import (
            matches_filter,
            summaries_for_intakes,
        )
        summaries = await summaries_for_intakes(db, [row[0].id for row in rows])
        rows = [row for row in rows if matches_filter(summaries.get(row[0].id), opportunity_filter)]
    intakes = [row[0] for row in rows]
    owners = await projections.intake_owners(db, intakes)
    return rows, owners, summaries


async def drilldown_cohort(db, *, overview_status, **scope):
    """The exact status cohort used before the list's total and pagination."""
    rows, owners, summaries = await load_cohort(db, **scope)
    matched = [row for row, funded in rows
        if lifecycle(row, profile=owners.get(row.id), funded=funded) == overview_status]
    return matched, owners, summaries


async def read(db, *, period, q=None, variant_filter=None, partner_user_id=None,
        probability_status=None, opportunity_filter="all", acquisition_source=None, ad_id=None,
        include_campaigns=True):
    # One global cohort supplies the all-dates pipeline and the selected creation
    # period. Project each open file only once, using shared batch contexts.
    rows, owners, _summaries = await load_cohort(db, q=q, variant_filter=variant_filter,
        acquisition_source=acquisition_source, ad_id=ad_id,
        partner_user_id=partner_user_id, probability_status=probability_status, opportunity_filter=opportunity_filter)
    period_ids = {intake.id for intake, _ in rows if in_period(intake.created_at, period)}
    counts = Counter()
    request_sum, fee_sum, pipeline_fee_sum = Decimal(0), Decimal(0), Decimal(0)
    requests, earnings, pipeline_earnings = FileOverviewRequests(), FileOverviewEarnings(), FileOverviewEarnings()
    open_rows = []
    for intake, funded in rows:
        profile = owners.get(intake.id)
        group = lifecycle(intake, profile=profile, funded=funded)
        if intake.id in period_ids:
            counts[group] += 1
            corrected = funding_requests.current_for_profile(profile) if profile else None
            amount = corrected if corrected is not None else funding_requests.intake_requested_amount(intake)
            if amount is None:
                requests.unknown_count += 1
            elif requested_currency(intake, profile, corrected is not None) != "USD":
                requests.excluded_currency_count += 1
            else:
                request_sum += amount
                requests.known_count += 1
        if group not in {"active", "approved"}:
            continue
        open_rows.append(intake)
    open_profiles = {owners[row.id].id: owners[row.id] for row in open_rows if row.id in owners}
    contexts = await projections.bulk_contexts(db, open_profiles.values()) if open_profiles else {}
    keys = {item.get("program_key") or item.get("key") for row in open_rows if row.id not in owners
        for item in funding_requests.requested_programs(row)} - {None}
    policies = await projections._policies(db, keys) if keys else {}
    for intake in open_rows:
        profile = owners.get(intake.id)
        keys = [item.get("program_key") or item.get("key") for item in funding_requests.requested_programs(intake)]
        display = projections.project(profile, contexts[profile.id] if profile else projections.Context(program_keys=keys, policies=policies),
            identity=intake.id, program_keys=keys, requested_amount=funding_requests.intake_requested_amount(intake), requested_source="intake_request")
        fees = display["projected_fee_economics"]
        pipeline_fee_sum += include_earnings(pipeline_earnings, fees)
        if intake.id in period_ids:
            fee_sum += include_earnings(earnings, fees)
    requests.total_amount = money(request_sum)
    requests.average_amount = money(request_sum / requests.known_count) if requests.known_count else None
    for summary, subtotal in ((earnings, fee_sum), (pipeline_earnings, pipeline_fee_sum)):
        summary.known_subtotal = money(subtotal)
        summary.total_amount = None if summary.unknown_count or summary.excluded_currency_count else money(subtotal)
    open_bucket_ids = [row.bucket_id for row in open_rows if row.id in period_ids]
    missing = await missing_items(db, open_bucket_ids)
    paid_campaigns, google_campaigns, search_campaigns = [], [], []
    if include_campaigns:
        paid_campaigns, google_campaigns, search_campaigns = await campaign_overview(
            db, [intake for intake, _ in rows if intake.id in period_ids], owners
        )
    return FileOverviewRead(period=period, files=FileOverviewCounts(total=len(period_ids), **counts),
        requested_loan=requests, potential_earnings=earnings, pipeline_earnings=pipeline_earnings,
        paid_campaigns=paid_campaigns, google_campaigns=google_campaigns,
        google_search_campaigns=search_campaigns,
        missing_items=FileOverviewMissing(total=sum(missing.get(bucket_id, 0) for bucket_id in open_bucket_ids),
            files_with_missing=sum(bool(missing.get(bucket_id)) for bucket_id in open_bucket_ids), open_file_count=len(open_bucket_ids)))



async def campaign_overview(db, intakes, owners):
    """Tag-labelled cohort counts, using original intake identity, not contact
    matching. Only explicit current funding-confirmation records count as funding.
    No events are sent to an ad network."""
    tagged = [(row, pilot_campaign_attribution.intake_pilot_tags(row.intake_state)) for row in intakes]
    # These legacy arrays have strict, deployed creative allowlists. Report
    # new Spanish creatives through the privacy-masked acquisition API only.
    tagged = [
        (row, labels) for row, labels in tagged
        if labels and labels["utm_content"] != "core_es" and labels["utm_campaign"] != "ultraflex_es"
    ]
    profile_ids = {owners[row.id].id for row, _ in tagged if row.id in owners}
    funded_profiles = set()
    if profile_ids:
        funded_profiles = set((await db.execute(
            select(ActualFundingConfirmation.application_profile_id)
            .where(ActualFundingConfirmation.application_profile_id.in_(profile_ids),
                   ActualFundingConfirmation.superseded_at.is_(None),
                   ActualFundingConfirmation.actual_funded_amount > 0)
        )).scalars().all())
    counts = {}
    seen = set()
    for row, labels in tagged:
        if row.id in seen:
            continue
        seen.add(row.id)
        key = labels["utm_source"], labels["utm_medium"], labels["utm_campaign"], labels["utm_content"]
        campaign = counts.setdefault(key, Counter())
        if labels["utm_source"] == "google":
            campaign["tagged_files"] += 1
        campaign.update(pilot_campaign_attribution.intake_milestones(row.intake_state, labels))
        profile = owners.get(row.id)
        if profile and profile.id in funded_profiles:
            campaign["funding_confirmations"] += 1
    meta, pmax, search = [], [], []
    for (source, medium, campaign, content), totals in sorted(counts.items()):
        fields = dict(source=source, medium=medium, campaign=campaign, content=content, **totals)
        if source == "meta":
            meta.append(FileOverviewCampaign(**fields))
        elif campaign == "ultraflex_search":
            search.append(FileOverviewGoogleSearchCampaign(**fields))
        else:
            pmax.append(FileOverviewGoogleCampaign(**fields))
    return meta, pmax, search


def in_period(created_at, period):
    # Database timestamps are UTC. SQLite test/session reloads may omit tzinfo.
    stamp = created_at.replace(tzinfo=UTC) if created_at.tzinfo is None else created_at
    return period.starts_at <= stamp < period.ends_before


def include_earnings(summary, fees):
    summary.open_file_count += 1
    if fees["currency"] != "USD":
        summary.excluded_currency_count += 1
    elif not fees["complete"] or number(fees["total_amount"]) is None:
        summary.unknown_count += 1
    else:
        summary.known_count += 1
        return number(fees["total_amount"])
    return Decimal(0)


async def missing_items(db, bucket_ids):
    """Unresolved collection rows, not upload units or unverified underwriting evidence."""
    if not bucket_ids:
        return Counter()
    documents = (await db.execute(select(BucketRequestedDocument).where(
        BucketRequestedDocument.bucket_id.in_(set(bucket_ids)), BucketRequestedDocument.required.is_(True)))).scalars().all()
    documents = await locked_file_requests.current_public_request_documents(db, documents)
    return Counter(doc.bucket_id for doc in documents if is_open_request(doc))
