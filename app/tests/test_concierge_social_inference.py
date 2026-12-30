"""Signed fictional turns, real local budget holds and no network access."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.models.concierge import (
    ClaudeCycle,
    Conversation,
    ResponseLead,
    SocialPairing,
    SocialReceipt,
)
from app.services.concierge import social_inbound as svc
from app.services.concierge.claude_budget import reserve, settle
from app.services.concierge.social_inbound import _rank
from app.tests.test_concierge_claude_identity import IDS, TOKEN
from app.tests.test_concierge_social_inbound import (
    database,  # noqa: F401
    room,  # noqa: F401
    staged_app,  # noqa: F401
    system,  # noqa: F401
)


@pytest.fixture
async def federated(system, monkeypatch):  # noqa: F811
    x = system
    for name, value in IDS.items():
        monkeypatch.setattr(x.cfg, "concierge_claude_wif_" + name, value)
    monkeypatch.setattr(x.cfg, "concierge_claude_wif_enabled", True)
    monkeypatch.setattr(x.cfg, "concierge_claude_max_organization_id", IDS["organization_id"])
    monkeypatch.setattr(x.cfg, "concierge_claude_max_only_until", x.cfg.concierge_claude_expires_at)
    monkeypatch.setattr(x.cfg, "concierge_claude_api_key", SecretStr(""))
    monkeypatch.setattr(x.cfg, "concierge_claude_opening_cents", 0)
    monkeypatch.setattr(svc.claude_budget, "reserve", reserve)
    monkeypatch.setattr(svc.claude_budget, "settle", settle)
    monkeypatch.setattr(svc.claude_budget.claude_alerts, "notify", AsyncMock(return_value=True))
    monkeypatch.setattr(svc, "_rank", _rank)
    x.acquire = AsyncMock(return_value=SecretStr(TOKEN))
    monkeypatch.setattr(svc.claude_identity, "acquire", x.acquire)

    async def choose(progress, locale, intent, *, bearer, social):
        assert bearer.get_secret_value() == TOKEN and social is True
        return await x.answer(progress, locale, intent)

    x.choose = AsyncMock(side_effect=choose)
    monkeypatch.setattr(svc.claude_api, "choose", x.choose)
    await x.connect()
    return x


async def test_unchanged_federated_turn_uses_only_the_reserved_credit(federated):
    x = federated
    # The final cent is already reserved. No unreserved credit is required.
    x.cfg.concierge_claude_opening_cents = 9999
    assert await x.incoming() == 200
    assert await x.incoming() == 200
    x.acquire.assert_awaited_once()
    x.choose.assert_awaited_once()
    x.send.assert_awaited_once()
    async with x.factory() as db:
        cycle = await db.scalar(select(ClaudeCycle))
        assert cycle.used_micros == 273 and not cycle.held_micros


@pytest.mark.parametrize("change", ["unverified", "different_org", "expiry"])
async def test_unverified_billing_skips_identity_model_and_send(federated, change):
    x = federated
    if change == "unverified":
        x.cfg.concierge_claude_max_only_until = None
    elif change == "expiry":
        x.cfg.concierge_claude_max_only_until += timedelta(minutes=1)
    else:
        x.cfg.concierge_claude_max_organization_id = "00000000-0000-4000-8000-000000000002"
    assert await x.incoming() == 200
    x.acquire.assert_not_awaited()
    x.choose.assert_not_awaited()
    x.send.assert_not_awaited()
    async with x.factory() as db:
        assert not await db.scalar(select(ClaudeCycle))


async def test_social_only_retries_low_credit_bell_without_model_or_customer(
    federated, monkeypatch
):
    x = federated
    assert x.cfg.concierge_social_claude and not x.cfg.concierge_claude_enabled
    x.cfg.concierge_claude_opening_cents = 8001
    notify = svc.claude_budget.claude_alerts.notify
    notify.side_effect = [False, True]
    now = datetime.now(UTC)
    for seconds in (0, 59, 60, 61, 180):
        monkeypatch.setattr(svc, "_now", lambda s=seconds: now + timedelta(seconds=s))
        await svc.recover()
        assert notify.await_count == (1 if seconds < 60 else 2)
    assert [call.args[1] for call in notify.await_args_list] == ["80", "80"]
    async with x.factory() as db:
        cycle = await db.scalar(select(ClaudeCycle))
        assert cycle.notices == "80" and not cycle.pending
        assert not cycle.used_micros and not cycle.held_micros
    x.acquire.assert_not_awaited()
    x.choose.assert_not_awaited()
    x.send.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    [
        "target",
        "stop",
        "takeover",
        "revoke",
        "progress",
        "expired",
        "paused",
        "lost_hold",
        "billing",
    ],
)
async def test_change_during_exchange_never_reaches_model(federated, monkeypatch, change):
    x = federated

    async def exchange(cfg):
        if change == "target":
            cfg.concierge_claude_wif_workspace_id = "wrkspc_different"
        elif change == "billing":
            cfg.concierge_claude_max_only_until = None
        elif change == "stop":
            assert await x.incoming("STOP", "stop") == 200
        elif change == "expired":
            later = datetime.now(UTC) + timedelta(seconds=115)
            monkeypatch.setattr(svc, "_now", lambda: later)
        else:
            async with x.factory.begin() as db:
                if change == "takeover":
                    (await db.scalar(select(ResponseLead))).owner_id = x.actor.id
                elif change == "revoke":
                    (await db.scalar(select(SocialPairing))).revoked_at = datetime.now(UTC)
                elif change == "progress":
                    (await db.scalar(select(Conversation))).inactive = True
                elif change == "paused":
                    cycle = await db.scalar(select(ClaudeCycle))
                    cycle.pause_until = datetime.now(UTC) + timedelta(minutes=1)
                else:
                    (await db.scalar(select(ClaudeCycle))).held_micros = 0
        return SecretStr(TOKEN)

    x.acquire.side_effect = exchange
    assert await x.incoming() == 200
    x.acquire.assert_awaited_once()
    x.choose.assert_not_awaited()
    x.send.assert_not_awaited()
    async with x.factory() as db:
        cycle = await db.scalar(select(ClaudeCycle))
        assert not cycle.used_micros and not cycle.held_micros
        receipt = await db.scalar(select(SocialReceipt).where(SocialReceipt.intent == "next"))
        assert receipt.state in ("blocked", "review")
