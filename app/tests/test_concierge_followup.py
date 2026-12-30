"""Verified intake to application log. No model, mail, Meta or phone access."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.concierge import Conversation, Event, ResponseLead
from app.services.concierge import automatic_consent, followup, followup_log, state, worker
from app.services.concierge.channels import Outcome
from app.services.sms.optout import record_opt_out
from app.tests.test_concierge_api import HELP, STAFF
from app.tests.test_concierge_api import room as room
from app.tests.test_lead_response import URL
from app.tests.test_lead_response import duty as duty
from app.tests.test_ultraflex_sessions import database as database
from app.tests.test_ultraflex_sessions import staged_app as staged_app
from app.tests.test_ultraflex_sessions import verify

SEC = timedelta(seconds=1)
PATH = HELP + "/automation"


def payload(data, channels):
    return dict(
        scope=data["scope"],
        version=data["version"],
        locale="es",
        channels=channels,
        disclosure_version=automatic_consent.DISCLOSURE,
    )


@pytest.fixture
async def pilot(duty, room, monkeypatch):
    x = duty
    assert "automation" not in (await x.client.get(HELP)).json()
    x.offer = (await x.client.get(HELP)).json()
    assert (await x.client.post(PATH, json=payload(x.offer, ["sms"]))).status_code == 409
    monkeypatch.setattr(x.cfg, "concierge_automation", True)
    monkeypatch.setattr(x.cfg, "concierge_reminders_approved", True)
    monkeypatch.setattr(state, "coverage", lambda *args: True)
    x.route = followup.Transport()
    x.route.offered = lambda: frozenset(("email", "sms", "whatsapp"))
    x.route.free_reminder = AsyncMock(return_value=True)
    x.route.submit = AsyncMock(return_value=Outcome("accepted", "synthetic", "fictional-id"))
    monkeypatch.setattr(followup, "Transport", lambda: x.route)
    offer = (await x.client.get(HELP)).json()
    assert offer["automation"] == {"channels": [], "available": ["sms", "whatsapp"]}
    assert (await x.client.post(PATH, json=payload(offer, ["email"]))).status_code == 409
    await verify(x.client, room[-1], "email")
    x.offer = (await x.client.get(HELP)).json()
    assert "email" in x.offer["automation"]["available"]
    x.draft = await x.db.scalar(select(state.Draft))
    return x


async def joined(x, selected):
    result = await x.client.post(PATH, json=payload(x.offer, selected))
    assert result.status_code == 200, result.text
    x.opt = result.json()
    assert x.opt["automation"]["channels"] == sorted(selected)
    assert not x.opt["sms"] and not x.opt["whatsapp"] and not x.opt["callback_requested"]
    x.row = await x.db.get(Conversation, x.intake.id)
    x.lead = await x.db.get(ResponseLead, x.intake.id)
    assert x.lead.kind == "preferences" and not x.lead.callback_requested_at
    x.due = state.utc(x.row.idle_at)
    assert x.due == state.utc(x.row.started_at) + timedelta(hours=24)
    await worker.maintain(x.db, x.due - SEC)
    assert not await followup.reserve(x.db, x.due - SEC)
    await x.db.commit()


async def queued(x):
    await worker.maintain(x.db, x.due)
    await x.db.commit()
    assert not await worker.reserve(x.db, x.due)
    x.job = await followup.reserve(x.db, x.due)
    assert x.job
    await x.db.commit()


@pytest.mark.parametrize(
    "selected,expected",
    [(["email"], "email"), (["sms"], "sms"), (["whatsapp", "sms", "email"], "sms")],
)
async def test_one_check_in_logged_on_exact_file(pilot, selected, expected):
    x = pilot
    await joined(x, selected)
    await queued(x)
    await followup.dispatch(x.db, x.job, x.due + SEC)
    await x.db.commit()
    await followup.dispatch(x.db, x.job, x.due + 2 * SEC)
    x.route.submit.assert_awaited_once()
    request = x.route.submit.await_args.kwargs
    assert request["channel"] == expected and request["intake_id"] == x.intake.id
    assert "PERSONA" in request["text"] and "/es/ultraflex?resume=1#apply" in request["text"]
    assert x.draft.email not in request["text"] and x.draft.phone not in request["text"]
    for status in ("delivered", "reply"):
        assert await followup_log.receipt(
            x.db,
            channel=expected,
            provider="synthetic",
            reference="fictional-id",
            status=status,
            now=x.due + 10 * SEC,
        )
    await x.db.commit()
    for path in (STAFF, URL):
        reply = await x.client.get(path + "?intake_id=" + str(x.intake.id))
        assert reply.status_code == 200
        logs = reply.json()["items"][0]["followup_log"]
        assert all(
            any(e["kind"] == kind and e["channel"] == expected for e in logs)
            for kind in ("auto_accepted", "auto_delivered", "auto_reply")
        )
        assert "fictional-id" not in reply.text and x.draft.email not in reply.text
    assert not x.lead.attempted_at and not x.lead.connected_at and not x.lead.assistant_accepted_at
    await state.saved(x.db, x.draft, x.intake, x.due + timedelta(minutes=1))
    await worker.maintain(x.db, x.due + timedelta(days=2))
    assert not await followup.reserve(x.db, x.due + timedelta(days=2))
    x.route.submit.assert_awaited_once()


@pytest.mark.parametrize(
    "reason",
    [
        "resume",
        "submitted",
        "takeover",
        "stop",
        "revoked",
        "expired",
        "fee",
        "off_hours",
        "lost_lease",
        "disabled",
    ],
)
async def test_no_send_on_change_after_reservation(pilot, reason, monkeypatch):
    x = pilot
    await joined(x, ["email", "sms"])
    await queued(x)
    now = x.due + SEC
    if reason == "resume":
        await state.saved(x.db, x.draft, x.intake, now)
    elif reason == "submitted":
        x.draft.submitted_at = now
    elif reason == "takeover":
        x.row.handoff = True
    elif reason == "stop":
        await record_opt_out(x.db, phone_e164="+12025550104", source="sms_reply")
    elif reason == "revoked":
        current = (await x.client.get(HELP)).json()
        r = await x.client.post(PATH, json=payload(current, []))
        assert r.status_code == 200 and r.json()["automation"]["channels"] == []
    elif reason == "expired":
        x.draft.expires_at = now
    elif reason == "fee":
        x.route.free_reminder.return_value = False
    elif reason == "off_hours":
        monkeypatch.setattr(state, "coverage", lambda *args: False)
    elif reason == "disabled":
        monkeypatch.setattr(x.cfg, "concierge_automation", False)
    else:
        now = x.due + followup.LEASE
    await x.db.commit()
    await followup.dispatch(x.db, x.job, now)
    await x.db.commit()
    x.route.submit.assert_not_awaited()
    assert not await followup.reserve(x.db, now + timedelta(minutes=5))


async def test_reply_only_option_is_independent_of_reminder_approval(pilot, monkeypatch):
    x = pilot
    monkeypatch.setattr(x.cfg, "concierge_reminders_approved", False)
    current = (await x.client.get(HELP)).json()
    assert current["automation"] == {"channels": [], "available": ["whatsapp"]}
    assert (await x.client.post(PATH, json=payload(current, ["sms"]))).status_code == 409
    await joined(x, ["whatsapp"])
    await worker.maintain(x.db, x.due)
    await x.db.commit()
    assert not await followup.reserve(x.db, x.due)
    monkeypatch.setattr(x.cfg, "concierge_automation", False)
    assert not followup.available(x.draft)
    x.route.submit.assert_not_awaited()


async def test_whatsapp_inbound_grant_never_prompts_after_inactivity(pilot):
    x = pilot
    await joined(x, ["whatsapp"])
    await worker.maintain(x.db, x.due)
    await x.db.commit()
    assert not await followup.reserve(x.db, x.due)
    assert not await worker.reserve(x.db, x.due)
    x.route.free_reminder.assert_not_awaited()
    x.route.submit.assert_not_awaited()


async def test_existing_whatsapp_job_cancelled_even_with_two_grants(pilot):
    x = pilot
    await joined(x, ["sms", "whatsapp"])
    await queued(x)
    event = await x.db.get(Event, x.job[0])
    assert event.channel == "sms"
    event.channel = "whatsapp"
    await x.db.commit()
    await followup.dispatch(x.db, x.job, x.due + SEC)
    await x.db.commit()
    assert (await x.db.get(Event, x.job[0])).state == "cancelled"
    x.route.submit.assert_not_awaited()


async def test_unknown_submission_never_retries_or_falls_back(pilot):
    x = pilot
    await joined(x, ["whatsapp", "email", "sms"])
    await queued(x)
    x.route.submit.side_effect = TimeoutError
    await followup.dispatch(x.db, x.job, x.due + SEC)
    await x.db.commit()
    assert (await x.db.get(Event, x.job[0])).state == "uncertain"
    assert not await followup.reserve(x.db, x.due + timedelta(days=1))
    x.route.submit.assert_awaited_once()


@pytest.mark.parametrize("reason", ["reply", "handoff", "stale_timer"])
async def test_early_or_superseded_timer_never_prompts(pilot, reason):
    x = pilot
    await joined(x, ["sms"])
    now = x.due - SEC
    if reason == "stale_timer":
        x.row.idle_at = now
        await x.db.commit()
        await worker.maintain(x.db, now)
    else:
        intent = "next" if reason == "reply" else "callback"
        await state._record_inbound(x.db, x.row, x.intake, "fictional-reply", now, intent)
        assert state.utc(x.row.idle_at) == (now + state.INACTIVITY if reason == "reply" else None)
        await x.db.commit()
        await worker.maintain(x.db, x.due)
    assert not await followup.reserve(x.db, x.due)
    x.route.submit.assert_not_awaited()
