"""Actual personal digest producer through SES with synthetic records and a stub transport."""

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.dealer_os.models import DealerRepInboxMessage, DealerRepInboxThread
from app.models.concierge import ResponseLead
from app.models.lead_alerts import LeadAlertDelivery
from app.models.ultraflex_draft import UltraFlexDraft
from app.services import lead_alert_mail as worker
from app.services import lead_alerts, lead_digest
from app.tests import test_lead_alert_mail as fixtures
from app.tests.test_file_clients import _file
from app.tests.test_lead_activity_counts import log

desk, template, NOW = fixtures.desk, fixtures.template, fixtures.NOW

ORIGIN = lead_digest.STAFF_ORIGIN
CUTOFF = NOW.replace(hour=23, minute=0)


async def _daily(desk, monkeypatch):
    monkeypatch.setattr(lead_alerts, "SessionLocal", worker.SessionLocal)
    desk.item.email_state = "off"
    desk.prefs.new_leads = False
    desk.settings.frontend_app_url = ORIGIN
    desk.settings.lead_response_enabled = True
    monkeypatch.setattr(lead_digest, "get_settings", lambda: desk.settings)
    desk.now = CUTOFF
    await desk.db.commit()
    await lead_alerts.queue_lead_alerts(now=desk.now)
    return await desk.db.scalar(select(LeadAlertDelivery).where(LeadAlertDelivery.kind == "daily"))


async def _message(desk):
    await worker.drain_lead_alert_mail()
    await worker.drain_lead_alert_mail()
    desk.ses.send_email.assert_called_once()
    call = desk.ses.send_email.call_args.kwargs
    assert call["Destination"] == {"ToAddresses": [desk.owner.email]}
    message = call["Message"]
    assert message["Subject"]["Data"] == "[Qualified Commercial] QC daily activity"
    return (message["Body"]["Html"]["Data"], message["Body"]["Text"]["Data"])


async def test_details_are_authorized_just_in_time_and_use_one_file_with_both_times(
    desk, monkeypatch
):
    file, _, _ = await _file(
        desk.db,
        full_name="Inés García",
        business="Robin & Finch",
        created_at=NOW,
        intake_state={
            "experience_mode": "ultraflex_staged",
            "ultraflex_guide_source": "loan_basics",
            "signup_attribution": {
                "page": "/es/ultraflex?code=NO_DISCLOSURE#apply",
                "utm_source": "google",
                "utm_medium": "cpc",
                "utm_campaign": "ultraflex_search",
                "utm_content": "core_es",
                "ad_metadata": {"ad_id": "123456789"},
                "referrer": "https://example.org/SECRET",
            },
        },
    )
    for name, stamp, archived in [
        ("Archived", NOW, True),
        ("Too Late", CUTOFF, False),
        ("Not Verified", NOW, False),
    ]:
        await _file(
            desk.db,
            business=name,
            created_at=stamp,
            archived=archived,
            intake_state={"experience_mode": "ultraflex_staged"},
        )
    log(
        desk.db,
        "application.submitted.application_room",
        file.id,
        NOW + timedelta(minutes=45),
        target_type="intake",
    )
    desk.db.add(
        UltraFlexDraft(
            intake_id=file.id,
            email="synthetic@example.test",
            phone="5551234567",
            locale="es",
            session_hash=uuid4().hex,
            session_expires_at=CUTOFF,
            expires_at=CUTOFF,
            submitted_at=NOW + timedelta(minutes=20),
            sms_verified_at=NOW,
        )
    )
    row = await _daily(desk, monkeypatch)
    assert "Applications received 1" in row.body
    assert "García" not in row.body
    desk.prefs.report_hour = 7
    desk.now += timedelta(hours=10)
    await desk.db.commit()
    html, text = await _message(desk)
    for content in (html, text):
        assert content.count(f"{ORIGIN}/files/{file.id}") == 1
        assert "Inés García" in content and "UltraFlex · submitted" in content
        assert "8:20 AM ET" in content and "8:40 AM ET" in content
        assert "Google Search" in content and "core_es" in content
        assert "https://qualifiedcommercial.com/es/ultraflex" in content
        assert not any(
            k in content
            for k in (
                "NO_DISCLOSURE",
                "SECRET",
                "123456789",
                "5551234567",
                "Archived",
                "Too Late",
                "Not Verified",
                file.email,
                file.token_hash,
            )
        )
    assert (
        "Robin &amp; Finch" in html
        and 'ses:no-track href="https://app.qualifiedcommercial.com/files/' in html
    )
    assert "García" not in html.split("</h1>")[0]


async def test_unread_is_owner_and_bucket_scoped_and_separate_from_daily_counts(desk, monkeypatch):
    for label in ("Visible", "Other staff", "Other bucket", "Read already"):
        file, _, profile = await _file(desk.db, business=label, created_at=NOW - timedelta(days=5))
        owner = desk.other.id if label == "Other staff" else desk.owner.id
        if label == "Other bucket":
            profile.primary_bucket_id = uuid4()
        thread = DealerRepInboxThread(
            id=uuid4(),
            owner_user_id=owner,
            subject="Secret subject",
            channel="email",
            profile_id=profile.id,
        )
        desk.db.add_all(
            [
                thread,
                DealerRepInboxMessage(
                    thread_id=thread.id,
                    owner_user_id=owner,
                    profile_id=profile.id,
                    created_at=NOW,
                    body="Secret body",
                    direction="inbound",
                    channel="email",
                    read_at=NOW if label == "Read already" else None,
                ),
            ]
        )
    await _daily(desk, monkeypatch)
    for content in await _message(desk):
        assert (
            "No new leads" in content
            and "Visible" in content
            and "Unread file emails · 1" in content
        )
        assert all(
            x not in content for x in ["Other staff", "Other bucket", "Read already", "Secret"]
        )
    assert (
        len(
            list(
                await desk.db.scalars(
                    select(DealerRepInboxMessage).where(DealerRepInboxMessage.read_at.is_(None))
                )
            )
        )
        == 3
    )


async def test_attention_distinguishes_staff_names_and_automation_from_human_contact(
    desk, monkeypatch
):
    desk.owner.name = "Desk Operator"
    for name, email in [
        ("Desk Operator", desk.owner.email),
        ("Desk Operator", "alias@sample.invalidmail"),
        ("Ari Vega", "sample@sample.invalidmail"),
    ]:
        file, _, _ = await _file(
            desk.db,
            full_name=name,
            business="",
            created_at=NOW,
            email=email,
            intake_state={"blueprint": {}},
        )
    desk.db.add(
        ResponseLead(
            intake_id=file.id,
            source="public",
            kind="started",
            started_at=NOW,
            due_at=NOW + timedelta(minutes=2),
            last_event="new",
            last_event_at=NOW,
            assistant_delivered_at=NOW,
        )
    )
    await _daily(desk, monkeypatch)
    for content in await _message(desk):
        assert (
            "1 to review" in content and "1 to verify" in content and "1 internal/test" in content
        )
        assert (
            content.index("RESPONSE OVERDUE")
            < content.index("VERIFY IDENTITY")
            < content.index("INTERNAL / TEST")
        )
        assert "Automated delivery" in content and "No staff contact confirmed" in content


@pytest.mark.parametrize("invalid", [None, "window", "recipient"])
async def test_empty_window_or_changed_recipient(desk, monkeypatch, invalid):
    row = await _daily(desk, monkeypatch)
    if invalid == "window":
        row.event_key = "daily:2025-12-25"
    if invalid == "recipient":
        desk.owner.account_status = "suspended"
    await desk.db.commit()
    if invalid == "recipient":
        await worker.drain_lead_alert_mail()
        desk.ses.send_email.assert_not_called()
    else:
        for content in await _message(desk):
            assert ("No new leads" in content) is (invalid is None)


async def test_first_verification_after_cutoff_shows_once_even_without_new_files(desk, monkeypatch):
    for name, email_stamp in (
        ("Later verification", None),
        ("Already verified", NOW - timedelta(days=2)),
    ):
        file, _, _ = await _file(
            desk.db,
            created_at=NOW - timedelta(days=2),
            business=name,
            intake_state={"experience_mode": "ultraflex_staged"},
        )
        desk.db.add(
            UltraFlexDraft(
                intake_id=file.id,
                email="synthetic@example.test",
                phone="5551234567",
                locale="en",
                session_hash=uuid4().hex,
                session_expires_at=CUTOFF,
                expires_at=CUTOFF,
                sms_verified_at=NOW,
                email_verified_at=email_stamp,
            )
        )
    await _daily(desk, monkeypatch)
    for content in await _message(desk):
        assert "Later verification" in content and "Already verified" not in content
        assert "8:20 AM ET" in content and "contact verified" in content
        assert "No new leads" not in content and "INCOMPLETE" in content


async def test_quiet_day_still_flags_older_pending_work_and_unchecked_channels(desk, monkeypatch):
    from app.services import connection_activity
    from app.tests.test_working_capital_alerts import _application

    desk.settings.primary_super_admin_email = desk.owner.email
    desk.settings.working_capital_daily_reminders_enabled = True
    monkeypatch.setattr(connection_activity, "get_settings", lambda: desk.settings)
    item = await _application(desk, age=timedelta(days=4), receipt=False)
    item.intake.created_at = NOW - timedelta(days=4)
    await _daily(desk, monkeypatch)
    assert await lead_digest.older_pending(db=desk.db, owner_id=desk.other.id, start=NOW) is None
    for body in await _message(desk):
        assert "No new leads" in body and "1 older pending file" in body
        assert "https://app.qualifiedcommercial.com/pipeline?attention=pending" in body
        assert "other inboxes aren’t checked" in body
        assert item.intake.full_name not in body


def test_priority_and_action_links_are_bounded():
    rows = [
        lead_digest.LeadRow(NOW, "File", None, "Sample", f"/files/{uuid4()}") for _ in range(22)
    ]
    rows[-1] = lead_digest.LeadRow(NOW, "File", "Jules Roy", None, rows[-1].path, unread=2)
    for content in lead_digest.render(rows, ORIGIN, 22, now=NOW):
        assert content.count("Open file") == 20
        assert content.index("Jules Roy") < content.index("Sample")
        assert "First 20 shown" in content
    assert lead_digest.render(rows, "https://untrusted.test", 22, now=NOW) == ("", "")


def test_public_paths_and_name_filters():
    for raw in [
        "https://evil.test/ultraflex",
        "//example.org/ultraflex",
        "/academy/private-token",
        "/room/secret",
        "/forms/abc",
        "/programs/arbitrary-token",
        "/es/foreclosure-bailout",
    ]:
        assert lead_digest.public_page(raw) is None
    assert (
        lead_digest.public_page("/es/funding-playbook?private=yes#access") == "/es/funding-playbook"
    )
    for raw in [
        "UltraFlex applicant",
        "mail@example.org",
        "<img src=bad>",
        "555-123-4567",
        "John\nDoe",
    ]:
        assert lead_digest.clean_name(raw, person=True) is None
    assert lead_digest.clean_name("黒田 杏", person=True) == "黒田 杏"
