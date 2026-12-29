"""Synthetic callbacks through the verified application and the staff response center."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from app.models.concierge import Conversation, ResponseEvent, ResponseLead
from app.routers import concierge
from app.services.concierge import response, state, worker
from app.services.concierge.channels import BUSINESS_LINE
from app.services.sms.optout import record_opt_out
from app.tests.test_concierge_api import HELP, choices
from app.tests.test_concierge_api import room as room
from app.tests.test_lead_response import SEC, URL
from app.tests.test_lead_response import duty as duty
from app.tests.test_ultraflex_sessions import database as database
from app.tests.test_ultraflex_sessions import staged_app as staged_app


async def _request(x, monkeypatch, *, inbound=False):
    monkeypatch.setattr(state, "coverage", lambda *_: True)
    monkeypatch.setattr(x.cfg, "concierge_automation", False)
    if inbound:
        consent = await x.client.post(HELP + "/preferences", json=choices(x.verified, sms=True))
        assert consent.status_code == 200
        await state.inbound(
            x.db,
            phone=x.intake.phone,
            to=BUSINESS_LINE,
            client_id=x.intake.client_id,
            provider="fixture",
            reference="synthetic-call",
            intent="callback",
            now=datetime.now(UTC),
        )
        await x.db.commit()
    else:
        payload = {"scope": x.verified["verification"]["scope"], "version": 0, "locale": "es"}
        assert (await x.client.post(HELP + "/callback", json=payload)).status_code == 200
    lead = await x.db.get(ResponseLead, x.intake.id)
    row = await x.db.get(Conversation, x.intake.id)
    assert lead.mode == "callback" and row.callback_requested and row.handoff
    return lead, row


async def _act(x, action):
    item = (await x.client.get(URL + "?view=all")).json()["items"][0]
    payload = {"version": item["version"], "action": action}
    return await x.client.post(URL + "/" + str(x.intake.id), json=payload)


@pytest.mark.parametrize("inbound", [False, True])
async def test_overdue_callback_remains_actionable_without_restarting_clock(
    duty, monkeypatch, inbound
):
    x = duty
    lead, row = await _request(x, monkeypatch, inbound=inbound)
    due = state.utc(row.due_at)
    requested = state.utc(lead.callback_requested_at)
    if inbound:
        assert (await _act(x, "claim")).status_code == 200
    await worker.maintain(x.db, due - SEC)
    assert not row.escalated
    await response.advance(x.db, due)
    await worker.maintain(x.db, due)
    await worker.maintain(x.db, due + SEC)
    await x.db.commit()
    assert row.escalated and row.handoff and row.callback_requested
    assert lead.phase == 120 and not lead.next_at and not lead.callback_completed_at
    assert state.utc(lead.callback_requested_at) == requested
    assert not await worker.reserve(x.db, due + SEC)
    assert (
        await x.db.scalar(
            select(func.count()).select_from(ResponseEvent).where(ResponseEvent.kind == "missed")
        )
        == 1
    )

    class LateClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (requested + 125 * SEC).astimezone(tz)

    monkeypatch.setattr(concierge, "datetime", LateClock)
    if not inbound:
        assert (await _act(x, "claim")).status_code == 200
    item = (await x.client.get(URL)).json()["items"][0]
    assert item["channel"] == "callback" and not item["draft"]
    assert "callback_done" in item["allowed_actions"]
    assert (await _act(x, "callback_done")).status_code == 200
    assert not row.callback_requested and state.utc(row.callback_at) == requested + 125 * SEC
    assert not lead.connected_at and not lead.assistant_accepted_at
    metrics = (await x.client.get(URL)).json()["metrics"]
    assert metrics["callback_completed"] == 1 and metrics["callback_within_120_pct"] == 0
    assert (await _act(x, "callback_done")).status_code == 409


@pytest.mark.parametrize("reason", ["stop", "submission", "suppression"])
async def test_timeout_never_restores_a_blocked_callback(duty, monkeypatch, reason):
    x = duty
    lead, row = await _request(x, monkeypatch)
    due = state.utc(row.due_at)
    assert (await _act(x, "claim")).status_code == 200
    if reason == "stop":
        await record_opt_out(x.db, phone_e164=state.canonical_phone(x.intake.phone))
    elif reason == "submission":
        draft = await x.db.scalar(select(state.Draft))
        draft.submitted_at = due - SEC
        await state.saved(x.db, draft, x.intake, due - SEC)
    else:
        x.intake.client_contact_suppressed = True
    await x.db.flush()
    await worker.maintain(x.db, due)
    await x.db.commit()
    item = (await x.client.get(URL + "?view=all")).json()["items"][0]
    assert "callback_done" not in item["allowed_actions"]
    assert not item["channel"] and not item["draft"]
    assert not row.callback_requested and not lead.callback_completed_at
    assert (await _act(x, "callback_done")).status_code == 409
