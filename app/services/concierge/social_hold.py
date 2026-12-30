"""Durable QC native-send holds. No actor identifiers, tokens or automatic resets."""

from datetime import datetime
from hashlib import sha256

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.concierge import SocialPrincipal
from app.services.concierge import social_alerts

_CHANNELS = {"messenger": 1, "instagram": 2}


def _key(channel: str) -> str:
    # These are public control names, never sender HMACs. Changing a routing
    # secret, access token or company asset cannot silently re-enable a channel.
    return sha256(b"qc:concierge:native-hold:v1:" + channel.encode("ascii")).hexdigest()


async def _lock(db: AsyncSession, channel: str) -> None:
    # Lock even when no row exists. Wait and read in separate statements so a
    # competing worker observes the preceding commit at READ COMMITTED.
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(select(func.pg_advisory_xact_lock(359, _CHANNELS[channel])))
    else:
        # Local SQLite ignores FOR UPDATE. A no-op write takes its writer lock.
        await db.execute(
            update(SocialPrincipal)
            .where(SocialPrincipal.key == _key(channel))
            .values(paused=SocialPrincipal.paused)
            .execution_options(synchronize_session=False)
        )


async def _read(db: AsyncSession, channel: str, *, lock: bool) -> SocialPrincipal | None:
    if lock:
        await _lock(db, channel)
    return await db.get(
        SocialPrincipal, _key(channel), populate_existing=True, with_for_update=lock
    )


def _held(row: SocialPrincipal | None, channel: str) -> bool:
    # A malformed control must never enable a send or mutate a real account.
    return row is not None and (
        row.paused
        or row.suppressed
        or row.channel != channel
        or row.intake_id is not None
        or row.linked_at is not None
    )


async def blocked(db: AsyncSession, channel: str, *, lock: bool = False) -> bool:
    """Read early without locking. Pass lock=True for the final dispatch check.

    Order: sender, receipt and file locks, channel, then any owner notification.
    Keep the final check, bounded send, hold and commit in one transaction.
    """
    if type(channel) is not str or channel not in _CHANNELS:
        return True
    return _held(await _read(db, channel, lock=lock), channel)


async def hold(db: AsyncSession, channel: str, reason: str, now: datetime) -> bool:
    """Record only the first channel restriction or throttle. The caller owns commit."""
    if (
        type(channel) is not str
        or channel not in _CHANNELS
        or type(reason) is not str
        or reason not in ("restricted", "limited")
    ):
        return False
    row = await _read(db, channel, lock=True)
    if _held(row, channel):
        return False
    if row is None:
        row = SocialPrincipal(key=_key(channel), channel=channel)
        db.add(row)
    row.paused = True
    row.last_reply_at = now
    await db.flush()

    # A failed or unroutable owner bell must not roll back the channel hold.
    try:
        async with db.begin_nested():
            if not await social_alerts.notify(db, channel, hold=True):
                raise RuntimeError("Owner bell unavailable")
    except Exception:
        pass
    return True
