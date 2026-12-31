"""Max-only admission for the isolated WhatsApp worker.

Only the private credential broker and trusted billing reader may supply these
inputs. Never deserialize them from a webhook, model result or public API.
Missing evidence keeps inference off. This module never reads a credential,
requests a balance, invokes a model, charges a transport or authorizes a send.

Lock the unique eligible receipt, reserve and commit together before inference.
Settle exactly once under the same receipt lock, retaining the original grant
snapshot even if the worker was disabled. Never retry an interrupted request.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.services.concierge import claude_alerts, claude_budget, claude_identity
from app.services.concierge.claude_api import RESERVE_MICROS, Status

FLOOR_MICROS = claude_budget.CAP_MICROS // 5
MAX_AGE = timedelta(seconds=60)
_HEADROOM = timedelta(seconds=15)
_LOW = "80"


@dataclass(frozen=True, slots=True, repr=False)
class WorkerIdentity:
    """Binding of the restricted credential used by this inference process."""

    organization_id: str
    workspace_id: str
    expires_at: datetime
    # Only the separate controller allocation path requires a broker-bound
    # fingerprint. Legacy Max-only admission is unchanged.
    credential_id: str = ""


@dataclass(frozen=True, slots=True, repr=False)
class MaxBalance:
    """One provider observation of the actual Max grant, in integer micro-USD.

    covered_usage_micros is the amount of *settled QC ledger usage* this
    observation demonstrably includes. Leave it at zero if unreconciled.
    Holds and any later settlements must always reduce available headroom.
    """

    organization_id: str
    workspace_id: str
    observed_at: datetime
    expires_at: datetime
    grant_micros: int
    remaining_micros: int
    purchased_micros: int
    auto_reload: bool
    paid_fallback: bool
    covered_usage_micros: int = 0


def _aware(value):
    return isinstance(value, datetime) and value.utcoffset() is not None


def _verified(now, snapshot, worker):
    if type(snapshot) is not MaxBalance or type(worker) is not WorkerIdentity:
        return None
    cfg = get_settings()
    # Read the shared cycle parameters without substituting or modifying the
    # WIF identity used by the staff and social workers.
    cycle = claude_budget._grant(settling=True)
    start = cfg.concierge_claude_start_at
    if not cycle or not all(
        _aware(v)
        for v in (now, start, snapshot.observed_at, snapshot.expires_at, worker.expires_at)
    ):
        return None
    end, opening, _ = cycle
    if not (
        cfg.concierge_enabled
        and cfg.lead_response_enabled
        and not cfg.concierge_bedrock
        and not cfg.concierge_claude_api_key
        and cfg.concierge_claude_max_only_until == end == snapshot.expires_at
        and start <= snapshot.observed_at <= now < end
        and now - snapshot.observed_at <= MAX_AGE
        and worker.expires_at > now + _HEADROOM
        and type(worker.organization_id) is str
        and re.fullmatch(claude_identity._IDS["organization_id"], worker.organization_id)
        and type(worker.workspace_id) is str
        and re.fullmatch(claude_identity._IDS["workspace_id"], worker.workspace_id)
        and worker.organization_id == cfg.concierge_claude_max_organization_id
        and worker.organization_id == snapshot.organization_id
        and worker.workspace_id == snapshot.workspace_id
        and type(snapshot.grant_micros) is int
        and snapshot.grant_micros == claude_budget.CAP_MICROS
        and type(snapshot.remaining_micros) is int
        and 0 <= snapshot.remaining_micros <= snapshot.grant_micros
        and type(snapshot.covered_usage_micros) is int
        and 0 <= snapshot.covered_usage_micros <= snapshot.grant_micros - snapshot.remaining_micros
        and type(snapshot.purchased_micros) is int
        and snapshot.purchased_micros == 0
        and snapshot.auto_reload is False
        and snapshot.paid_fallback is False
        and 0 < RESERVE_MICROS <= 10_000
    ):
        return None
    return end, opening, True


async def _warn(db, row, now):
    """An external balance drop can precede all local spending thresholds."""
    sent, pending = claude_budget._codes(row.notices), claude_budget._codes(row.pending)
    if _LOW in sent:
        return
    if _LOW in pending and row.notice_retry_at and claude_budget._utc(row.notice_retry_at) > now:
        return
    pending.add(_LOW)
    row.pending = claude_budget._encode(pending)
    try:
        async with db.begin_nested():
            if not await claude_alerts.notify(db, _LOW):
                raise RuntimeError("Private Claude alert unavailable")
    except Exception:
        row.notice_retry_at = now + claude_budget._RETRY
        return
    row.notices = claude_budget._encode(sent | {_LOW})
    row.pending = claude_budget._encode(pending - {_LOW})
    row.notice_retry_at = None


def _remaining(row, snapshot):
    # A repeated observation cannot restore locally spent credit.
    return min(
        claude_budget.CAP_MICROS - row.opening_micros - row.used_micros,
        snapshot.remaining_micros - (row.used_micros - snapshot.covered_usage_micros),
    )


async def _check(db, now, snapshot, worker, *, hold, recheck=False, failure=None):
    grant = _verified(now, snapshot, worker)
    if not grant:
        return False
    row = await claude_budget._locked(db, grant, create=not recheck)
    if not row or claude_budget._state(row, grant, now) == "unconfigured":
        return False
    if snapshot.covered_usage_micros > row.used_micros:
        return False
    # A failed or delivered 20% warning latches this channel off for this grant.
    remaining = _remaining(row, snapshot)
    if not row.stop_reason and (
        remaining <= FLOOR_MICROS
        or _LOW in claude_budget._codes(row.notices)
        or _LOW in claude_budget._codes(row.pending)
    ):
        await _warn(db, row, now)
        return False
    await claude_budget._notices(db, row, grant, now, failure=failure)
    if claude_budget._state(row, grant, now) != "ready":
        return False
    if recheck:
        return row.held_micros >= RESERVE_MICROS and remaining - row.held_micros >= FLOOR_MICROS
    if remaining - row.held_micros - RESERVE_MICROS < FLOOR_MICROS:
        return False
    if hold:
        row.held_micros += RESERVE_MICROS
    return True


async def reserve(
    db: AsyncSession, now: datetime, snapshot: MaxBalance | None, *, worker: WorkerIdentity | None
) -> bool:
    """Hold up to one cent for one eligible, uniquely claimed work item."""
    return await _check(db, now, snapshot, worker, hold=True)


async def can_dispatch(
    db: AsyncSession, now: datetime, snapshot: MaxBalance | None, *, worker: WorkerIdentity | None
) -> bool:
    """Recheck after committing the worker's receipt and hold. No new debit.

    The caller must also recheck the specific receipt, consent and ownership.
    This aggregate ledger alone cannot identify whose hold is outstanding.
    """
    return await _check(db, now, snapshot, worker, hold=False, recheck=True)


async def maintain(
    db: AsyncSession, now: datetime, snapshot: MaxBalance | None, *, worker: WorkerIdentity | None
) -> bool:
    """Idle check and owner bell retry. No reservation or credential exchange."""
    if not _verified(now, snapshot, worker):
        # Even if the balance feed goes offline, keep retrying an already
        # observed low-credit warning. Never create a grant or allow spend.
        grant = claude_budget._grant(settling=True)
        if grant and _aware(now) and now < grant[0]:
            row = await claude_budget._locked(db, grant, create=False)
            if row and not row.stop_reason and _LOW in claude_budget._codes(row.pending):
                await _warn(db, row, now)
        return False
    return await _check(db, now, snapshot, worker, hold=False)


async def settle(
    db: AsyncSession,
    now: datetime,
    cost_micros: int | None,
    status: Status,
    snapshot: MaxBalance,
    *,
    worker: WorkerIdentity | None,
) -> None:
    """Account for an existing hold even after expiry or loss of authorization."""
    grant = claude_budget._grant(settling=True)
    if (
        not grant
        or type(snapshot) is not MaxBalance
        or snapshot.expires_at != grant[0]
        or not _aware(now)
    ):
        return
    row = await claude_budget._locked(db, grant, create=False)
    if not row or row.held_micros < RESERVE_MICROS:
        return
    # Preserve the shared ledger's uncertain-charge policy. Its standard
    # settle() checks WIF before notices, which is a separate worker identity.
    if (
        type(cost_micros) is not int
        or not 0 <= cost_micros <= RESERVE_MICROS
        or status not in ("ok", "fallback", "unavailable", "exhausted", "invalid_auth", "limited")
    ):
        cost_micros = RESERVE_MICROS
        if status not in ("invalid_auth", "exhausted"):
            status = "uncertain"
    row.held_micros -= RESERVE_MICROS
    row.used_micros += cost_micros
    failure = None
    if status in ("invalid_auth", "exhausted"):
        row.stop_reason = row.stop_reason or status
    elif status != "ok" and not (status == "fallback" and cost_micros == 0):
        failure = "provider"
        row.pause_until = max(
            claude_budget._utc(row.pause_until) or now, now + claude_budget._RETRY
        )
    await db.flush()
    if not _verified(now, snapshot, worker):
        # A call admitted with fresh evidence may finish just after expiry
        # of that observation. Never lose the low-credit warning in this gap.
        if (
            not row.stop_reason
            and now < grant[0]
            and _verified(snapshot.observed_at, snapshot, worker)
            and snapshot.observed_at <= now
            and _remaining(row, snapshot) <= FLOOR_MICROS
        ):
            await _warn(db, row, now)
            return
        await claude_budget._notices(db, row, grant, now, failure=failure)
        return
    await _check(db, now, snapshot, worker, hold=False, failure=failure)
