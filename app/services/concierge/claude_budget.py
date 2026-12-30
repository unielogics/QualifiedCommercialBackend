"""Single authorized Claude cycle, in integer micro-USD.

The caller commits the hold before I/O and settles each durable attempt once.
A lost attempt remains fully encumbered until the worker reconciles it as
uncertain. Neither the clock nor a configuration change replenishes credit.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.concierge import ClaudeCycle
from app.services.concierge import claude_alerts, claude_identity
from app.services.concierge.claude_api import RESERVE_MICROS, Status

CAP_MICROS = 100_000_000
_CENT = 10_000
_RETRY = timedelta(seconds=60)
_THRESHOLDS = claude_alerts.THRESHOLDS
_REASONS = ("exhausted", "setup", "budget", "provider", *_THRESHOLDS)
_HARD_STOPS = {"invalid_auth": "setup", "exhausted": "exhausted", "budget": "budget"}


def _utc(stamp):
    # SQLite reads UTC columns back as naive datetimes.
    return stamp.replace(tzinfo=stamp.tzinfo or UTC).astimezone(UTC) if stamp else None


def _max_only(cfg, end: datetime) -> bool:
    """Require an independent verification of provider-side cutoff for this grant.

    This is an operator attestation, not a live read of Anthropic's balance.
    Production inference also requires an isolated identity in the linked org.
    """
    until = getattr(cfg, "concierge_claude_max_only_until", None)
    if not isinstance(until, datetime) or until.utcoffset() is None or until != end:
        return False
    org = getattr(cfg, "concierge_claude_max_organization_id", "")
    return bool(
        getattr(cfg, "concierge_claude_wif_enabled", False)
        and org
        and org == getattr(cfg, "concierge_claude_wif_organization_id", None)
    )


def _grant(*, settling=False):
    cfg = get_settings()
    end = getattr(cfg, "concierge_claude_expires_at", None)
    opening = getattr(cfg, "concierge_claude_opening_cents", None)
    if not isinstance(end, datetime) or end.utcoffset() is None:
        return None
    if type(opening) is not int or not 0 <= opening * _CENT <= CAP_MICROS:
        return None
    verified = _max_only(cfg, end)
    if not verified and not settling:
        return None
    return end.astimezone(UTC), opening * _CENT, verified and claude_identity.configured(cfg)


async def _locked(db, grant, *, create):
    """Serialize reservations, settlement and bell delivery in the caller's transaction."""
    end, opening, _ = grant
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        # SQLite ignores SELECT FOR UPDATE. Acquire its write lock before reading.
        await db.execute(
            update(ClaudeCycle)
            .where(ClaudeCycle.ends_at == end)
            .values(held_micros=ClaudeCycle.held_micros)
            .execution_options(synchronize_session=False)
        )
    query = select(ClaudeCycle).limit(2).with_for_update().execution_options(populate_existing=True)
    rows = (await db.scalars(query)).all()
    if create and not rows:
        if dialect == "postgresql":
            # Two workers could start with different configuration. The second
            # must check for an existing grant after acquiring the initial lock.
            await db.execute(select(func.pg_advisory_xact_lock(351, 1)))
        if not await db.scalar(select(ClaudeCycle.ends_at).limit(1)):
            await db.execute(
                insert(ClaudeCycle)
                .values(ends_at=end, opening_micros=opening)
                .on_conflict_do_nothing(index_elements=[ClaudeCycle.ends_at])
            )
        rows = (await db.scalars(query)).all()
    return rows[0] if len(rows) == 1 and _utc(rows[0].ends_at) == end else None


def _codes(raw):
    return set((raw or "").split(",")).intersection(_REASONS)


def _encode(codes):
    return ",".join(code for code in _REASONS if code in codes)


def _remaining(row):
    return max(0, CAP_MICROS - row.opening_micros - row.used_micros - row.held_micros)


def _state(row, grant, now):
    if not grant or not row or row.opening_micros != grant[1]:
        return "unconfigured"
    if row.used_micros < 0 or row.held_micros < 0 or row.held_micros % RESERVE_MICROS:
        return "unconfigured"
    if now >= grant[0]:
        return "expired"
    # Do not start or resume a model call across the expiry boundary.
    if (
        row.stop_reason
        or grant[0] - now <= timedelta(seconds=15)
        or CAP_MICROS - row.opening_micros - row.used_micros < RESERVE_MICROS
    ):
        return "stopped"
    if not grant[2]:
        return "unconfigured"
    if row.pause_until and _utc(row.pause_until) > now:
        return "paused"
    return "busy" if _remaining(row) < RESERVE_MICROS else "ready"


async def _notices(db, row, grant, now, *, failure=None):
    """Only the highest current threshold is actionable when opening mid-cycle."""
    spent = row.opening_micros + row.used_micros
    if not row.stop_reason and (now >= grant[0] or CAP_MICROS - spent < RESERVE_MICROS):
        row.stop_reason = "budget"
    sent, pending = _codes(row.notices), _codes(row.pending)
    if row.stop_reason:
        pending = {_HARD_STOPS.get(row.stop_reason, "setup")}
    elif _state(row, grant, now) == "unconfigured":
        pending.add("setup")
    else:
        pending.discard("setup")
        if failure:
            pending.add(failure)
        # Keep a missed 20%-remaining warning until a successful owner bell.
        # A complete cutoff supersedes it with the stronger hard stop above.
        overdue = "80" in pending
        pending.difference_update(_THRESHOLDS)
        for threshold in _THRESHOLDS:
            if spent * 100 >= int(threshold) * CAP_MICROS:
                pending.add("80" if overdue else threshold)
                break
    pending -= sent
    new = pending - _codes(row.pending)
    urgent = bool(new and (row.stop_reason or new.intersection({"80", "90"})))
    row.pending = _encode(pending)
    if not pending:
        row.notice_retry_at = None
        return
    if not urgent and row.notice_retry_at and _utc(row.notice_retry_at) > now:
        return
    for reason in _REASONS:
        if reason not in pending:
            continue
        # A failed staff notification must never discard a hold or measured cost.
        try:
            async with db.begin_nested():
                if not await claude_alerts.notify(db, reason):
                    raise RuntimeError("Claude bell unavailable")
        except Exception:
            row.notice_retry_at = now + _RETRY
            return
        sent.add(reason)
        pending.remove(reason)
        row.notices, row.pending = _encode(sent), _encode(pending)
    row.notice_retry_at = None


async def reserve(db: AsyncSession, now: datetime) -> bool:
    """Hold one maximum-cost request. The worker owns rollout and enrollment checks."""
    grant = _grant()
    if not grant:
        return False
    row = await _locked(db, grant, create=True)
    if not row:
        return False
    now = _utc(now)
    await _notices(db, row, grant, now)
    if _state(row, grant, now) != "ready":
        return False
    row.held_micros += RESERVE_MICROS
    return True


async def settle(db: AsyncSession, now: datetime, cost_micros: int | None, status: Status) -> None:
    """Settle a previously held request, including late or uncertain outcomes."""
    # Revoking the attestation stops new reservations but must never erase
    # the cost of a request already dispatched under the previous approval.
    grant = _grant(settling=True)
    if not grant:
        return
    row = await _locked(db, grant, create=False)
    if not row or row.held_micros < RESERVE_MICROS:
        return
    now = _utc(now)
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
        row.pause_until = max(_utc(row.pause_until) or now, now + _RETRY)
    await _notices(db, row, grant, now, failure=failure)


async def maintain(db: AsyncSession, now: datetime) -> None:
    """Retry pending bells and check the opening balance and expiry even while idle."""
    grant = _grant()
    if grant:
        row = await _locked(db, grant, create=True)
        if row:
            await _notices(db, row, grant, _utc(now))


async def health(db: AsyncSession, now: datetime) -> dict:
    """Redacted snapshot for the admin route. No writes, credential probes or traffic."""
    grant = _grant()
    rows = (
        await db.scalars(select(ClaudeCycle).limit(2).execution_options(populate_existing=True))
    ).all()
    row = rows[0] if len(rows) == 1 else None
    if not rows and grant:
        row = ClaudeCycle(ends_at=grant[0], opening_micros=grant[1], used_micros=0, held_micros=0)
    if row and grant and _utc(row.ends_at) != grant[0]:
        grant = None
    state = _state(row, grant, _utc(now))
    reason = row.stop_reason if row else None
    return {
        "state": state,
        "expires_at": _utc(row.ends_at) if row else None,
        "cap_micros": CAP_MICROS,
        "opening_micros": row.opening_micros if row else 0,
        "used_micros": row.used_micros if row else 0,
        "held_micros": row.held_micros if row else 0,
        "remaining_micros": _remaining(row) if row and state != "unconfigured" else 0,
        "pause_until": _utc(row.pause_until) if row else None,
        "stop_reason": reason if reason in _HARD_STOPS else None,
        "pending_notice_count": len(_codes(row.pending)) if row else 0,
    }
