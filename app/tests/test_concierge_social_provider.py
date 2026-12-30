"""Synthetic Graph exchanges only. No real credentials, accounts or recipients."""

import asyncio
import json
import logging
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest

from app.services.concierge import social_guidance, social_provider

_ACTOR = "900000000000001"
_PAGE = "900000000000002"
_TOKEN = "fictional-test-token"
_REF = "internal-test-reservation"
_RECEIPT = {"recipient_id": _ACTOR, "message_id": "mid.synthetic$-123"}
_NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)


@pytest.fixture
def params(monkeypatch):
    monkeypatch.setattr(social_provider, "_now", lambda: _NOW)
    return dict(
        channel="messenger",
        actor=_ACTOR,
        asset=_PAGE,
        credential=_TOKEN,
        text=social_guidance.render_public("apply", "en"),
        reference=_REF,
        window_open=True,
        free=True,
        permit=social_provider.Permit(
            channel="messenger",
            received_at=_NOW,
            origin="inbound_message",
            native_approved=True,
            restricted=False,
            staff_owned=False,
        ),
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


@pytest.mark.parametrize("channel,locale", [("messenger", "en"), ("instagram", "es")])
async def test_only_scoped_text_sent_once(params, exchange, caplog, channel, locale):
    transport, calls, _ = exchange
    caplog.set_level(logging.DEBUG)
    body = social_guidance.render_public("apply", locale)
    params.update(channel=channel, text=body, permit=replace(params["permit"], channel=channel))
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


async def test_required_frozen_inbound_permit(params, exchange):
    transport, calls, _ = exchange
    permit = params.pop("permit")
    with pytest.raises(FrozenInstanceError):
        permit.staff_owned = True
    assert await social_provider.reply(**params, client=transport) == "blocked"
    for value in (None, True, asdict(permit)):
        assert await social_provider.reply(**params, permit=value, client=transport) == "blocked"
    assert not calls


@pytest.mark.parametrize(
    "change",
    [
        {"channel": "instagram"},
        {"received_at": _NOW.replace(tzinfo=None)},
        {"received_at": _NOW.isoformat()},
        {"received_at": _NOW + timedelta(microseconds=1)},
        {"received_at": _NOW - timedelta(seconds=120)},
        {"received_at": _NOW - timedelta(hours=23, minutes=59)},
        {"received_at": _NOW - timedelta(hours=24)},
        {"received_at": _NOW - timedelta(days=7)},
        {"origin": "follow"},
        {"origin": "click"},
        {"origin": "ad_click"},
        {"origin": "comment"},
        {"origin": "HUMAN_AGENT"},
        {"origin": "sponsored_message"},
        {"native_approved": False},
        {"native_approved": 1},
        {"staff_owned": True},
        {"staff_owned": 0},
        {"restricted": True},
        {"restricted": None},
    ],
)
async def test_ineligible_authorization_never_reaches_transport(params, exchange, change):
    transport, calls, _ = exchange
    params["permit"] = replace(params["permit"], **change)
    assert await social_provider.reply(**params, client=transport) == "blocked"
    assert not calls


async def test_offsets_and_final_deadline_at_network_boundary(params, exchange, monkeypatch):
    transport, calls, _ = exchange
    east = timezone(timedelta(hours=-5))
    start = (_NOW - timedelta(seconds=119, microseconds=999999)).astimezone(east)
    params["permit"] = replace(params["permit"], received_at=start)
    assert await social_provider.reply(**params, client=transport) == "accepted"
    times = iter([_NOW, _NOW + timedelta(microseconds=1)])
    monkeypatch.setattr(social_provider, "_now", lambda: next(times))
    assert await social_provider.reply(**params, client=transport) == "blocked"
    assert len(calls) == 1


@pytest.mark.parametrize("locale", ["en", "es"])
async def test_exact_approved_copy_only(params, exchange, locale):
    transport, calls, _ = exchange
    approved = [
        social_guidance.render_public(intent, locale) for intent in ("apply", "program", "playbook")
    ] + [social_guidance.render_step(locale, action) for action in social_guidance.STEP_ACTIONS]
    for body in approved:
        params["text"] = body
        assert await social_provider.reply(**params, client=transport) == "accepted"
    for altered in (
        "Send this instead.",
        "Your loan has been approved.",
        approved[0] + " ",
        approved[1] + "\nhttps://example.invalid",
        approved[2] + "?utm_campaign=private",
        approved[-1] + _REF,
        _ACTOR + approved[-1],
    ):
        params["text"] = altered
        assert await social_provider.reply(**params, client=transport) == "blocked"
    assert len(calls) == len(approved)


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
    if "channel" in change:
        params["permit"] = replace(params["permit"], channel=change["channel"])
    assert await social_provider.reply(**(params | change), client=transport) == "blocked"
    assert not calls


@pytest.mark.parametrize(
    "status,data,expected",
    [
        (400, {"error": {"code": 100}}, "failed"),
        (401, {"error": {"code": 190}}, "restricted"),
        (200, {"error": {"code": 368}, **_RECEIPT}, "restricted"),
        (404, {"error": {"code": 10}}, "restricted"),
        (403, {"error": {"code": 10}}, "restricted"),
        (429, {"error": {"code": 4}}, "limited"),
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


@pytest.mark.parametrize(
    "code,outcome",
    [(v, "restricted") for v in (3, 10, 102, 190, 200, 230, 299, 368)]
    + [(v, "limited") for v in (4, 17, 32, 341, 613, 80001, 80002, 80006)],
)
async def test_native_graph_error_overrides_retry_hint(params, exchange, caplog, code, outcome):
    transport, calls, responses = exchange
    error = {"code": code, "is_transient": True, "message": "private-provider-text"}
    responses.append(httpx.Response(400, json={"error": error}, headers={"Retry-After": "1"}))
    assert await social_provider.reply(**params, client=transport) == outcome
    assert len(calls) == 1
    assert "private-provider-text" not in caplog.text


@pytest.mark.parametrize(
    "status,outcome", [(401, "restricted"), (403, "restricted"), (429, "limited")]
)
async def test_hold_on_empty_or_non_json_error_without_retry(params, exchange, status, outcome):
    transport, calls, responses = exchange
    responses.append(httpx.Response(status, text="Access refused", headers={"Retry-After": "1"}))
    assert await social_provider.reply(**params, client=transport) == outcome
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
