"""Fictional unlinked role test with a signed webhook and memory-only transport."""

import json
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.models.concierge import SocialPrincipal, SocialReceipt
from app.services.concierge import social_inbound as svc
from app.tests.test_concierge_social_inbound import (
    database,  # noqa: F401
    room,  # noqa: F401
    staged_app,  # noqa: F401
)
from app.tests.test_concierge_social_inbound import system as system
from app.tests.test_concierge_social_scope import pilot
from app.tests.test_concierge_social_signatures import _ACTOR

_REPLY = svc.social_provider.reply
_GUIDE = (
    "I’m Qualified Commercial’s AI assistant. Here’s the Funding Playbook you asked for. "
    "https://www.qualifiedcommercial.com/funding-playbook"
)


async def guide_scope(x, channel="messenger"):
    await pilot(x, channel)
    field = f"concierge_social_{channel}_scope"
    original = getattr(x.cfg, field).get_secret_value()
    setattr(x.cfg, field, SecretStr(original.replace(":pilot:", ":guide-only:pilot:")))
    x.cfg.concierge_social_dialogue = x.cfg.concierge_social_claude = False


async def test_demonstration_cannot_be_used_for_other_questions_or_file_access(system):
    x = system
    await guide_scope(x)
    dest = svc.route("messenger")
    restricted = svc.social_scope.audience(dest)
    assert restricted.guide_only and not restricted.permits_file(dest, None)
    for i, body in enumerate(("hi", "playbook", "GUÍA", "How do I apply?", "next", " PLAYBOOK")):
        assert await x.incoming(body, f"before{i}") == 200
    x.model.assert_not_awaited()
    x.send.assert_not_awaited()
    async with x.factory() as db:
        assert not await db.scalar(select(SocialPrincipal))
    assert await x.incoming("PLAYBOOK", "authorized") == 200
    assert await x.incoming("PLAYBOOK", "again") == 200
    x.send.assert_awaited_once()
    assert x.send.await_args.kwargs["text"] == _GUIDE
    x.model.assert_not_awaited()


@pytest.mark.parametrize("case", ["stop", "staff", "dialogue", "claude", "instagram"])
async def test_one_message_demo_fails_closed(system, case):
    x = system
    channel = "instagram" if case == "instagram" else "messenger"
    await guide_scope(x, channel)
    if case == "stop":
        await x.incoming("STOP", "withdraw")
    elif case == "staff":
        await x.incoming("staff", "staff", echo=True)
    elif case == "instagram":
        assert not svc.social_scope.audience(svc.route(channel))
    else:
        setattr(x.cfg, "concierge_social_" + case, True)
    assert await x.incoming("PLAYBOOK", "authorized", channel) == 200
    x.send.assert_not_awaited()
    x.model.assert_not_awaited()


@pytest.mark.parametrize("channel", ["messenger", "instagram"])
async def test_role_only_unlinked_playbook_exactly_once(system, monkeypatch, channel):
    x = system
    await pilot(x, channel)
    monkeypatch.setattr(x.cfg, "concierge_social_dialogue", False)
    monkeypatch.setattr(x.cfg, "concierge_social_claude", False)
    monkeypatch.setattr(svc.social_provider, "reply", _REPLY)
    lookup = AsyncMock(side_effect=AssertionError("unexpected application lookup"))
    monkeypatch.setattr(svc, "_linked", lookup)
    sent = []

    async def exchange(request):
        sent.append((request.method, request.url.host, json.loads(request.content)))
        return httpx.Response(200, json={"recipient_id": _ACTOR, "message_id": "mid.simulation"})

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(exchange))
    assert await x.incoming("PLAYBOOK", channel=channel, actor_id="77777") == 200
    assert not sent
    assert await x.incoming("PLAYBOOK", channel=channel) == 200
    expected = {"recipient": {"id": _ACTOR}, "message": {"text": _GUIDE}}
    if channel == "messenger":
        expected["messaging_type"] = "RESPONSE"
    assert sent == [("POST", "graph.facebook.com", expected)]
    assert await x.incoming("PLAYBOOK", channel=channel) == 200
    async with x.factory() as db:
        principal = (await db.scalars(select(SocialPrincipal))).one()
        assert principal.intake_id is None and principal.linked_at is None
        receipt = (await db.scalars(select(SocialReceipt))).one()
        assert receipt.state == "accepted" and receipt.intake_id is None
        # A distinct event after the short cooldown must still hit the pilot limit.
        principal.last_reply_at -= timedelta(seconds=21)
        await db.commit()
    assert await x.incoming("PLAYBOOK", "another", channel) == 200
    assert await x.incoming("How do I apply?", "different", channel) == 200
    assert sent == [("POST", "graph.facebook.com", expected)]
    lookup.assert_not_awaited()
    x.model.assert_not_awaited()
    x.reserve.assert_not_awaited()
