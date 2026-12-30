"""Real database and SES client contract with no network activity."""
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
from app.models.message_send import MessageSend
from app.models.notification import Notification
from app.models.prospect_outreach import EmailSuppression
from app.models.user import User
from app.models.working_capital_alert import WorkingCapitalAlert as Alert
from app.models.working_capital_review import WorkingCapitalReview as Review
from app.routers import notifications
from app.services import scheduler
from app.services import working_capital_alerts as worker
from app.services.email import ses_client
from app.services.messaging import outbox
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_file_clients import _file

START = datetime(2026, 12, 24, 18, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "working_capital_alerts")


@pytest.fixture
async def desk(template, tmp_path, monkeypatch):
    async with sqlite_session(template, tmp_path) as db:
        event.listen(
            db.bind.sync_engine, "connect",
            lambda conn, _: conn.create_function("pg_advisory_xact_lock", 1, lambda key: 0),
        )
        primary = User(role=Role.SUPER_ADMIN, email="admin@example.test", clerk_id="primary")
        db.add_all([
            primary,
            User(role=Role.SUPER_ADMIN, email="other@example.test", clerk_id="other"),
            User(role=Role.LOAN_EXEC, email="loan@example.test", clerk_id="underwriter"),
            User(role=Role.CLIENT, email="client@example.test", clerk_id="client"),
        ])
        await db.commit()
        cfg = Settings(
            _env_file=None, app_env="production", frontend_app_url="https://desk.example.test",
            primary_super_admin_email=primary.email, primary_super_admin_emails="other@example.test",
            ses_from_address="desk@example.test", ses_configuration_set="fixture",
            provider_secrets_kms_key_id="", working_capital_daily_reminders_enabled=True,
        )
        ctx = SimpleNamespace(
            db=db, primary=primary, settings=cfg, now=START, provider=Mock(), transport=Mock(),
        )
        ctx.provider.send_email.side_effect = lambda **kw: {"MessageId": uuid4().hex}
        ctx.transport.return_value = ctx.provider
        monkeypatch.setattr(boto3, "client", ctx.transport)
        monkeypatch.setattr(worker, "SessionLocal", async_sessionmaker(db.bind, expire_on_commit=False))
        monkeypatch.setattr(worker, "_now", lambda: ctx.now)
        for module in (worker, worker.connection_activity, ses_client):
            monkeypatch.setattr(module, "get_settings", lambda: cfg)
        monkeypatch.setattr(outbox, "_encrypt_body", lambda body: ("ciphertext" if body else None, "fernet"))
        monkeypatch.setattr(worker.notifications, "fire_and_forget_push", lambda *a, **kw: pytest.fail("push"))
        monkeypatch.setattr(worker.notifications, "_send_notification_email", lambda *a, **kw: pytest.fail("duplicate"))
        yield ctx


async def _application(desk, *, business="Sample Supply", age=timedelta(), web=True, receipt=True):
    intake, bucket, profile = await _file(desk.db, business=business)
    row = Review(
        id=uuid4(), profile_id=profile.id, request_hash="a" * 64, created_at=desk.now - age,
        consent={"disclosure": "working-capital-contact-v1"} if web else {},
        applicant_data={"business_name": business, "phone": "5551234567", "email": "private@example.test",
                        "annual_revenue": 329134, "full_name": "Sensitive Name"},
        screening={}, initial_screening={}, status="received",
    )
    desk.db.add(row)
    alert_id = worker.queue_receipt(desk.db, row) if receipt else None
    await desk.db.commit()
    return SimpleNamespace(intake=intake, bucket=bucket, profile=profile, review=row, alert_id=alert_id)


async def _rows(model):
    async with worker.SessionLocal() as db:
        return list(await db.scalars(select(model)))


async def _one(identifier):
    async with worker.SessionLocal() as db:
        return await db.get(Alert, identifier)


async def test_personal_subscription_defers_to_pipeline_for_primary_only(desk, monkeypatch):
    from app.models.lead_alerts import LeadAlertDelivery, LeadAlertPreference
    from app.services import lead_alerts

    monkeypatch.setattr(lead_alerts, "SessionLocal", worker.SessionLocal)
    other = await desk.db.scalar(select(User).where(User.email == "other@example.test"))
    for recipient in (desk.primary, other):
        desk.db.add(LeadAlertPreference(
            user_id=recipient.id, channel="both", new_leads=True, leads_since=START - timedelta(days=1),
        ))
    working = await _application(desk)
    working.intake.created_at = START
    playbook = await _playbook(desk)
    await desk.db.commit()
    for _ in range(2):
        await lead_alerts.queue_lead_alerts(now=START + timedelta(minutes=2))
    deliveries = await _rows(LeadAlertDelivery)
    for intake_id in (working.intake.id, playbook.intake.id):
        mine, = [d for d in deliveries if d.user_id == desk.primary.id and d.source_id == intake_id]
        theirs, = [d for d in deliveries if d.user_id == other.id and d.source_id == intake_id]
        assert mine.email_state == "off" and not mine.notification_id
        assert theirs.email_state == "pending" and theirs.notification_id
    await scheduler.job_working_capital_alerts()
    assert desk.provider.send_email.call_count == 2
    assert len([n for n in await _rows(Notification) if n.recipient_user_id == desk.primary.id]) == 2


async def test_immediate_kick_races_scheduler_and_keeps_one_private_bell(desk):
    item = await _application(desk)
    await asyncio.gather(worker.deliver_receipt(item.alert_id), scheduler.job_working_capital_alerts())
    await worker.deliver_receipt(item.alert_id)
    desk.provider.send_email.assert_called_once()
    call = desk.provider.send_email.call_args.kwargs
    assert call["Destination"] == {"ToAddresses": ["admin@example.test"]}
    assert "New working capital application" in call["Message"]["Subject"]["Data"]
    assert desk.transport.call_args.kwargs["config"].retries["max_attempts"] == 0
    (notice,) = await _rows(Notification)
    assert notice.deep_link == f"/pipeline?review={item.review.id}"
    body = call["Message"]["Body"]["Text"]["Data"]
    assert "Sample Supply" in body and "https://desk.example.test" + notice.deep_link in body
    html = call["Message"]["Body"]["Html"]["Data"]
    assert "Sample Supply" in html and "Review application" in html
    assert f'href="https://desk.example.test{notice.deep_link}"' in html and "wa.me" not in html
    assert notice.recipient_user_id == desk.primary.id and notice.emailed_at and not notice.pushed_at
    assert all(word not in body + html + notice.body for word in ("private@", "Sensitive", "5551234567", "329134"))
    (record,) = await _rows(MessageSend)
    assert record.status == "sent" and record.context == "working_capital_alert"
    assert record.body_text_enc == record.body_html_enc == "ciphertext" and record.request_id == item.alert_id.hex
    assert not any([record.actor_user_id, record.owner_user_id, record.profile_id, record.intake_id])
    alert = await _one(item.alert_id)
    assert alert.email_state == "sent" and alert.email_attempts == 1 and alert.notified_at
    desk.primary.role = Role.LOAN_EXEC
    await desk.db.commit()
    assert not (await notifications.list_notifications(desk.primary, desk.db, "all", 20, 0, None)).items


async def test_daily_summary_excludes_today_and_stops_after_review_or_closure(desk):
    a = await _application(desk, age=timedelta(days=10))
    b = await _application(desk)
    await _application(desk, age=timedelta(days=10), web=False, receipt=False)
    await scheduler.job_working_capital_alerts()
    assert desk.provider.send_email.call_count == 2
    assert any("Outstanding working capital" in n.title for n in await _rows(Notification))
    desk.now = datetime(2026, 12, 25, 13, 59, tzinfo=UTC)  # 8:59 Eastern
    await scheduler.job_working_capital_alerts()
    assert desk.provider.send_email.call_count == 2
    desk.now += timedelta(minutes=1)
    await asyncio.gather(scheduler.job_working_capital_alerts(), scheduler.job_working_capital_alerts())
    assert desk.provider.send_email.call_count == 3
    last = desk.provider.send_email.call_args.kwargs["Message"]
    assert "2 working capital applications" in last["Subject"]["Data"]
    assert "https://desk.example.test/pipeline?attention=pending" in last["Body"]["Text"]["Data"]
    a.review.status = "needs_information"
    await desk.db.commit()
    desk.now += timedelta(days=1)
    await scheduler.job_working_capital_alerts()
    assert desk.provider.send_email.call_count == 4
    assert "1 working capital application" in desk.provider.send_email.call_args.kwargs["Message"]["Subject"]["Data"]
    b.intake.archived_at = desk.now
    await desk.db.commit()
    desk.now += timedelta(days=1)
    await scheduler.job_working_capital_alerts()
    assert desk.provider.send_email.call_count == 4 and len(await _rows(Notification)) == 4


async def test_no_nonproduction_send_or_forbidden_recipients(desk):
    item = await _application(desk)
    desk.settings.app_env = "test"
    await worker.deliver_receipt(item.alert_id)
    await scheduler.job_working_capital_alerts()
    assert (await _one(item.alert_id)).email_state == "pending"
    desk.settings.app_env = "production"
    desk.settings.primary_super_admin_email = "loan@example.test"
    await scheduler.job_working_capital_alerts()
    assert (await _one(item.alert_id)).email_state == "retry"
    desk.settings.primary_super_admin_email = desk.primary.email
    desk.primary.account_status = "suspended"
    await desk.db.commit()
    desk.now += timedelta(minutes=10)
    await scheduler.job_working_capital_alerts()
    assert not await _rows(Notification) and not await _rows(MessageSend)
    desk.provider.send_email.assert_not_called()


async def test_exclude_staff_opened_closed_suspended_and_archived_files(desk):
    await _application(desk, web=False)
    (await _application(desk)).intake.outcome_status = "denied"
    (await _application(desk)).intake.outcome_status = "disqualified"
    (await _application(desk)).bucket.archived_at = desk.now
    (await _application(desk)).profile.underwriting_status = "withdrawn"
    (await _application(desk)).profile.underwriting_status = "closed_lost"
    (await _application(desk)).intake.status = "suspended"
    (await _application(desk)).review.status = "ready_for_underwriting"
    await desk.db.commit()
    await scheduler.job_working_capital_alerts()
    desk.now += timedelta(days=1)
    await scheduler.job_working_capital_alerts()
    assert {a.email_state for a in await _rows(Alert)} == {"skipped"}
    assert not await _rows(Notification) and not await _rows(MessageSend)
    desk.provider.send_email.assert_not_called()


async def test_completed_intake_waiting_for_staff_is_still_actionable(desk):
    (await _application(desk)).intake.status = "completed"
    await desk.db.commit()
    await scheduler.job_working_capital_alerts()
    desk.provider.send_email.assert_called_once()


async def test_rejected_email_retried_without_another_bell_and_reminders_can_be_disabled(desk):
    item = await _application(desk, business="test\r\nhttps://unsafe.example.test")
    desk.settings.working_capital_daily_reminders_enabled = False
    desk.provider.send_email.side_effect = [
        ClientError({"Error": {"Code": "Throttling", "Message": "private-fragment"}}, "SendEmail"),
        {"MessageId": "synthetic-retry"},
    ]
    await worker.deliver_receipt(item.alert_id)
    await scheduler.job_working_capital_alerts()
    assert (await _one(item.alert_id)).email_state == "retry"
    desk.now += timedelta(minutes=1)
    await scheduler.job_working_capital_alerts()
    desk.now += timedelta(days=1)
    await scheduler.job_working_capital_alerts()
    assert (await _one(item.alert_id)).email_state == "sent"
    assert desk.provider.send_email.call_count == 2
    (notice,) = await _rows(Notification)
    assert "unsafe" not in notice.title + notice.body + str(desk.provider.send_email.call_args)
    assert {r.status for r in await _rows(MessageSend)} == {"failed", "sent"}


async def test_stale_and_uncertain_handoffs_are_not_replayed(desk, monkeypatch):
    first = await _application(desk)
    desk.provider.send_email.side_effect = TimeoutError("ambiguous")
    await worker.deliver_receipt(first.alert_id)
    assert (await _one(first.alert_id)).email_state == "uncertain"
    second = await _application(desk)
    desk.provider.send_email.side_effect = None
    desk.provider.send_email.return_value = {"MessageId": "synthetic"}
    async def fail_commit(*args):
        raise RuntimeError("post-SES transaction failed")
    monkeypatch.setattr(worker, "_finish", fail_commit)
    await worker.deliver_receipt(second.alert_id)
    assert (await _one(second.alert_id)).email_state == "sending"
    desk.now += timedelta(hours=1)
    await scheduler.job_working_capital_alerts()
    await scheduler.job_working_capital_alerts()
    assert (await _one(second.alert_id)).email_state == "uncertain"
    assert {r.status for r in await _rows(MessageSend)} == {"uncertain"}
    assert desk.provider.send_email.call_count == 2


async def test_delivery_then_bounce_and_late_delivery_do_not_reopen_suppressed_feedback(desk):
    item = await _application(desk)
    await worker.deliver_receipt(item.alert_id)
    (record,) = await _rows(MessageSend)
    for feedback, state in [("Delivery", "delivered"), ("Bounce", "failed"), ("Delivery", "failed")]:
        assert await outbox.mark_delivery(
            desk.db, provider_message_id=record.provider_message_id, event=feedback, detail="Permanent/private",
        )
        await desk.db.commit()
        assert (await _one(item.alert_id)).email_state == state
    other = await _application(desk)
    await worker.deliver_receipt(other.alert_id)
    assert (await _one(other.alert_id)).email_error == "address_suppressed"
    (hold,) = await _rows(EmailSuppression)
    assert hold.active and "private" not in str(hold.details)
    assert len(await _rows(Notification)) == 2
    desk.provider.send_email.assert_called_once()


async def _playbook(desk, *, address="public_form", age=timedelta()):
    intake, bucket, profile = await _file(
        desk.db, business="Example Orchard", source_kind=address, referral_source="capital_blueprint",
        intake_state={"experience_mode": "blueprint", "blueprint": {"token_nonce": "private-key"}},
        underwriting_status="screening", outcome_status="screening", created_at=desk.now - age,
    )
    identifier = await worker.queue_playbook(desk.db, intake.id)
    await desk.db.commit()
    return SimpleNamespace(intake=intake, bucket=bucket, profile=profile, alert_id=identifier)


async def test_playbook_signup_and_first_completion_each_deliver_once_with_mixed_digest(desk):
    lead = await _playbook(desk)
    await worker.deliver_receipt(lead.alert_id)
    assert await worker.queue_playbook(desk.db, lead.intake.id) is None
    assert "New Funding Playbook signup" in desk.provider.send_email.call_args.kwargs["Message"]["Subject"]["Data"]
    signup = await desk.db.get(Alert, lead.alert_id)
    signup.acknowledged_at = desk.now
    signup.acknowledged_by_user_id = desk.primary.id
    await desk.db.commit()
    desk.now += timedelta(days=1)
    await scheduler.job_working_capital_alerts()
    desk.provider.send_email.assert_called_once()
    complete = await worker.queue_playbook(desk.db, lead.intake.id, completed=True)
    await desk.db.commit()
    assert await worker.queue_playbook(desk.db, lead.intake.id, completed=True) is None
    await desk.db.commit()
    await worker.deliver_receipt(complete)
    message = desk.provider.send_email.call_args.kwargs["Message"]
    assert "Funding Playbook completed" in message["Subject"]["Data"]
    assert f"https://desk.example.test/pipeline?playbook={lead.intake.id}" in message["Body"]["Text"]["Data"]
    html = message["Body"]["Html"]["Data"]
    assert f'href="https://desk.example.test/pipeline?playbook={lead.intake.id}"' in html
    assert "Review Playbook lead" in html and "Funding Playbook completed" in html
    assert "private-key" not in str(message)
    assert desk.provider.send_email.call_count == 2
    assert {r.deep_link for r in await _rows(Notification)} == {f"/pipeline?playbook={lead.intake.id}"}
    await _application(desk)
    await scheduler.job_working_capital_alerts()
    desk.now += timedelta(days=1)
    await scheduler.job_working_capital_alerts()
    assert desk.provider.send_email.call_count == 4
    digest = desk.provider.send_email.call_args.kwargs["Message"]
    assert "1 working capital application and 1 Funding Playbook lead" in digest["Subject"]["Data"]
    assert "/pipeline?attention=pending" in digest["Body"]["Text"]["Data"]
    summary = digest["Body"]["Html"]["Data"]
    assert "2 files need your review" in summary and "/pipeline?attention=pending" in summary
    assert "Working capital applications" in summary and "Funding Playbook leads" in summary


async def test_playbook_completion_supersedes_signup_and_stops_after_acknowledgment(desk):
    lead = await _playbook(desk)
    completed = await worker.queue_playbook(desk.db, lead.intake.id, completed=True)
    await desk.db.commit()
    await scheduler.job_working_capital_alerts()
    assert (await _one(lead.alert_id)).email_error == "superseded"
    assert (await _one(completed)).email_state == "sent"
    desk.provider.send_email.assert_called_once()
    desk.now += timedelta(days=1)
    await scheduler.job_working_capital_alerts()
    assert "1 Funding Playbook lead" in desk.provider.send_email.call_args.kwargs["Message"]["Subject"]["Data"]
    row = await desk.db.get(Alert, completed)
    row.acknowledged_at = desk.now
    await desk.db.commit()
    desk.now += timedelta(days=1)
    await scheduler.job_working_capital_alerts()
    assert desk.provider.send_email.call_count == 2


async def test_converted_and_internal_playbooks_are_excluded(desk):
    await _playbook(desk, address="internal_user")
    converted = await _playbook(desk)
    converted.intake.intake_state = {"experience_mode": "application"}
    archived = await _playbook(desk)
    archived.intake.archived_at = desk.now
    denied = await _playbook(desk)
    denied.intake.outcome_status = "denied"
    await desk.db.commit()
    await scheduler.job_working_capital_alerts()
    desk.now += timedelta(days=1)
    await scheduler.job_working_capital_alerts()
    desk.provider.send_email.assert_not_called()
    assert not await _rows(Notification)


async def test_alert_does_not_survive_a_rolled_back_public_submission(desk):
    desk.settings.working_capital_daily_reminders_enabled = False
    lead = await _playbook(desk)
    completion = await worker.queue_playbook(desk.db, lead.intake.id, completed=True)
    await desk.db.rollback()
    assert not await _one(completion)
    assert (await _one(lead.alert_id)).email_state == "pending"
    await scheduler.job_working_capital_alerts()
    desk.provider.send_email.assert_called_once()
    assert "signup" in desk.provider.send_email.call_args.kwargs["Message"]["Subject"]["Data"]


async def test_rechecks_pending_files_before_retrying_a_digest(desk):
    lead = await _playbook(desk)
    await worker.deliver_receipt(lead.alert_id)
    desk.now += timedelta(days=1)
    desk.provider.send_email.side_effect = ClientError({"Error": {"Code": "Throttling"}}, "SendEmail")
    await scheduler.job_working_capital_alerts()
    alert = await desk.db.get(Alert, lead.alert_id)
    alert.acknowledged_at = desk.now
    await desk.db.commit()
    desk.now += timedelta(minutes=1)
    await scheduler.job_working_capital_alerts()
    assert desk.provider.send_email.call_count == 2
    (summary,) = [a for a in await _rows(Alert) if a.kind == "reminder"]
    assert summary.email_state == "skipped"


async def test_invalid_dashboard_origin_keeps_private_bell_and_holds_email(desk):
    item = await _application(desk)
    desk.settings.frontend_app_url = "https://[bad"
    await worker.deliver_receipt(item.alert_id)
    assert (await _one(item.alert_id)).email_error == "dashboard_unavailable"
    desk.provider.send_email.assert_not_called()
    (bell,) = await _rows(Notification)
    assert bell.deep_link == f"/pipeline?review={item.review.id}"
    desk.settings.frontend_app_url = "https://desk.example.test"
    desk.now += timedelta(minutes=1)
    await scheduler.job_working_capital_alerts()
    assert len(await _rows(Notification)) == 1
    desk.provider.send_email.assert_called_once()


async def test_pending_rows_exist_only_in_the_authorized_reminder_body(desk, monkeypatch):
    desk.settings.frontend_app_url = "https://app.qualifiedcommercial.com"
    item = await _application(desk, business="Cedar Bakery", receipt=False)
    item.review.applicant_data = {**item.review.applicant_data, "full_name": "Sam Rivera"}
    lead = await _playbook(desk, age=timedelta(hours=1))
    lead.intake.intake_state = {
        **lead.intake.intake_state,
        "signup_attribution": {"page": "/es/funding-playbook"},
    }
    await desk.db.commit()
    await worker.deliver_receipt(lead.alert_id)
    desk.provider.send_email.reset_mock()
    encrypt = Mock(wraps=outbox._encrypt_body)
    monkeypatch.setattr(outbox, "_encrypt_body", encrypt)
    desk.now += timedelta(days=1)
    await _application(desk, business="Today Only", receipt=False)
    await scheduler.job_working_capital_alerts()
    await scheduler.job_working_capital_alerts()

    desk.provider.send_email.assert_called_once()
    call = desk.provider.send_email.call_args.kwargs
    assert call["Destination"] == {"ToAddresses": [desk.primary.email]}
    message = call["Message"]
    html = message["Body"]["Html"]["Data"]
    text = message["Body"]["Text"]["Data"]
    assert "1 working capital application and 1 Funding Playbook lead" in message["Subject"]["Data"]
    private = ("Cedar Bakery", "Sam Rivera", "Example Orchard", "Dana Ruiz", str(item.review.id), str(lead.intake.id))
    for body in (html, text):
        assert all(value in body for value in private)
        assert "1:00 PM ET" in body and "12:00 PM ET" in body
        assert "https://qualifiedcommercial.com/es/funding-playbook" in body
        assert "https://app.qualifiedcommercial.com/pipeline?attention=pending" in body
        assert all(value not in body for value in (
            "Today Only", "private@", "private-key", "5551234567", "329134", "dana@",
        ))
    assert f'ses:no-track href="https://app.qualifiedcommercial.com/pipeline?review={item.review.id}"' in html
    assert f'ses:no-track href="https://app.qualifiedcommercial.com/pipeline?playbook={lead.intake.id}"' in html
    (notice,) = [n for n in await _rows(Notification) if n.event_type == "working_capital_reminder"]
    assert notice.recipient_user_id == desk.primary.id and notice.emailed_at and not notice.pushed_at
    assert encrypt.call_count == 2
    aggregate = [
        notice.title, notice.body, notice.deep_link, message["Subject"]["Data"], html.split("</h1>")[0],
        *[c.args[0] for c in encrypt.call_args_list],
    ]
    assert all(value not in part for value in private for part in aggregate)


@pytest.mark.parametrize("change", [
    "disabled", "next_day", "suspended", "role", "pending_clerk", "address",
    "primary", "suppression", "origin", "closed",
])
async def test_pending_reminder_rechecks_after_the_claim(desk, change):
    desk.settings.frontend_app_url = "https://app.qualifiedcommercial.com"
    item = await _application(desk, business="Private Bakery", age=timedelta(days=1), receipt=False)
    identifier = uuid4()
    desk.db.add(Alert(id=identifier, kind="reminder", reminder_date=desk.now.date(), created_at=desk.now))
    await desk.db.commit()
    async with worker.SessionLocal.begin() as db:
        attempt = await worker._claim(db, identifier, desk.now)
    assert attempt and "Private Bakery" not in attempt.draft.body_text

    if change == "disabled":
        desk.settings.working_capital_daily_reminders_enabled = False
    elif change == "next_day":
        desk.now += timedelta(days=1)
    elif change == "suspended":
        desk.primary.account_status = "suspended"
    elif change == "role":
        desk.primary.role = Role.LOAN_EXEC
    elif change == "pending_clerk":
        desk.primary.clerk_id = " Pending:invite "
    elif change == "address":
        desk.primary.email = desk.settings.primary_super_admin_email = "new@example.test"
    elif change == "primary":
        desk.settings.primary_super_admin_email = "other@example.test"
    elif change == "suppression":
        desk.db.add(EmailSuppression(
            email_normalized=desk.primary.email, active=True, reason="administrative", source="synthetic",
        ))
    elif change == "origin":
        desk.settings.frontend_app_url = "https://elsewhere.example.test"
    elif change == "closed":
        item.review.status = "needs_information"
    await desk.db.commit()
    async with worker.SessionLocal.begin() as db:
        await worker._handoff_reminder(db, attempt)
    assert (await _one(identifier)).email_state == "skipped"
    (ledger,) = await _rows(MessageSend)
    assert ledger.status == "blocked"
    desk.provider.send_email.assert_not_called()


async def test_untrusted_dashboard_origin_gets_aggregate_only(desk):
    desk.settings.frontend_app_url = "https://app.qualifiedcommercial.com.example.test"
    item = await _application(desk, business="Cedar Bakery", age=timedelta(days=1), receipt=False)
    await scheduler.job_working_capital_alerts()
    desk.provider.send_email.assert_called_once()
    payload = desk.provider.send_email.call_args.kwargs["Message"]
    assert "1 working capital application" in payload["Subject"]["Data"]
    assert "Cedar Bakery" not in str(payload) and str(item.review.id) not in str(payload)


async def test_pending_detail_error_preserves_aggregate_reminder(desk, monkeypatch, caplog):
    from app.services import lead_digest

    desk.settings.frontend_app_url = "https://app.qualifiedcommercial.com"
    await _application(desk, business="Cedar Bakery", age=timedelta(days=1), receipt=False)

    owners = []

    async def unavailable(*args, owner_id):
        owners.append(owner_id)
        raise ValueError("Cedar Bakery")

    monkeypatch.setattr(lead_digest, "pending_rows", unavailable)
    await scheduler.job_working_capital_alerts()
    assert owners == [desk.primary.id]
    desk.provider.send_email.assert_called_once()
    payload = desk.provider.send_email.call_args.kwargs["Message"]
    assert "1 working capital application" in payload["Subject"]["Data"]
    assert "Pipeline reminder details unavailable" in caplog.text
    assert "Cedar Bakery" not in str(payload) + caplog.text
