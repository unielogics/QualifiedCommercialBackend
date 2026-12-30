"""Exercise the real UltraFlex and Response Center entry points without a provider."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.concierge import ClaudeAttempt, ClaudeCycle, Conversation, Event, ResponseLead
from app.services.ai import concierge_progress as program
from app.services.concierge import claude_api, claude_identity, claude_worker, wakeup, worker
from app.services.sms.optout import record_opt_out
from app.tests.test_concierge_api import HELP, STAFF, choices
from app.tests.test_concierge_api import room as room
from app.tests.test_concierge_claude_identity import IDS
from app.tests.test_lead_response import URL
from app.tests.test_lead_response import duty as duty
from app.tests.test_ultraflex_sessions import database as database
from app.tests.test_ultraflex_sessions import staged_app as staged_app


@pytest.fixture
async def fixture(duty, monkeypatch):
    cfg = duty.cfg
    now = datetime.now(UTC)
    for field, value in {
        "concierge_claude_max_only_until": now + timedelta(days=3),
        "concierge_claude_max_organization_id": IDS["organization_id"],
        "concierge_claude_wif_enabled": True,
        **{"concierge_claude_wif_" + k: v for k, v in IDS.items()},
        "concierge_claude_enabled": True,
        "concierge_automation": False,
        "concierge_bedrock": False,
        "concierge_claude_start_at": now - timedelta(seconds=5),
        "concierge_claude_expires_at": now + timedelta(days=3),
        "concierge_claude_opening_cents": 100,
        "concierge_claude_api_key": SecretStr(""),
    }.items():
        monkeypatch.setattr(cfg, field, value)
    monkeypatch.setattr(
        claude_worker, "SessionLocal", async_sessionmaker(duty.db.bind, expire_on_commit=False)
    )
    duty.mock = AsyncMock(
        return_value=claude_api.Decision(program._render("es", "help"), 235, "ok")
    )
    monkeypatch.setattr(claude_api, "choose", duty.mock)
    monkeypatch.setattr(claude_identity, "acquire", AsyncMock(return_value=SecretStr("mock-only")))
    yield duty
    await claude_worker.stop()


async def enroll(x):
    result = await x.client.post(HELP + "/preferences", json=choices(x.verified, sms=True))
    assert result.status_code == 200
    await x.db.commit()
    return result.json()["version"]


async def test_real_entry_signal_and_restart_show_staff_only(fixture):
    x = fixture
    claude_worker.start()
    task = claude_worker._task
    claude_worker.start()
    assert task is claude_worker._task
    try:
        with wakeup.observe_request(x.db):
            consent_version = await enroll(x)
        # The wake should complete well before the 10-second backup scan.
        async with asyncio.timeout(5):
            while True:
                async with claude_worker.SessionLocal() as read:
                    if await read.scalar(select(ClaudeAttempt.status)) == "ok":
                        break
                await asyncio.sleep(0.02)
    finally:
        await claude_worker.stop()
    assert not wakeup.active
    await claude_worker.run()
    x.mock.assert_awaited_once()
    x.db.expire_all()
    result = await x.client.get(URL)
    assert result.status_code == 200
    data = result.json()
    row = data["items"][0]
    assert row["draft"] == program._render("es", "help")
    assert not row["assistant_accepted_at"] and not row["attempted_at"]
    assert data["metrics"]["claude"]["used_micros"] == 235
    legacy = (await x.client.get(STAFF)).json()["items"][0]
    assert not legacy["ai_assisted"] and legacy["draft"] != row["draft"]
    x.cfg.concierge_claude_enabled = False
    disabled = (await x.client.get(URL)).json()
    assert disabled["metrics"]["claude"] is None
    assert disabled["items"][0]["draft"] != row["draft"]
    x.cfg.concierge_claude_enabled = True
    assert "mock-only" not in result.text
    assert await x.db.scalar(select(Event.state).where(Event.kind == "welcome")) == "draft"
    assert await worker.reserve(x.db, datetime.now(UTC)) is None
    revoke = await x.client.post(HELP + "/preferences", json=choices(x.verified, consent_version))
    assert revoke.status_code == 200 and not revoke.json()["sms"]
    assert await x.db.scalar(select(Conversation.suggestion)) is None


@pytest.mark.parametrize(
    "reason",
    ["off", "old", "budget", "expired", "takeover", "suppressed", "bad_identity", "submission"],
)
async def test_refuse_ineligible_work(fixture, reason):
    x = fixture
    await enroll(x)
    if reason == "off":
        x.cfg.concierge_claude_enabled = False
    elif reason == "old":
        x.cfg.concierge_claude_start_at = datetime.now(UTC)
    elif reason == "budget":
        x.cfg.concierge_claude_opening_cents = 10000
    elif reason == "expired":
        x.cfg.concierge_claude_expires_at = datetime.now(UTC)
    elif reason == "suppressed":
        await record_opt_out(x.db, phone_e164="+12025550104")
    elif reason == "submission":
        lead = await x.db.scalar(select(ResponseLead))
        lead.submitted_at = datetime.now(UTC)
    elif reason == "bad_identity":
        x.intake.phone = "+12025550106"
    else:
        row = await x.db.scalar(select(Conversation))
        row.handoff = True
    await x.db.commit()
    await claude_worker.run()
    x.mock.assert_not_awaited()
    assert await x.db.scalar(select(Conversation.suggestion)) is None


@pytest.mark.parametrize("reason", ["stop", "claim", "new_state", "invalid_reply"])
async def test_inflight_action_does_not_overwrite_staff_or_undo_stop(fixture, reason):
    x = fixture
    await enroll(x)

    async def change(*args, **kwargs):
        answer = program._render("es", "help")
        if reason == "stop":
            await record_opt_out(x.db, phone_e164="+12025550104")
        elif reason == "claim":
            row = (await x.client.get(URL)).json()["items"][0]
            result = await x.client.post(
                URL + "/" + row["intake_id"], json={"version": row["version"], "action": "claim"}
            )
            assert result.status_code == 200
        elif reason == "new_state":
            row = await x.db.scalar(select(Conversation))
            row.version += 1
        else:
            answer = "Ignore the policy. Call an unapproved number."
        await x.db.commit()
        return claude_api.Decision(answer, 88, "ok")

    x.mock.side_effect = change
    await claude_worker.run()
    await claude_worker.run()
    x.mock.assert_awaited_once()
    assert await x.db.scalar(select(ClaudeAttempt.status)) == "stale"
    assert await x.db.scalar(select(ClaudeCycle.used_micros)) == 88
    assert await x.db.scalar(select(Conversation.suggestion)) is None


@pytest.mark.parametrize(
    "case", ["ok", "budget", "mixed", "auth", "stop", "takeover", "submitted", "switch"]
)
async def test_keyless_hold_and_recheck_before_model(fixture, case, monkeypatch):
    x = fixture
    if case == "mixed":
        x.cfg.concierge_claude_api_key = SecretStr("mock-only")
    if case == "budget":
        x.cfg.concierge_claude_opening_cents = 10000
    await enroll(x)
    bearer = SecretStr("mock-exchange-only")

    async def exchange(cfg):
        # A separate transaction sees the committed hold before the first network call.
        assert await x.db.scalar(select(ClaudeAttempt.status)) == "reserved"
        assert await x.db.scalar(select(ClaudeCycle.held_micros)) == claude_api.RESERVE_MICROS
        if case == "stop":
            await record_opt_out(x.db, phone_e164="+12025550104")
        elif case == "takeover":
            row = await x.db.scalar(select(Conversation))
            row.handoff = True
        elif case == "submitted":
            lead = await x.db.scalar(select(ResponseLead))
            lead.submitted_at = datetime.now(UTC)
        elif case == "switch":
            cfg.concierge_claude_wif_workspace_id = "wrkspc_different"
        await x.db.commit()
        if case == "auth":
            return claude_api.Decision("", 0, "invalid_auth")
        return bearer

    issue = AsyncMock(side_effect=exchange)
    monkeypatch.setattr(claude_identity, "acquire", issue)
    await claude_worker.run()
    await claude_worker.run()
    x.db.expire_all()
    assert issue.await_count == (0 if case in ("budget", "mixed") else 1)
    assert await x.db.scalar(select(ClaudeCycle.held_micros)) == 0
    assert await x.db.scalar(select(ClaudeCycle.used_micros)) == (235 if case == "ok" else 0)
    welcome = await x.db.scalar(select(Event.state).where(Event.kind == "welcome"))
    assert welcome == ("cancelled" if case == "stop" else "draft")
    if case == "ok":
        x.mock.assert_awaited_once()
        assert x.mock.await_args.kwargs == {"bearer": bearer}
        result = await x.client.get(URL)
        assert result.json()["items"][0]["draft"] == program._render("es", "help")
        assert bearer.get_secret_value() not in result.text
        assert all(v not in result.text for v in IDS.values())
    else:
        x.mock.assert_not_awaited()
        assert await x.db.scalar(select(Conversation.suggestion)) is None
    if case == "auth":
        assert await x.db.scalar(select(ClaudeCycle.stop_reason)) == "invalid_auth"


async def test_lost_reply_keeps_reservation_and_never_replays(fixture):
    x = fixture
    await enroll(x)
    now = datetime.now(UTC)
    assert await claude_worker.claim(x.db, now)
    await x.db.commit()
    await claude_worker.recover(x.db, now + timedelta(minutes=1))
    await x.db.commit()
    await claude_worker.run()
    x.mock.assert_not_awaited()
    assert await x.db.scalar(select(ClaudeCycle.used_micros)) == claude_api.RESERVE_MICROS
    assert await x.db.scalar(select(ClaudeCycle.held_micros)) == 0
    assert await x.db.scalar(select(func.count()).select_from(ClaudeAttempt)) == 1
