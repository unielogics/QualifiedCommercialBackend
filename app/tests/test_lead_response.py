"""Synthetic staff journeys through existing public and staff routes. No live provider."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from app.config import get_settings
from app.enums import Role
from app.models.concierge import Conversation, ResponseAlert, ResponseEvent, ResponseLead
from app.models.notification import Notification
from app.models.user import User
from app.services.concierge import alerts, response, response_desk, state
from app.services.sms.optout import record_opt_out
from app.tests.test_concierge_api import HELP, STAFF, choices
from app.tests.test_concierge_api import room as room
from app.tests.test_ultraflex_sessions import database as database
from app.tests.test_ultraflex_sessions import staged_app as staged_app

URL = "/api/v1/communications/lead-response"
NOW = datetime(2026, 12, 28, 16, tzinfo=UTC)
SEC = timedelta(seconds=1)


@pytest.fixture
async def duty(room, monkeypatch):
    client, db, actor, verified, _ = room
    staff = await db.get(User, actor.id)
    staff.clerk_id = "user_duty"
    actor.role = staff.role = Role.SUPER_ADMIN
    backup = User(
        id=uuid4(), clerk_id="user_backup", role=Role.LOAN_EXEC, email="backup@example.test"
    )
    db.add(backup)
    await db.commit()
    cfg = get_settings()
    monkeypatch.setattr(cfg, "lead_response_enabled", True)
    monkeypatch.setattr(cfg, "lead_response_push_enabled", False)
    monkeypatch.setattr(cfg, "lead_response_duty_ids", str(actor.id))
    monkeypatch.setattr(cfg, "lead_response_backup_ids", str(backup.id))
    intake = await db.scalar(select(state.Intake))
    return SimpleNamespace(
        client=client,
        db=db,
        actor=actor,
        intake=intake,
        backup=backup,
        staff=staff,
        cfg=cfg,
        verified=verified,
    )


async def test_file_trigger_claim_shared_owner_attempt_and_conversation(duty):
    x = duty
    path = URL + "/" + str(x.intake.id)
    assert (await x.client.get(URL)).json()["total"] == 0
    a = await x.client.post(HELP + "/preferences", json=choices(x.verified, sms=True))
    assert a.status_code == 200
    result = await x.client.get(URL)
    assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
    data = result.json()
    assert data["metrics"]["eligible"] == data["total"] == 1
    row = data["items"][0]
    assert row["stage"] == "banking" and "banking" in row["missing"]
    assert row["draft"] and row["channel"] == "sms"
    assert row["resume_url"].endswith("/ultraflex?resume=1#apply")
    assert x.intake.email not in result.text and x.intake.phone not in result.text
    assert (await x.client.get(URL + "/alerts")).json()["unclaimed"] == 1
    payload = {"version": row["version"], "action": "claim"}
    assert (await x.client.post(path, json=payload)).status_code == 200
    assert (await x.client.post(path, json=payload)).status_code == 409
    claimed = (await x.client.get(URL)).json()["items"][0]
    assert claimed["acknowledged_at"] and not claimed["attempted_at"]
    assert claimed["owner_id"] == str(x.actor.id)
    original = (await x.client.get(STAFF)).json()["items"][0]
    assert original["handoff"] and original["owner_id"] == claimed["owner_id"]
    assert (
        await x.client.post(path, json={"action": "attempt", "version": claimed["version"]})
    ).status_code == 200
    data = (await x.client.get(URL)).json()
    assert data["metrics"]["attempted"] == 1 and not data["metrics"]["connected"]
    assert (
        data["metrics"]["within_120_pct"] == 100
        and data["metrics"]["connected_within_120_pct"] == 0
    )
    for name in ("connected", "close", "resume"):
        r = (await x.client.get(URL + "?intake_id=" + str(x.intake.id))).json()["items"][0]
        assert (
            await x.client.post(path, json={"version": r["version"], "action": name})
        ).status_code == 200
    assert (await x.client.get(URL)).json()["metrics"]["connected"] == 1
    row = await x.db.get(Conversation, x.intake.id)
    assert not row.callback_at and not row.accepted_at and not row.delivered_at


async def test_staff_manual_never_enrolls_arbitrary_file_and_honors_stop(duty):
    x = duty
    path = URL + "/" + str(x.intake.id)
    assert (await x.client.get(URL + "?intake_id=" + str(uuid4()))).status_code == 404
    assert (
        await x.client.post(URL + "/" + str(uuid4()), json={"action": "manual", "version": 0})
    ).status_code == 404
    payload = {"action": "manual", "version": 0}
    assert (await x.client.post(path, json=payload)).status_code == 200
    assert (await x.client.post(path, json=payload)).status_code == 409
    item = (await x.client.get(URL)).json()["items"][0]
    assert not item["channel"] and not item["draft"]
    assert (
        await x.client.post(path, json={"action": "claim", "version": item["version"]})
    ).status_code == 200
    msg = await x.client.post(
        HELP + "/preferences", json=choices(x.verified, whatsapp=True, sms=True)
    )
    assert msg.status_code == 200
    row = (await x.client.get(URL)).json()["items"][0]
    assert row["channel"] == "whatsapp" and row["owner_id"] == str(x.actor.id)
    await record_opt_out(x.db, phone_e164=state.canonical_phone(x.intake.phone), source="sms_reply")
    await x.db.commit()
    assert not (await x.client.get(URL + "/alerts")).json()["open"]
    current = (await x.client.get(URL + "?view=closed")).json()["items"][0]
    assert (
        current["suppressed"]
        and not current["channel"]
        and not current["draft"]
        and not current["resume_url"]
    )
    assert (
        await x.client.post(path, json={"action": "attempt", "version": row["version"]})
    ).status_code == 409


async def test_no_double_enrollment_or_stale_alerts(duty):
    x = duty
    lead = await response.ingest(x.db, x.intake, kind="verified_start", now=NOW)
    due = lead.due_at
    for kind in ("verified_start", "inbound", "inbound", "callback"):
        await response.ingest(
            x.db,
            x.intake,
            kind=kind,
            reference=None if kind == "verified_start" else "same",
            now=NOW + 15 * SEC,
        )
    assert state.utc(lead.due_at) == state.utc(due) == NOW + 120 * SEC
    assert await x.db.scalar(select(func.count()).select_from(ResponseEvent)) == 3
    for elapsed, expected in (
        (0, 0),
        (59, 0),
        (60, 60),
        (60, 60),
        (89, 60),
        (90, 90),
        (119, 90),
        (120, 120),
        (200, 120),
    ):
        await response.advance(x.db, NOW + elapsed * SEC)
        assert lead.phase == expected
    assert not lead.next_at
    result = await response_desk.summary(x.db, NOW + 120 * SEC)
    assert result["missed"] == result["unclaimed"] == result["urgent"] == 1
    rows = (await x.db.scalars(select(ResponseAlert))).all()
    assert {a.phase for a in rows} == {0, 60, 90, 120}
    assert len(rows) == len({(r.phase, r.recipient_id) for r in rows})
    assert await x.db.scalar(select(func.count()).select_from(Notification)) == len(rows)
    await response._operate(x.db, lead, x.staff, "connected", NOW + 125 * SEC)
    await x.db.flush()
    summary = await response_desk.metrics(x.db, NOW + 130 * SEC)
    assert summary["missed"] == 1 and summary["p90_seconds"] == 125 and not summary["open"]
    await response.ingest(x.db, x.intake, kind="inbound", reference="same", now=NOW + 130 * SEC)
    assert lead.generation == 1
    await response.ingest(x.db, x.intake, kind="inbound", reference="new", now=NOW + 145 * SEC)
    assert lead.generation == 2 and not lead.connected_at and not lead.owner_id
    assert (await response_desk.metrics(x.db, NOW + 150 * SEC))["within_120_pct"] == 0


async def test_role_fallback_takeover_and_atomic_recovery(duty, monkeypatch):
    x = duty
    failing = AsyncMock(side_effect=RuntimeError("transient"))
    with monkeypatch.context() as patch:
        patch.setattr(alerts, "enqueue", failing)
        lead = await response.ingest(x.db, x.intake, kind="verified_start", now=NOW)
        assert lead.next_at == NOW + 5 * SEC
    await response.advance(x.db, NOW + 5 * SEC)
    assert lead.phase == 0 and lead.next_at == NOW + 60 * SEC
    await x.db.commit()

    def act(name):
        return SimpleNamespace(action=name, version=lead.version)

    await response.action(x.db, x.intake.id, x.staff, act("claim"), NOW + 10 * SEC)
    assert "takeover" not in response.actions(lead, x.backup, suppressed=False)
    await response.advance(x.db, NOW + 60 * SEC)
    await response.action(x.db, x.intake.id, x.backup, act("takeover"), NOW + 61 * SEC)
    assert lead.owner_id == x.backup.id and state.utc(lead.acknowledged_at) == NOW + 10 * SEC
    assert not lead.attempted_at
    await response.advance(x.db, NOW + 145 * SEC)
    assert lead.phase == 120
    assert 90 not in set(await x.db.scalars(select(ResponseAlert.phase)))
    await x.db.commit()
    x.actor.id, x.actor.role = x.backup.id, Role.LOAN_EXEC
    assert (await x.client.get(URL)).json()["metrics"] is None
    monkeypatch.setattr(x.cfg, "lead_response_backup_ids", "")
    assert (await x.client.get(URL)).status_code == 403
    x.actor.role = Role.CLIENT
    assert (await x.client.get(URL + "/alerts")).status_code == 403
    monkeypatch.setattr(x.cfg, "lead_response_enabled", False)
    x.actor.role = Role.LOAN_EXEC
    assert (await x.client.get(URL)).status_code == 404


async def test_callback_distinct_from_answered_staff_conversation(duty):
    x = duty
    request = {"scope": x.verified["verification"]["scope"], "version": 0, "locale": "es"}
    assert (await x.client.post(HELP + "/callback", json=request)).status_code == 200
    old = (await x.client.get(STAFF)).json()["items"][0]
    for action in ["claim", "callback_done"]:
        assert (
            await x.client.post(
                STAFF + "/" + old["intake_id"], json={"action": action, "version": old["version"]}
            )
        ).status_code == 200
        old = (await x.client.get(STAFF)).json()["items"][0]
    lead = await x.db.get(ResponseLead, UUID(old["intake_id"]))
    assert lead.attempted_at and not lead.connected_at and lead.owner_id == x.staff.id
    assert (await x.client.get(URL)).json()["metrics"]["connected"] == 0
