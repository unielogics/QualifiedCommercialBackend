"""Synthetic response queue tests. No messaging SDK may contact a provider."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.enums import Role
from app.models.client import Client
from app.models.concierge import Conversation, ResponseAlert, ResponseLead
from app.models.device_token import DeviceToken
from app.models.lead_alerts import LeadAlertPreference
from app.models.notification import Notification
from app.models.sms_opt_out import SmsOptOut
from app.models.user import User
from app.services import communication_events, notifications, push
from app.services.concierge import alerts
from app.services.notification_groups import recipient_scope
from app.tests.test_file_overview import add_file
from app.tests.test_file_overview import db as db
from app.tests.test_file_overview import template_database as template_database

NOW = datetime(2026, 12, 28, 16, 0, tzinfo=UTC)
SECOND = timedelta(seconds=1)
TOKEN = "synthetic:" + "F" * 70


def _staff(role=Role.LOAN_EXEC, **changes):
    return User(
        **{
            "id": uuid4(),
            "role": role,
            "clerk_id": "user_" + uuid4().hex,
            "email": uuid4().hex + "@example.test",
            "last_seen_at": NOW,
            **changes,
        }
    )


@pytest.fixture
async def case(db, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected external provider or unscoped background task")

    for module, name in (
        (notifications, "fire_and_forget_push"),
        (notifications, "_send_notification_email"),
        (push, "_ensure_apns"),
        (push, "_ensure_response_apns"),
        (push, "_ensure_fcm"),
        (push.messaging, "send"),
    ):
        monkeypatch.setattr(module, name, forbidden)
    primary = _staff(Role.SUPER_ADMIN)
    backup = _staff()
    extra = _staff(Role.SUPER_ADMIN)
    db.add_all([primary, backup, extra])
    intake, bucket, _ = await add_file(db)
    lead = ResponseLead(
        intake_id=intake.id,
        generation=1,
        phase=0,
        status="open",
        kind="new",
        source="synthetic",
        started_at=NOW,
        due_at=NOW + 120 * SECOND,
        last_event="started",
        last_event_at=NOW,
    )
    phone = DeviceToken(user_id=primary.id, platform="device", token=TOKEN)
    db.add_all([lead, phone])
    await db.commit()
    config = SimpleNamespace(
        concierge_enabled=True,
        lead_response_enabled=True,
        lead_response_push_enabled=True,
        lead_response_duty_ids=str(primary.id),
        lead_response_backup_ids=str(backup.id),
        lead_response_push_device_ids=f"{primary.id}:{phone.id}",
    )
    monkeypatch.setattr(alerts, "get_settings", lambda: config)
    monkeypatch.setattr(push, "get_settings", lambda: config)
    monkeypatch.setattr(alerts, "SessionLocal", async_sessionmaker(db.bind, expire_on_commit=False))
    monkeypatch.setattr(
        alerts.agent_settings, "load_firm_communication_rules", AsyncMock(return_value={})
    )
    signals = Mock()
    monkeypatch.setattr(communication_events.broker, "dispatch", signals)
    return SimpleNamespace(
        primary=primary,
        backup=backup,
        extra=extra,
        lead=lead,
        phone=phone,
        cfg=config,
        signals=signals,
        intake=intake,
        bucket=bucket,
    )


async def _all(db, model):
    return list(await db.scalars(select(model).execution_options(populate_existing=True)))


async def _enroll(db, case):
    await alerts.enqueue(db, case.lead, NOW, covered=True)
    await db.commit()
    ticket = await alerts._reserve(db, NOW)
    await db.commit()
    assert ticket
    return ticket


async def test_roster_role_preferences_duplicate_and_private_bell(db, case):
    inactive = [
        _staff(account_status="suspended"),
        _staff(deleted_at=NOW),
        _staff(clerk_id="pending:test"),
        _staff(clerk_id=None),
        _staff(Role.BROKER),
        _staff(Role.CLIENT),
        _staff(Role.FIELD_REP),
    ]
    outsider = _staff()
    db.add_all([*inactive, outsider])
    await db.commit()
    case.cfg.lead_response_duty_ids = ",".join(
        str(u.id) for u in (case.primary, case.primary, *inactive)
    )
    for user in inactive + [outsider]:
        assert not await alerts.allowed(db, user)
    for user in (case.primary, case.backup, case.extra):
        assert await alerts.allowed(db, user)
    for _ in range(2):
        await alerts.enqueue(db, case.lead, NOW, covered=True)
    await db.commit()
    (alert,) = await _all(db, ResponseAlert)
    (bell,) = await _all(db, Notification)
    assert alert.recipient_id == bell.recipient_user_id == case.primary.id
    assert alert.notification_id == bell.id and alert.state == "pending"
    assert bell.event_type == bell.target_type == "lead_response"
    assert bell.target_id == str(case.lead.intake_id)
    assert bell.deep_link == f"/messages?view=response&intake_id={case.lead.intake_id}"
    assert bell.channels == ["in_app"] and not bell.pushed_at and not bell.emailed_at
    case.signals.assert_called_once()
    event = case.signals.call_args.args[0]
    assert event["type"] == "notification.created" and event["audiences"] == [
        f"user:{case.primary.id}"
    ]
    for private in (case.intake.email, case.intake.full_name, case.primary.email, TOKEN):
        assert private not in str(event) + bell.title + bell.body + str(bell.meta)
    assert bell.target_id not in str(event)
    case.primary.role = Role.CLIENT
    await db.commit()
    assert not await db.scalar(select(Notification).where(recipient_scope(case.primary)))


@pytest.mark.parametrize(("new_leads", "channel"), [(False, "both"), (True, "email")])
async def test_existing_preferences_disable_alert_and_never_broadcast(db, case, new_leads, channel):
    db.add(LeadAlertPreference(user_id=case.primary.id, new_leads=new_leads, channel=channel))
    case.cfg.lead_response_backup_ids = ""
    await db.commit()
    for _ in range(2):
        await alerts.enqueue(db, case.lead, NOW, covered=True)
    assert not await _all(db, Notification)
    (marker,) = await _all(db, ResponseAlert)
    assert marker.recipient_id is None and marker.state == "unavailable"
    assert not await alerts._reserve(db, NOW)


async def test_disconnected_and_staged_escalation_survive_attempt_but_not_connection(db, case):
    case.primary.last_seen_at = NOW - timedelta(days=1)
    await db.commit()
    await alerts.enqueue(db, case.lead, NOW, covered=True)
    case.lead.owner_id, case.lead.acknowledged_at, case.lead.attempted_at = (
        case.primary.id,
        NOW,
        NOW,
    )
    for phase in (60, 90, 120):
        case.lead.phase = phase
        await alerts.enqueue(db, case.lead, NOW + phase * SECOND, covered=True)
    await db.commit()
    rows = await _all(db, ResponseAlert)
    primary, backup = case.primary.id, case.backup.id
    assert {(r.phase, r.recipient_id) for r in rows} == {
        (0, primary),
        (0, backup),
        (60, backup),
        (90, primary),
        (120, primary),
        (120, backup),
    }
    case.lead.connected_at = NOW
    case.lead.generation += 1
    await alerts.enqueue(db, case.lead, NOW, covered=True)
    assert len(await _all(db, ResponseAlert)) == len(rows)
    case.cfg.lead_response_backup_ids = ""
    assert not await alerts.allowed(db, case.backup)
    assert not await db.scalar(select(Notification).where(recipient_scope(case.backup)))


async def test_rollback_coverage_and_feature_flags(db, case):
    await alerts.enqueue(db, case.lead, NOW, covered=True)
    await db.rollback()
    assert not await _all(db, Notification) and not await _all(db, ResponseAlert)
    await db.refresh(case.lead)
    case.cfg.lead_response_enabled = False
    await alerts.enqueue(db, case.lead, NOW, covered=True)
    assert not await _all(db, ResponseAlert)
    case.cfg.lead_response_enabled = True
    await alerts.enqueue(db, case.lead, NOW, covered=False)
    case.cfg.lead_response_push_enabled = False
    case.lead.generation += 1
    await alerts.enqueue(db, case.lead, NOW, covered=True)
    assert [row.state for row in await _all(db, ResponseAlert)] == ["in_app", "in_app"]
    assert not await alerts._reserve(db, NOW)


@pytest.mark.parametrize("reason", ["intake", "client", "conversation", "stop", "client_stop"])
async def test_customer_suppression_cancels_reserved_alert_and_later_waves(db, case, reason):
    client = Client(id=uuid4(), name="Synthetic customer", phone="(202) 555-0102")
    case.intake.client_id = client.id
    case.intake.phone = "202-555-0101"
    db.add(client)
    ticket = await _enroll(db, case)
    # The worker still has the original lead, intake and client cached.
    # Simulate a committed hold even if no separate lead closure was recorded.
    async with alerts.SessionLocal.begin() as other:
        if reason == "intake":
            intake = await other.get(alerts.state.Intake, case.intake.id)
            intake.client_contact_suppressed = True
        elif reason == "client":
            customer = await other.get(Client, client.id)
            customer.contact_permission = "save_lead_only"
        elif reason == "conversation":
            other.add(
                Conversation(
                    intake_id=case.intake.id,
                    recipient_key="f" * 64,
                    program="ultraflex",
                    locale="en",
                    last_action="suppressed",
                    last_action_at=NOW,
                    status="suppressed",
                )
            )
        else:
            phone = "+12025550102" if reason == "client_stop" else "+12025550101"
            other.add(SmsOptOut(phone_e164=phone, source="sms_reply"))
    await alerts._deliver(db, ticket, NOW + SECOND)
    case.lead.phase = 60
    await alerts.enqueue(db, case.lead, NOW + 60 * SECOND, covered=True)
    await db.commit()
    (alert,) = await _all(db, ResponseAlert)
    (notice,) = await _all(db, Notification)
    assert alert.state == "cancelled" and not alert.next_at
    assert not notice.pushed_at and notice.recipient_user_id == case.primary.id
    assert not await alerts._reserve(db, NOW + 61 * SECOND)


async def test_route_changed_while_waiting_for_recipient_lock(db, case, monkeypatch):
    case.intake.phone = "2025550101"
    ticket = await _enroll(db, case)

    async def change_route(session, phone):
        assert phone == "+12025550101"
        case.intake.phone = "2025550102"
        await session.flush()

    monkeypatch.setattr(alerts.state, "lock_recipient", change_route)
    await alerts._deliver(db, ticket, NOW + SECOND)
    await db.commit()
    (alert,) = await _all(db, ResponseAlert)
    assert alert.state == "cancelled"


@pytest.mark.parametrize("prior", ["pending", "sending", "accepted", "unavailable"])
async def test_failure_skips_prior_recipient_in_same_wave_only(db, case, prior, monkeypatch):
    case.cfg.lead_response_backup_ids = f"{case.backup.id},{case.extra.id}"
    case.primary.last_seen_at = NOW - timedelta(days=1)
    case.lead.generation = 2
    await alerts.enqueue(db, case.lead, NOW, covered=True)
    # Offline hint already paged backup one. The next available colleague had
    # alerts in a prior cycle, which must not exclude them from this cycle.
    db.add(
        ResponseAlert(
            intake_id=case.intake.id,
            generation=1,
            phase=0,
            recipient_id=case.extra.id,
            state="accepted",
            created_at=NOW - timedelta(days=1),
        )
    )
    backup = await db.scalar(
        select(ResponseAlert).where(ResponseAlert.recipient_id == case.backup.id)
    )
    backup.state = prior
    backup.next_at = NOW + 10 * SECOND if prior in ("pending", "sending") else None
    await db.commit()
    ticket = await alerts._reserve(db, NOW)
    await db.commit()
    send = AsyncMock(return_value="failed")
    monkeypatch.setattr(push, "send_lead_response_alert", send)
    await alerts._deliver(db, ticket, NOW + SECOND)
    await db.commit()
    send.assert_awaited_once()
    current = {a.recipient_id: a.state for a in await _all(db, ResponseAlert) if a.generation == 2}
    assert current == {case.primary.id: "failed", case.backup.id: prior, case.extra.id: "pending"}
    assert len(await _all(db, Notification)) == 3


@pytest.mark.parametrize(
    "change",
    [
        "closed",
        "connected",
        "paused",
        "ack",
        "owner",
        "phase",
        "generation",
        "expired",
        "toggle",
        "opt_out",
        "read",
        "suspended",
        "off_hours",
        "duty",
        "intake_archived",
        "bucket_archived",
        "deletion_requested",
        "disabled",
    ],
)
async def test_dispatch_rechecks_after_reservation(db, case, change, monkeypatch):
    ticket = await _enroll(db, case)
    stamp = NOW
    if change in ("closed", "paused"):
        case.lead.status = change
    elif change == "connected":
        case.lead.connected_at = NOW
    elif change == "ack":
        case.lead.acknowledged_at = NOW
    elif change == "owner":
        case.lead.owner_id = case.primary.id
    elif change == "phase":
        case.lead.phase = 60
    elif change == "generation":
        case.lead.generation += 1
    elif change == "expired":
        stamp = NOW + 60 * SECOND
    elif change == "toggle":
        case.cfg.lead_response_push_enabled = False
    elif change == "opt_out":
        db.add(LeadAlertPreference(user_id=case.primary.id, new_leads=False))
    elif change == "read":
        (await db.scalar(select(Notification))).read_at = NOW
    elif change == "suspended":
        case.primary.account_status = "suspended"
    elif change == "off_hours":
        monkeypatch.setattr(alerts.state, "coverage", lambda rules, stamp: False)
    elif change == "duty":
        case.cfg.lead_response_duty_ids = ""
    elif change == "intake_archived":
        case.intake.archived_at = NOW
    elif change == "bucket_archived":
        case.bucket.archived_at = NOW
    elif change == "deletion_requested":
        case.intake.delete_requested_at = NOW
    elif change == "disabled":
        case.cfg.concierge_enabled = False
    await db.commit()
    await alerts._deliver(db, ticket, stamp)
    await db.commit()
    row = await db.get(ResponseAlert, ticket[1])
    assert row.state == "cancelled" and not row.next_at
    assert not (await db.get(Notification, row.notification_id)).pushed_at


@pytest.mark.parametrize(
    "invalid",
    [
        "shared",
        "ambiguous",
        "wrong_owner",
        "malformed",
        "expo",
        "removed",
        "unknown",
        "wrong_platform",
        "changed",
    ],
)
async def test_only_explicit_owner_device_pair_and_supported_native_tokens(db, case, invalid):
    ticket = await _enroll(db, case)
    if invalid == "shared":
        db.add(DeviceToken(user_id=case.extra.id, platform="device", token=TOKEN))
    elif invalid == "ambiguous":
        case.cfg.lead_response_push_device_ids += f",{case.extra.id}:{case.phone.id}"
    elif invalid == "wrong_owner":
        case.phone.user_id = case.extra.id
    elif invalid == "malformed":
        case.cfg.lead_response_push_device_ids = str(case.phone.id)
    elif invalid == "removed":
        await db.delete(case.phone)
    elif invalid == "wrong_platform":
        case.phone.token = "e" * 64
    elif invalid == "changed":
        case.phone.token = "other-device:" + "G" * 64
        case.phone.updated_at = case.phone.created_at + SECOND
    else:
        case.phone.platform = invalid
    await db.commit()
    await alerts._deliver(db, ticket, NOW)
    await db.commit()
    assert (await db.get(ResponseAlert, ticket[1])).state == "unavailable"
    assert {n.recipient_user_id for n in await _all(db, Notification)} == {
        case.primary.id,
        case.backup.id,
    }
    assert all(not n.pushed_at for n in await _all(db, Notification))


@pytest.mark.parametrize("platform", ["device", "android", "ios"])
async def test_push_acceptance_private_payload_and_no_replay(db, case, monkeypatch, platform):
    if platform != "device":
        case.phone = DeviceToken(
            user_id=case.primary.id,
            platform=platform,
            token="f" * 64 if platform == "ios" else "other-device:" + "G" * 64,
        )
        db.add(case.phone)
        await db.commit()
        case.cfg.lead_response_push_device_ids = f"{case.primary.id}:{case.phone.id}"
    ticket = await _enroll(db, case)
    if platform == "ios":
        send = AsyncMock(return_value=SimpleNamespace(is_successful=True))
        monkeypatch.setattr(
            push,
            "_ensure_response_apns",
            AsyncMock(return_value=SimpleNamespace(send_notification=send)),
        )
    else:
        send = Mock(return_value="synthetic-response")
        monkeypatch.setattr(push, "_ensure_fcm", lambda: True)
        monkeypatch.setattr(push.messaging, "send", send)
    for _ in range(2):
        await alerts._deliver(db, ticket, NOW + 4 * SECOND)
        await db.commit()
    send.assert_called_once()
    request = send.call_args.args[0]
    if platform == "ios":
        assert request.time_to_live == 56 and request.device_token == case.phone.token
        assert (
            set(request.message) == {"kind", "aps"} and request.message["kind"] == "lead_response"
        )
        exposed = str(request.message)
    else:
        assert request.android.ttl == 56 and request.token == case.phone.token
        assert request.data == {"kind": "lead_response"}
        exposed = str(request.data) + request.notification.title + request.notification.body
    for value in (
        case.primary.email,
        case.intake.email,
        case.intake.full_name,
        "https",
        "/messages",
        str(case.lead.intake_id),
        str(case.primary.id),
        case.phone.token,
    ):
        assert value not in exposed
    (bell,) = await _all(db, Notification)
    assert bell.pushed_at and bell.channels == ["in_app", "push"]
    assert (await db.get(ResponseAlert, ticket[1])).state == "accepted"
    assert not await alerts._reserve(db, NOW + 30 * SECOND)


async def test_retry_only_on_definite_rejection_then_stop_and_fallback(db, case, monkeypatch):
    ticket = await _enroll(db, case)
    send = AsyncMock(return_value="retry")
    monkeypatch.setattr(push, "send_lead_response_alert", send)
    for elapsed in (0, 5, 15):
        stamp = NOW + elapsed * SECOND
        if elapsed:
            assert not await alerts._reserve(db, stamp - SECOND)
            ticket = await alerts._reserve(db, stamp)
            await db.commit()
        await alerts._deliver(db, ticket, stamp)
        await db.commit()
        if not elapsed:
            # No device authorized on backup. Its bell is still persisted.
            backup = await alerts._reserve(db, stamp)
            await db.commit()
            await alerts._deliver(db, backup, stamp)
            await db.commit()
    assert not await alerts._reserve(db, NOW + 40 * SECOND)
    assert send.await_count == 3
    assert (await db.get(ResponseAlert, ticket[1])).state == "failed"
    assert len(await _all(db, Notification)) == 2


@pytest.mark.parametrize("lost", [False, True])
async def test_timeout_or_abandoned_attempt_never_replayed(db, case, lost, monkeypatch, caplog):
    case.cfg.lead_response_backup_ids = ""
    ticket = await _enroll(db, case)
    send = AsyncMock(side_effect=TimeoutError("PRIVATE " + TOKEN))
    monkeypatch.setattr(push, "send_lead_response_alert", send)
    stamp = NOW
    if lost:
        stamp += alerts._LEASE
        ticket = await alerts._reserve(db, stamp)
        await db.commit()
    await alerts._deliver(db, ticket, stamp)
    await db.commit()
    assert (await db.get(ResponseAlert, ticket[1])).state == "uncertain"
    assert not await alerts._reserve(db, stamp + 30 * SECOND)
    assert send.await_count == int(not lost)
    assert TOKEN not in caplog.text


async def test_scheduler_uses_committed_work_and_falls_back_on_rate_limit(
    db, case, monkeypatch, caplog
):
    # No call from the lead transaction. A bounded worker consumes committed
    # rows and handles an explicit provider rejection without replay on restart.
    clock = NOW + 3 * SECOND
    monkeypatch.setattr(alerts, "datetime", SimpleNamespace(now=lambda tz: clock))
    exc = RuntimeError(TOKEN)
    exc.http_response = SimpleNamespace(status_code=429)
    send = Mock(side_effect=[exc, "synthetic-response"])
    monkeypatch.setattr(push, "_ensure_fcm", lambda: True)
    monkeypatch.setattr(push.messaging, "send", send)
    await alerts.enqueue(db, case.lead, NOW, covered=True)
    await db.commit()
    send.assert_not_called()
    await alerts.run()
    await alerts.run()
    send.assert_called_once()
    states = {a.recipient_id: a.state for a in await _all(db, ResponseAlert)}
    assert states == {case.primary.id: "retry", case.backup.id: "unavailable"}
    await db.commit()
    clock += 5 * SECOND
    await alerts.run()
    await alerts.run()
    assert send.call_count == 2 and TOKEN not in caplog.text
    states = {a.recipient_id: a.state for a in await _all(db, ResponseAlert)}
    assert states == {case.primary.id: "accepted", case.backup.id: "unavailable"}


async def test_staff_apns_uses_single_attempt_without_reconfiguring_legacy_client(
    tmp_path, monkeypatch
):
    import aioapns

    path = tmp_path / "fake.p8"
    cfg = SimpleNamespace(
        apns_key_path=str(path),
        apns_key_id="fake_id",
        apns_team_id="fake_team",
        apns_bundle_id="test.example",
        apns_use_sandbox=True,
    )
    legacy = object()
    init = Mock()
    monkeypatch.setattr(push, "get_settings", lambda: cfg)
    monkeypatch.setattr(push, "_apns_client", legacy)
    monkeypatch.setattr(push, "_response_apns_client", None)
    monkeypatch.setattr(aioapns, "APNs", init)
    assert await push._ensure_response_apns() is None
    init.assert_not_called()
    fake = "-----BEGIN PRIVATE KEY-----\nsynthetic-test-only\n-----END PRIVATE KEY-----"
    path.write_text(fake, encoding="ascii")
    assert await push._ensure_response_apns() is init.return_value
    assert await push._ensure_response_apns() is init.return_value
    init.assert_called_once_with(
        key=fake,
        key_id="fake_id",
        team_id="fake_team",
        topic="test.example",
        use_sandbox=True,
        max_connection_attempts=1,
    )
    assert push._apns_client is legacy
