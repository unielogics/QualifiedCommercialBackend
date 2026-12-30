"""Fictional unlinked role test with a signed webhook and memory-only transport."""

import json
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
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
