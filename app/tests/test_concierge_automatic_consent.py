"""Fictional verified UltraFlex files with fake OTP and no customer messaging."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models.client import Client
from app.models.concierge import Conversation, Event
from app.models.prospect_outreach import EmailSuppression
from app.services.communication_scope import canonical_phone
from app.services.concierge import automatic_consent as consent
from app.services.concierge import state
from app.services.sms.optout import record_opt_out
from app.tests.test_ultraflex_sessions import PIN, URL, browser, start, verify
from app.tests.test_ultraflex_sessions import database as database
from app.tests.test_ultraflex_sessions import staged_app as staged_app


@pytest.fixture
async def verified(staged_app):
    app, db, _, otp = staged_app
    async with browser(app) as client:
        assert (await start(client, verification_flow="sms_first")).status_code == 200
        await verify(client, otp, "sms", code_length=4)
        assert (await client.post(URL + "/pin", json={"pin": PIN})).status_code == 200
        await verify(client, otp, "email")
    draft = await db.scalar(select(state.Draft))
    intake = await db.get(state.Intake, draft.intake_id)
    now = datetime.now(UTC) + timedelta(seconds=2)
    row = Conversation(
        intake_id=intake.id,
        recipient_key=state.key(draft.phone),
        locale="en",
        program=state.PROGRAM,
        last_action="created",
        last_action_at=now,
    )
    db.add(row)
    await db.flush()
    yield db, row, draft, intake, now


async def test_no_inferred_grant_and_same_timestamp_replay(verified):
    db, row, draft, intake, now = verified
    args = (db, row, draft, intake)
    assert not await consent.current(db, None, draft, intake, now)
    assert not await consent.save(db, None, draft, intake, set(), "en", now)
    row.sms = True
    state.record(db, row, "preferences", now, disclosure=state.DISCLOSURE)
    assert not await consent.current(*args, now)
    assert not await consent.save(*args, set(), "en", now)
    assert await consent.save(*args, {"email"}, "es", now)
    assert await consent.current(*args, now) == {"email"}
    assert not await consent.save(*args, {"email"}, "es", now)
    assert await consent.save(*args, {"whatsapp", "sms"}, "en", now)
    assert await consent.current(*args, now) == {"whatsapp", "sms"}
    assert await consent.save(*args, set(), "en", now)
    await db.commit()
    assert not await consent.current(*args, now)
    assert row.sms and not row.whatsapp and row.locale == "en"
    events = (
        await db.scalars(
            select(Event)
            .where(Event.kind.in_(("auto_grant", "auto_revoke")))
            .order_by(Event.dedupe)
        )
    ).all()
    assert len(events) == 6
    assert events[0].locale == "es" and events[0].channel == "email"
    for e in events:
        assert e.disclosure == "uf-assist-auto-v2" and e.actor_id is None
        assert e.state == "recorded" and e.next_at is None
        assert draft.phone not in e.dedupe and draft.email not in e.dedupe
        assert len(e.dedupe) <= 80


async def test_regrant_never_replays_or_crosses_same_time(verified):
    *args, now = verified
    later = now + timedelta(seconds=1)
    last = later + timedelta(seconds=1)
    assert await consent.save(*args, {"sms"}, "en", now)
    assert await consent.granted_before(*args, "sms", later, later)
    assert not await consent.granted_before(*args, "email", later, later)
    assert await consent.save(*args, set(), "en", later)
    assert await consent.save(*args, {"sms"}, "en", last)
    assert not await consent.granted_before(*args, "sms", later, last)
    assert not await consent.granted_before(*args, "sms", last, last)
    assert not await consent.granted_before(*args, "sms", last + timedelta(seconds=1), last)


async def test_contact_change_and_scope_mismatch(verified):
    db, row, draft, intake, now = verified
    args = (db, row, draft, intake)
    assert await consent.save(*args, {"sms", "email"}, "es", now)
    person = await db.get(Client, intake.client_id)
    draft.email = intake.email = person.email = "other@example.test"
    assert not await consent.current(*args, now)
    assert await consent.save(*args, {"email"}, "en", now)
    assert not await consent.current(*args, now)
    assert await consent.save(*args, set(), "en", now)
    row.intake_id = uuid4()
    assert not await consent.current(*args, now)
    with pytest.raises(HTTPException):
        await consent.save(*args, {"sms"}, "en", now)


async def test_duplicate_email_global_suppression_and_stale_verification(verified):
    db, row, draft, intake, now = verified
    args = (db, row, draft, intake)
    assert await consent.save(*args, {"email", "whatsapp"}, "en", now)
    original = draft.email_verified_at
    for invalid in (None, now + timedelta(days=1), state.utc(draft.created_at) - timedelta(days=1)):
        draft.email_verified_at = invalid
        assert await consent.current(*args, now) == {"whatsapp"}
    draft.email_verified_at = original
    assert await consent.current(*args, now + timedelta(hours=25)) == {"email", "whatsapp"}
    intake.email = "different@example.test"
    assert await consent.current(*args, now) == {"whatsapp"}
    intake.email = draft.email
    other = Client(name="Other", email=draft.email.upper())
    db.add(other)
    assert await consent.current(*args, now) == {"whatsapp"}
    await db.delete(other)
    db.add(EmailSuppression(email_normalized=draft.email, reason="unsubscribe", source="fixture"))
    assert await consent.current(*args, now) == {"whatsapp"}
    assert await consent.save(*args, set(), "en", now)
    with pytest.raises(HTTPException):
        await consent.save(*args, {"email"}, "en", now)


async def test_stop_and_revocation_are_durable(verified):
    db, row, draft, intake, now = verified
    args = (db, row, draft, intake)
    assert await consent.save(*args, {"sms", "email", "whatsapp"}, "en", now)
    await record_opt_out(db, phone_e164=canonical_phone(draft.phone))
    await db.commit()
    assert not await consent.current(*args, now)
    assert await consent.save(*args, {"email"}, "en", now)
    assert await consent.save(*args, set(), "en", now)
    with pytest.raises(HTTPException):
        await consent.save(*args, {"sms"}, "en", now)


async def test_lifting_hold_or_editing_another_choice_does_not_restore_pre_stop_grant(verified):
    db, row, draft, intake, now = verified
    args = (db, row, draft, intake)
    assert await consent.save(*args, {"sms"}, "en", now)
    state.record(db, row, "suppressed", now, disclosure=state.DISCLOSURE)
    assert not await consent.current(*args, now)
    assert await consent.selections(db, row) == {"sms"}
    later = now + timedelta(seconds=2)
    assert await consent.save(*args, {"sms", "email"}, "en", later)
    assert await consent.current(*args, later) == {"email"}
    assert await consent.save(*args, set(), "en", later)
    assert await consent.save(*args, {"sms"}, "en", later)
    assert await consent.current(*args, later) == {"sms"}


@pytest.mark.parametrize(
    "change",
    [
        "handoff",
        "owner",
        "callback",
        "submitted",
        "expired",
        "sms_lost",
        "archived",
        "manual_block",
    ],
)
async def test_holds_block_dispatch_but_never_revocation(verified, change):
    db, row, draft, intake, now = verified
    args = (db, row, draft, intake)
    assert await consent.save(*args, {"sms"}, "en", now)
    if change == "handoff":
        row.handoff = True
    elif change == "owner":
        row.owner_id = uuid4()
    elif change == "callback":
        row.callback_requested = True
    elif change == "submitted":
        draft.submitted_at = now
    elif change == "expired":
        draft.expires_at = now
    elif change == "sms_lost":
        draft.sms_verified_at = None
    elif change == "archived":
        intake.archived_at = now
    else:
        intake.client_contact_suppressed = True
    assert not await consent.current(*args, now)
    with pytest.raises(HTTPException):
        await consent.save(*args, {"sms", "email"}, "en", now)
    assert await consent.save(*args, set(), "en", now)
    assert not await consent.save(*args, set(), "en", now)


async def test_malformed_or_conflicting_version_fails_closed(verified):
    db, row, draft, intake, now = verified
    args = (db, row, draft, intake)
    with pytest.raises(HTTPException):
        await consent.save(*args, {"voice"}, "en", now)
    assert await consent.save(*args, {"sms"}, "en", now)
    version = row.version
    conflict = state.record(db, row, "auto_grant", now, disclosure=consent.DISCLOSURE)
    conflict.channel = "sms"
    conflict.dedupe = f"a2:{version:010d}:" + "0" * 64
    assert not await consent.current(*args, now)
    conflict.dedupe = "corrupt"
    assert not await consent.current(*args, now)
