"""An open social request cannot become an SMS or WhatsApp draft in either desk."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models.concierge import Conversation
from app.services.concierge import state
from app.tests.test_concierge_api import HELP, STAFF, choices
from app.tests.test_concierge_api import database as database
from app.tests.test_concierge_api import room as room
from app.tests.test_concierge_api import staged_app as staged_app

CENTER = "/api/v1/communications/lead-response"


@pytest.fixture
async def enrolled(room, monkeypatch):
    client, db, actor, secure, _ = room
    cfg = get_settings()
    for key, value in {
        "lead_response_enabled": True,
        "lead_response_push_enabled": False,
        "concierge_automation": False,
        "concierge_bedrock": False,
    }.items():
        monkeypatch.setattr(cfg, key, value)
    result = await client.post(HELP + "/preferences", json=choices(secure, sms=True, whatsapp=True))
    assert result.status_code == 200
    row = await db.scalar(select(Conversation))
    return client, db, actor, row


async def _turn(db, row, channel, *, callback=False):
    now = datetime.now(UTC)
    row.reply_at = now
    row.due_at = now + timedelta(seconds=120)
    row.status, row.handoff = "paused", True
    row.callback_requested = callback
    row.intent = "callback" if callback else "next"
    event = state.record(db, row, "inbound", now)
    event.channel = channel
    await db.commit()
    return event


async def _items(client):
    for url in (STAFF, CENTER):
        reply = await client.get(url)
        assert reply.status_code == 200, reply.text
        (item,) = reply.json()["items"]
        yield item


@pytest.mark.parametrize(
    "channel,review",
    [
        ("messenger", "Messenger"),
        ("instagram", "Instagram"),
        ("whatsapp", "WhatsApp Business"),
    ],
)
async def test_social_hold_survives_claim_and_unrelated_actions(enrolled, channel, review):
    client, db, actor, row = enrolled
    await _turn(db, row, channel)
    row.owner_id = actor.id
    row.suggestion, row.ai_assisted = "private-fake-draft", True
    for _ in range(21):
        state.record(db, row, "claim", datetime.now(UTC), actor=actor.id)
    await db.commit()
    async for item in _items(client):
        assert item["channel"] is None
        assert item["draft"] == "" and not item.get("resume_url")
        assert not item.get("ai_assisted") and not item.get("can_record_sms")
        assert review in item["guidance"] and "private-fake-draft" not in str(item)
    assert row.sms and row.whatsapp


@pytest.mark.parametrize("action", ["retry", "sms_recorded", "suggest"])
async def test_direct_actions_cannot_switch_channel(enrolled, action):
    client, db, actor, row = enrolled
    await _turn(db, row, "instagram")
    row.owner_id = actor.id
    row.status = "dead_letter"
    old = state.record(db, row, "welcome", datetime.now(UTC) - timedelta(minutes=1))
    old.channel, old.state = "sms", "dead_letter"
    await db.commit()
    result = await client.post(
        f"{STAFF}/{row.intake_id}", json={"action": action, "version": row.version}
    )
    assert result.status_code == 409
    assert "original channel" in result.json()["detail"]
    await db.refresh(old)
    assert old.state == "dead_letter"


async def test_requested_callback_remains_available_without_a_message(enrolled):
    client, db, _, row = enrolled
    await _turn(db, row, "messenger", callback=True)
    async for item in _items(client):
        assert item["channel"] == "callback" and item["draft"] == ""


@pytest.mark.parametrize("next_turn", ["answered", "sms"])
async def test_isolation_only_applies_to_the_current_unanswered_turn(enrolled, next_turn):
    client, db, _, row = enrolled
    row.whatsapp = False
    first = await _turn(db, row, "messenger")
    if next_turn == "answered":
        first.answered_at = datetime.now(UTC)
        await db.commit()
    else:
        await _turn(db, row, "sms")
    async for item in _items(client):
        assert item["channel"] == "sms" and item["draft"]
        assert "Meta Business Suite" not in item["guidance"]
