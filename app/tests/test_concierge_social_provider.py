"""Synthetic Graph exchanges only. No real credentials, accounts or recipients."""

import asyncio
import json
import logging

import httpx
import pytest

from app.services.concierge import social_provider

_ACTOR = "900000000000001"
_PAGE = "900000000000002"
_TOKEN = "fictional-test-token"
_REF = "internal-test-reservation"
_RECEIPT = {"recipient_id": _ACTOR, "message_id": "mid.synthetic$-123"}


@pytest.fixture
def params():
    return dict(
        channel="messenger",
        actor=_ACTOR,
        asset=_PAGE,
        credential=_TOKEN,
        text="Open the secure form.",
        reference=_REF,
        window_open=True,
        free=True,
    )


@pytest.fixture
def exchange(monkeypatch):
    requests = []
    responses = []

    async def respond(request):
        requests.append(request)
        if not responses:
            return httpx.Response(200, json=_RECEIPT)
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    # Intercept the production transport constructor as well as explicit
    # injections. A regression cannot contact a provider from this test.
    def intercepted(*, trust_env, retries):
        assert trust_env is False and retries == 0
        return httpx.MockTransport(respond)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", intercepted)
    return httpx.MockTransport(respond), requests, responses


@pytest.mark.parametrize(
    "channel,body",
    [
        ("messenger", "Open the secure form."),
        ("instagram", "Abra su formulario seguro. ¿Necesita ayuda?"),
    ],
)
async def test_only_scoped_text_sent_once(params, exchange, caplog, channel, body):
    transport, calls, _ = exchange
    caplog.set_level(logging.DEBUG)
    params.update(channel=channel, text=body)
    assert await social_provider.reply(**params, client=transport) == "accepted"
    (request,) = calls
    assert request.method == "POST"
    assert str(request.url) == f"https://graph.facebook.com/v27.0/{_PAGE}/messages"
    assert request.headers["authorization"] == f"Bearer {_TOKEN}"
    assert request.headers["accept-encoding"] == "identity"
    assert set(request.extensions["timeout"].values()) == {5}
    payload = {"recipient": {"id": _ACTOR}, "message": {"text": body}}
    if channel == "messenger":
        payload["messaging_type"] = "RESPONSE"
    assert json.loads(request.content) == payload
    assert _TOKEN not in repr(request.headers) + request.content.decode()
    assert _REF not in repr(request.headers) + request.content.decode()
    assert not caplog.records


async def test_default_transport_is_single_attempt_no_proxy(params, exchange):
    _, calls, _ = exchange
    assert await social_provider.reply(**params) == "accepted"
    assert len(calls) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"window_open": False},
        {"window_open": 1},
        {"free": False},
        {"free": "true"},
        {"free": 1},
        {"channel": "whatsapp", "asset": "+12025550151", "actor": "+12025550197"},
        {"channel": "ycloud"},
        {"channel": "whatsapp"},
        {"channel": "instagram_login"},
        {"channel": "sms"},
        {"actor": _PAGE},
        {"actor": "+12025550197"},
        {"actor": "٠١٢"},
        {"actor": 12345},
        {"actor": "0"},
        {"asset": "123/../../me"},
        {"asset": "123?access_token=fiction"},
        {"asset": "https://example.invalid"},
        {"asset": "123\n"},
        {"asset": ""},
        {"credential": ""},
        {"credential": "fake\r\nhost: example.invalid"},
        {"reference": ""},
        {"reference": None},
        {"text": " \t"},
        {"text": "\ud800"},
        {"text": "hi\x00"},
        {"text": "x" * 1000},
        {"channel": "instagram", "text": "á" * 501},
    ],
)
async def test_fail_closed_without_a_request(params, exchange, change):
    transport, calls, _ = exchange
    assert await social_provider.reply(**(params | change), client=transport) == "blocked"
    assert not calls


@pytest.mark.parametrize(
    "status,data,expected",
    [
        (400, {"error": {"code": 100}}, "failed"),
        (401, {"error": {"code": 190}}, "failed"),
        (403, {"error": {"code": 10}}, "failed"),
        (429, {"error": {"code": 4}}, "failed"),
        (400, {"error": {"code": 2, "is_transient": True}}, "unknown"),
        (400, {"error": {"code": True}}, "unknown"),
        (400, {"error": {"code": 100}, **_RECEIPT}, "unknown"),
        (408, {"error": {"code": 100}}, "unknown"),
        (503, {"error": {"code": 2}}, "unknown"),
        (200, {"success": True}, "unknown"),
        (200, {"message_id": "mid.wrong", "recipient_id": _PAGE}, "unknown"),
        (200, {**_RECEIPT, "message_id": ""}, "unknown"),
        (200, {**_RECEIPT, "error": None}, "unknown"),
        (200, [_RECEIPT], "unknown"),
        (202, _RECEIPT, "unknown"),
    ],
)
async def test_only_confirmed_result_counts(params, exchange, status, data, expected):
    transport, calls, responses = exchange
    responses.append(httpx.Response(status, json=data))
    assert await social_provider.reply(**params, client=transport) == expected
    assert len(calls) == 1


async def test_redirect_not_followed_with_injected_client(params, exchange):
    transport, calls, responses = exchange
    responses.append(httpx.Response(307, headers={"Location": "https://example.invalid/"}))
    async with httpx.AsyncClient(
        transport=transport,
        follow_redirects=True,
        auth=("fake", "credentials"),
        params={"inherited": "false"},
        cookies={"unsafe": "cookie"},
    ) as client:
        assert await social_provider.reply(**params, client=client) == "unknown"
    (request,) = calls
    assert request.url.host == "graph.facebook.com" and not request.url.query
    assert "cookie" not in request.headers
    assert request.headers["authorization"] == f"Bearer {_TOKEN}"


async def test_bad_response_or_disconnect_never_retried_or_logged(params, exchange, caplog):
    transport, calls, responses = exchange
    caplog.set_level(logging.DEBUG)
    private = f"{_ACTOR} +12025550197 {_TOKEN} {_REF} {params['text']}"
    duplicate = '{"message_id":"mid.duplicate",' + json.dumps(_RECEIPT)[1:]
    responses.extend(
        [
            httpx.Response(200, text=duplicate),
            httpx.Response(200, text=private),
            httpx.Response(200, json=_RECEIPT, headers={"content-length": "2"}),
            httpx.Response(200, json=_RECEIPT, headers={"content-range": "bytes 0-2/10"}),
            httpx.Response(200, content=b" " * 16385 + json.dumps(_RECEIPT).encode()),
            httpx.ReadTimeout(private),
            httpx.RemoteProtocolError(private),
        ]
    )
    for attempt in range(len(responses)):
        assert await social_provider.reply(**params, client=transport) == "unknown"
        assert len(calls) == attempt + 1
    assert not caplog.records


async def test_total_deadline_includes_provider_wait(params, exchange, monkeypatch):
    _, calls, _ = exchange

    async def stalled(request):
        calls.append(request)
        await asyncio.sleep(1)
        return httpx.Response(200, json=_RECEIPT)

    monkeypatch.setattr(social_provider, "_DEADLINE", 0.03)
    result = await social_provider.reply(**params, client=httpx.MockTransport(stalled))
    assert result == "unknown"
    assert len(calls) == 1
