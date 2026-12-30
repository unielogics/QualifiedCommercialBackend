"""Signed fictional callbacks and interrupted native-send bookkeeping."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.models.concierge import (
    Conversation,
    ResponseEvent,
    ResponseLead,
    SocialPairing,
    SocialReceipt,
)
from app.services.concierge import social_inbound as svc
from app.tests.test_concierge_social_inbound import (
    database,  # noqa: F401
    room,  # noqa: F401
    staged_app,  # noqa: F401
)
from app.tests.test_concierge_social_inbound import (
    system as system,
)
from app.tests.test_concierge_social_signatures import _ACTOR


@pytest.mark.parametrize("gate", ["restricted", "expired", "review"])
@pytest.mark.parametrize(
    "channel,locale,request_text",
    [("messenger", "en", "Call me"), ("instagram", "es", "Llámame")],
)
async def test_verified_callback_survives_reply_hold(system, gate, channel, locale, request_text):
    x = system
    await x.connect(channel, locale)
    now = datetime.now(UTC)
    if gate == "restricted":
        async with x.factory.begin() as db:
            assert await svc.social_hold.hold(db, channel, gate, now)
    elif gate == "expired":
        setattr(x.cfg, f"concierge_social_{channel}_cleared_until", now - timedelta(seconds=1))
    else:
        setattr(x.cfg, f"concierge_social_{channel}", "review")

    for _ in range(2):
        assert await x.incoming(request_text, "request", channel) == 200
    async with x.factory() as db:
        row = (await db.scalars(select(Conversation))).one()
        lead = (await db.scalars(select(ResponseLead))).one()
        receipt = (
            await db.scalars(select(SocialReceipt).where(SocialReceipt.intent == "callback"))
        ).one()
        assert row.intake_id == receipt.intake_id == lead.intake_id
        assert row.callback_requested and row.handoff and row.status == "paused"
        assert receipt.state == "review" and not receipt.action
        assert lead.mode == "callback" and lead.callback_requested_at
        assert not lead.callback_completed_at and not lead.attempted_at and not lead.connected_at
        assert not lead.assistant_event_id and not lead.assistant_accepted_at
        callbacks = select(ResponseEvent).where(ResponseEvent.kind == "callback_requested")
        assert (await db.scalars(callbacks)).one().intake_id == row.intake_id
    x.send.assert_not_awaited()
    x.model.assert_not_awaited()
    x.reserve.assert_not_awaited()


@pytest.mark.parametrize(
    "reason",
    ["sender", "binding", "revoked", "submitted", "staff", "stop", "before_link", "pilot_file"],
)
async def test_held_channel_cannot_bypass_existing_grant_or_ownership(system, reason):
    x = system
    await x.connect()
    kwargs = {}
    async with x.factory.begin() as db:
        assert await svc.social_hold.hold(db, "messenger", "limited", datetime.now(UTC))
        link = (await db.scalars(select(SocialPairing))).one()
        if reason == "sender":
            kwargs["actor_id"] = "900009"
        elif reason == "binding":
            link.binding = "0" * 64
        elif reason == "revoked":
            link.revoked_at = datetime.now(UTC)
        elif reason == "submitted":
            (await db.scalar(select(svc.state.Draft))).submitted_at = datetime.now(UTC)
        elif reason == "staff":
            (await db.scalar(select(Conversation))).handoff = True
        elif reason == "before_link":
            kwargs["timestamp"] = svc.state.utc(link.used_at) - timedelta(seconds=1)
        elif reason == "pilot_file":
            dest = svc.route("messenger")
            x.cfg.concierge_social_messenger_scope = SecretStr(
                f"messenger:{dest.own_app}:{dest.page}:{dest.asset}:pilot:"
                f"{dest.identity(_ACTOR)}:{'0' * 64}"
            )
    if reason == "stop":
        assert await x.incoming("STOP", "stop") == 200
    assert await x.incoming("Call me", "request", **kwargs) == 200
    async with x.factory() as db:
        row = (await db.scalars(select(Conversation))).one()
        assert not row.callback_requested
        assert not await db.scalar(select(ResponseLead))
        receipt = (
            await db.scalars(select(SocialReceipt).where(SocialReceipt.intent == "callback"))
        ).one()
        assert receipt.intake_id is None
    x.send.assert_not_awaited()
    x.model.assert_not_awaited()


@pytest.mark.parametrize("result", ["restricted", "limited"])
async def test_failed_lead_update_preserves_channel_hold_and_prevents_retries(
    system, monkeypatch, result
):
    x = system
    await x.connect("instagram")
    x.send.return_value = result
    transition = svc.response.transition

    async def broken_update(db, event, name, now):
        changed = await transition(db, event, name, now)
        if name == "failed":
            # Force a real SQL constraint failure after the provider response.
            await db.flush()
            prior = await db.scalar(select(ResponseEvent).limit(1))
            db.add(
                ResponseEvent(
                    intake_id=prior.intake_id,
                    generation=prior.generation,
                    kind=prior.kind,
                    at=now,
                    dedupe=prior.dedupe,
                )
            )
            await db.flush()
        return changed

    with monkeypatch.context() as patch:
        patch.setattr(svc.response, "transition", broken_update)
        assert await x.incoming("next", "first", "instagram") == 200
    x.send.assert_awaited_once()
    x.bell.assert_awaited_once()
    assert x.bell.await_args.kwargs["hold"] is True
    async with x.factory.begin() as db:
        assert await svc.social_hold.blocked(db, "instagram")
        assert not await svc.social_hold.blocked(db, "messenger")
        receipt = (
            await db.scalars(select(SocialReceipt).where(SocialReceipt.intent == "next"))
        ).one()
        assert receipt.state == "sending"
        receipt.updated_at -= timedelta(minutes=2)
    assert await x.incoming("PLAYBOOK", "other", "instagram", actor_id="900009") == 200
    await svc.recover()
    assert await x.incoming("next", "first", "instagram") == 200
    async with x.factory() as db:
        assert await svc.social_hold.blocked(db, "instagram")
        assert (await db.get(SocialReceipt, receipt.reference)).state == "unknown"
        lead = (await db.scalars(select(ResponseLead))).one()
        assert lead.mode == "exception" and not lead.assistant_accepted_at
    x.send.assert_awaited_once()
    x.model.assert_awaited_once()
