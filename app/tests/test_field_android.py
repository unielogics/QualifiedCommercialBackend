"""Isolated Android consent, idempotency and exact receipt binding."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from app.models.sms_message import SmsMessage
from app.services import sms
from app.services.sms import field_android as fold
from app.tests.test_field_desk_handoff import (
    ROOT,
    database,  # noqa: F401
    payload,
    setup,  # noqa: F401
)


async def test_fold_link(setup, monkeypatch):  # noqa: F811
    client, db, *_ = setup
    monkeypatch.setattr(sms._provider(), "selected_provider", lambda: "android")
    send = AsyncMock(return_value="queued")
    monkeypatch.setattr(fold, "_relay", send)
    data = (await client.post(ROOT, json=payload())).json()
    url = ROOT + "/" + data["id"] + "/delivery"
    request = {"channel": "sms", "disclosure_version": "field-application-link-v1", "applicant_opt_in": True}
    for _ in range(2):
        assert (await client.post(url, json=request)).json() == {"status": "accepted"}
    send.assert_awaited_once()
    row = await db.scalar(select(SmsMessage))
    assert row.body == fold.MASK and row.status == "queued"
    assert send.await_args.args[:3] == ("send", row.provider_message_id, row.phone_e164)
    assert data["application_url"] in send.await_args.args[3]
    from contextlib import asynccontextmanager

    from app import db as database_module

    @asynccontextmanager
    async def session():
        yield db

    monkeypatch.setattr(database_module, "SessionLocal", session)
    send.return_value = "delivered"
    await fold.check_field_receipts()
    assert send.await_args.args == ("status", row.provider_message_id, row.phone_e164)
    await fold.check_field_receipts()
    assert send.await_count == 2
    fold._apply(row, "sent")
    assert row.status == "delivered" and row.delivered_at
    await db.commit()
    assert (await client.get(url)).json()["channels"][0]["status"] == "delivered"


async def test_fold_suppression_race(setup, monkeypatch):  # noqa: F811
    _, db, *_ = setup
    send = AsyncMock()
    monkeypatch.setattr(fold, "_relay", send)
    monkeypatch.setattr(fold, "is_opted_out", AsyncMock(return_value=True))
    result = await fold.send_link(db, "+12025550144", "placeholder")
    assert not result.ok
    send.assert_not_awaited()


async def test_receipt_binding(monkeypatch):
    monkeypatch.setattr(fold, "get_settings", lambda: SimpleNamespace(
        sms_provider="android", relay_auth_token="fixture", relay_sms_url="http://127.0.0.1:3000"
    ))
    ref, phone = "fd" + "a" * 32, "+12025550144"
    valid = {"id": ref, "to": phone, "from": fold.LINE, "state": "delivered"}
    for delta in ({"id": "other"}, {"to": "+12025550150"}, {"from": phone}, {"state": "ok"}, {}):
        response = httpx.Response(200, json={**valid, **delta}, request=httpx.Request("POST", "http://localhost"))
        post = AsyncMock(return_value=response)
        monkeypatch.setattr(httpx.AsyncClient, "post", post)
        assert await fold._relay("status", ref, phone) == ("unknown" if delta else "delivered")
        assert "message" not in post.await_args.kwargs["json"]




async def test_waiting_only_before_dispatch(setup, monkeypatch):  # noqa: F811
    from contextlib import asynccontextmanager

    client, db, *_ = setup
    monkeypatch.setattr(sms._provider(), "selected_provider", lambda: "android")
    monkeypatch.setattr(fold, "get_settings", lambda: SimpleNamespace(
        resource_marketing_url="https://qualifiedcommercial.com"
    ))
    send = AsyncMock(side_effect=["waiting", "waiting", "sent"])
    monkeypatch.setattr(fold, "_relay", send)
    data = (await client.post(ROOT, json=payload())).json()
    url = ROOT + "/" + data["id"] + "/delivery"
    request = {"channel": "sms", "disclosure_version": "field-application-link-v1", "applicant_opt_in": True}
    for _ in range(2):
        assert (await client.post(url, json=request)).json() == {"status": "waiting"}
    assert send.await_count == 1

    @asynccontextmanager
    async def session():
        yield db

    for _ in range(3):
        await fold.drain_waiting(session)
    assert send.await_count == 3
    assert send.await_args_list[0] == send.await_args_list[1] == send.await_args_list[2]
    assert (await client.get(url)).json()["channels"][0]["status"] == "sent"


@pytest.mark.parametrize("reason", ["expired", "suppressed", "ambiguous", "suspended"])
async def test_cancel_waiting(setup, monkeypatch, reason):  # noqa: F811
    from contextlib import asynccontextmanager
    from datetime import UTC, datetime

    client, db, *_ = setup
    monkeypatch.setattr(sms._provider(), "selected_provider", lambda: "android")
    send = AsyncMock(return_value="waiting")
    monkeypatch.setattr(fold, "_relay", send)
    data = (await client.post(ROOT, json=payload())).json()
    url = ROOT + "/" + data["id"] + "/delivery"
    request = {"channel": "sms", "disclosure_version": "field-application-link-v1", "applicant_opt_in": True}
    assert (await client.post(url, json=request)).json() == {"status": "waiting"}

    @asynccontextmanager
    async def session():
        yield db

    row = await db.scalar(select(SmsMessage))
    if reason == "expired":
        row.created_at = datetime.now(UTC) - fold.WINDOW
    elif reason == "suppressed":
        monkeypatch.setattr(fold, "is_opted_out", AsyncMock(return_value=True))
    elif reason == "suspended":
        setup[3].account_status = "suspended"
    else:
        send.return_value = "unknown"
    await db.commit()
    for _ in range(2):
        await fold.drain_waiting(session)
    expected = {"expired": "expired", "ambiguous": "needs_review"}.get(reason, "failed")
    assert (await client.get(url)).json()["channels"][0]["status"] == expected
    assert send.await_count == (2 if reason == "ambiguous" else 1)




async def test_only_trusted_non_dispatch_may_wait(monkeypatch):
    monkeypatch.setattr(fold, "get_settings", lambda: SimpleNamespace(
        sms_provider="android", relay_auth_token="fixture", relay_sms_url="http://127.0.0.1:3000"
    ))
    ref = "fd" + "d" * 32
    proof = {"id": ref, "dispatch": "not_started"}
    for code, result, expected in [
        (425, proof, "waiting"), (425, {}, "unknown"), (425, {**proof, "id": "wrong"}, "unknown"),
        (502, proof, "unknown"), (409, proof, "blocked"),
    ]:
        response = httpx.Response(code, json=result, request=httpx.Request("POST", "http://localhost"))
        monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(return_value=response))
        assert await fold._relay("send", ref, "+12025550144", "fixture") == expected

