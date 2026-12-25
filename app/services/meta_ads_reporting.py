"""Hourly Meta read and private reports. A Files request never contacts Meta."""

import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import and_, delete, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import SessionLocal
from app.models.meta_ads import MetaAdDelivery, MetaAdsSync
from app.schemas.meta_ads import CampaignCostReport
from app.services import file_overview, meta_ads_client, meta_ads_costs
from app.services.meta_ads_config import configuration

log = logging.getLogger(__name__)
_RETAIN_DAYS = 366
_BACKFILL_DAYS = 90
_RECENT_DAYS = 8


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def _claim(db: AsyncSession, account: str, now: datetime) -> int | None:
    """One worker per account. Release the DB transaction before the network read."""
    await db.execute(pg_insert(MetaAdsSync).values(account_id=account).on_conflict_do_nothing())
    stmt = (
        update(MetaAdsSync)
        .where(
            MetaAdsSync.account_id == account,
            or_(
                MetaAdsSync.last_attempt_at.is_(None),
                MetaAdsSync.last_attempt_at < now - timedelta(minutes=50),
            ),
        )
        .values(last_attempt_at=now)
        .returning(MetaAdsSync.coverage_to, MetaAdsSync.timezone)
    )
    row = (await db.execute(stmt)).first()
    if row is None:
        return None
    # Reconcile the longer window once each account day, including on first run.
    if row.timezone and row.coverage_to == now.astimezone(ZoneInfo(row.timezone)).date():
        return _RECENT_DAYS
    return _BACKFILL_DAYS


async def _publish(db: AsyncSession, state: MetaAdsSync, data: meta_ads_client.Delivery) -> None:
    """Replace a complete interval, including days whose delivery disappeared."""
    earliest = data.date_to - timedelta(days=_RETAIN_DAYS - 1)
    contiguous = (
        state.currency == data.currency
        and state.timezone == data.timezone
        and state.coverage_from is not None
        and state.coverage_to is not None
        and data.date_from <= state.coverage_to + timedelta(days=1)
        and state.coverage_to <= data.date_to
    )
    remove = delete(MetaAdDelivery).where(MetaAdDelivery.account_id == state.account_id)
    if contiguous:
        remove = remove.where(
            or_(MetaAdDelivery.day >= data.date_from, MetaAdDelivery.day < earliest)
        )
    await db.execute(remove)
    if data.rows:
        await db.execute(
            insert(MetaAdDelivery),
            [
                dict(
                    account_id=state.account_id,
                    day=r.day,
                    ad_id=r.ad_id,
                    spend=r.spend,
                    link_clicks=r.link_clicks,
                    outbound_clicks=r.outbound_clicks,
                )
                for r in data.rows
            ],
        )
    state.coverage_from = (
        max(earliest, min(state.coverage_from, data.date_from)) if contiguous else data.date_from
    )
    state.coverage_to = data.date_to
    state.currency = data.currency
    state.timezone = data.timezone
    state.error_code = None
    state.last_synced_at = state.last_attempt_at


async def refresh_meta_ads(*, now: datetime | None = None) -> None:
    """No request parameters from QC files or staff. Only sanitized failure codes persist."""
    settings = get_settings()
    if not settings.meta_ads_enabled:
        return
    try:
        configuration(settings)
    except ValueError:
        log.warning("Meta reporting configuration invalid")
        return
    now = now or datetime.now(UTC)
    account = settings.meta_ads_account_id
    async with SessionLocal.begin() as db:
        days = await _claim(db, account, now)
    if days is None:
        return
    try:
        delivery = await meta_ads_client.fetch_delivery(
            account_id=account,
            token=settings.meta_ads_access_token.get_secret_value(),
            version=settings.meta_ads_api_version,
            days=days,
            now=now,
        )
        failure = None
    except meta_ads_client.MetaAdsError as exc:
        failure = exc.code
    except Exception:
        # Never log a provider exception, request URL or response body.
        failure = "unavailable"

    async with SessionLocal.begin() as db:
        state = await db.get(MetaAdsSync, account, with_for_update=True)
        if state is None or _utc(state.last_attempt_at) != now:
            return
        if failure:
            state.error_code = failure
            log.warning("Meta reporting refresh failed (%s)", failure)
        else:
            await _publish(db, state, delivery)


async def report(
    db: AsyncSession,
    *,
    date_from: date,
    date_to: date,
    now: datetime | None = None,
) -> CampaignCostReport:
    if date_from > date_to or (date_to - date_from).days >= _RETAIN_DAYS:
        raise HTTPException(422, "Choose a date range of 1 to 366 days")
    result = CampaignCostReport(status="not_connected", date_from=date_from, date_to=date_to)
    settings = get_settings()
    if not settings.meta_ads_enabled:
        return result
    try:
        mappings = configuration(settings)
    except ValueError:
        result.status = "configuration_error"
        return result

    # One statement keeps the coverage metadata and ad rows on the same snapshot
    # even when an hourly refresh commits during a dashboard request.
    stmt = (
        select(MetaAdsSync, MetaAdDelivery)
        .outerjoin(
            MetaAdDelivery,
            and_(
                MetaAdDelivery.account_id == MetaAdsSync.account_id,
                MetaAdDelivery.day.between(date_from, date_to),
            ),
        )
        .where(MetaAdsSync.account_id == settings.meta_ads_account_id)
        .execution_options(populate_existing=True)
    )
    snapshot = (await db.execute(stmt)).all()
    result.status = "pending"
    if not snapshot:
        return result
    state = snapshot[0][0]
    if state.error_code:
        result.status = (
            state.error_code
            if state.error_code in {"authorization", "rate_limit"}
            else "unavailable"
        )
    if not state.last_synced_at:
        return result
    result.last_synced_at = _utc(state.last_synced_at)
    result.timezone, result.currency = state.timezone, state.currency
    result.coverage_from, result.coverage_to = state.coverage_from, state.coverage_to
    if date_from < state.coverage_from or date_to > state.coverage_to:
        if not state.error_code:
            result.status = "incomplete"
        return result
    if not state.error_code:
        age = (now or datetime.now(UTC)) - result.last_synced_at
        result.status = "stale" if age > timedelta(minutes=90) else "ready"

    deliveries = [row for _, row in snapshot if row is not None]
    period = file_overview.reporting_period(date_from, date_to, timezone=state.timezone)
    # Do not divide an earlier spend snapshot by leads that arrived after the pull.
    # The current stage of each included file can still mature over time.
    period.ends_before = min(period.ends_before, result.last_synced_at)
    spend = sum((row.spend for row in deliveries), Decimal(0))
    result.account_spend = float(spend)
    result.account_link_clicks = meta_ads_costs.click_total(r.link_clicks for r in deliveries)
    result.account_outbound_clicks = meta_ads_costs.click_total(
        r.outbound_clicks for r in deliveries
    )
    cpc = meta_ads_costs.cost(spend, result.account_link_clicks)
    result.account_cost_per_click = float(cpc) if cpc is not None else None
    result.rows, result.unmapped_spend, result.unmapped_ads = await meta_ads_costs.calculate(
        db,
        period=period,
        deliveries=deliveries,
        mappings=mappings,
    )
    return result
