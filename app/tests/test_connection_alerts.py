"""Exercise the alert drain against real tables, with only a synthetic SES transport."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import boto3
import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.dealer_os.models import DealerBusiness
from app.enums import Role
from app.models.connection_event import ConnectionEvent
from app.models.message_send import MessageSend
from app.models.notification import Notification
from app.models.prospect_outreach import EmailSuppression
from app.models.user import User
from app.routers import communications, notifications
from app.services import connection_alerts as worker
from app.services.email import ses_client
from app.services.messaging import outbox
from app.tests._sqlite_schema import sqlite_session, sqlite_template

START = datetime(2026, 12, 19, 15, 30, tzinfo=UTC)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "connection_alerts")


def _event(owner, kind="connected", environment="production"):
    return ConnectionEvent(
        owner_kind="dealer", owner_id=owner.id, item_id=uuid4(), created_at=START,
        environment=environment, institution_name="Example Bank", event_type=kind,
    )


@pytest.fixture
async def desk(template, tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected transport")

    async with sqlite_session(template, tmp_path) as db:
        event.listen(db.bind.sync_engine, "connect", lambda conn, _:
                     conn.create_function("pg_advisory_xact_lock", 1, lambda key: 0))
        primary = User(role=Role.SUPER_ADMIN, email="primary@example.test", clerk_id="primary")
        second = User(role=Role.SUPER_ADMIN, email="second@example.test", clerk_id="second")
        business = DealerBusiness(id=uuid4(), name="Example Orchard")
        alert = _event(business)
        db.add_all([
            primary, second, business, alert,
            User(role=Role.SUPER_ADMIN, email="old@example.test", deleted_at=START),
            User(role=Role.SUPER_ADMIN, email="inactive@example.test", account_status="suspended"),
            User(role=Role.LOAN_EXEC, email="staff@example.test"),
            User(role=Role.CLIENT, email="business@example.test"),
        ])
        await db.commit()
        settings = Settings(
            _env_file=None, app_env="production", frontend_app_url="https://desk.example.test",
            primary_super_admin_email=primary.email, primary_super_admin_emails=second.email,
            ses_from_address="alerts@example.test", ses_configuration_set="fixture",
            provider_secrets_kms_key_id="",
        )
        context = SimpleNamespace(
            db=db, alert=alert, primary=primary, second=second, settings=settings, business=business,
            now=START, provider=Mock(),
        )
        context.provider.send_email.return_value = {"MessageId": "synthetic-accepted"}
        context.transport = Mock(return_value=context.provider)
        monkeypatch.setattr(boto3, "client", context.transport)
        monkeypatch.setenv("DEALER_OS_PLAID_ENV", "production")
        monkeypatch.setattr(worker, "SessionLocal", async_sessionmaker(db.bind, expire_on_commit=False))
        monkeypatch.setattr(worker, "_now", lambda: context.now)
        monkeypatch.setattr(worker, "get_settings", lambda: settings)
        monkeypatch.setattr(worker.connection_activity, "get_settings", lambda: settings)
        monkeypatch.setattr(ses_client, "get_settings", lambda: settings)
        monkeypatch.setattr(outbox, "_encrypt_body", lambda body: ("ciphertext" if body else None, "fernet"))
        monkeypatch.setattr(worker.notifications, "fire_and_forget_push", unexpected)
        monkeypatch.setattr(worker.notifications, "_send_notification_email", unexpected)
        yield context


async def _drain(desk, minutes=0):
    desk.now += timedelta(minutes=minutes)
    await worker.drain_connection_alerts()
    await desk.db.refresh(desk.alert)
    await desk.db.commit()
    return desk.alert.email_state


async def _rows(desk, model):
    async with worker.SessionLocal() as db:
        return (await db.scalars(select(model))).all()


async def test_concurrent_drains_commit_bells_and_one_ledger_before_single_attempt(desk, monkeypatch):
    send = worker._send

    async def after_commit(draft):
        (row,) = await _rows(desk, MessageSend)
        assert row.status == "sending" and row.request_id == desk.alert.id.hex
        assert len(await _rows(desk, Notification)) == 2
        return await send(draft)

    monkeypatch.setattr(worker, "_send", after_commit)
    await asyncio.gather(worker.drain_connection_alerts(), worker.drain_connection_alerts())
    assert await _drain(desk, 120) == "sent"
    assert desk.alert.notified_at and desk.alert.emailed_at and desk.alert.email_attempts == 1
    notices = {n.recipient_user_id: n for n in await _rows(desk, Notification)}
    assert set(notices) == {desk.primary.id, desk.second.id}
    assert notices[desk.primary.id].emailed_at and notices[desk.primary.id].channels == ["in_app", "email"]
    assert not notices[desk.second.id].emailed_at and notices[desk.second.id].channels == ["in_app"]
    for row in notices.values():
        assert row.target_id == str(desk.alert.id) and row.target_type == "plaid_connection"
        assert row.deep_link == "/#connection-activity" and row.event_type == "plaid_connection_connected"
        assert not row.pushed_at and not row.meta
    desk.provider.send_email.assert_called_once()
    assert desk.transport.call_args.kwargs["config"].retries["max_attempts"] == 0
    request = desk.provider.send_email.call_args.kwargs
    assert request["Destination"] == {"ToAddresses": [desk.primary.email]}
    assert request["ConfigurationSetName"] == "fixture"
    assert request["Message"]["Subject"]["Data"].startswith("[Qualified Commercial] ")
    text = request["Message"]["Body"]["Text"]["Data"]
    assert "https://desk.example.test/?workspace=connection-activity#connection-activity" in text
    assert "2026-12-19 15:30 UTC" in text
    assert str(desk.alert.item_id) not in text
    html = request["Message"]["Body"]["Html"]["Data"]
    assert "Example Orchard" in html and "Example Bank" in html and "Audit" in html
    assert "Dec 19, 2026 at 10:30 AM ET" in html
    assert "Review banking" in html and f"/dealers/{desk.business.id}/documents#plaid" in html
    assert 'href="https://desk.example.test/?workspace=connection-activity#connection-activity"' in html
    assert str(desk.alert.item_id) not in html and "wa.me" not in html
    (ledger,) = await _rows(desk, MessageSend)
    assert ledger.status == "sent" and ledger.provider_message_id == "synthetic-accepted"
    assert not any([ledger.actor_user_id, ledger.owner_user_id, ledger.profile_id, ledger.dealer_id, ledger.intake_id])
    assert ledger.body_text_enc == ledger.body_html_enc == "ciphertext"


async def test_bank_email_escapes_provider_labels_and_uses_approved_reason_only(desk):
    desk.alert.event_type = "reconnect_required"
    desk.alert.reason = "item_login_required"
    desk.alert.institution_name = "<strong>Community</strong> & Coast"
    await desk.db.commit()
    assert await _drain(desk) == "sent"
    html = desk.provider.send_email.call_args.kwargs["Message"]["Body"]["Html"]["Data"]
    assert "Bank connection needs attention" in html
    assert "The client needs to sign in to the bank again." in html
    assert "item_login_required" not in html
    assert "&lt;strong&gt;Community&lt;/strong&gt; &amp; Coast" in html
    assert "<strong>Community" not in html


async def test_nonproduction_and_ineligible_owners_do_not_notify(desk, monkeypatch):
    desk.settings.app_env = "test"
    assert await _drain(desk) == "pending"
    desk.settings.app_env = "production"
    monkeypatch.setenv("DEALER_OS_PLAID_ENV", "sandbox")
    assert await _drain(desk) == "pending"
    monkeypatch.setenv("DEALER_OS_PLAID_ENV", "production")
    other = DealerBusiness(id=uuid4(), name="Synthetic Sandbox")
    desk.business.is_training = True
    desk.db.add_all([other, _event(other, environment="sandbox")])
    await desk.db.commit()
    assert await _drain(desk) == "skipped"
    assert not await _rows(desk, Notification)
    assert not await _rows(desk, MessageSend)
    desk.provider.send_email.assert_not_called()


async def test_missing_primary_waits_without_fallback_or_duplicate_bells(desk):
    desk.settings.primary_super_admin_email = ""
    assert await _drain(desk) == "retry"
    assert len(await _rows(desk, Notification)) == 2
    assert desk.alert.email_error == "primary_admin_unavailable"
    desk.settings.primary_super_admin_email = desk.primary.email
    desk.primary.account_status = "suspended"
    await desk.db.commit()
    assert await _drain(desk, 1) == "retry"
    desk.provider.send_email.assert_not_called()
    desk.primary.account_status = "active"
    await desk.db.commit()
    assert await _drain(desk, 5) == "sent"
    assert len(await _rows(desk, Notification)) == 2
    desk.provider.send_email.assert_called_once()


async def test_refused_sends_back_off_and_stop(desk, caplog):
    desk.provider.send_email.side_effect = ClientError(
        {"Error": {"Code": "Throttling", "Message": "private-provider-text"}}, "SendEmail",
    )
    assert await _drain(desk) == "retry"
    assert await _drain(desk) == "retry"
    desk.provider.send_email.assert_called_once()
    for minutes in worker._RETRY_MINUTES:
        await _drain(desk, minutes)
    assert await _drain(desk, 600) == "failed"
    assert desk.provider.send_email.call_count == len(worker._RETRY_MINUTES) + 1
    assert desk.alert.email_next_attempt_at is None and desk.alert.email_error == "ses_rejected"
    assert len(await _rows(desk, Notification)) == 2
    assert all(row.detail == "ses_rejected" and row.status == "failed" for row in await _rows(desk, MessageSend))
    assert "private-provider-text" not in caplog.text


@pytest.mark.parametrize("error", [
    TimeoutError("sensitive-response"),
    ClientError({"Error": {"Code": "InternalFailure"}, "ResponseMetadata": {"HTTPStatusCode": 500}}, "SendEmail"),
])
async def test_unconfirmed_provider_handoff_is_never_retried(desk, error):
    desk.provider.send_email.side_effect = error
    assert await _drain(desk) == "uncertain"
    assert await _drain(desk, 1000) == "uncertain"
    desk.provider.send_email.assert_called_once()
    (row,) = await _rows(desk, MessageSend)
    assert row.status == "uncertain" and row.detail == "delivery_unconfirmed"
    assert not any(n.emailed_at for n in await _rows(desk, Notification))


async def test_restart_after_result_transaction_fails_does_not_resend(desk, monkeypatch):
    finish = worker._finish

    async def fail_commit(*args):
        await finish(*args)
        await args[0].flush()
        raise RuntimeError("simulate aborted result transaction")

    monkeypatch.setattr(worker, "_finish", fail_commit)
    assert await _drain(desk) == "sending"
    assert await _drain(desk, 1) == "sending"
    assert await _drain(desk, 60) == "uncertain"
    assert await _drain(desk, 60) == "uncertain"
    desk.provider.send_email.assert_called_once()
    assert len(await _rows(desk, Notification)) == 2
    (ledger,) = await _rows(desk, MessageSend)
    assert ledger.status == "uncertain"


@pytest.mark.parametrize("feedback", ["Bounce", "Complaint"])
async def test_permanent_feedback_blocks_further_email_but_not_the_bell(desk, feedback):
    assert await _drain(desk) == "sent"
    assert await outbox.mark_delivery(
        desk.db, provider_message_id="synthetic-accepted", event=feedback,
        detail="Permanent/private-provider-text",
    )
    desk.db.add(_event(desk.business, "revoked"))
    await desk.db.commit()
    await _drain(desk, 1)
    desk.provider.send_email.assert_called_once()
    (hold,) = await _rows(desk, EmailSuppression)
    assert hold.active and hold.email_normalized == desk.primary.email
    assert "private-provider-text" not in str(hold.details)
    (ledger,) = await _rows(desk, MessageSend)
    assert ledger.status in {"bounced", "complained"} and ledger.detail == ledger.status
    notices = await _rows(desk, Notification)
    assert len(notices) == 4 and sum(n.priority == "high" for n in notices) == 2
    assert {row.email_state for row in await _rows(desk, ConnectionEvent)} == {"failed", "skipped"}
    assert desk.alert.email_error == ledger.status and desk.alert.emailed_at


async def test_privileged_history_and_unread_counts_follow_current_role(desk):
    assert await _drain(desk) == "sent"
    admin = desk.primary
    db = desk.db
    (notice,) = [n for n in await _rows(desk, Notification) if n.recipient_user_id == admin.id]
    assert (await communications.communication_sync_state(admin, db))["unread_notifications"] == 1
    ordinary = Notification(
        recipient_user_id=admin.id, event_type="appointment_created", title="Test", body="Example",
    )
    db.add(ordinary)
    admin.role = Role.LOAN_EXEC
    await db.commit()
    alerts = await notifications.list_notifications(admin, db, "all", 20, 0, None)
    assert alerts.total == alerts.unread_count == 1
    assert alerts.items[0].id == ordinary.id
    assert (await communications.communication_sync_state(admin, db))["unread_notifications"] == 1
    with pytest.raises(HTTPException) as denied:
        await notifications.mark_notification_read(notice.id, admin, db)
    assert denied.value.status_code == 404
    await notifications.mark_all_notifications_read(admin, db, None)
    await db.commit()
    assert (await communications.communication_sync_state(admin, db))["unread_notifications"] == 0
    admin.role = Role.SUPER_ADMIN
    await db.commit()
    alerts = await notifications.list_notifications(admin, db, "unread", 20, 0, None)
    assert alerts.total == alerts.unread_count == 1 and alerts.items[0].id == notice.id
    assert (await notifications.mark_notification_read(notice.id, admin, db)).read_at
