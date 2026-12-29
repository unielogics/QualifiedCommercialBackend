"""Actual public intake, fake transport availability, no provider or model calls."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.concierge import Conversation, Event
from app.models.user import User
from app.services.concierge import automatic_consent, channels, followup, state, worker
from app.tests.test_concierge_api import HELP, choices
from app.tests.test_concierge_api import room as room
from app.tests.test_ultraflex_sessions import database as database
from app.tests.test_ultraflex_sessions import staged_app as staged_app


@pytest.fixture
async def protected(room, monkeypatch):
    client, db, _, secured, _ = room
    sender = AsyncMock(side_effect=AssertionError("unexpected real transport"))
    monkeypatch.setattr(channels, "send_sms_checked", sender)
    monkeypatch.setattr(channels.Channels, "sms_ready", lambda self: True)
    monkeypatch.setattr(state, "coverage", lambda *args: True)
    monkeypatch.setattr(followup, "available", lambda draft: {"sms"})
    data = choices(secured, sms=True)
    path = HELP + "/preferences"
    # A forged future version on the old form cannot upgrade an applicant.
    assert (
        await client.post(
            path,
            json={
                **data,
                "disclosure_version": automatic_consent.DISCLOSURE,
            },
        )
    ).status_code == 422
    assert (await client.post(path, json=data)).status_code == 200
    row = await db.scalar(select(Conversation))
    assert row.status == "draft"
    assert not await worker.reserve(db, datetime.now(UTC))
    draft = await db.scalar(select(state.Draft))
    intake = await db.get(state.Intake, draft.intake_id)
    yield db, row, draft, intake, datetime.now(UTC) + timedelta(seconds=1)
    sender.assert_not_awaited()


async def test_reviewed_opt_in_preserves_staff_draft_on_real_inbound(protected):
    db, row, draft, intake, now = protected
    await state.inbound(
        db,
        phone=draft.phone,
        to=channels.BUSINESS_LINE,
        client_id=intake.client_id,
        provider="fixture",
        reference="one",
        intent="status",
        now=now,
    )
    await db.commit()
    reply = await db.scalar(select(Event).where(Event.kind == "inbound"))
    assert reply and reply.state == "draft" and reply.channel == "sms"
    assert state.utc(row.idle_at) == now + state.INACTIVITY
    assert not await worker.reserve(db, now)
    assert row.reply_at and not row.accepted_at
    # Even a stale pre-upgrade reservation cannot cross the send boundary.
    reply.channel, reply.state = "sms", "reserved"
    await db.commit()
    assert (
        await channels.Channels().send(
            db,
            channel="sms",
            draft=draft,
            intake=intake,
            text="fixture",
            key=reply.id,
        )
    ).status == "blocked"
    await worker.dispatch(db, (reply.id, intake.id), now)
    await db.commit()
    assert reply.state == "draft" and reply.attempts == 0


@pytest.mark.parametrize(
    "change",
    [
        "different_file",
        "other_channel",
        "legacy",
        "suppressed",
        "takeover",
        "callback",
        "late",
        "simultaneous",
        "unverified",
        "welcome",
        "inactive",
        "staff",
        "wrong_locale",
    ],
)
async def test_automated_reply_requires_prior_unique_current_grant(protected, change):
    db, row, draft, intake, now = protected
    await automatic_consent.save(db, row, draft, intake, {"sms"}, "es", now)
    await db.flush()
    grant = await db.scalar(select(Event).where(Event.kind == "auto_grant"))
    event = state.record(db, row, "inbound", now + timedelta(seconds=1))
    event.channel = "sms"
    await db.commit()
    route = channels.Channels().route
    assert await route(db, row, event, now + timedelta(seconds=2)) == "sms"
    if change == "different_file":
        event.intake_id = uuid4()
    elif change == "other_channel":
        event.channel = "whatsapp"
    elif change == "legacy":
        grant.disclosure = state.DISCLOSURE
    elif change == "suppressed":
        state.record(db, row, "suppressed", now + timedelta(seconds=1))
    elif change == "takeover":
        row.owner_id = uuid4()
    elif change == "callback":
        row.callback_requested = True
    elif change == "late":
        grant.at = now + timedelta(seconds=2)
    elif change == "simultaneous":
        await automatic_consent.save(db, row, draft, intake, set(), "es", now)
    elif change == "unverified":
        event.channel = None
    elif change == "staff":
        grant.actor_id = await db.scalar(select(User.id))
    elif change == "wrong_locale":
        grant.locale = "en"
    else:
        event.kind = change
    assert not await route(db, row, event, now + timedelta(seconds=2))
