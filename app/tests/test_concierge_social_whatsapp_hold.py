"""Signed YCloud → ASGI → local SQLite only. No customer data or actual transport."""

import hmac
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.models.concierge import Conversation, SocialPrincipal, SocialReceipt
from app.models.sms_opt_out import SmsOptOut
from app.services.concierge import social_inbound as svc
from app.tests.test_concierge_api import HELP, choices
from app.tests.test_concierge_social_inbound import (
    database,  # noqa: F401
    room,  # noqa: F401
    staged_app,  # noqa: F401
    system,  # noqa: F401
)
from app.tests.test_concierge_social_signatures import _ASSET, _PHONE, _SECRET, _event

_PATH = "/api/v1/concierge/social/events/whatsapp"
_VERIFIED = "+12025550104"  # Reserved fictional phone in the staged UltraFlex session.


@pytest.fixture
async def wa(system, monkeypatch):  # noqa: F811
    x = system
    monkeypatch.setattr(x.cfg, "concierge_social_waba_id", _ASSET)
    monkeypatch.setattr(x.cfg, "concierge_social_ycloud_secret", SecretStr(_SECRET.decode()))
    monkeypatch.setattr(x.cfg, "concierge_social_whatsapp", "review")
    dispatch = AsyncMock()
    monkeypatch.setattr(svc, "dispatch", dispatch)

    async def post(text="next", mid="one", *, phone=_VERIFIED, age=0, tamper=False, **fields):
        now = datetime.now(UTC)
        event = _event("whatsapp", text)
        event["createTime"] = now.isoformat()
        message = event["whatsappInboundMessage"]
        message.update(
            {
                "wamid": "wamid." + mid,
                "from": phone,
                "sendTime": (now - timedelta(seconds=age)).isoformat(),
                **fields,
            }
        )
        raw = json.dumps(event).encode()
        stamp = str(int(now.timestamp()))
        digest = hmac.new(_SECRET, stamp.encode() + b"." + raw, "sha256").hexdigest()
        result = await x.client.post(
            _PATH,
            content=raw + (b" " if tamper else b""),
            headers={
                "Content-Type": "application/json",
                "YCloud-Signature": f"t={stamp},s={digest}",
            },
        )
        assert not result.content and result.headers["cache-control"] == "private, no-store"
        return result.status_code

    x.post_wa = post
    yield x
    dispatch.assert_not_awaited()
    x.send.assert_not_awaited()
    x.model.assert_not_awaited()
    x.reserve.assert_not_awaited()


async def test_1951_inactive_by_default_and_never_live(wa):
    default = type(wa.cfg).model_fields["concierge_social_whatsapp"].default
    assert default == "off"
    for mode in (default, "live"):
        wa.cfg.concierge_social_whatsapp = mode
        assert await wa.post_wa() == 404
    wa.bell.assert_not_awaited()
    async with wa.factory() as db:
        assert not await db.scalar(select(SocialPrincipal))


async def test_wrong_line_waba_stale_or_unsigned_have_no_side_effects(wa):
    assert await wa.post_wa("STOP", to=_PHONE) == 403
    assert await wa.post_wa("STOP", wabaId="900000000000004") == 403
    assert await wa.post_wa("STOP", tamper=True) == 403
    assert await wa.post_wa("How do I apply?", age=301) == 403
    wa.bell.assert_not_awaited()
    async with wa.factory() as db:
        assert not await db.scalar(select(SocialPrincipal))
        assert not await db.scalar(select(SocialReceipt))
        assert not await db.scalar(select(SmsOptOut))


async def test_review_does_not_bind_an_unrelated_sender_or_expose_their_text(wa, caplog):
    consent = choices(wa.secured, whatsapp=True)
    assert (await wa.client.post(HELP + "/preferences", json=consent)).status_code == 200
    payload = "fictional private marker 0000"
    assert await wa.post_wa(payload, phone=_PHONE) == 200
    assert await wa.post_wa(payload, phone=_PHONE) == 200
    async with wa.factory() as db:
        receipt = (await db.scalars(select(SocialReceipt))).one()
        assert receipt.state == "review" and receipt.intake_id is None
        assert receipt.intent == "sensitive"
        principal = (await db.scalars(select(SocialPrincipal))).one()
        assert not principal.paused and principal.intake_id is None
        assert not (await db.scalar(select(Conversation))).reply_at
        saved = str(vars(receipt)) + str(vars(principal)) + caplog.text
        assert _PHONE not in saved and payload not in saved
    wa.bell.assert_awaited_once()


async def test_review_only_verified_1951_turn_then_delayed_stop_suppresses_both_channels(wa):
    consent = choices(wa.secured, sms=True, whatsapp=True)
    assert (await wa.client.post(HELP + "/preferences", json=consent)).status_code == 200
    assert await wa.post_wa("¿Qué sigue?") == 200
    async with wa.factory() as db:
        row = (await db.scalars(select(Conversation))).one()
        first = (await db.scalars(select(SocialReceipt))).one()
        assert first.state == "review" and first.intake_id == row.intake_id
        assert row.handoff and row.status == "paused"
    for _ in range(2):
        assert await wa.post_wa("STOP", "opt-out", age=3600) == 200
    assert await wa.post_wa("How do I apply?", "later") == 200
    async with wa.factory() as db:
        principal = (await db.scalars(select(SocialPrincipal))).one()
        assert principal.suppressed and principal.paused
        block = (await db.scalars(select(SmsOptOut))).one()
        assert block.phone_e164 == _VERIFIED and block.source == "whatsapp_reply"
        assert block.cleared_at is None
        row = (await db.scalars(select(Conversation))).one()
        assert row.status == "suppressed" and not row.sms and not row.whatsapp
        states = (await db.scalars(select(SocialReceipt.state))).all()
        assert sorted(states) == ["ignored", "review", "suppressed"]
