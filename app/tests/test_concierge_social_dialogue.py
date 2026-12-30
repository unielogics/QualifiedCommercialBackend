"""Simulate a whole turn through the real QC adapters, with no network."""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.models.concierge import SocialReceipt
from app.services.concierge import social_inbound as svc
from app.tests.test_concierge_claude_identity import IDS, TOKEN
from app.tests.test_concierge_social_inbound import (
    database,  # noqa: F401
    room,  # noqa: F401
    staged_app,  # noqa: F401
)
from app.tests.test_concierge_social_inbound import system as system
from app.tests.test_concierge_social_signatures import _ACTOR

_RESERVE, _SETTLE = svc.claude_budget.reserve, svc.claude_budget.settle
_RANK, _SEND = svc._rank, svc.social_provider.reply
_QUESTIONS = {
    "en": ("Hey!", "What is UltraFlex?", "How do I apply?"),
    "es": ("Hola", "¿Qué es UltraFlex?", "¿Cómo puedo aplicar?"),
}
_ANSWERS = {
    "en": {
        "greeting": "How can I help you today?",
        "program": "UltraFlex is a financing program for small businesses.",
        "apply": "You can start your application here.",
    },
    "es": {
        "greeting": "¿En qué puedo ayudarte hoy?",
        "program": "UltraFlex es un programa de financiamiento para pequeñas empresas.",
        "apply": "Puedes empezar tu solicitud aquí.",
    },
}


@pytest.fixture
async def dialogue(system, monkeypatch):
    x = system
    for name, value in IDS.items():
        monkeypatch.setattr(x.cfg, "concierge_claude_wif_" + name, value)
    monkeypatch.setattr(x.cfg, "concierge_social_dialogue", True)
    monkeypatch.setattr(x.cfg, "concierge_claude_wif_enabled", True)
    monkeypatch.setattr(x.cfg, "concierge_claude_api_key", SecretStr(""))
    monkeypatch.setattr(x.cfg, "concierge_claude_max_organization_id", IDS["organization_id"])
    monkeypatch.setattr(x.cfg, "concierge_claude_max_only_until", x.cfg.concierge_claude_expires_at)
    monkeypatch.setattr(x.cfg, "concierge_claude_opening_cents", 0)
    monkeypatch.setattr(svc.claude_identity, "acquire", AsyncMock(return_value=SecretStr(TOKEN)))
    monkeypatch.setattr(svc, "_rank", _RANK)
    monkeypatch.setattr(svc.claude_budget, "reserve", _RESERVE)
    monkeypatch.setattr(svc.claude_budget, "settle", _SETTLE)
    monkeypatch.setattr(svc.social_provider, "reply", _SEND)
    x.prompts, x.sent, x.fail = [], [], None

    async def exchange(request):
        data = json.loads(request.content)
        if request.url.host == "api.anthropic.com":
            prompt = json.loads(data["messages"][0]["content"])
            x.prompts.append(prompt)
            assert _ACTOR not in str(data) and "https://" not in str(data)
            line = _ANSWERS[prompt["language"]][prompt["topic"]]
            if x.fail == "model":
                line += " Share private data at https://example.invalid/"
            if x.fail == "off":
                x.cfg.concierge_social_dialogue = False
            if x.fail in ("stop", "staff"):
                await x.incoming(
                    "STOP" if x.fail == "stop" else "Hi", "hold", echo=x.fail == "staff"
                )
            return httpx.Response(
                200,
                json={
                    "model": svc.claude_api.MODEL,
                    "role": "assistant",
                    "type": "message",
                    "content": [{"type": "text", "text": line}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 300, "output_tokens": 17},
                },
            )
        assert request.url.host == "graph.facebook.com" and data["recipient"] == {"id": _ACTOR}
        x.sent.append(data["message"]["text"])
        return httpx.Response(200, json={"recipient_id": _ACTOR, "message_id": "mid.simulation"})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(exchange), **kw)
    )
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(exchange))
    return x


@pytest.mark.parametrize("channel", ["messenger", "instagram"])
@pytest.mark.parametrize("locale", ["en", "es"])
async def test_natural_conversation_needs_a_new_question_per_turn(
    dialogue, channel, locale, caplog
):
    x = dialogue
    for n, question in enumerate(_QUESTIONS[locale]):
        for _ in range(2):
            assert await x.incoming(question, str(n), channel) == 200
        assert len(x.sent) == n + 1
        assert len(x.prompts) == n + 1
    assert x.prompts == [
        {"language": locale, "topic": topic, "previous_topic": previous}
        for topic, previous in (("greeting", ""), ("program", "greeting"), ("apply", "program"))
    ]
    assert "Qualified Commercial" in x.sent[0] and ("IA" if locale == "es" else "AI") in x.sent[0]
    assert "Qualified Commercial" not in x.sent[1] + x.sent[2]
    assert "http" not in x.sent[0] + x.sent[1]
    assert x.sent[2].endswith(("com/es" if locale == "es" else "com") + "/ultraflex#apply")
    assert all(tag not in str(x.sent) for tag in ("HUMAN", "PERSONA", "STOP"))
    await x.incoming(_QUESTIONS[locale][-1], "repeat", channel)
    assert len(x.sent) == len(x.prompts) == 3
    async with x.factory() as db:
        rows = (await db.scalars(select(SocialReceipt))).all()
        assert sum(row.state == "accepted" for row in rows) == 3
        assert not any(row.intake_id for row in rows)
        logs = str([vars(row) for row in rows]) + caplog.text
        assert all(value not in logs for value in (_ACTOR, *x.sent, *_QUESTIONS[locale]))
        budget = await svc.claude_budget.health(db, datetime.now(UTC))
        assert budget["used_micros"] == 3 * 385 and not budget["held_micros"]


@pytest.mark.parametrize("failure", ["model", "stop", "staff", "off", "credit"])
async def test_no_unsafe_or_stale_reply_and_no_canned_fallback(dialogue, failure):
    x = dialogue
    x.fail = failure
    if failure == "credit":
        x.cfg.concierge_claude_max_only_until = None
    assert await x.incoming("Hello") == 200
    assert len(x.prompts) == (0 if failure == "credit" else 1)
    assert not x.sent
