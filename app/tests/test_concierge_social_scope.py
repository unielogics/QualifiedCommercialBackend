"""Rehearse the real signed intake, consent and both adapters with no network."""

import json
from datetime import UTC, datetime
from time import perf_counter
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.models.concierge import ResponseLead, SocialPrincipal, SocialReceipt
from app.services.concierge import social_inbound as svc
from app.services.concierge.social_scope import audience, file_digest
from app.tests.test_concierge_claude_identity import IDS, TOKEN
from app.tests.test_concierge_social_inbound import (
    database,  # noqa: F401
    room,  # noqa: F401
    staged_app,  # noqa: F401
)
from app.tests.test_concierge_social_inbound import system as system
from app.tests.test_concierge_social_link import ISSUE, ROOT, payload
from app.tests.test_concierge_social_signatures import _ACTOR

_RANK = svc._rank
_RESERVE = svc.claude_budget.reserve
_SETTLE = svc.claude_budget.settle
_REPLY = svc.social_provider.reply


async def pilot(x, channel, *, file_id=None, actor=_ACTOR):
    dest = svc.route(channel)
    async with x.factory() as db:
        file_id = file_id or await db.scalar(select(svc.state.Draft.intake_id))
    assert file_id
    digest = dest.identity(actor)
    scope = f"{channel}:{dest.own_app}:{dest.page}:{dest.asset}:pilot:{digest}:{file_digest(dest, file_id)}"
    setattr(x.cfg, f"concierge_social_{channel}_scope", SecretStr(scope))
    return file_id


@pytest.mark.parametrize("field", ["meta_app_id", "page_id", "instagram_id"])
async def test_asset_change_requires_a_new_grant(system, field, monkeypatch):
    x = system
    await pilot(x, "instagram")
    assert svc.cleared("instagram", datetime.now(UTC))
    monkeypatch.setattr(x.cfg, f"concierge_social_{field}", "123456789")
    assert not svc.cleared("instagram", datetime.now(UTC))
    assert not audience(svc.route("instagram"))
    assert not (await x.client.get(ROOT)).json()["channels"]["instagram"]["available"]


@pytest.mark.parametrize(
    "suffix", ["", "customers", "pilot:", "customers:all", "CUSTOMERS", "pilot:" + "a" * 64]
)
async def test_missing_or_ambiguous_audience_cannot_enable_a_reply(system, suffix):
    x = system
    dest = svc.route("messenger")
    prefix = f"messenger:{dest.own_app}:{dest.page}:{dest.asset}:"
    x.cfg.concierge_social_messenger_scope = SecretStr(
        prefix + suffix if suffix != "customers" else suffix
    )
    assert not svc.cleared("messenger", datetime.now(UTC))
    assert await x.incoming("PLAYBOOK") == 200
    x.send.assert_not_awaited()
    x.model.assert_not_awaited()
    async with x.factory() as db:
        assert not await db.scalar(select(SocialPrincipal))


async def test_pilot_scope_excludes_other_files_and_consumers(system):
    x = system
    await pilot(x, "messenger", file_id=uuid4())
    assert not (await x.client.get(ROOT)).json()["channels"]["messenger"]["available"]
    assert (await x.client.post(ISSUE, json=payload(x.secured))).status_code == 409
    assert await x.incoming("PLAYBOOK", actor_id="77777") == 200
    async with x.factory() as db:
        assert not await db.scalar(select(SocialPrincipal))
        assert not await db.scalar(select(SocialReceipt))
    x.send.assert_not_awaited()
    x.model.assert_not_awaited()
    x.bell.assert_not_awaited()


@pytest.mark.parametrize("phase", ["before_request", "before_callback", "after_queue"])
async def test_pilot_file_gate_precedes_draft_lookup(system, monkeypatch, phase):
    x = system
    await pilot(x, "messenger")
    await x.connect()
    queued = AsyncMock()
    dispatch = svc.dispatch
    monkeypatch.setattr(svc, "dispatch", queued)
    if phase == "after_queue":
        assert await x.incoming("next") == 200
        queued.assert_awaited_once()
    await pilot(x, "messenger", file_id=uuid4())
    lookup = AsyncMock(side_effect=AssertionError("pilot crossed file boundary"))
    monkeypatch.setattr(svc, "_linked", lookup)
    if phase == "after_queue":
        await dispatch(*queued.await_args.args)
    else:
        assert await x.incoming("Call me" if phase == "before_callback" else "next") == 200
        queued.assert_not_awaited()
    lookup.assert_not_awaited()
    x.model.assert_not_awaited()
    x.send.assert_not_awaited()


async def test_audience_change_before_dispatch_and_stop(system, monkeypatch):
    x = system
    await pilot(x, "messenger")
    await x.connect()
    pending = []
    dispatch = svc.dispatch

    async def save(signal):
        pending.append(signal)

    monkeypatch.setattr(svc, "dispatch", save)
    assert await x.incoming("next") == 200
    (signal,) = pending
    await pilot(x, "messenger", actor="123456789")
    await dispatch(signal)
    x.model.assert_not_awaited()
    x.send.assert_not_awaited()
    assert await x.incoming("STOP", mid="stop") == 200
    async with x.factory() as db:
        assert (await db.scalar(select(SocialPrincipal))).suppressed


@pytest.mark.parametrize("channel", ["messenger", "instagram"])
@pytest.mark.parametrize("language", ["en", "es"])
async def test_scoped_pilot_round_trip(system, monkeypatch, channel, language, caplog):
    x = system
    file_id = await pilot(x, channel)
    await x.connect(channel, language)
    for name, value in IDS.items():
        monkeypatch.setattr(x.cfg, "concierge_claude_wif_" + name, value)
    monkeypatch.setattr(x.cfg, "concierge_claude_wif_enabled", True)
    monkeypatch.setattr(x.cfg, "concierge_claude_api_key", SecretStr(""))
    monkeypatch.setattr(x.cfg, "concierge_claude_opening_cents", 0)
    monkeypatch.setattr(x.cfg, "concierge_claude_max_organization_id", IDS["organization_id"])
    monkeypatch.setattr(x.cfg, "concierge_claude_max_only_until", x.cfg.concierge_claude_expires_at)
    monkeypatch.setattr(svc.claude_identity, "acquire", AsyncMock(return_value=SecretStr(TOKEN)))
    monkeypatch.setattr(svc, "_rank", _RANK)
    monkeypatch.setattr(svc.claude_budget, "reserve", _RESERVE)
    monkeypatch.setattr(svc.claude_budget, "settle", _SETTLE)
    monkeypatch.setattr(svc.social_provider, "reply", _REPLY)
    effects = []
    body = "siguiente" if language == "es" else "next"

    async def exchange(request):
        data = json.loads(request.content)
        if request.url.host == "api.anthropic.com":
            codes = json.loads(data["messages"][0]["content"])
            assert codes["language"] == language
            assert set(codes) == {"phase", "state", "request", "options", "language"}
            assert all(value not in str(data) for value in (_ACTOR, str(file_id), "siguiente"))
            assert data["system"] == svc.social_guidance.INSTRUCTIONS
            effects.append("model")
            return httpx.Response(
                200,
                json={
                    "model": svc.claude_api.MODEL,
                    "role": "assistant",
                    "type": "message",
                    "content": [{"type": "text", "text": codes["options"][0]}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 210, "output_tokens": 2},
                },
            )
        assert request.url.host == "graph.facebook.com" and data["recipient"] == {"id": _ACTOR}
        assert ("IA" if language == "es" else "AI") in data["message"]["text"]
        assert all(tag not in data["message"]["text"] for tag in ("HUMAN", "PERSONA", "STOP"))
        assert str(file_id) not in str(data)
        effects.append("accepted")
        return httpx.Response(200, json={"recipient_id": _ACTOR, "message_id": "mid.simulation"})

    original = httpx.AsyncClient

    def client(**kwargs):
        return original(transport=httpx.MockTransport(exchange), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(exchange))
    started = perf_counter()
    assert await x.incoming(body, channel=channel) == 200
    elapsed = perf_counter() - started
    assert elapsed < 120
    assert await x.incoming(body, channel=channel) == 200
    assert effects == ["model", "accepted"]
    async with x.factory() as db:
        lead = await db.scalar(select(ResponseLead))
        assert lead.assistant_accepted_at and not lead.assistant_delivered_at
        assert not lead.attempted_at and not lead.connected_at
        budget = await svc.claude_budget.health(db, datetime.now(UTC))
        assert budget["used_micros"] == 220 and not budget["held_micros"]
    assert _ACTOR not in caplog.text and str(file_id) not in caplog.text
    print(f"synthetic {channel} {language} webhook-to-mock-acceptance {elapsed:.3f}s")
