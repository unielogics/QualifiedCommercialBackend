"""Optional, controller-authorized inference allocation for WhatsApp.

No traffic, provider administration, money movement or customer data here.
Only a trusted server controller may install a policy. The broker independently
authenticates the matching restricted credential. Neither input may come from a
webhook or an applicant. A shared balance is an estimate, never reserved funds.
Provider-side denial of all charges beyond existing funds is mandatory.

Use separate committed transactions to reserve, begin_dispatch and settle.
Only a newly successful begin_dispatch permits one model request. Never replay
a dispatch after a timeout. A crash leaves the full hold in place. Limits count
uncertain outcomes at maximum cost and do not depend on notification delivery.
"""

import hashlib
import hmac
import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.concierge import ClaudeCycle
from app.models.whatsapp_credit import WhatsAppCreditAllocation as Ledger
from app.models.whatsapp_credit import WhatsAppCreditAttempt as Attempt
from app.services.concierge import claude_alerts, claude_budget, claude_identity
from app.services.concierge.claude_api import RESERVE_MICROS, Status
from app.services.concierge.whatsapp_budget import MAX_AGE, WorkerIdentity

_HEX = re.compile(r"[a-f0-9]{64}")
_OPEN = ("held", "dispatching")
_SAFETY = timedelta(seconds=15)
_ATTEMPT = timedelta(seconds=120)
_RETRY = timedelta(seconds=60)


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class Allocation:
    """Manual, immutable policy. All amounts are micro-USD. Days are UTC.

    Omit an absent pool with zero balances and None for its identifier.
    A new grant or prepaid top-up requires a new explicit allocation. Never
    derive an expiry from a recurring billing schedule. The controller must
    retire this policy no later than the first source or credential expiry.
    """

    allocation_id: UUID
    organization_id: str
    workspace_id: str
    credential_id: str
    credential_expires_at: datetime
    observed_at: datetime
    expires_at: datetime
    daily_limit_micros: int
    total_limit_micros: int
    max_remaining_micros: int
    max_expires_at: datetime | None
    prepaid_baseline_micros: int
    prepaid_remaining_micros: int
    top_up_id: UUID | None
    provider_cutoff: bool
    exclusive_funds: bool
    max_first: bool
    auto_reload: bool
    postpaid: bool


def _aware(value):
    return type(value) is datetime and value.utcoffset() is not None


def _hex(value):
    return type(value) is str and bool(_HEX.fullmatch(value))


def _fingerprint(policy):
    # Persist only a commitment to the controller inputs. No credential, raw
    # organization identifier or workspace identifier is needed for recovery.
    fields = {
        k: v.astimezone(UTC).isoformat() if type(v) is datetime else v
        for k, v in asdict(policy).items()
    }
    return hashlib.sha256(json.dumps(fields, sort_keys=True, default=str).encode()).hexdigest()


def _verified(now, p, worker):
    if type(p) is not Allocation or type(worker) is not WorkerIdentity or not _aware(now):
        return False
    cfg = get_settings()
    return bool(
        cfg.concierge_enabled
        and cfg.lead_response_enabled
        and not cfg.concierge_bedrock
        and not cfg.concierge_claude_api_key
        and p.provider_cutoff is True
        and p.postpaid is False
        and p.auto_reload is False
        and type(p.exclusive_funds) is bool
        and type(p.max_first) is bool
        and type(p.allocation_id) is UUID
        and p.allocation_id.int
        and all(
            _aware(t)
            for t in (p.observed_at, p.expires_at, p.credential_expires_at, worker.expires_at)
        )
        and p.observed_at <= now
        and now + _SAFETY < p.expires_at <= p.credential_expires_at == worker.expires_at
        and type(p.organization_id) is str
        and re.fullmatch(claude_identity._IDS["organization_id"], p.organization_id)
        and type(p.workspace_id) is str
        and re.fullmatch(claude_identity._IDS["workspace_id"], p.workspace_id)
        and p.organization_id == worker.organization_id
        and p.workspace_id == worker.workspace_id
        and _hex(worker.credential_id)
        and _hex(p.credential_id)
        and hmac.compare_digest(p.credential_id, worker.credential_id)
        and all(
            type(v) is int
            for v in (
                p.max_remaining_micros,
                p.prepaid_remaining_micros,
                p.prepaid_baseline_micros,
                p.daily_limit_micros,
                p.total_limit_micros,
            )
        )
        and 0 <= p.max_remaining_micros <= claude_budget.CAP_MICROS
        and (
            (p.max_expires_at is None and p.max_remaining_micros == 0)
            or (_aware(p.max_expires_at) and p.expires_at <= p.max_expires_at)
        )
        and 0 <= p.prepaid_remaining_micros <= p.prepaid_baseline_micros < 2**63
        and (
            (p.top_up_id is None and p.prepaid_baseline_micros == 0)
            or (type(p.top_up_id) is UUID and p.top_up_id.int and p.prepaid_baseline_micros > 0)
        )
        and (not p.max_remaining_micros or not p.prepaid_remaining_micros or p.max_first)
        and RESERVE_MICROS == 10_000
        and RESERVE_MICROS <= p.daily_limit_micros <= p.total_limit_micros < 2**63
        and p.total_limit_micros <= p.max_remaining_micros + p.prepaid_remaining_micros
    )


async def _lock(db):
    # A single transaction-level lock covers overlapping allocations, UTC day
    # boundaries and attempts using different allocations. Never hold over I/O.
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        await db.execute(select(func.pg_advisory_xact_lock(360, 1)))
    elif dialect == "sqlite":
        await db.execute(
            update(Ledger)
            .where(Ledger.id.is_(None))
            .values(stopped=Ledger.stopped)
            .execution_options(synchronize_session=False)
        )
    else:
        raise RuntimeError("Unsupported credit ledger")


async def _bound(db, now, policy, worker):
    if not _verified(now, policy, worker):
        return None
    await _lock(db)
    row = await db.get(Ledger, policy.allocation_id, with_for_update=True, populate_existing=True)
    if (
        not row
        or not hmac.compare_digest(row.policy_hash, _fingerprint(policy))
        or claude_budget._utc(row.expires_at) != policy.expires_at
        or claude_budget._utc(row.observed_at) > now
        or row.total_limit_micros != policy.total_limit_micros
        or row.daily_limit_micros != policy.daily_limit_micros
        or row.max_remaining_micros > policy.max_remaining_micros
        or row.prepaid_remaining_micros > policy.prepaid_remaining_micros
        or row.prepaid_baseline_micros != policy.prepaid_baseline_micros
        or row.top_up_id != policy.top_up_id
        or claude_budget._utc(row.max_expires_at) != policy.max_expires_at
    ):
        return None
    return row


async def _warnings(db, row, now):
    if row.notice_retry_at and claude_budget._utc(row.notice_retry_at) > now:
        return
    low_max = row.max_expires_at and row.max_remaining_micros * 5 <= claude_budget.CAP_MICROS
    low_paid = row.top_up_id and row.prepaid_remaining_micros * 5 <= row.prepaid_baseline_micros
    row.notice_retry_at = None
    for due, flag, reason in (
        (low_max, "max_warned", "80"),
        (low_paid, "prepaid_warned", "prepaid"),
    ):
        if not due or getattr(row, flag):
            continue
        try:
            async with db.begin_nested():
                if reason == "80":
                    prior = await db.scalar(
                        select(ClaudeCycle.notices).where(ClaudeCycle.ends_at == row.max_expires_at)
                    )
                    if "80" in claude_budget._codes(prior):
                        row.max_warned = True
                        continue
                if not await claude_alerts.notify(db, reason):
                    raise RuntimeError("Private notice unavailable")
        except Exception:
            row.notice_retry_at = now + _RETRY
        else:
            setattr(row, flag, True)


async def install(
    db: AsyncSession, now: datetime, allocation: Allocation, *, worker: WorkerIdentity
) -> bool:
    """Controller only. Never called automatically on startup or on a new day."""
    p = allocation
    if not _verified(now, p, worker) or now - p.observed_at > MAX_AGE:
        return False
    await _lock(db)
    conflicts = [Ledger.id == p.allocation_id, Ledger.expires_at > p.observed_at]
    if p.max_expires_at:
        conflicts.append(Ledger.max_expires_at == p.max_expires_at)
    if p.top_up_id:
        conflicts.append(Ledger.top_up_id == p.top_up_id)
    if await db.scalar(select(Ledger.id).where(or_(*conflicts)).limit(1)):
        return False
    row = Ledger(
        id=p.allocation_id,
        policy_hash=_fingerprint(p),
        observed_at=p.observed_at.astimezone(UTC),
        expires_at=p.expires_at.astimezone(UTC),
        max_expires_at=claude_budget._utc(p.max_expires_at),
        top_up_id=p.top_up_id,
        daily_limit_micros=p.daily_limit_micros,
        total_limit_micros=p.total_limit_micros,
        max_remaining_micros=p.max_remaining_micros,
        prepaid_baseline_micros=p.prepaid_baseline_micros,
        prepaid_remaining_micros=p.prepaid_remaining_micros,
    )
    db.add(row)
    await db.flush()
    await _warnings(db, row, now)
    return True


async def _capacity(db, row, now, *, extra):
    if row.stopped or (row.paused_until and claude_budget._utc(row.paused_until) > now):
        return False
    start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    amount = func.coalesce(func.sum(Attempt.amount_micros), 0)
    day = await db.scalar(select(amount).where(Attempt.reserved_at >= start))
    total, held = (
        await db.execute(
            select(
                amount,
                func.coalesce(func.sum(Attempt.amount_micros).filter(Attempt.status.in_(_OPEN)), 0),
            ).where(Attempt.allocation_id == row.id)
        )
    ).one()
    return bool(
        day + extra <= row.daily_limit_micros
        and total + extra <= row.total_limit_micros
        and held + extra <= row.max_remaining_micros + row.prepaid_remaining_micros
    )


async def maintain(db, now, allocation, *, worker) -> bool:
    """Retry the owner's private bell and check headroom without debiting a request."""
    row = await _bound(db, now, allocation, worker)
    if not row:
        return False
    await _warnings(db, row, now)
    return await _capacity(db, row, now, extra=RESERVE_MICROS)


async def reserve(db, now, allocation, *, worker, reference: str) -> bool:
    """Hold one cent once across all grants for an already eligible event."""
    if not _hex(reference):
        return False
    row = await _bound(db, now, allocation, worker)
    if not row or await db.get(Attempt, reference):
        return False
    await _warnings(db, row, now)
    if not await _capacity(db, row, now, extra=RESERVE_MICROS):
        return False
    db.add(
        Attempt(
            reference=reference,
            allocation_id=row.id,
            reserved_at=now.astimezone(UTC),
            status="held",
            amount_micros=RESERVE_MICROS,
        )
    )
    await db.flush()
    return True


async def begin_dispatch(db, now, allocation, *, worker, reference: str) -> bool:
    """Only a new success followed by commit allows one call. Never retry on ambiguity."""
    if not _hex(reference):
        return False
    row = await _bound(db, now, allocation, worker)
    if not row:
        return False
    attempt = await db.get(Attempt, reference, with_for_update=True, populate_existing=True)
    if (
        not attempt
        or attempt.allocation_id != row.id
        or attempt.status != "held"
        or attempt.amount_micros != RESERVE_MICROS
        or not timedelta() <= now - claude_budget._utc(attempt.reserved_at) < _ATTEMPT
        or now.astimezone(UTC).date() != claude_budget._utc(attempt.reserved_at).date()
        or not await _capacity(db, row, now, extra=0)
    ):
        return False
    attempt.status, attempt.dispatched_at = "dispatching", now.astimezone(UTC)
    await db.flush()
    return True


async def settle(db, now, cost_micros: int | None, status: Status, *, reference: str) -> bool:
    """Settle once even after revocation. Unknown results consume the whole cent."""
    if not _hex(reference) or not _aware(now):
        return False
    await _lock(db)
    attempt = await db.get(Attempt, reference, with_for_update=True, populate_existing=True)
    if not attempt or attempt.status not in _OPEN or now < claude_budget._utc(attempt.reserved_at):
        return False
    row = await db.get(Ledger, attempt.allocation_id, with_for_update=True, populate_existing=True)
    if not row:
        return False
    if attempt.status == "held":
        if type(cost_micros) is not int or cost_micros != 0 or status != "fallback":
            return False
        status = "cancelled"
    else:
        if now < claude_budget._utc(attempt.dispatched_at):
            return False
        if status in ("exhausted", "invalid_auth") or (
            type(cost_micros) is int and cost_micros > RESERVE_MICROS
        ):
            row.stopped = True
        measured = (
            type(cost_micros) is int
            and 0 < cost_micros <= RESERVE_MICROS
            and status in ("ok", "fallback")
        )
        rejected = (
            type(cost_micros) is int
            and cost_micros == 0
            and status in ("exhausted", "invalid_auth", "limited", "unavailable")
        )
        if not measured and not rejected:
            cost_micros, status = RESERVE_MICROS, "uncertain"
        if status != "ok" and not row.stopped:
            row.paused_until = now.astimezone(UTC) + _RETRY
    # Max-first estimates only. A newer provider reading may restrict them
    # further, including when another consumer spends from this organization.
    maximum = min(row.max_remaining_micros, cost_micros)
    row.max_remaining_micros -= maximum
    row.prepaid_remaining_micros = max(0, row.prepaid_remaining_micros - (cost_micros - maximum))
    attempt.amount_micros = cost_micros
    attempt.status, attempt.settled_at = status, now.astimezone(UTC)
    await db.flush()
    await _warnings(db, row, now)
    return True


async def reconcile(
    db,
    now,
    allocation,
    *,
    worker,
    observed_at: datetime,
    max_remaining_micros: int,
    prepaid_remaining_micros: int,
) -> bool:
    """Apply a newer trusted reading. Never release holds or raise an existing cap."""
    if (
        not _aware(now)
        or not _aware(observed_at)
        or not timedelta() <= now - observed_at <= MAX_AGE
        or type(max_remaining_micros) is not int
        or type(prepaid_remaining_micros) is not int
        or min(max_remaining_micros, prepaid_remaining_micros) < 0
    ):
        return False
    row = await _bound(db, now, allocation, worker)
    if not row or observed_at <= claude_budget._utc(row.observed_at):
        return False
    row.max_remaining_micros = min(row.max_remaining_micros, max_remaining_micros)
    row.prepaid_remaining_micros = min(row.prepaid_remaining_micros, prepaid_remaining_micros)
    row.observed_at = observed_at.astimezone(UTC)
    await db.flush()
    await _warnings(db, row, now)
    return True
