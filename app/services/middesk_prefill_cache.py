"""Reuse Smart Populate results without keeping raw EINs or provider payloads."""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID
from weakref import WeakValueDictionary

from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app import request_context
from app.models.middesk_prefill_cache import MiddeskPrefillCacheEntry
from app.services import middesk_prefill
from app.services.middesk_prefill import PrefillResult

log = logging.getLogger(__name__)
MATCH_TTL = timedelta(days=30)
NO_MATCH_TTL = timedelta(hours=1)
UNAVAILABLE_TTL = timedelta(seconds=30)
_TTL = {"matched": MATCH_TTL, "no_match": NO_MATCH_TTL, "unavailable": UNAVAILABLE_TTL}
_PURGE_BATCH = 100
_LOCAL_LOCKS: WeakValueDictionary[tuple[int, str], asyncio.Lock] = WeakValueDictionary()


def _now() -> datetime:
    return datetime.now(UTC)


def _fingerprint(ein: str, key: str, *, firm_id: UUID | None) -> str:
    if firm_id is None:
        namespace = "qc-ultraflex-public-middesk-prefill-v1"
    else:
        namespace = f"qc-partner-middesk-prefill-v1:{firm_id}"
    return hmac.digest(key.encode(), f"{namespace}:{ein}".encode(), "sha256").hex()


@asynccontextmanager
async def _serialized_lookup(db: AsyncSession, fingerprint: str):
    if db.get_bind().dialect.name == "postgresql":
        lock_id = int.from_bytes(bytes.fromhex(fingerprint[:16]), "big", signed=True)
        await db.execute(select(func.pg_advisory_xact_lock(lock_id)))
        yield
        return
    lock_key = (id(asyncio.get_running_loop()), fingerprint)
    lock = _LOCAL_LOCKS.setdefault(lock_key, asyncio.Lock())
    async with lock:
        yield


@asynccontextmanager
async def _cache_transaction(db: AsyncSession, fingerprint: str, *, caller_transaction: bool):
    if caller_transaction:
        # Use a savepoint so cache errors leave the draft request usable.
        async with db.begin_nested(), _serialized_lookup(db, fingerprint):
            yield
        return
    async with _serialized_lookup(db, fingerprint):
        yield
        await db.commit()


async def _prune_expired(db: AsyncSession, now: datetime) -> None:
    entry = MiddeskPrefillCacheEntry
    expired = select(entry.fingerprint).where(entry.expires_at <= now).order_by(entry.expires_at).limit(_PURGE_BATCH)
    if db.get_bind().dialect.name == "postgresql":
        expired = expired.with_for_update(skip_locked=True)
    await db.execute(
        delete(entry).where(entry.fingerprint.in_(expired)).execution_options(synchronize_session=False)
    )


async def lookup_cached(
    db: AsyncSession, ein: str, key: str, *, firm_id: UUID | None = None,
) -> PrefillResult:
    """Reuse a normalized EIN's result within the calling workspace until it expires."""
    fingerprint = _fingerprint(ein, key, firm_id=firm_id)
    scope = "Partner" if firm_id is not None else "Public"
    trace = request_context.request_id()
    if not re.fullmatch(r"[0-9a-f]{32}", trace):
        trace = "-"
    try:
        async with _cache_transaction(db, fingerprint, caller_transaction=firm_id is not None):
            # Keep concurrent pruning on other EINs from deleting this row while it refreshes.
            entry = await db.get(
                MiddeskPrefillCacheEntry, fingerprint, populate_existing=True, with_for_update=True
            )
            now = _now()
            if entry is not None:
                expires = entry.expires_at
                if expires.replace(tzinfo=expires.tzinfo or UTC) > now:
                    result = PrefillResult.model_validate(entry.result)
                    log.info("%s Middesk prefill cache hit request_id=%s status=%s", scope, trace, result.status)
                    return result

            result = await middesk_prefill.lookup(ein, key)
            log.info("%s Middesk prefill upstream result request_id=%s status=%s", scope, trace, result.status)
            now = _now()
            if entry is None:
                entry = MiddeskPrefillCacheEntry(fingerprint=fingerprint)
                db.add(entry)
            entry.result = result.model_dump(mode="json")
            entry.expires_at = now + _TTL[result.status]
            await db.flush()
            await _prune_expired(db, now)
            return result
    except (SQLAlchemyError, ValidationError):
        if firm_id is None:
            await db.rollback()
        log.warning("%s Middesk prefill cache unavailable request_id=%s", scope, trace)
        return PrefillResult(status="unavailable")
