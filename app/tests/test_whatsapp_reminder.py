"""Fictional application, real portal locks and evidence, no network or real provider."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.client import Client
from app.models.concierge import Event
from app.services.concierge import automatic_consent, followup, followup_log, state, worker
from app.services.concierge import whatsapp_reminder as wa
from app.services.concierge.channels import Outcome
from app.services.sms.optout import record_opt_out
from app.services.ultraflex_progress import PROGRESS_KEY
from app.tests.test_concierge_api import HELP, choices
from app.tests.test_whatsapp_context import OTHER, PHONE, _enable
from app.tests.test_whatsapp_context import database as database
from app.tests.test_whatsapp_context import duty as duty
from app.tests.test_whatsapp_context import room as room
from app.tests.test_whatsapp_context import staged_app as staged_app

SEC = timedelta(seconds=1)
PATH = HELP + "/whatsapp-reminder"
CAP = "whatsapp_reminder"
OFFER = {"selected": False, "available": True, "disclosure_version": "uf-wa-reminder-v1"}


def payload(data, agree=True, locale="es"):
    return {
        "scope": data["scope"], "version": data["version"], "locale": locale,
        "disclosure_version": "uf-wa-reminder-v1", "agree": agree,
    }


async def setup(duty, monkeypatch, locale="es"):
    x = duty
    monkeypatch.setattr(x.cfg, "concierge_whatsapp_reminder_consent", True)
    monkeypatch.setattr(x.cfg, "concierge_whatsapp_reminder_approved", True)
    monkeypatch.setattr(state, "coverage", lambda *args: True)
    await _enable(x, monkeypatch, locale)
    data = (await x.client.get(HELP)).json()
    assert data[CAP] == OFFER
    x.payload = payload(data, locale=locale)
    response = await x.client.post(PATH, json=x.payload)
    assert response.status_code == 200, response.text
    x.saved = response.json()
    assert x.saved[CAP] == {**OFFER, "selected": True}
    assert x.saved["version"] == data["version"] + 1
    assert x.saved["whatsapp"] and x.saved["automation"]["channels"] == ["whatsapp"]
    assert (await x.client.get(HELP)).json()[CAP] == x.saved[CAP]
    other = "en" if locale == "es" else "es"
    switched = (await x.client.get(HELP, params={"locale": other})).json()
    assert switched[CAP] == {**OFFER, "selected": True, "available": False}
    x.due = state.utc(x.row.idle_at)
    # The response center must have genuinely handled the original request.
    await worker.answered(x.db, x.row, x.now)
    await x.db.commit()
    x.transport = SimpleNamespace(
        free_template=AsyncMock(return_value=True),
        submit=AsyncMock(return_value=Outcome("accepted", "ycloud", "fictional-id")),
    )
    return x


async def reserve(x):
    await worker.maintain(x.db, x.due - SEC)
    assert not await wa.claim_due(x.db, x.due - SEC)
    await worker.maintain(x.db, x.due)
    await x.db.commit()
    assert not await followup.reserve(x.db, x.due)
    assert not await worker.reserve(x.db, x.due)
    x.ticket = await wa.claim_due(x.db, x.due)
    assert x.ticket and x.ticket[1] == x.intake.id
    await x.db.commit()
    assert not await wa.claim_due(x.db, x.due + SEC)
    x.event = await x.db.get(Event, x.ticket[0])


async def test_off_by_default_and_otp_or_an_inbound_grant_never_implies_opt_in(duty, monkeypatch):
    x = duty
    assert type(x.cfg).model_fields["concierge_whatsapp_reminder_consent"].default is False
    assert type(x.cfg).model_fields["concierge_whatsapp_reminder_approved"].default is False
    data = (await x.client.get(HELP)).json()
    assert CAP not in data
    assert (await x.client.post(PATH, json=payload(data))).status_code == 409
    await _enable(x, monkeypatch)
    data = (await x.client.get(HELP)).json()
    assert CAP not in data
    assert (await x.client.post(PATH, json=payload(data))).status_code == 409
    monkeypatch.setattr(x.cfg, "concierge_whatsapp_reminder_consent", True)
    data = (await x.client.get(HELP)).json()
    assert data[CAP] == OFFER
    for change, status in (
        ({"disclosure_version": automatic_consent.DISCLOSURE}, 422), ({"agree": "true"}, 422),
        ({"version": 0}, 409), ({"scope": "0" * 64}, 409),
        ({"phone": OTHER}, 422), ({"locale": "en"}, 409),
    ):
        response = await x.client.post(PATH, json={**payload(data), **change})
        assert response.status_code == status
        assert OTHER not in response.text
    assert not await x.db.scalar(select(Event.id).where(Event.kind == wa.GRANT))
    # Failed API requests roll back the shared synthetic session.
    await x.db.refresh(x.row)
    await worker.answered(x.db, x.row, x.now)
    await worker.maintain(x.db, state.utc(x.row.idle_at))
    assert not await x.db.scalar(select(Event.id).where(Event.kind == followup.KIND))


@pytest.mark.parametrize("locale", ["en", "es"])
async def test_public_flow_one_template_only_with_separate_receipt(duty, monkeypatch, locale):
    x = await setup(duty, monkeypatch, locale)
    assert (await x.client.post(PATH, json=x.payload)).status_code == 409
    assert not x.cfg.concierge_automation and not x.cfg.concierge_reminders_approved
    await reserve(x)
    await followup.dispatch(x.db, x.ticket, x.due + SEC)
    await worker.dispatch(x.db, x.ticket, x.due + SEC)
    assert x.event.state == "reserved"
    await wa.dispatch(x.db, (uuid4(), x.ticket[1]), x.due + SEC, x.transport)
    x.transport.free_template.assert_not_awaited()
    await wa.dispatch(x.db, x.ticket, x.due + SEC, x.transport)
    await x.db.commit()
    await wa.dispatch(x.db, x.ticket, x.due + 2 * SEC, x.transport)
    x.transport.submit.assert_awaited_once_with(
        recipient=PHONE, template="qc_application_resume_v1", locale=locale, key=x.ticket[0]
    )
    assert x.event.state == "accepted" and x.event.receipt != "fictional-id"
    data = dict(
        recipient=PHONE, reference="fictional-id", status="delivered",
        now=x.due + 4 * SEC, verified=True,
    )
    for override in (
        {"verified": False}, {"verified": 1}, {"recipient": OTHER}, {"reference": "wrong"},
        {"now": x.due}, {"status": "reply"},
    ):
        assert not await wa.receipt(x.db, **{**data, **override})
    assert not await followup_log.receipt(
        x.db, provider="ycloud", channel="whatsapp", reference="fictional-id",
        status="delivered", now=x.due + 4 * SEC,
    )
    assert x.event.state == "accepted"
    assert await wa.receipt(x.db, **data)
    assert not await wa.receipt(x.db, **data)
    assert x.event.state == "delivered" and not x.row.delivered_at
    timeline = await followup_log.timeline(x.db, x.intake.id)
    assert [v["kind"] for v in timeline[:3]] == ["auto_delivered", "auto_accepted", "auto_reminder"]
    assert not any(s in str(timeline) for s in (x.draft.phone, "fictional-id", str(x.intake.id)))
    x.row.idle_at = x.due + 5 * SEC
    await worker.maintain(x.db, x.due + 5 * SEC)
    assert not await wa.claim_due(x.db, x.due + 5 * SEC)


@pytest.mark.parametrize("cause", [
    "withdrawal", "channel", "auto", "stop", "resumed", "submitted", "expired", "handoff",
    "collision", "moved", "suppression", "new_activity", "wrong_target", "tampered",
    "billing", "approval", "after_hours", "timeout", "unverified_reference", "expired_lease",
    "stop_during_preflight", "lease_during_preflight",
])
async def test_recheck_and_terminal_no_replay(duty, monkeypatch, cause):
    x = await setup(duty, monkeypatch)
    await reserve(x)
    now = x.due + SEC
    if cause == "withdrawal":
        monkeypatch.setattr(x.cfg, "concierge_whatsapp_reminder_consent", False)
        current = (await x.client.get(HELP)).json()
        result = await x.client.post(PATH, json=payload(current, False, "en"))
        assert result.json()[CAP] == {**OFFER, "available": False}
        assert result.json()["whatsapp"] and result.json()["automation"]["channels"] == ["whatsapp"]
    elif cause == "channel":
        current = (await x.client.get(HELP)).json()
        revoke = choices(x.verified, current["version"])
        response = await x.client.post(HELP + "/preferences", json=revoke)
        assert response.status_code == 200 and CAP not in response.json()
    elif cause == "auto":
        current = (await x.client.get(HELP)).json()
        revoke = dict(
            scope=current["scope"], version=current["version"], locale="es",
            disclosure_version=automatic_consent.DISCLOSURE, channels=[],
        )
        response = await x.client.post(HELP + "/automation", json=revoke)
        assert response.status_code == 200 and CAP not in response.json()
    elif cause == "stop":
        await record_opt_out(x.db, phone_e164=PHONE, source="whatsapp_reply")
    elif cause == "resumed":
        await state.saved(x.db, x.draft, x.intake, now)
    elif cause == "submitted":
        x.draft.submitted_at = now
    elif cause == "expired":
        x.draft.expires_at = now
    elif cause == "handoff":
        x.row.handoff = True
    elif cause == "collision":
        x.db.add(Client(name="Second file", phone="202 555-0104"))
    elif cause == "moved":
        x.intake.outcome_status = "closed"
    elif cause == "suppression":
        x.intake.client_contact_suppressed = True
    elif cause == "wrong_target":
        x.draft.phone = OTHER[2:]
    elif cause == "tampered":
        grant = await x.db.scalar(select(Event).where(Event.kind == wa.GRANT))
        grant.dedupe = grant.dedupe[:-1] + ("0" if grant.dedupe[-1] != "0" else "1")
    elif cause == "new_activity":
        x.intake.intake_state = {
            **x.intake.intake_state, PROGRESS_KEY: {"last_saved_at": now.isoformat()},
        }
    elif cause == "billing":
        x.transport.free_template.return_value = 1  # strict bool only
    elif cause == "stop_during_preflight":
        async def stop(**_):
            await record_opt_out(x.db, phone_e164=PHONE, source="whatsapp_reply")
            return True

        x.transport.free_template.side_effect = stop
    elif cause == "lease_during_preflight":
        readings = iter([0])
        monkeypatch.setattr(wa, "monotonic", lambda: next(readings, followup.LEASE.total_seconds()))
    elif cause == "approval":
        monkeypatch.setattr(x.cfg, "concierge_whatsapp_reminder_approved", False)
    elif cause == "after_hours":
        monkeypatch.setattr(state, "coverage", lambda *_: False)
    elif cause == "timeout":
        x.transport.submit.side_effect = TimeoutError
    elif cause == "unverified_reference":
        x.transport.submit.return_value = Outcome("accepted", "ycloud", "")
    elif cause == "expired_lease":
        now = x.due + followup.LEASE
        assert not await wa.claim_due(x.db, now)
    await x.db.commit()
    await wa.dispatch(x.db, x.ticket, now, x.transport)
    await x.db.commit()
    await wa.dispatch(x.db, x.ticket, now + SEC, x.transport)
    assert not await wa.claim_due(x.db, now + state.SLA)
    assert x.event.state in ("cancelled", "blocked", "uncertain")
    if cause in ("timeout", "unverified_reference"):
        assert x.event.state == "uncertain"
        x.transport.submit.assert_awaited_once()
    else:
        x.transport.submit.assert_not_awaited()


async def test_no_approval_is_logged_and_never_falls_back_or_backfills(duty, monkeypatch):
    x = await setup(duty, monkeypatch)
    monkeypatch.setattr(x.cfg, "concierge_whatsapp_reminder_approved", False)
    await worker.maintain(x.db, x.due)
    await x.db.commit()
    event = await x.db.scalar(select(Event).where(Event.kind == followup.KIND))
    assert event and event.channel == "whatsapp" and event.state == "blocked"
    monkeypatch.setattr(x.cfg, "concierge_whatsapp_reminder_approved", True)
    assert not await wa.claim_due(x.db, x.due + SEC)
    assert not await followup.reserve(x.db, x.due + SEC)


async def test_no_override_of_unanswered_handoff(duty, monkeypatch):
    x = await setup(duty, monkeypatch)
    x.row.due_at = x.due - SEC
    await x.db.commit()
    await worker.maintain(x.db, x.due)
    assert x.row.handoff and not await wa.claim_due(x.db, x.due)


async def test_quiet_hours_then_resume_retires_reminder_without_replaying(duty, monkeypatch):
    x = await setup(duty, monkeypatch)
    next_window = x.due + timedelta(hours=2)
    monkeypatch.setattr(state, "coverage", lambda _, now: now >= next_window)
    await worker.maintain(x.db, x.due)
    assert x.row.inactive and state.utc(x.row.idle_at) >= next_window
    assert not await wa.claim_due(x.db, x.due)
    await state.saved(x.db, x.draft, x.intake, x.due + SEC)
    await x.db.commit()
    assert not x.row.inactive and x.row.whatsapp
    assert (await wa._selection(x.db, x.row)).kind == wa.REVOKE
    await worker.maintain(x.db, state.utc(x.row.idle_at))
    assert not await wa.claim_due(x.db, state.utc(x.due) + state.INACTIVITY + SEC)


async def test_other_reminder_cap_is_shared_and_old_job_cannot_be_promoted(duty, monkeypatch):
    x = await setup(duty, monkeypatch)
    event = state.record(x.db, x.row, "inactive", x.now, dedupe="inactive")
    event.channel, event.state = "sms", "accepted"
    await x.db.commit()
    await worker.maintain(x.db, x.due)
    assert not await wa.claim_due(x.db, x.due)
    assert not await x.db.scalar(select(Event.id).where(Event.kind == followup.KIND))
