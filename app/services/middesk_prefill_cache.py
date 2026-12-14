"""Reuse public UltraFlex results without keeping raw EINs or provider payloads."""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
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


def _fingerprint(ein: str, key: str) -> str:
    # Scope to this public form and this production credential.
    message = ("qc-ultraflex-public-middesk-prefill-v1:" + ein).encode()
    return hmac.digest(key.encode(), message, "sha256").hex()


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


async def _prune_expired(db: AsyncSession, now: datetime) -> None:
    entry = MiddeskPrefillCacheEntry
    expired = select(entry.fingerprint).where(entry.expires_at <= now).order_by(entry.expires_at).limit(_PURGE_BATCH)
    if db.get_bind().dialect.name == "postgresql":
        expired = expired.with_for_update(skip_locked=True)
    await db.execute(
        delete(entry).where(entry.fingerprint.in_(expired)).execution_options(synchronize_session=False)
    )


async def lookup_cached(db: AsyncSession, ein: str, key: str) -> PrefillResult:
    """Look up a normalized EIN at most once while its cached result is fresh."""
    fingerprint = _fingerprint(ein, key)
    trace = request_context.request_id()
    if not re.fullmatch(r"[0-9a-f]{32}", trace):
        trace = "-"
    try:
        async with _serialized_lookup(db, fingerprint):
            # Keep concurrent pruning on other EINs from deleting this row while it refreshes.
            entry = await db.get(
                MiddeskPrefillCacheEntry, fingerprint, populate_existing=True, with_for_update=True
            )
            now = _now()
            if entry is not None:
                expires = entry.expires_at
                if expires.replace(tzinfo=expires.tzinfo or UTC) > now:
                    result = PrefillResult.model_validate(entry.result)
                    await db.commit()
                    log.info("Public Middesk prefill cache hit request_id=%s status=%s", trace, result.status)
                    return result

            result = await middesk_prefill.lookup(ein, key)
            log.info("Public Middesk prefill upstream result request_id=%s status=%s", trace, result.status)
            now = _now()
            if entry is None:
                entry = MiddeskPrefillCacheEntry(fingerprint=fingerprint)
                db.add(entry)
            entry.result = result.model_dump(mode="json")
            entry.expires_at = now + _TTL[result.status]
            await db.flush()
            await _prune_expired(db, now)
            await db.commit()
            return result
    except (SQLAlchemyError, ValidationError):
        await db.rollback()
        log.warning("Public Middesk prefill cache unavailable request_id=%s", trace)
        return PrefillResult(status="unavailable")
