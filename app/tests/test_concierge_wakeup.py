"""Synthetic, observer-only proof. No model, provider, real records or outbound channel."""

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from app.models.concierge import Conversation, Event
from app.services.concierge import state, worker
from app.services.concierge.channels import BUSINESS_LINE
from app.services.concierge.wakeup import QueueWakeup
from app.tests.test_concierge_api import HELP, choices
from app.tests.test_concierge_api import room as room
from app.tests.test_ultraflex_sessions import database as database
from app.tests.test_ultraflex_sessions import staged_app as staged_app


async def quiet(signal):
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(signal.wait(), 0.03)


async def test_consent_wakes_waiter_and_duplicate_does_not(room):
    client, db, _, secured, _ = room
    signal = QueueWakeup()
    with signal.observe(db):
        assert (await client.post(HELP + "/preferences", json=choices(secured))).status_code == 200
        await quiet(signal)
        data = choices(secured, sms=True, whatsapp=True)
        waiting = asyncio.create_task(signal.wait())
        await asyncio.sleep(0)
        assert (await client.post(HELP + "/preferences", json=data)).status_code == 200
        assert await asyncio.wait_for(waiting, 1) is None
        assert (await client.post(HELP + "/preferences", json=data)).status_code == 409
        await quiet(signal)
        assert await db.scalar(select(func.count()).where(Event.kind == "welcome")) == 1
        assert await db.scalar(select(Event.state).where(Event.kind == "welcome")) == "draft"
        assert await worker.reserve(db, datetime.now(UTC)) is None


async def test_inbound_replay_wrong_sender_and_stop(room):
    client, db, _, secured, _ = room
    assert (
        await client.post(HELP + "/preferences", json=choices(secured, sms=True))
    ).status_code == 200
    intake = await db.scalar(select(state.Intake))
    params = dict(
        phone="+12025550104",
        to=BUSINESS_LINE,
        client_id=intake.client_id,
        provider="synthetic",
        reference="a",
        intent="status",
        now=datetime.now(UTC),
    )
    signal = QueueWakeup()
    with signal.observe(db):
        await state.inbound(db, **{**params, "phone": "+12025550106"})
        await db.commit()
        await quiet(signal)
        await state.inbound(db, **params)
        await db.flush()
        await quiet(signal)
        await db.commit()
        assert await asyncio.wait_for(signal.wait(), 1) is None
        await state.inbound(db, **params)
        await db.commit()
        await quiet(signal)
        await state.inbound(db, **{**params, "reference": "b", "intent": "stop"})
        await db.commit()
        await quiet(signal)
        assert await db.scalar(select(Conversation.status)) == "suppressed"
        assert await worker.reserve(db, datetime.now(UTC)) is None


async def test_rollback_savepoints_and_burst(room):
    client, db, _, secured, _ = room
    assert (
        await client.post(HELP + "/preferences", json=choices(secured, sms=True))
    ).status_code == 200
    signal = QueueWakeup()
    with signal.observe(db):

        async def queue():
            row = await db.scalar(select(Conversation))
            await state.enqueue(db, row, "inbound", datetime.now(UTC))
            await db.flush()

        await queue()
        await db.rollback()
        await db.commit()
        await quiet(signal)
        savepoint = await db.begin_nested()
        await queue()
        await savepoint.rollback()
        await db.commit()
        await quiet(signal)
        async with db.begin_nested():
            await queue()
        await quiet(signal)
        await db.commit()
        assert await asyncio.wait_for(signal.wait(), 1) is None
        for _ in range(3):
            await queue()
            await db.commit()
        assert await asyncio.wait_for(signal.wait(), 1) is None
        await quiet(signal)
        assert await worker.reserve(db, datetime.now(UTC)) is None
