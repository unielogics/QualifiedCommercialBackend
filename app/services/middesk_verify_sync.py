"""Read existing production reports. The only trigger shared with ordering is a durable due date."""

import asyncio
import hashlib
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.application_profile import ApplicationProfile
from app.models.middesk_verify import MiddeskVerifyEvent, MiddeskVerifyRun
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.schemas.middesk_verify import VerifySyncRead
from app.services import middesk_verify_alerts as alerts
from app.services import middesk_verify_evidence as evidence
from app.services import middesk_verify_orders as orders
from app.services.middesk_verify_client import VerifyProviderError, production_key

logger = logging.getLogger(__name__)
POLL = timedelta(seconds=60)
LEASE = timedelta(seconds=90)
MAX_INCOMPLETE_READS = 6
OUTSTANDING = {"pending", "submitting"}
UNCERTAIN = {"submission_unconfirmed", "missing_results"}


def _now() -> datetime:
    return datetime.now(UTC)


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value and value.tzinfo is None else value


def _states(run: MiddeskVerifyRun) -> dict[str, str]:
    research = run.research or {}
    states = {"verify": "complete" if run.status in ("needs_review", "complete") else run.status}
    for item in orders.read_products(research):
        state = item.status
        # An order receipt alone is not proof that the report contains the results.
        if state == "complete" and item.count is None:
            state = "missing_results"
        if state == "unavailable" and orders.claimed(run, item.product):
            state = "submission_unconfirmed"
        states[item.product] = state
    if "ucc_liens" not in states and (ucc := research.get("ucc")):
        states["ucc_liens"] = ucc["status"]
        if ucc["status"] == "complete" and ucc.get("filing_count") is None:
            states["ucc_liens"] = "missing_results"
    return states


def describe(run: MiddeskVerifyRun) -> VerifySyncRead | None:
    if run.provider_business_id is None:
        return None
    states = set(_states(run).values())
    if run.next_sync_at is not None:
        state = "retrying" if run.sync_failures else "pending"
    elif states & (OUTSTANDING | UNCERTAIN | {"failed"}) or run.sync_failures:
        state = "attention"
    elif not run.last_synced_at:
        return None  # Older, settled receipts have no known retrieval time.
    else:
        state = "complete"
    return VerifySyncRead(
        state=state, last_synced_at=_utc(run.last_synced_at), next_sync_at=_utc(run.next_sync_at),
    )


def schedule(run: MiddeskVerifyRun, *, immediate: bool = False) -> None:
    """Persist the next read with the claim or receipt, even if the process stops."""
    run.sync_lease_until = None
    run.sync_failures = 0
    states = set(_states(run).values())
    run.next_sync_at = None
    if run.provider_business_id and (immediate or states & (OUTSTANDING | UNCERTAIN)):
        run.next_sync_at = _now() if immediate else _now() + POLL


async def _eligible(db: AsyncSession, run: MiddeskVerifyRun) -> bool:
    from app.services.middesk_verify import access_block

    profile = await db.get(ApplicationProfile, run.profile_id, populate_existing=True)
    if profile is None or await access_block(db, profile, admin=False):
        return False
    if profile.intake_id:
        intake = await db.get(PublicUnderwritingIntake, profile.intake_id, populate_existing=True)
        if not intake or intake.archived_at or intake.delete_requested_at:
            return False
    return True


async def queue_webhook(db: AsyncSession, *, business_id: UUID, event_id: str) -> bool:
    """Treat a signed delivery as a wake-up only. Commit the fingerprint and due time together."""
    run = await db.scalar(select(MiddeskVerifyRun).where(MiddeskVerifyRun.provider_business_id == business_id))
    if run is None or not await _eligible(db, run):
        return False
    fingerprint = hashlib.sha256(event_id.encode()).hexdigest()
    try:
        async with db.begin_nested():
            db.add(MiddeskVerifyEvent(fingerprint=fingerprint))
            await db.flush()
    except IntegrityError:
        if await db.get(MiddeskVerifyEvent, fingerprint) is None:
            raise
        return False
    now = _now()
    await db.execute(update(MiddeskVerifyRun).where(
        MiddeskVerifyRun.id == run.id, MiddeskVerifyRun.provider_business_id == business_id,
        or_(MiddeskVerifyRun.next_sync_at.is_(None), MiddeskVerifyRun.next_sync_at > now),
    ).values(next_sync_at=now).execution_options(synchronize_session=False))
    return True


async def fetch(run: MiddeskVerifyRun) -> tuple[dict, dict | None]:
    """Read from fixed business endpoints only. No create, order, update or PDF call."""
    from app.services import middesk_verify as verify

    client = verify.MiddeskVerifyClient()
    data = await client.retrieve(run.provider_business_id)
    verify._association(run, data)
    data = await orders.enrich(client, run.provider_business_id, data)
    connections = None
    if verify._verify_order_status(data, run.provider_business_id)[0]:
        try:
            connections = await client.connections(run.provider_business_id)
        except VerifyProviderError:
            # Some accounts can read Verify but lack access to connections.
            pass
    return data, connections


async def save_snapshot(db: AsyncSession, run: MiddeskVerifyRun, data: dict, connections: dict | None = None) -> bool:
    """Called under the receipt lock. Keep results, scheduling and in-app alerts atomic."""
    from app.services import middesk_verify as verify

    verify._association(run, data)
    updated = verify._provider_timestamp(data)
    if updated and run.provider_updated_at and updated < _utc(run.provider_updated_at):
        return False
    before = _states(run)
    failures = run.sync_failures or 0
    verify.apply_result(run, data)
    research = run.research or {}
    if connections is not None and run.status in verify.FINAL and research.get("details") is not None:
        run.research = {
            **research, "details": {**research["details"], **evidence.connections_for(connections)},
        }
    run.last_synced_at = _now()
    schedule(run)
    after = _states(run)
    # A missing array is unknown, never an empty search. Allow for eventual
    # consistency, then ask staff to check instead of polling an ambiguous claim forever.
    if set(after.values()) & UNCERTAIN and not set(after.values()) & OUTSTANDING:
        run.sync_failures = failures + 1
        if run.sync_failures >= MAX_INCOMPLETE_READS:
            run.next_sync_at = None
    if run.status in verify.FINAL and data.get("status") == "pending":
        # The last add-on may finish before the updated business checks settle.
        run.next_sync_at = _now() + POLL
    # There is one claim per product per run. Even a later correction from
    # complete to rejected and back must not send another readiness alert.
    announced = set(research.get("announced_results", []))
    completed = [
        key for key, value in after.items()
        if value == "complete" and before.get(key) != "complete" and key not in announced
    ]
    if completed:
        await alerts.notify_completion(db, run, completed=completed)
        run.research = {**(run.research or {}), "announced_results": sorted(announced.union(completed))}
    return True


def _due(now: datetime):
    return (
        MiddeskVerifyRun.provider_business_id.is_not(None),
        MiddeskVerifyRun.next_sync_at <= now,
        or_(MiddeskVerifyRun.sync_lease_until.is_(None), MiddeskVerifyRun.sync_lease_until <= now),
    )


async def _claim(db: AsyncSession, run_id: UUID) -> MiddeskVerifyRun | None:
    now = _now()
    run = await db.scalar(select(MiddeskVerifyRun).where(
        MiddeskVerifyRun.id == run_id, *_due(now),
    ).with_for_update(skip_locked=True))
    if run is None:
        return None
    if not await _eligible(db, run):
        run.next_sync_at = run.sync_lease_until = None
        run.sync_failures = 1
        return None
    # Release the database connection before I/O. A stopped worker becomes
    # recoverable at lease expiry. A manual refresh or new order clears the lease.
    run.sync_lease_until = run.next_sync_at = now + LEASE
    return run


async def _sync_one(run_id: UUID) -> None:
    from app.db import SessionLocal

    async with SessionLocal.begin() as db:
        claimed = await _claim(db, run_id)
        if claimed is None:
            return
    result = None
    try:
        async with asyncio.timeout(55):
            result = await fetch(claimed)
    except (VerifyProviderError, TimeoutError):
        pass

    async with SessionLocal.begin() as db:
        run = await db.scalar(select(MiddeskVerifyRun).where(
            MiddeskVerifyRun.id == run_id,
            MiddeskVerifyRun.sync_lease_until == claimed.sync_lease_until,
            MiddeskVerifyRun.provider_business_id == claimed.provider_business_id,
            MiddeskVerifyRun.profile_id == claimed.profile_id,
        ).with_for_update())
        if run is None:
            return
        if not await _eligible(db, run):
            run.next_sync_at = run.sync_lease_until = None
            run.sync_failures = 1
            return
        # If a new event arrived during the read, process it on the next tick.
        woken = run.next_sync_at != run.sync_lease_until
        if result is None or not await save_snapshot(db, run, *result):
            run.sync_lease_until = None
            run.sync_failures += 1
            retry = min(15, 2 ** min(run.sync_failures - 1, 4))
            run.next_sync_at = _now() + timedelta(minutes=retry)
        if woken:
            run.next_sync_at = _now()


async def drain_due(*, limit: int = 12) -> None:
    """Scheduler ticks every ten seconds. Each pending receipt has its own one-minute deadline."""
    from app.db import SessionLocal
    from app.services.middesk_verify import get_settings

    settings = get_settings()
    if settings.app_env.lower() != "production" or not settings.middesk_verify_enabled or not production_key(settings):
        return
    async with SessionLocal() as db:
        ids = (await db.scalars(select(MiddeskVerifyRun.id).where(*_due(_now())).order_by(
            MiddeskVerifyRun.next_sync_at, MiddeskVerifyRun.id,
        ).limit(limit))).all()
    slots = asyncio.Semaphore(4)

    async def process(run_id: UUID) -> None:
        async with slots:
            try:
                await _sync_one(run_id)
            except Exception as exc:
                # Do not log provider response bodies, client data or database parameters.
                logger.error("Middesk sync interrupted (%s). The lease will expire.", type(exc).__name__)

    await asyncio.gather(*(process(run_id) for run_id in ids))
