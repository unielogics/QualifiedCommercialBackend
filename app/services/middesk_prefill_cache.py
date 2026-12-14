"""Reuse exact UltraFlex observations without returning the private provider payload."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from weakref import WeakValueDictionary

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app import request_context
from app.models.middesk_prefill_cache import MiddeskPrefillCacheEntry, MiddeskPrefillSnapshot
from app.models.ultraflex_draft import UltraFlexDraft
from app.services import middesk_prefill, secure_ssns
from app.services.middesk_prefill import BusinessSuggestions, PrefillResult
from app.services.resource_assessments import _secret

log = logging.getLogger(__name__)
MATCH_TTL = timedelta(days=30)
NO_MATCH_TTL = timedelta(hours=1)
UNAVAILABLE_TTL = timedelta(seconds=30)
_TTL = {"matched": MATCH_TTL, "no_match": NO_MATCH_TTL, "unavailable": UNAVAILABLE_TTL}
_PURGE_BATCH = 100
_ARCHIVE_KEY_ID = uuid5(NAMESPACE_URL, "https://qualifiedcommercial.com/ultraflex/middesk-source-archive/v1")
_LOCAL_LOCKS: WeakValueDictionary[tuple[int, str], asyncio.Lock] = WeakValueDictionary()


def _now() -> datetime:
    return datetime.now(UTC)


def _fingerprint(ein: str, key: str, *, firm_id: UUID | None) -> str:
    if firm_id is None:
        namespace = "qc-ultraflex-public-middesk-prefill-v1"
    else:
        namespace = f"qc-partner-middesk-prefill-v1:{firm_id}"
    return hmac.digest(key.encode(), f"{namespace}:{ein}".encode(), "sha256").hex()


def _ein_fingerprint(ein: str) -> str:
    # Independent of the provider credential so key rotation does not alter source ownership.
    return hmac.digest(_secret(), b"qc:middesk-prefill-ein:v1:" + ein.encode("ascii"), "sha256").hex()


def _archive_context(lookup_id: UUID, ein_fingerprint: str) -> bytes:
    return b"qc:middesk-prefill-archive:v1:" + lookup_id.bytes + bytes.fromhex(ein_fingerprint)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=value.tzinfo or UTC)


def _snapshot_result(snapshot: MiddeskPrefillSnapshot) -> PrefillResult:
    return PrefillResult(
        status="matched", suggestions=BusinessSuggestions.model_validate(snapshot.suggestions),
        lookup_id=snapshot.id, fetched_at=_utc(snapshot.fetched_at),
    )


async def bind_snapshot(db: AsyncSession, lookup_id: UUID, normalized_ein: str) -> MiddeskPrefillSnapshot | None:
    """Read a reviewed observation only for its own EIN and lock it while the draft attaches."""
    if not re.fullmatch(r"[0-9]{9}", normalized_ein):
        return None
    snapshot = await db.scalar(
        select(MiddeskPrefillSnapshot).where(
            MiddeskPrefillSnapshot.id == lookup_id,
            MiddeskPrefillSnapshot.ein_fingerprint == _ein_fingerprint(normalized_ein),
            MiddeskPrefillSnapshot.fetched_at > _now() - MATCH_TTL,
        ).with_for_update()
    )
    return snapshot if snapshot is not None and snapshot.suggestions.get("legal_name") else None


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


async def _prune_snapshots(db: AsyncSession, now: datetime) -> None:
    entry = MiddeskPrefillCacheEntry
    snapshot = MiddeskPrefillSnapshot
    stale_snapshots = (
        select(snapshot.id).where(
            snapshot.fetched_at <= now - MATCH_TTL,
            ~select(entry.fingerprint).where(entry.snapshot_id == snapshot.id).exists(),
            ~select(UltraFlexDraft.id).where(UltraFlexDraft.middesk_prefill_id == snapshot.id).exists(),
        ).order_by(snapshot.fetched_at).limit(_PURGE_BATCH)
    )
    if db.get_bind().dialect.name == "postgresql":
        stale_snapshots = stale_snapshots.with_for_update(skip_locked=True)
    await db.execute(
        delete(snapshot).where(snapshot.id.in_(stale_snapshots)).execution_options(synchronize_session=False)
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
            if entry is not None and _utc(entry.expires_at) > now:
                cached = PrefillResult.model_validate(entry.result)
                if firm_id is not None or cached.status != "matched":
                    log.info("%s Middesk prefill cache hit request_id=%s status=%s", scope, trace, cached.status)
                    return cached
                if entry.snapshot_id:
                    snapshot = await db.get(MiddeskPrefillSnapshot, entry.snapshot_id)
                    if (
                        snapshot is not None and snapshot.suggestions.get("legal_name")
                        and hmac.compare_digest(snapshot.ein_fingerprint, _ein_fingerprint(ein))
                    ):
                        log.info("Public Middesk prefill cache hit request_id=%s status=matched", trace)
                        return _snapshot_result(snapshot)

            snapshot_id = None
            if firm_id is not None:
                result = await middesk_prefill.lookup(ein, key)
            else:
                result, snapshot_id = await _fetch_source_snapshot(db, ein, key)
            log.info("%s Middesk prefill upstream result request_id=%s status=%s", scope, trace, result.status)
            now = _now()
            if entry is None:
                entry = MiddeskPrefillCacheEntry(fingerprint=fingerprint)
                db.add(entry)
            entry.snapshot_id = snapshot_id
            # Keep the safe shape readable by an older server during deployment rollback.
            entry.result = result.model_dump(mode="json", exclude={"lookup_id", "fetched_at"})
            entry.expires_at = now + _TTL[result.status]
            await db.flush()
            await _prune_expired(db, now)
            if firm_id is None:
                await _prune_snapshots(db, now)
            return result
    except (HTTPException, SQLAlchemyError, ValidationError, ValueError):
        if firm_id is None:
            await db.rollback()
        log.warning("%s Middesk prefill cache unavailable request_id=%s", scope, trace)
        return PrefillResult(status="unavailable")


async def _fetch_source_snapshot(db: AsyncSession, ein: str, key: str) -> tuple[PrefillResult, UUID | None]:
    # Prepare encryption before requesting data. Old normalized matches have no
    # source snapshot, so their next explicit lookup also takes this path.
    source_key = _ein_fingerprint(ein)
    cipher = await asyncio.to_thread(secure_ssns._file_cipher, _ARCHIVE_KEY_ID, create=True)
    captured = await middesk_prefill.capture_source(ein, key)
    result = captured.result
    if captured.raw_body is None:
        if result.status == "matched":
            raise ValueError("Matched prefill observation missing its source body")
        return result, None
    lookup_id = uuid4()
    nonce = os.urandom(12)
    snapshot = MiddeskPrefillSnapshot(
        id=lookup_id, ein_fingerprint=source_key, fetched_at=_now(),
        suggestions=result.suggestions.model_dump(mode="json") if result.suggestions else {},
        encrypted_body=nonce + cipher.encrypt(nonce, captured.raw_body, _archive_context(lookup_id, source_key)),
    )
    db.add(snapshot)
    await db.flush()
    return (_snapshot_result(snapshot) if result.suggestions else result), snapshot.id
