"""Isolated Android consent, idempotency and exact receipt binding."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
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

