"""Opt-in monthly comparison of an existing sandbox business record."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import or_, select

from app.models.application_profile import ApplicationProfile
from app.models.middesk_sandbox import MiddeskSandboxCheck, MiddeskSandboxMonitor, MiddeskSandboxRun
from app.schemas.middesk_sandbox import MiddeskMonitoringCheck, MiddeskMonitoringRead
from app.services.middesk_monitoring_snapshot import compare, snapshot_for
from app.services.middesk_sandbox import (
    REPORT_RUN_STATUSES,
    aware,
    findings_for,
    now,
    provider_time,
    report_business_id,
    snapshot_status,
    validate_association,
)
from app.services.middesk_sandbox_client import (
    MiddeskError,
    MiddeskSandboxClient,
    allowed_profile_ids,
    configuration_error,
)

LEASE_DURATION = timedelta(minutes=2)
HISTORY_LIMIT = 24
SUCCESSFUL_STATUSES = ("changed", "unchanged")
CheckTrigger = Literal["manual", "scheduled"]


@dataclass(frozen=True)
class CheckClaim:
    run: MiddeskSandboxRun
    business_id: str
    lease_id: UUID
    started_at: datetime
    trigger: CheckTrigger


def next_monthly_check(anchor: datetime, current: datetime) -> datetime:
    """Keep the calendar day and time in UTC, clamped in shorter months."""
    anchor, current = aware(anchor), aware(current)
    month_offset = max(1, (current.year - anchor.year) * 12 + current.month - anchor.month)
    month_index = anchor.year * 12 + anchor.month - 1 + month_offset
    year, month = divmod(month_index, 12)
    month += 1
    candidate = anchor.replace(year=year, month=month, day=min(anchor.day, monthrange(year, month)[1]))
    if candidate > current:
        return candidate
    next_year, next_index = divmod(month_index + 1, 12)
    next_month = next_index + 1
    return anchor.replace(
        year=next_year,
        month=next_month,
        day=min(anchor.day, monthrange(next_year, next_month)[1]),
    )


def _busy(plan: MiddeskSandboxMonitor, stamp: datetime) -> bool:
    return bool(plan.lease_id and plan.lease_expires_at and aware(plan.lease_expires_at) > stamp)


def _eligible_runs(profile_id: UUID):
    return select(MiddeskSandboxRun).where(
        MiddeskSandboxRun.profile_id == profile_id,
        MiddeskSandboxRun.provider_business_id.is_not(None),
        MiddeskSandboxRun.status.in_(REPORT_RUN_STATUSES),
        MiddeskSandboxRun.submission_uncertain.is_(False),
    )


async def _scoped_run(db, profile_id: UUID, run_id: UUID) -> MiddeskSandboxRun | None:
    return await db.scalar(
        select(MiddeskSandboxRun).where(
            MiddeskSandboxRun.id == run_id,
            MiddeskSandboxRun.profile_id == profile_id,
        )
    )


async def _plan(db, profile_id: UUID, *, lock: bool = False) -> MiddeskSandboxMonitor | None:
    query = select(MiddeskSandboxMonitor).where(MiddeskSandboxMonitor.profile_id == profile_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


def _history(run_id: UUID):
    return (
        select(MiddeskSandboxCheck)
        .where(MiddeskSandboxCheck.run_id == run_id)
        .order_by(MiddeskSandboxCheck.checked_at.desc(), MiddeskSandboxCheck.id.desc())
    )


async def read_monitoring(db, profile_id: UUID) -> MiddeskMonitoringRead | None:
    plan = await _plan(db, profile_id)
    if plan is None:
        run = await db.scalar(
            _eligible_runs(profile_id)
            .order_by(MiddeskSandboxRun.created_at.desc(), MiddeskSandboxRun.id.desc())
            .limit(1)
        )
    else:
        run = await _scoped_run(db, profile_id, plan.run_id)
    if run is None:
        return None
    checks = list((await db.scalars(_history(run.id).limit(HISTORY_LIMIT))).all())
    last_check = next((check for check in checks if check.status != "baseline"), None)
    last_success = next((check for check in checks if check.status in SUCCESSFUL_STATUSES), None)
    if last_check and last_success is None and len(checks) == HISTORY_LIMIT:
        last_success = await db.scalar(
            _history(run.id).where(MiddeskSandboxCheck.status.in_(SUCCESSFUL_STATUSES)).limit(1)
        )
    return MiddeskMonitoringRead(
        configured=bool(plan and plan.anchor_at),
        enabled=bool(plan and plan.enabled),
        run_id=run.id,
        last_run_at=run.created_at,
        last_checked_at=last_check.checked_at if last_check else None,
        last_successful_check_at=last_success.checked_at if last_success else None,
        next_check_at=plan.next_check_at if plan and plan.enabled else None,
        check_in_progress=bool(plan and _busy(plan, now())),
        can_check=report_business_id(run) is not None,
        checks=[MiddeskMonitoringCheck.model_validate(check, from_attributes=True) for check in checks],
    )


async def _lock_profile(db, profile_id: UUID) -> None:
    await db.scalar(
        select(ApplicationProfile.id).where(ApplicationProfile.id == profile_id).with_for_update()
    )


async def _ensure_baseline(db, run: MiddeskSandboxRun) -> None:
    baseline = await db.scalar(
        select(MiddeskSandboxCheck.id).where(
            MiddeskSandboxCheck.run_id == run.id,
            MiddeskSandboxCheck.status == "baseline",
        ).limit(1)
    )
    if baseline is None:
        db.add(MiddeskSandboxCheck(
            run_id=run.id,
            trigger="manual",
            status="baseline",
            checked_at=run.created_at,
            provider_updated_at=run.provider_updated_at,
            snapshot=run.monitoring_baseline or snapshot_for(run.findings or [], {}),
            changes=[],
        ))


def _require_sandbox(profile_id: UUID, *, require_connection: bool = True) -> None:
    if profile_id not in allowed_profile_ids():
        raise HTTPException(404, "Middesk sandbox is unavailable for this file.")
    if require_connection and configuration_error():
        raise HTTPException(503, "Middesk sandbox monitoring is unavailable.")


def _target_error() -> HTTPException:
    return HTTPException(409, "Choose a finished verification report on this sandbox file.")


async def set_monitoring(
    db, profile_id: UUID, run_id: UUID, *, enabled: bool
) -> MiddeskMonitoringRead:
    _require_sandbox(profile_id, require_connection=enabled)
    await _lock_profile(db, profile_id)
    plan = await _plan(db, profile_id, lock=True)
    run = await _scoped_run(db, profile_id, run_id)
    if run is None or (enabled and report_business_id(run) is None):
        raise _target_error()
    stamp = now()
    if plan is None:
        if not enabled:
            raise HTTPException(409, "Monthly monitoring is already off.")
        plan = MiddeskSandboxMonitor(profile_id=profile_id, run_id=run_id, enabled=False)
        db.add(plan)
    elif plan.run_id != run_id:
        if not enabled or _busy(plan, stamp):
            raise HTTPException(409, "The monitoring target changed or is being checked. Reload and try again.")
        plan.run_id = run_id
        plan.enabled = False
        plan.anchor_at = None
        plan.lease_id = None
        plan.lease_expires_at = None
    if enabled and not plan.enabled:
        plan.anchor_at = plan.anchor_at or stamp
        plan.next_check_at = next_monthly_check(plan.anchor_at, stamp)
        await _ensure_baseline(db, run)
    elif not enabled:
        plan.next_check_at = None
    plan.enabled = enabled
    await db.commit()
    return await read_monitoring(db, profile_id)


async def _claim(
    db, profile_id: UUID, *, trigger: CheckTrigger, run_id: UUID | None = None
) -> CheckClaim | None:
    _require_sandbox(profile_id)
    if trigger == "manual":
        await _lock_profile(db, profile_id)
    plan = await _plan(db, profile_id, lock=True)
    stamp = now()
    if trigger == "scheduled" and (
        plan is None or not plan.enabled or plan.next_check_at is None
        or aware(plan.next_check_at) > stamp or _busy(plan, stamp)
    ):
        return None
    if plan is not None and run_id is not None and plan.run_id != run_id:
        raise HTTPException(409, "The monitoring target changed. Reload and try again.")
    target_run_id = plan.run_id if plan else run_id
    run = await _scoped_run(db, profile_id, target_run_id) if target_run_id else None
    business_id = report_business_id(run) if run is not None else None
    if business_id is None:
        if trigger == "scheduled":
            # Leave enough time for the original run to reconcile before retrying.
            plan.next_check_at = stamp + timedelta(days=1)
            await db.commit()
            return None
        raise _target_error()
    if plan is None:
        plan = MiddeskSandboxMonitor(profile_id=profile_id, run_id=run.id, enabled=False)
        db.add(plan)
    if _busy(plan, stamp):
        raise HTTPException(409, "A check is already in progress for this sandbox file.")
    await _ensure_baseline(db, run)
    claim = CheckClaim(run, business_id, uuid4(), stamp, trigger)
    plan.lease_id = claim.lease_id
    plan.lease_expires_at = stamp + LEASE_DURATION
    await db.commit()
    return claim


def _snapshot(run: MiddeskSandboxRun, data: dict, previous: MiddeskSandboxCheck | None):
    validate_association(run, data)
    revision = provider_time(data.get("updated_at"))
    if revision is None or any(
        recorded is not None and revision < aware(recorded)
        for recorded in (run.provider_updated_at, previous.provider_updated_at if previous else None)
    ):
        raise MiddeskError("Middesk returned an older or undated sandbox record.")
    findings = findings_for(data, run.include_ein)
    if snapshot_status(data, findings) not in REPORT_RUN_STATUSES:
        raise MiddeskError("Middesk has not finished processing this sandbox record.")
    return revision, snapshot_for(findings, data)


async def _complete(db, claim: CheckClaim, data: dict | None) -> None:
    plan = await _plan(db, claim.run.profile_id, lock=True)
    if plan is None or plan.run_id != claim.run.id or plan.lease_id != claim.lease_id:
        return
    prior_success = _history(claim.run.id).where(MiddeskSandboxCheck.status.in_(SUCCESSFUL_STATUSES))
    baseline = _history(claim.run.id).where(MiddeskSandboxCheck.status == "baseline")
    previous = await db.scalar(prior_success.limit(1)) or await db.scalar(baseline.limit(1))
    revision, snapshot, changes, error = None, None, [], None
    if data is None:
        error = "The existing sandbox record could not be retrieved. Try again later."
    else:
        try:
            revision, current = _snapshot(claim.run, data, previous)
            snapshot, changes = compare(previous.snapshot if previous else [], current)
        except MiddeskError as failure:
            error = str(failure)
    stamp = now()
    db.add(MiddeskSandboxCheck(
        id=claim.lease_id,
        run_id=claim.run.id,
        trigger=claim.trigger,
        status="failed" if error else "changed" if changes else "unchanged",
        checked_at=stamp,
        provider_updated_at=revision,
        snapshot=snapshot,
        changes=changes,
        error=error,
    ))
    plan.lease_id = None
    plan.lease_expires_at = None
    if (
        plan.enabled and plan.anchor_at and plan.next_check_at
        and (claim.trigger == "scheduled" or aware(plan.next_check_at) <= claim.started_at)
    ):
        next_check = next_monthly_check(plan.anchor_at, stamp)
        plan.next_check_at = min(next_check, stamp + timedelta(days=1)) if error else next_check
    await db.commit()


async def _check_claim(db, claim: CheckClaim) -> None:
    data = None
    if claim.run.profile_id in allowed_profile_ids():
        try:
            data = await MiddeskSandboxClient().retrieve(claim.business_id)
        except MiddeskError:
            # Provider errors may contain operational details. Persist only a safe message.
            pass
    await _complete(db, claim, data)


async def check_now(db, profile_id: UUID, run_id: UUID) -> MiddeskMonitoringRead:
    claim = await _claim(db, profile_id, trigger="manual", run_id=run_id)
    await _check_claim(db, claim)
    return await read_monitoring(db, profile_id)


async def drain_due(*, limit: int = 10) -> None:
    if configuration_error():
        return
    from app.db import SessionLocal

    stamp = now()
    async with SessionLocal() as db:
        ids = list((await db.scalars(
            select(MiddeskSandboxMonitor.profile_id).where(
                MiddeskSandboxMonitor.profile_id.in_(allowed_profile_ids()),
                MiddeskSandboxMonitor.enabled.is_(True),
                MiddeskSandboxMonitor.next_check_at <= stamp,
                or_(
                    MiddeskSandboxMonitor.lease_id.is_(None),
                    MiddeskSandboxMonitor.lease_expires_at <= stamp,
                ),
            ).order_by(MiddeskSandboxMonitor.next_check_at, MiddeskSandboxMonitor.profile_id)
            .limit(max(1, min(limit, 50)))
        )).all())
    for profile_id in ids:
        async with SessionLocal() as db:
            claim = await _claim(db, profile_id, trigger="scheduled")
            if claim is not None:
                await _check_claim(db, claim)
