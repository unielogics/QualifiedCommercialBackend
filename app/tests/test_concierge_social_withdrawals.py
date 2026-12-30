"""Signed fictional Meta deliveries. The only valid actions here are safety controls."""

import hmac
import json
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.models.concierge import SocialPrincipal, SocialReceipt
from app.routers import concierge_social as http
from app.services.concierge import social_signatures as receiver
from app.tests.test_concierge_social_inbound import (
    PAGE,
    SECRET,
    database,  # noqa: F401
    room,  # noqa: F401
    staged_app,  # noqa: F401
)
from app.tests.test_concierge_social_inbound import (
    system as system,
)
from app.tests.test_concierge_social_signatures import (
    _ACTOR,
    _APP,
    _ASSET,
    _CODE,
    _META,
    _event,
    _reject,
    _sign,
)

pytestmark = pytest.mark.parametrize("channel", _META)


def _quoted(channel, body="STOP", *, offset=0, echo=False, asset=_ASSET):
    data = _event(channel, body, offset=offset, asset=asset)
    event = data["entry"][0]["messaging"][0]
    event["message"]["reply_to"] = {"mid": "mid.private-quoted-marker"}
    if echo:
        event["sender"], event["recipient"] = event["recipient"], event["sender"]
        event["message"]["is_echo"] = True
    return data


@pytest.mark.parametrize("body", ["STOP", "¡ALTO!", "Do not contact me"])
@pytest.mark.parametrize("offset", [0, -86400])
def test_quote_uses_only_the_new_withdrawal_and_its_own_id(channel, body, offset, caplog):
    quoted = _quoted(channel, body, offset=offset)
    (stop,) = receiver.decode(**_sign(channel, quoted))
    assert stop.intent == "stop" and stop.actor == _ACTOR and not stop.pair
    assert (stop,) == receiver.decode(**_sign(channel, _event(channel, body, offset)))
    assert "private-quoted-marker" not in repr(asdict(stop)) + caplog.text


@pytest.mark.parametrize("body", ["Next", "How do I apply?", "PLAYBOOK", "QC " + _CODE, "HUMAN"])
def test_quoting_never_grants_a_reply_pairing_or_callback(channel, body):
    _reject(_sign(channel, _quoted(channel, body)))


@pytest.mark.parametrize("echo", [False, True])
@pytest.mark.parametrize(
    "context",
    [{"mid": ""}, {"mid": 123}, {"mid": "bad id"}, {"mid": "valid", "text": "STOP"}, None],
)
def test_bad_quote_never_creates_a_control(channel, echo, context):
    data = _quoted(channel, echo=echo)
    data["entry"][0]["messaging"][0]["message"]["reply_to"] = context
    _reject(_sign(channel, data))


def test_quoted_echo_never_classifies_outgoing_text_or_pauses_on_own_echo(channel, monkeypatch):
    data = _quoted(channel, echo=True)
    monkeypatch.setattr(receiver.program, "classify_inbound", lambda _: pytest.fail("read echo"))
    (pause,) = receiver.decode(**_sign(channel, data))
    assert pause.actor == _ACTOR and pause.intent == "takeover"
    data["entry"][0]["messaging"][0]["message"]["app_id"] = _APP
    assert receiver.decode(**_sign(channel, data), own_app=_APP) == ()
    _reject(_sign(channel, _quoted(channel, echo=True, offset=-301)))


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize(
    "bad", ["postback", "wrong_target", "missing_body", "future", "null", "quote"]
)
def test_malformed_sibling_quarantines_all_requests_but_preserves_valid_controls(
    channel, first, bad
):
    data = _event(channel, "STOP", offset=-86400)
    events = data["entry"][0]["messaging"]
    pause = _quoted(channel, echo=True)["entry"][0]["messaging"][0]
    pause["message"]["mid"] = "mid.echo"
    request = _event(channel, "PLAYBOOK")["entry"][0]["messaging"][0]
    request["message"]["mid"] = "mid.request"
    malformed = deepcopy(request)
    malformed["message"].update(mid="mid.bad", text="STOP")
    if bad == "postback":
        malformed["postback"] = malformed.pop("message")
    elif bad == "wrong_target":
        malformed["recipient"]["id"] = _APP
    elif bad == "missing_body":
        del malformed["message"]["text"]
    elif bad == "future":
        malformed["timestamp"] += 16000
    elif bad == "null":
        malformed = None
    else:
        malformed["message"]["reply_to"] = {"mid": "invalid space"}
    events.extend([pause, request, deepcopy(events[0])])
    events.insert(0 if first else len(events), malformed)
    signals = receiver.decode(**_sign(channel, data))
    assert [(s.intent, s.actor) for s in signals] == [("stop", _ACTOR), ("takeover", _ACTOR)]
    events[:] = [request, malformed]
    _reject(_sign(channel, data))


def test_strict_signed_envelope_scope_and_reference_integrity(channel):
    data = _quoted(channel)
    args = _sign(channel, data)
    _reject(args | {"raw": args["raw"] + b" "})
    _reject(args | {"asset": _APP})
    _reject(_sign(channel, _quoted(channel, offset=16)))
    events = data["entry"][0]["messaging"]
    other = deepcopy(events[0])
    other["sender"]["id"] = _APP
    events.append(other)
    _reject(_sign(channel, data))
    events[:] = [events[0]] * 33
    _reject(_sign(channel, data))
    events[:] = events[:1]
    data["entry"].append(_event(channel, asset=_APP)["entry"][0])
    _reject(_sign(channel, data))


@pytest.mark.parametrize("echo", [False, True])
async def test_signed_http_persists_only_control_and_blocks_later_request(system, channel, echo):
    asset = PAGE if channel == "messenger" else _ASSET
    data = _quoted(channel, asset=asset, echo=echo)
    entry = data["entry"][0]
    entry["time"] = now = int(datetime.now(UTC).timestamp() * 1000)
    events = entry["messaging"]
    events[0]["timestamp"] = now if echo else now - 86400000
    request = _event(channel, "PLAYBOOK", asset=asset)["entry"][0]["messaging"][0]
    request["timestamp"] = now
    request["message"]["mid"] = "mid.other"
    events.extend([{"unsupported": True}, request])
    raw = json.dumps(data).encode()
    signature = hmac.new(SECRET.encode(), raw, "sha256").hexdigest()
    for _ in range(2):
        res = await system.client.post(
            http.BASE + "/" + channel,
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": "sha256=" + signature,
            },
        )
        assert res.status_code == 200 and not res.content
    async with system.factory() as db:
        receipt = (await db.scalars(select(SocialReceipt))).one()
        assert receipt.state == ("takeover" if echo else "suppressed")
        principal = (await db.scalars(select(SocialPrincipal))).one()
        assert principal.paused and principal.suppressed is (not echo)
    assert await system.incoming("PLAYBOOK", mid="later", channel=channel) == 200
    system.model.assert_not_awaited()
    system.send.assert_not_awaited()
    system.bell.assert_not_awaited()
