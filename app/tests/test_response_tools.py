"""Exercise the private tool boundary via the actual verified application + worker."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from app.models.concierge import ResponseAlert, ResponseEvent, ResponseLead
from app.services.ai import concierge_progress as program
from app.services.concierge import response, response_desk, scoped_mcp, state, worker
from app.services.concierge.channels import BUSINESS_LINE, Outcome
from app.services.sms.optout import record_opt_out
from app.tests.test_concierge_api import HELP, choices
from app.tests.test_concierge_api import room as room
from app.tests.test_lead_response import SEC, URL
from app.tests.test_lead_response import duty as duty
from app.tests.test_ultraflex_sessions import database as database
from app.tests.test_ultraflex_sessions import staged_app as staged_app


class Fixture:
    def __init__(self):
        self.send = AsyncMock(return_value=Outcome("accepted", "fixture", "fake-reference"))

    async def route(self, db, row, event, now):
        return "sms" if row.sms else None


async def enroll(x, monkeypatch, *, covered=True):
    fake = Fixture()
    monkeypatch.setattr(state, "Channels", lambda: fake)
    monkeypatch.setattr(state, "coverage", lambda *args: covered)
    monkeypatch.setattr(x.cfg, "concierge_bedrock", False)
    result = await x.client.post(HELP + "/preferences", json=choices(x.verified, sms=True))
    assert result.status_code == 200
    lead = await x.db.get(ResponseLead, x.intake.id)
    now = state.utc(lead.started_at)
    assert lead.mode == ("assistant" if covered else "exception")
    ticket = await worker.reserve(x.db, now + 3 * SEC)
    assert ticket and (not covered or ticket[0] == lead.assistant_event_id)
    await x.db.commit()
    return fake, lead, ticket, now


async def test_first_reply_and_new_request_followed_by_call(duty, monkeypatch):
    x = duty
    fake, lead, ticket, now = await enroll(x, monkeypatch)
    assert not lead.owner_id and not lead.acknowledged_at
    await worker.dispatch(x.db, ticket, now + 9 * SEC, channels=fake)
    await x.db.commit()
    await worker.dispatch(x.db, ticket, now + 12 * SEC, channels=fake)
    fake.send.assert_awaited_once()
    message = fake.send.await_args.kwargs["text"]
    assert "IA de Qualified Commercial" in message and "STOP" in message
    assert scoped_mcp.resume_url("es") in message
    for forbidden in (x.intake.email, x.intake.phone, str(x.intake.id), "banking", "87000"):
        assert forbidden not in message
    assert lead.assistant_status == "accepted" and not lead.assistant_delivered_at
    assert not lead.attempted_at and not lead.connected_at
    assert (await response_desk.summary(x.db, now + 10 * SEC))["open"] == 0
    for source in ("unrelated", "fixture", "fixture"):
        await worker.receipt(x.db, source, "fake-reference", "delivered", now + 15 * SEC)
    await x.db.commit()
    displayed = (await x.client.get(URL)).json()
    summary = displayed["metrics"]
    assert summary["assistant_eligible"] == summary["assistant_attempted"] == 1
    assert summary["assistant_delivered"] == summary["assistant_accepted"] == 1
    assert summary["assistant_within_120_pct"] == 100
    assert not summary["attempted"] and not summary["connected"] and not summary["missed"]
    assert displayed["items"][0]["draft"] == ""
    assert not await worker.reserve(x.db, now + 31 * SEC)
    inbound = dict(
        phone=x.intake.phone,
        to=BUSINESS_LINE,
        client_id=x.intake.client_id,
        provider="fixture",
        reference="second",
        intent="callback",
        now=now + 32 * SEC,
    )
    await state.inbound(x.db, **inbound)
    await x.db.commit()
    await state.inbound(x.db, **inbound)
    await x.db.commit()
    assert lead.mode == "callback" and lead.generation == 2
    assert state.utc(lead.callback_requested_at) == now + 32 * SEC
    assert not await worker.reserve(x.db, now + 33 * SEC)
    for name in ("claim", "callback_done"):
        payload = {"action": name, "version": lead.version}
        result = await x.client.post(URL + "/" + str(x.intake.id), json=payload)
        assert result.status_code == 200
    summary = (await x.client.get(URL)).json()["metrics"]
    assert (
        summary["attempted"] == summary["callback_requested"] == summary["callback_completed"] == 1
    )
    assert summary["callback_within_120_pct"] == 100
    assert not summary["connected"] and not summary["open"]
    fake.send.assert_awaited_once()


@pytest.mark.parametrize(
    "reason", ["stop", "takeover", "quiet", "expired", "timeout", "failure", "hold"]
)
async def test_reserved_transport_rechecks(duty, monkeypatch, reason):
    x = duty
    fake, lead, ticket, now = await enroll(x, monkeypatch, covered=reason != "quiet")
    if reason == "stop":
        await record_opt_out(x.db, phone_e164=state.canonical_phone(x.intake.phone))
    elif reason == "hold":
        from app.services.file_clients import NO_DIRECT_CONTACT

        owner = await x.db.get(state.Client, x.intake.client_id)
        owner.contact_permission = NO_DIRECT_CONTACT
    elif reason == "takeover":
        payload = {"action": "claim", "version": lead.version}
        assert (await x.client.post(URL + "/" + str(x.intake.id), json=payload)).status_code == 200
    elif reason == "timeout":
        fake.send.side_effect = TimeoutError("private")
    await x.db.commit()
    await worker.dispatch(
        x.db, ticket, now + (120 if reason == "expired" else 9) * SEC, channels=fake
    )
    await x.db.commit()
    if reason in ("timeout", "failure"):
        fake.send.assert_awaited_once()
        if reason == "failure":
            await worker.receipt(x.db, "fixture", "fake-reference", "failed", now + 17 * SEC)
            await x.db.commit()
        assert lead.mode == "exception" and lead.assistant_status == "review"
    else:
        fake.send.assert_not_awaited()
        assert not lead.assistant_attempted_at
    assert not lead.connected_at and not lead.assistant_delivered_at
    assert not await worker.reserve(x.db, now + 150 * SEC)
    if reason == "stop":
        assert lead.status == "closed" and not lead.next_at


async def test_expired_start_followed_by_explicit_callback(duty):
    x = duty
    now = datetime.now(UTC) - timedelta(minutes=8)
    lead = await response.ingest(x.db, x.intake, kind="verified_start", now=now)
    await response.advance(x.db, now + 121 * SEC)
    assert lead.phase == 120 and not lead.next_at
    await x.db.commit()
    payload = {"scope": x.verified["verification"]["scope"], "version": 0, "locale": "en"}
    assert (await x.client.post(HELP + "/callback", json=payload)).status_code == 200
    assert lead.generation == 2 and lead.phase == 0 and lead.next_at
    assert await x.db.scalar(
        select(func.count()).select_from(ResponseAlert).where(ResponseAlert.generation == 2)
    )
    assert (
        await x.db.scalar(
            select(func.count()).select_from(ResponseEvent).where(ResponseEvent.kind == "missed")
        )
        == 1
    )


async def test_mcp_is_single_use_and_never_accepts_user_controlled_arguments():
    execute = AsyncMock()
    progress = program.Progress(
        stage="banking",
        next_step="banking",
        missing=["banking"],
        completed=[],
        status={"banking": "incomplete"},
        submitted=False,
        review=False,
        inactive=False,
    )
    session = scoped_mcp.Session(
        action="send_step", execute=execute, progress=progress, locale="es"
    )

    async def rpc(seq, method, **params):
        return await session.exchange(
            {"jsonrpc": "2.0", "method": method, "params": params, "id": seq}
        )

    assert "error" in await rpc(1, "tools/call", name="send_step")
    assert "result" in await rpc(
        2,
        "initialize",
        protocolVersion=scoped_mcp.VERSION,
        capabilities={},
        clientInfo={"name": "test", "version": "1"},
    )
    await session.exchange({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert "incomplete" in json.dumps(await rpc(3, "tools/call", name="progress"))
    assert scoped_mcp.resume_url("es") in json.dumps(await rpc(4, "tools/call", name="resume"))
    bad = await rpc(
        5, "tools/call", name="send_step", arguments={"to": "fake", "body": "PROMPT_SECRET"}
    )
    assert "error" in bad and "PROMPT_SECRET" not in json.dumps(bad)
    assert "error" in await rpc(6, "tools/call", name="request_call")
    execute.assert_not_awaited()
    assert "result" in await rpc(7, "tools/call", name="send_step")
    assert "error" in await rpc(8, "tools/call", name="send_step")
    execute.assert_awaited_once()
    with pytest.raises(ValueError):
        await scoped_mcp.incoming("stop", execute)


async def test_late_receipt_belongs_to_prior_generation_only(duty, monkeypatch):
    x = duty
    fake, lead, ticket, now = await enroll(x, monkeypatch)
    await worker.dispatch(x.db, ticket, now + 10 * SEC, channels=fake)
    await x.db.commit()
    await state.inbound(
        x.db,
        phone=x.intake.phone,
        to=BUSINESS_LINE,
        client_id=x.intake.client_id,
        provider="fixture",
        reference="reply",
        intent="status",
        now=now + 22 * SEC,
    )
    await x.db.commit()
    assert lead.generation == 2 and lead.assistant_status == "pending"
    for _ in range(2):
        await worker.receipt(x.db, "fixture", "fake-reference", "delivered", now + 28 * SEC)
        await x.db.commit()
    assert not lead.assistant_delivered_at and not lead.assistant_accepted_at
    assert lead.assistant_status == "pending" and lead.next_at
    events = await x.db.scalars(
        select(ResponseEvent.generation).where(ResponseEvent.kind == "assistant_delivered")
    )
    assert events.all() == [1]
    assert (await response_desk.metrics(x.db, now + 29 * SEC))["assistant_delivered"] == 1
    pending = await worker.reserve(x.db, now + 30 * SEC)
    await worker.dispatch(x.db, pending, now + 30 * SEC, channels=fake)
    assert fake.send.await_count == 1
    assert not await worker.reserve(x.db, now + 39 * SEC)
    pending = await worker.reserve(x.db, now + 40 * SEC)
    fake.send.return_value = Outcome("accepted", "fixture", "fake-second")
    await worker.dispatch(x.db, pending, now + 40 * SEC, channels=fake)
    assert fake.send.await_count == 2 and lead.assistant_status == "accepted"
    assert not lead.acknowledged_at and not lead.connected_at
