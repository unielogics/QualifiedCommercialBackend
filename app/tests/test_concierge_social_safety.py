"""A follow, ad impression, unverified Story or expired grant cannot authorize a send."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import Settings
from app.models.concierge import SocialReceipt
from app.services.concierge import social_inbound as svc
from app.services.concierge.social_signatures import decode
from app.tests.test_concierge_social_inbound import (
    database,  # noqa: F401
    room,  # noqa: F401
    staged_app,  # noqa: F401
)
from app.tests.test_concierge_social_inbound import (
    system as system,
)
from app.tests.test_concierge_social_link import ISSUE, ROOT, payload
from app.tests.test_concierge_social_signatures import _event, _reject, _sign

STORY = {
    "id": "9900000000003",
    "url": "https://scontent.cdninstagram.com/test?private=media-marker",
}


@pytest.mark.parametrize("story", [None, STORY])
@pytest.mark.parametrize("message,language", [("Playbook", "en"), ("GUÍA", "es"), ("GUIA", "es")])
async def test_requested_guide_only_in_same_channel(system, story, message, language, caplog):
    x = system
    for _ in range(2):
        assert await x.incoming(message, channel="instagram", story=story) == 200
    x.send.assert_awaited_once()
    sent = x.send.await_args.kwargs
    assert sent["channel"] == sent["permit"].channel == "instagram"
    assert sent["permit"].origin == "inbound_message"
    path = "/es" if language == "es" else ""
    assert "https://www.qualifiedcommercial.com" + path + "/funding-playbook" in sent["text"]
    assert sent["text"].count("https://") == 1 and "apply" not in sent["text"].lower()
    assert "ultraflex" not in sent["text"].lower()
    x.model.assert_not_awaited()
    async with x.factory() as db:
        receipt = (await db.scalars(select(SocialReceipt))).one()
        assert receipt.intent == receipt.action == "playbook" and receipt.intake_id is None
        for private in ("media-marker", STORY["id"], STORY["url"]):
            assert private not in str(vars(receipt)) + caplog.text + str(sent)


@pytest.mark.parametrize("message", ["¿Qué programas ofrecen?", "What is UltraFlex?"])
async def test_program_does_not_solicit_or_send_a_link(system, message):
    assert await system.incoming(message) == 200
    system.send.assert_awaited_once()
    text = system.send.await_args.kwargs["text"]
    assert "UltraFlex" in text and "http" not in text and "?" not in text
    system.model.assert_not_awaited()


@pytest.mark.parametrize(
    "fields",
    [
        {"reply_to": {"mid": "old"}},
        {"reply_to": {"story": None}},
        {"reply_to": {"story": {**STORY, "caption": "Playbook"}}},
        {"reply_to": {"story": {**STORY, "url": "https://cdninstagram.com.fake.invalid/x"}}},
        {"reply_to": {"story": {**STORY, "url": "file:///invalid"}}},
        {"reply_to": {"story": {**STORY, "id": "0"}}},
        {"reply_to": {"story": STORY}, "is_deleted": True},
        {"reply_to": {"story": STORY}, "is_echo": True},
        {"reply_to": {"story": STORY}, "is_self": True},
        {"reply_to": {"story": STORY}, "is_unsupported": True},
        {"reply_to": {"story": STORY}, "attachments": [{"type": "story_mention"}]},
        {"attachments": [{"type": "image"}]},
        {"reaction": {"action": "react"}},
        {"source": "follow"},
        {"tag": "HUMAN_AGENT"},
    ],
)
def test_malformed_or_nontext_never_counts_as_a_request(fields):
    data = _event("instagram", "PLAYBOOK")
    data["entry"][0]["messaging"][0]["message"].update(fields)
    _reject(_sign("instagram", data))


@pytest.mark.parametrize("field", ["follow", "reaction", "referral", "mention", "postback"])
def test_follow_and_unverified_ad_actions_are_not_inbound(field):
    data = _event("instagram")
    event = data["entry"][0]["messaging"][0]
    event[field] = event.pop("message")
    _reject(_sign("instagram", data))


def test_no_window_extension_or_story_lookup():
    for channel in ("instagram", "messenger"):
        data = _event(channel, "PLAYBOOK", offset=-86401)
        data["entry"][0]["messaging"][0]["message"]["reply_to"] = {"story": STORY}
        _reject(_sign(channel, data))
    data = _event("instagram", "STOP", offset=-86401)
    data["entry"][0]["messaging"][0]["message"]["reply_to"] = {"story": STORY}
    (stop,) = decode(**_sign("instagram", data))
    assert stop.intent == "stop" and not stop.pair and "media-marker" not in repr(stop)


@pytest.mark.parametrize("reason", ["restricted", "limited"])
async def test_failed_channel_holds_all_senders_and_never_switches_transport(system, reason):
    x = system
    x.send.return_value = reason
    assert await x.incoming("PLAYBOOK", channel="instagram") == 200
    async with x.factory() as db:
        assert await svc.social_hold.blocked(db, "instagram")
        assert not await svc.social_hold.blocked(db, "messenger")
        assert (await db.scalar(select(SocialReceipt))).state == reason
    x.bell.assert_awaited_once()
    assert x.bell.await_args.kwargs["hold"] is True
    assert await x.incoming("PLAYBOOK", channel="instagram") == 200
    assert (
        await x.incoming("How do I apply?", "other", channel="instagram", actor_id="990001") == 200
    )
    x.send.assert_awaited_once()
    assert x.send.await_args.kwargs["channel"] == "instagram"
    x.model.assert_not_awaited()
    assert not (await x.client.get(ROOT)).json()["channels"]["instagram"]["available"]


def test_expiry_cannot_become_clearance_by_waiting(monkeypatch):
    now = datetime.now(UTC)
    end = now + timedelta(days=30)
    cfg = Settings(
        _env_file=None,
        concierge_social_instagram_checked_at=end - timedelta(hours=1),
        concierge_social_instagram_cleared_until=end,
        concierge_social_messenger_checked_at=now,
        concierge_social_messenger_cleared_until=end,
    )
    monkeypatch.setattr(svc, "get_settings", lambda: cfg)
    assert cfg.concierge_social_instagram_checked_at is None
    for channel in ("instagram", "messenger"):
        assert not svc.cleared(channel, now)
        assert not svc.cleared(channel, end - timedelta(minutes=5))


async def test_fresh_message_before_actual_check_stays_on_hold(system):
    x = system
    now = datetime.now(UTC)
    x.cfg.concierge_social_instagram_checked_at = now - timedelta(seconds=5)
    assert (
        await x.incoming(
            "GUÍA", channel="instagram", story=STORY, timestamp=now - timedelta(seconds=15)
        )
        == 200
    )
    x.send.assert_not_awaited()
    x.model.assert_not_awaited()
    x.bell.assert_awaited_once()


@pytest.mark.parametrize("offset", [None, -5, 1, 90000])
async def test_uncleared_channel_cannot_issue_codes_or_send_even_with_global_access(system, offset):
    x = system
    x.cfg.concierge_social_instagram_cleared_until = (
        datetime.now(UTC) + timedelta(seconds=offset) if offset is not None else None
    )
    assert (
        await x.client.post(ISSUE, json=payload(x.secured, channel="instagram"))
    ).status_code == 409
    assert await x.incoming("GUÍA", channel="instagram", story=STORY) == 200
    x.send.assert_not_awaited()
    x.model.assert_not_awaited()
    x.bell.assert_awaited_once()


@pytest.mark.parametrize(
    "body",
    [
        "PLAYBOOK my income is $30000",
        "GUÍA mi cuenta es 0000",
        "SSN 000-00-0000",
        "Can you ask for my email?",
        "Am I approved?",
        "¿Qué tasa me ofrecen?",
        "Send me a DM",
        "What is my credit score?",
        "Mi correo es prueba@example.invalid",
    ],
)
async def test_volunteered_or_ambiguous_message_never_reaches_model(system, body, caplog):
    x = system
    await x.connect("instagram")
    assert await x.incoming(body, channel="instagram", story=STORY) == 200
    x.send.assert_not_awaited()
    x.model.assert_not_awaited()
    async with x.factory() as db:
        rows = (await db.scalars(select(SocialReceipt))).all()
        assert len(rows) == 2 and body not in str([vars(r) for r in rows]) + caplog.text


@pytest.mark.parametrize("kind", ["stop", "echo", "hold"])
async def test_story_followup_cannot_bypass_takeover_or_stop(system, kind):
    x = system
    if kind == "hold":
        async with x.factory() as db, db.begin():
            await svc.social_hold.hold(db, "instagram", "restricted", datetime.now(UTC))
    else:
        assert (
            await x.incoming(
                "STOP" if kind == "stop" else "team", kind, "instagram", echo=kind == "echo"
            )
            == 200
        )
    assert await x.incoming("PLAYBOOK", channel="instagram", story=STORY) == 200
    x.send.assert_not_awaited()
    x.model.assert_not_awaited()
