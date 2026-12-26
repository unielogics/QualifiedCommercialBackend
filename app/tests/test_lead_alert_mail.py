"""Isolated SQLite outbox and real mail rendering. SES never leaves the process."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import boto3
import pytest
from botocore.exceptions import ClientError
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.enums import Role
from app.models.lead_alerts import LeadAlertDelivery, LeadAlertPreference
from app.models.message_send import MessageSend
from app.models.notification import Notification
from app.models.prospect_outreach import EmailSuppression
from app.models.user import User
from app.services import lead_alert_mail as worker
from app.services import provider_secrets
from app.services.email import ses_client, user_inbox_sync
from app.services.messaging import outbox
from app.tests._sqlite_schema import sqlite_session, sqlite_template

NOW = datetime(2026, 12, 25, 13, 20, tzinfo=UTC)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "lead_alert_mail")


def _delivery(user_id, kind="lead", **extra):
    values = dict(
        user_id=user_id,
        kind=kind,
        created_at=NOW,
        event_key=f"{kind}:{uuid4()}",
        email_state="pending",
        title="New QC file",
        body="A new file was created.",
        deep_link=f"/files/{uuid4()}",
    )
    if kind == "daily":
        values.update(
            title="QC daily activity",
            body="3 files and 2 contact requests.",
            deep_link="/admin/ai-underwriter-leads",
        )
    return LeadAlertDelivery(**(values | extra))


@pytest.fixture
async def desk(template, tmp_path, monkeypatch):
    async with sqlite_session(template, tmp_path) as db:
        event.listen(
            db.bind.sync_engine,
            "connect",
            lambda conn, _: conn.create_function("pg_advisory_xact_lock", 1, lambda key: 0),
        )
        owner = User(
            id=uuid4(),
            role=Role.SUPER_ADMIN,
            email="owner@example.test",
            clerk_id="synthetic-owner",
        )
        other = User(
            id=uuid4(),
            role=Role.SUPER_ADMIN,
            email="other@example.test",
            clerk_id="synthetic-other",
        )
        prefs = LeadAlertPreference(
            user_id=owner.id,
            new_leads=True,
            leads_since=NOW,
            daily_report=True,
            reports_since=NOW,
            channel="both",
        )
        bell = Notification(
            id=uuid4(),
            recipient_user_id=owner.id,
            event_type="new_lead",
            title="New QC file",
            body="A new file was created.",
            channels=["in_app"],
        )
        item = _delivery(owner.id, notification_id=bell.id)
        db.add_all([owner, other, prefs, bell, item])
        await db.commit()

        settings = Settings(
            _env_file=None,
            app_env="production",
            frontend_app_url="https://desk.example.test/",
            primary_super_admin_email=other.email,
            ses_from_address="desk@example.test",
            ses_configuration_set="synthetic",
            provider_secrets_kms_key_id="",
            provider_secrets_encryption_key="synthetic-test-only-secret",
        )
        ses = Mock()
        ses.send_email.return_value = {"MessageId": "synthetic-accepted"}
        factory = Mock(return_value=ses)
        ctx = SimpleNamespace(
            db=db,
            owner=owner,
            other=other,
            prefs=prefs,
            bell=bell,
            item=item,
            settings=settings,
            now=NOW,
            ses=ses,
            factory=factory,
        )
        monkeypatch.setattr(boto3, "client", factory)
        monkeypatch.setattr(
            worker, "SessionLocal", async_sessionmaker(db.bind, expire_on_commit=False)
        )
        monkeypatch.setattr(worker, "_now", lambda: ctx.now)
        for module in (worker, ses_client, provider_secrets, user_inbox_sync):
            monkeypatch.setattr(module, "get_settings", lambda: settings)
        yield ctx


async def _drain(desk, minutes=0):
    desk.now += timedelta(minutes=minutes)
    await worker.drain_lead_alert_mail()
    await desk.db.refresh(desk.item)
    await desk.db.refresh(desk.bell)
    await desk.db.commit()
    return desk.item.email_state


async def _rows(model=MessageSend):
    async with worker.SessionLocal() as db:
        return (await db.scalars(select(model))).all()


async def test_concurrent_claim_commits_encrypted_ledger_before_one_handoff(desk, monkeypatch):
    send = worker._send

    async def after_commit(draft):
        (ledger,) = await _rows()
        (item,) = await _rows(LeadAlertDelivery)
        assert item.email_state == ledger.status == "sending"
        assert ledger.context == "lead_activity_alert" and ledger.request_id == desk.item.id.hex
        assert ledger.actor_label == "cron" and ledger.job == "lead_activity_mail"
        assert not any(
            [ledger.owner_user_id, ledger.actor_user_id, ledger.intake_id, ledger.client_id]
        )
        assert ledger.body_text_enc != draft.body_text
        assert (
            user_inbox_sync.decrypt_body(ledger.body_text_enc, ledger.encryption_provider)
            == draft.body_text
        )
        return await send(draft)

    monkeypatch.setattr(worker, "_send", after_commit)
    await asyncio.gather(worker.drain_lead_alert_mail(), worker.drain_lead_alert_mail())
    assert await _drain(desk, 180) == "sent"
    assert desk.item.email_attempts == 1 and desk.bell.emailed_at == desk.item.emailed_at
    assert desk.bell.channels == ["in_app", "email"] and not desk.bell.pushed_at
    desk.ses.send_email.assert_called_once()
    assert desk.factory.call_args.args == ("ses",)
    assert desk.factory.call_args.kwargs["config"].retries["max_attempts"] == 0
    request = desk.ses.send_email.call_args.kwargs
    assert request["Destination"] == {"ToAddresses": [desk.owner.email]}
    assert request["ConfigurationSetName"] == "synthetic"
    assert request["Message"]["Subject"]["Data"] == "[Qualified Commercial] New QC file"
    body = request["Message"]["Body"]
    assert set(body) == {"Text", "Html"}
    html = body["Html"]["Data"]
    assert desk.item.body in html and "Review file" in html
    assert f'href="https://desk.example.test{desk.item.deep_link}"' in html
    assert "wa.me" not in html and "instagram.com" not in html
    assert body["Text"]["Data"] == (
        f"{desk.item.body}\n\nRecorded 2026-12-25 13:20 UTC\n\n"
        f"Open in Qualified Commercial\nhttps://desk.example.test{desk.item.deep_link}"
    )
    (ledger,) = await _rows()
    assert ledger.status == "sent" and ledger.provider_message_id == "synthetic-accepted"
    assert ledger.body_html_enc and ledger.body_html_enc != html
    assert user_inbox_sync.decrypt_body(ledger.body_html_enc, ledger.encryption_provider) == html


async def test_email_only_daily_and_contact_go_to_current_account(desk):
    desk.owner.email = "updated@example.test"
    desk.prefs.channel = "email"
    desk.item.email_state = "off"
    daily = _delivery(desk.owner.id, "daily")
    contact = _delivery(desk.owner.id, title="New contact request", deep_link=f"/clients/{uuid4()}")
    desk.db.add_all([daily, contact])
    await desk.db.commit()
    assert await _drain(desk) == "off"
    messages = [call.kwargs for call in desk.ses.send_email.call_args_list]
    assert len(messages) == 2
    assert all(m["Destination"] == {"ToAddresses": [desk.owner.email]} for m in messages)
    texts = [m["Message"]["Body"]["Text"]["Data"] for m in messages]
    designs = [m["Message"]["Body"]["Html"]["Data"] for m in messages]
    for item in (daily, contact):
        assert any(text.startswith(item.body) and text.endswith(item.deep_link) for text in texts)
        assert any(item.body in html and item.deep_link in html for html in designs)
    assert not desk.bell.emailed_at and len(await _rows(Notification)) == 1


def test_historical_summary_is_shown_as_escaped_text_without_inventing_counts():
    html = worker._daily_summary(
        "Earlier snapshot <em>follow-up</em>\n7 inquiries & 2 bookings", "https://desk.example.test"
    )
    assert "&lt;em&gt;" in html and "7 inquiries &amp; 2 bookings" in html
    assert "<em>" not in html and "Confirmed funding" not in html


@pytest.mark.parametrize(
    ("target", "field", "value"),
    [
        ("owner", "role", Role.LOAN_EXEC),
        ("owner", "role", Role.CLIENT),
        ("owner", "account_status", "suspended"),
        ("owner", "deleted_at", NOW),
        ("owner", "clerk_id", None),
        ("owner", "clerk_id", ""),
        ("owner", "clerk_id", "pending:123"),
        ("owner", "clerk_id", "   "),
        ("owner", "clerk_id", " Pending:123"),
        ("owner", "email", "bad"),
        ("owner", "email", "x,y@example.test"),
        ("prefs", "channel", "bell"),
        ("prefs", "new_leads", False),
        ("prefs", "leads_since", None),
        ("prefs", "leads_since", NOW + timedelta(seconds=1)),
        ("item", "kind", "unknown"),
        ("item", "title", "Private person"),
        ("item", "body", "person@example.test"),
        ("item", "deep_link", "//example.test"),
        ("item", "deep_link", f"/files/{uuid4()}?token=secret"),
        ("item", "deep_link", f"/clients/{uuid4()}"),
    ],
)
async def test_ineligible_canceled_or_unsafe_leads_are_skipped(desk, target, field, value):
    setattr(getattr(desk, target), field, value)
    await desk.db.commit()
    assert await _drain(desk) == "skipped"
    assert not desk.item.email_attempts and not desk.bell.emailed_at
    assert not await _rows()
    desk.factory.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"daily_report": False},
        {"reports_since": None},
        {"reports_since": NOW + timedelta(seconds=1)},
    ],
)
async def test_daily_subscription_has_its_own_cutoff(desk, changes):
    desk.item.email_state = "off"
    daily = _delivery(desk.owner.id, "daily")
    desk.db.add(daily)
    for field, value in changes.items():
        setattr(desk.prefs, field, value)
    await desk.db.commit()
    await _drain(desk)
    await desk.db.refresh(daily)
    assert daily.email_state == "skipped"
    desk.factory.assert_not_called()


async def test_nonproduction_noop_and_missing_preferences(desk):
    desk.settings.app_env = "development"
    assert await _drain(desk) == "pending"
    desk.settings.app_env = "production"
    await desk.db.delete(desk.prefs)
    await desk.db.commit()
    assert await _drain(desk) == "skipped"
    desk.factory.assert_not_called()


async def test_suppression_and_notification_ownership(desk):
    desk.bell.recipient_user_id = desk.other.id
    desk.db.add(
        EmailSuppression(
            email_normalized=desk.owner.email, active=True, reason="unsubscribe", source="synthetic"
        )
    )
    await desk.db.commit()
    assert await _drain(desk) == "skipped"
    desk.factory.assert_not_called()
    (hold,) = (await desk.db.scalars(select(EmailSuppression))).all()
    hold.active = False
    desk.db.add(_delivery(desk.owner.id, notification_id=desk.bell.id))
    await desk.db.commit()
    assert await _drain(desk) == "skipped"
    desk.ses.send_email.assert_called_once()
    assert not desk.bell.emailed_at and desk.bell.channels == ["in_app"]


@pytest.mark.parametrize("change", ["disable", "suppress", "address"])
async def test_recheck_after_claim_prevents_racing_cancellation(desk, change):
    async with worker.SessionLocal.begin() as db:
        attempt = await worker._claim(db, desk.item.id, NOW)
    assert attempt
    if change == "disable":
        desk.prefs.new_leads = False
    elif change == "suppress":
        desk.db.add(
            EmailSuppression(
                email_normalized=desk.owner.email,
                active=True,
                reason="administrative",
                source="synthetic",
            )
        )
    else:
        desk.owner.email = "changed@example.test"
    await desk.db.commit()
    async with worker.SessionLocal.begin() as db:
        await worker._handoff(db, attempt)
    assert await _drain(desk) == "skipped"
    (ledger,) = await _rows()
    assert ledger.status == "blocked" and ledger.detail == "recipient_ineligible"
    desk.factory.assert_not_called()


async def test_unavailable_ledger_and_invalid_origin_cannot_send(desk, monkeypatch, caplog):
    desk.settings.frontend_app_url = "https://example.test/?token=secret"
    assert await _drain(desk) == "retry"
    desk.settings.frontend_app_url = "https://desk.example.test"
    with monkeypatch.context() as m:
        m.setattr(outbox, "_encrypt_body", Mock(side_effect=RuntimeError("private-fixture-text")))
        assert await _drain(desk, 1) == "retry"
    assert not await _rows()
    assert "private-fixture-text" not in caplog.text
    desk.factory.assert_not_called()
    assert await _drain(desk, 5) == "sent"
    desk.ses.send_email.assert_called_once()


async def test_explicit_refusal_backs_off_until_terminal(desk, caplog):
    desk.ses.send_email.side_effect = ClientError(
        {"Error": {"Code": "Throttling", "Message": "private-provider-text"}}, "SendEmail"
    )
    assert await _drain(desk) == "retry"
    assert await _drain(desk) == "retry"
    desk.ses.send_email.assert_called_once()
    for delay in worker._RETRY_MINUTES:
        await _drain(desk, delay)
    assert await _drain(desk, 600) == "failed"
    assert not desk.item.email_next_attempt_at and not desk.item.emailed_at
    assert desk.ses.send_email.call_count == len(worker._RETRY_MINUTES) + 1
    assert all(r.status == "failed" and r.detail == "ses_rejected" for r in await _rows())
    assert "private-provider-text" not in caplog.text


async def test_retries_honor_a_canceled_subscription(desk):
    desk.settings.ses_from_address = ""
    assert await _drain(desk) == "retry"
    desk.settings.ses_from_address = "fixture@example.test"
    desk.prefs.channel = "bell"
    await desk.db.commit()
    assert await _drain(desk, 1) == "skipped"
    desk.factory.assert_not_called()


@pytest.mark.parametrize(
    "result",
    [
        TimeoutError("private-provider-text"),
        ClientError(
            {"Error": {"Code": "Unknown"}, "ResponseMetadata": {"HTTPStatusCode": 500}}, "SendEmail"
        ),
        {},
    ],
)
async def test_ambiguous_handoff_is_not_retried(desk, result, caplog):
    desk.ses.send_email.side_effect = [result]
    assert await _drain(desk) == "unconfirmed"
    assert await _drain(desk, 600) == "unconfirmed"
    desk.ses.send_email.assert_called_once()
    (ledger,) = await _rows()
    assert ledger.status == "uncertain" and ledger.detail == "delivery_unconfirmed"
    assert not desk.bell.emailed_at and not desk.item.emailed_at
    assert "private-provider-text" not in caplog.text


async def test_aborted_result_recovers_stale_claim_without_resending(desk, monkeypatch, caplog):
    finish = worker._finish

    async def failed_commit(db, *args):
        await finish(db, *args)
        await db.flush()
        raise RuntimeError("private-fixture-text")

    monkeypatch.setattr(worker, "_finish", failed_commit)
    assert await _drain(desk) == "sending"
    assert await _drain(desk, 1) == "sending"
    assert await _drain(desk, 30) == "unconfirmed"
    assert await _drain(desk, 600) == "unconfirmed"
    assert not desk.bell.emailed_at and not desk.item.emailed_at
    desk.ses.send_email.assert_called_once()
    (ledger,) = await _rows()
    assert ledger.status == "uncertain" and ledger.detail == "delivery_unconfirmed"
    assert "private-fixture-text" not in caplog.text


@pytest.mark.parametrize("event_name", ["Bounce", "Complaint"])
async def test_permanent_feedback_suppresses_subsequent_mail(desk, event_name):
    assert await _drain(desk) == "sent"
    assert await outbox.mark_delivery(
        desk.db,
        provider_message_id="synthetic-accepted",
        event=event_name,
        detail="Permanent/private-provider-text",
    )
    desk.db.add(_delivery(desk.owner.id))
    await desk.db.commit()
    assert await _drain(desk, 1) == "failed"
    assert desk.item.emailed_at and desk.bell.emailed_at
    assert {i.email_state for i in await _rows(LeadAlertDelivery)} == {"failed", "skipped"}
    (suppression,) = await _rows(EmailSuppression)
    assert suppression.active and suppression.email_normalized == desk.owner.email
    assert "private-provider-text" not in str(suppression.details)
    (ledger,) = await _rows()
    assert ledger.status in {"bounced", "complained"} and ledger.detail == ledger.status
    desk.ses.send_email.assert_called_once()


async def test_queue_through_mail_preserves_only_system_copy(desk, monkeypatch):
    from app.models.activity import Activity
    from app.models.public_underwriting_intake import PublicUnderwritingIntake
    from app.services import lead_alerts

    monkeypatch.setattr(lead_alerts, "SessionLocal", worker.SessionLocal)
    desk.item.email_state = "off"
    desk.prefs.report_hour = 8
    intake = PublicUnderwritingIntake(
        bucket_id=uuid4(),
        token_hash="synthetic-private-token",
        full_name="Confidential Example",
        email="private@example.test",
        created_at=NOW,
        intake_state={"experience_mode": "ultraflex_staged"},
    )
    contact = Activity(
        client_id=uuid4(),
        kind="resource.lead_received",
        occurred_at=NOW,
        summary="Confidential Example",
        payload={"email": "private@example.test"},
    )
    desk.db.add_all([intake, contact])
    await desk.db.commit()
    desk.ses.send_email.side_effect = [{"MessageId": f"synthetic-{i}"} for i in range(3)]
    for minutes in (1, 0, 24 * 60, 0):
        desk.now += timedelta(minutes=minutes)
        await lead_alerts.queue_lead_alerts(now=desk.now)
        await worker.drain_lead_alert_mail()

    messages = [call.kwargs["Message"] for call in desk.ses.send_email.call_args_list]
    assert len(messages) == 3
    bodies = [message["Body"]["Text"]["Data"] for message in messages]
    assert all("private" not in text and "Confidential" not in text for text in bodies)
    assert any(
        "UltraFlex start" in text and text.endswith(f"/files/{intake.id}") for text in bodies
    )
    assert any(
        "Contact request" in text and text.endswith(f"/clients/{contact.client_id}")
        for text in bodies
    )
    assert any(
        "New files 1" in text
        and "Contact requests without files 1" in text
        and text.endswith("/admin/ai-underwriter-leads")
        for text in bodies
    )
    assert len(await _rows()) == 3
    assert sum(bool(bell.emailed_at) for bell in await _rows(Notification)) == 3
