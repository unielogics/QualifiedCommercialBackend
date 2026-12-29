"""Offline synthetic results only. No providers, customer records or dispatch."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db import Base
from app.models.concierge import Conversation, Event
from app.services import ultraflex_verification
from app.services.concierge import followup_log as log
from app.services.concierge import state

NOW = datetime(2026, 1, 5, 12, tzinfo=UTC)
SECOND = timedelta(seconds=1)
FAKE = {"provider": "synthetic", "reference": "checkin-0001"}


@pytest.fixture
async def db(monkeypatch):
    monkeypatch.setattr(ultraflex_verification, "_secret", lambda: b"fictional-test-key")
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                Base.metadata.create_all, tables=[Conversation.__table__, Event.__table__]
            )
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session
    finally:
        await engine.dispose()


async def queued(db, channel="sms", status="reserved"):
    row = Conversation(
        intake_id=uuid4(), program=state.PROGRAM, locale="es", recipient_key="private-key",
        last_action="preferences", last_action_at=NOW, sms=channel == "sms",
        whatsapp=channel == "whatsapp",
    )
    db.add(row)
    await db.flush()
    grant = state.record(db, row, "auto_grant", NOW, disclosure="fixture")
    grant.channel = channel
    event = state.record(db, row, "auto_reminder", NOW + SECOND, dedupe="auto_reminder")
    event.channel, event.state, event.next_at = channel, status, NOW + 60 * SECOND
    await db.commit()
    return row, event


@pytest.mark.parametrize("channel", ["sms", "whatsapp", "email"])
@pytest.mark.parametrize("first", ["delivered", "reply"])
async def test_linked_delivery_and_reply_are_distinct_and_idempotent(db, channel, first):
    row, event = await queued(db, channel)
    assert await log.record_result(db, row, event, NOW + 2 * SECOND, status="accepted", **FAKE)
    await db.commit()
    assert event.state == "accepted" and event.next_at is None
    assert len(event.receipt) == 64 and FAKE["reference"] not in event.receipt
    assert not await log.record_result(db, row, event, NOW + 3 * SECOND, status="failed")
    second = "delivered" if first == "reply" else "reply"
    for index, status in enumerate((first, second), start=3):
        params = {**FAKE, "channel": channel, "now": NOW + index * SECOND}
        assert await log.receipt(db, **params, status=status)
        await db.commit()
        if index == 3 and first == "reply":
            assert event.state == "accepted"  # no inferred delivery
        assert not await log.receipt(db, **params, status=status)
        assert not await log.receipt(db, **params, status="failed")
    assert not await log.receipt(db, **FAKE, channel=channel, status="received", now=NOW + 7 * SECOND)
    assert not row.accepted_at and not row.delivered_at and not row.reply_at
    assert event.state == "delivered" and event.answered_at
    items = await log.timeline(db, row.intake_id)
    assert [item["kind"] for item in items] == [
        f"auto_{second}", f"auto_{first}", "auto_accepted", "auto_reminder", "auto_grant"
    ]
    assert [i["status"] for i in items[:3]] == [second, first, "accepted"]
    assert all(i["channel"] == channel and i["at"].utcoffset() == timedelta(0) for i in items)
    assert all(set(i) == {"channel", "kind", "at", "status"} for i in items)
    for value in (FAKE["reference"], event.receipt, str(row.intake_id), row.recipient_key, "synthetic"):
        assert value not in str(items)


@pytest.mark.parametrize(("result", "expected"), [
    ("uncertain", "uncertain"), ("unknown", "uncertain"), ("failed", "failed"),
    ("blocked", "blocked"), ("accepted", "uncertain"),
])
async def test_no_replay_after_terminal_or_unconfirmed_results(db, result, expected):
    row, event = await queued(db, status="draft" if result == "blocked" else "reserved")
    assert await log.record_result(db, row, event, NOW + 2 * SECOND, status=result)
    await db.commit()
    assert event.state == expected and event.next_at is None
    assert not event.provider and not event.receipt
    assert not await log.record_result(db, row, event, NOW + 3 * SECOND, status="accepted", **FAKE)
    assert not await log.receipt(db, channel="sms", status="delivered", now=NOW + 5 * SECOND, **FAKE)
    assert len(await log.timeline(db, row.intake_id)) == 3


async def test_receipts_require_matching_channel_reference_provider_and_order(db):
    row, event = await queued(db)
    now = NOW + 3 * SECOND
    assert await log.record_result(db, row, event, now, status="accepted", **FAKE)
    good = {**FAKE, "channel": "sms", "status": "delivered", "now": now + SECOND}
    for override in (
        {"channel": "email"}, {"reference": "other"}, {"provider": "android"},
        {"reference": event.receipt}, {"provider": "auto:synthetic"}, {"reference": None},
        {"now": now - SECOND}, {"now": now.replace(tzinfo=None)}, {"status": "accepted"},
    ):
        assert not await log.receipt(db, **{**good, **override})
    assert event.state == "accepted" and not event.answered_at
    assert await log.receipt(db, **{**good, "status": "failed"})
    assert not await log.receipt(db, **good)
    assert not await log.receipt(db, **{**good, "status": "reply"})
    assert event.state == "failed" and not event.next_at


async def test_cross_file_receipt_reuse_cannot_retarget_a_callback(db):
    row, event = await queued(db)
    other, other_event = await queued(db, "email")
    now = NOW + 3 * SECOND
    assert not await log.record_result(db, other, event, now, status="accepted", **FAKE)
    assert await log.record_result(db, row, event, now, status="accepted", **FAKE)
    assert await log.record_result(db, other, other_event, now, status="accepted", **FAKE)
    await db.commit()
    assert other_event.state == "uncertain" and not other_event.receipt and not other_event.next_at
    assert not await log.receipt(db, channel="email", now=now, status="delivered", **FAKE)
    assert await log.receipt(db, channel="sms", now=now, status="delivered", **FAKE)
    assert event.state == "delivered"
    assert (await log.timeline(db, other.intake_id))[0]["status"] == "uncertain"


async def test_same_tick_receipts_sort_after_their_originating_action(db):
    row, event = await queued(db)
    now = NOW + SECOND
    assert await log.record_result(db, row, event, now, status="accepted", **FAKE)
    for status in ("delivered", "reply"):
        assert await log.receipt(db, channel="sms", now=now, status=status, **FAKE)
    assert [i["kind"] for i in await log.timeline(db, row.intake_id)] == [
        "auto_reply", "auto_delivered", "auto_accepted", "auto_reminder", "auto_grant"
    ]


@pytest.mark.parametrize("override", [
    {"provider": "twilio"}, {"provider": "evolution"}, {"provider": "ses"},
    {"reference": "fixture@example.test"}, {"reference": "private\nmessage"},
    {"reference": "a" * 161}, {"reference": ["body"]},
])
async def test_unapproved_provider_and_bad_reference_are_never_persisted(db, override):
    row, event = await queued(db)
    assert await log.record_result(
        db, row, event, NOW + 3 * SECOND, status="accepted", **{**FAKE, **override}
    )
    assert event.state == "uncertain" and not event.receipt and not event.provider
    assert not await db.scalar(select(Event.id).where(Event.receipt.is_not(None)))


async def test_no_acceptance_for_pending_draft_cancelled_or_unrelated_events(db):
    for status in ("pending", "draft", "cancelled"):
        row, event = await queued(db, status=status)
        assert not await log.record_result(db, row, event, NOW + 2 * SECOND, status="accepted", **FAKE)
        assert event.state == status
    row, event = await queued(db)
    event.kind = "welcome"
    await db.commit()
    assert not await log.record_result(db, row, event, NOW + 2 * SECOND, status="accepted", **FAKE)
    assert event.state == "reserved"


async def test_late_receipt_never_reopens_revoked_application_and_timeline_is_bounded(db):
    row, event = await queued(db)
    assert await log.record_result(db, row, event, NOW + 2 * SECOND, status="accepted", **FAKE)
    for i in range(3, 26):
        state.record(db, row, "response_attempt", NOW + i * SECOND, actor=uuid4())
    state.record(db, row, "private", NOW + 30 * SECOND).channel = "sms"
    state.record(db, row, "auto_grant", NOW + 31 * SECOND).channel = "private"
    state.record(db, row, "auto_grant", NOW + 32 * SECOND).state = "private"
    state.record(db, row, "auto_revoke", NOW + 33 * SECOND).channel = "sms"
    row.status, row.handoff, row.sms = "suppressed", True, False
    await db.commit()
    assert await log.receipt(db, channel="sms", now=NOW + 34 * SECOND, status="received", **FAKE)
    assert row.status == "suppressed" and row.handoff and not row.sms
    assert not event.next_at and not row.reply_at
    rows = await log.timeline(db, row.intake_id)
    assert len(rows) == 20 and "private" not in str(rows)
    assert [r["kind"] for r in rows[:3]] == ["auto_reply", "auto_revoke", "response_attempt"]
    assert rows == sorted(rows, key=lambda item: item["at"], reverse=True)
    assert not await log.timeline(db, uuid4())
