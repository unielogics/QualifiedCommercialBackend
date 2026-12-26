"""QC-only opt-in, delivery boundaries and authenticated notification reads."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.activity import Activity
from app.models.lead_alerts import LeadAlertDelivery as Delivery
from app.models.lead_alerts import LeadAlertPreference as Preference
from app.models.notification import Notification
from app.models.user import User
from app.routers.notifications import router
from app.schemas.lead_alerts import LeadAlertUpdate
from app.services import lead_alert_mail
from app.services import lead_alerts as alerts
from app.tests.test_file_overview import add_file
from app.tests.test_file_overview import db as db
from app.tests.test_file_overview import template_database as template_database

DUE = datetime(2026, 12, 3, 23, tzinfo=UTC)
START = DUE - timedelta(hours=10)
PATH = "/notifications/lead-preferences"
BOTH = dict(channel="both", report_hour=18, new_leads=True, daily_report=True)


@pytest.fixture
async def admin(db, monkeypatch):
    user = User(email="alert@example.test", clerk_id="fixture", role=Role.SUPER_ADMIN)
    db.add(user)
    await db.commit()
    monkeypatch.setattr(alerts, "SessionLocal", async_sessionmaker(db.bind, expire_on_commit=False))
    monkeypatch.setattr(alerts.ses_client, "ses_configured", lambda: True)

    def forbidden(*a, **kw):
        pytest.fail("direct provider contact")

    monkeypatch.setattr(alerts.ses_client, "send_email", forbidden)
    monkeypatch.setattr(alerts.notifications, "fire_and_forget_push", forbidden)
    monkeypatch.setattr(alerts.notifications, "_send_notification_email", forbidden)
    return user


def api(db, user):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def subscribe(db, admin, now=START, **changes):
    result = await alerts.preferences(db, admin, LeadAlertUpdate(**(BOTH | changes)), now=now)
    await db.commit()
    return result


async def new_file(db, when=START, **changes):
    row, _, _ = await add_file(db, **changes)
    row.created_at = when
    await db.commit()
    return row


async def all_rows(model):
    async with alerts.SessionLocal() as db:
        return list(await db.scalars(select(model).order_by(model.created_at)))


async def test_personal_settings_exact_body_and_no_recipient_override(db, admin):
    async with api(db, admin) as client:
        initial = await client.get(PATH)
        assert (
            initial.status_code == 200 and initial.headers["cache-control"] == "private, no-store"
        )
        assert initial.json() == dict(
            new_leads=False,
            daily_report=False,
            channel="both",
            report_hour=18,
            destination=admin.email,
            email_configured=True,
            email_status="off",
            last_report_at=None,
            last_alert_at=None,
        )
        assert await db.get(Preference, admin.id) is None
        for invalid in (
            {"destination": "other@example.test"},
            {"channel": "sms"},
            {"report_hour": 19},
            {"daily_report": "true"},
        ):
            assert (await client.put(PATH, json=BOTH | invalid)).status_code == 422
        saved = await client.put(PATH, json=BOTH)
        assert saved.status_code == 200 and saved.json()["email_status"] == "ready"
        assert (await client.get(PATH)).json() == saved.json()
        assert (await client.put(PATH, json=BOTH)).json() == saved.json()
        assert not list(await db.scalars(select(Delivery)))
    other = User(email="other@example.test", role=Role.SUPER_ADMIN, clerk_id="other")
    db.add(other)
    await db.commit()
    assert not (await alerts.preferences(db, other)).daily_report


@pytest.mark.parametrize(
    "changed",
    [
        {"role": Role.CLIENT},
        {"role": Role.LOAN_EXEC},
        {"role": Role.DEALER_PARTNER},
        {"clerk_id": None},
        {"clerk_id": "pending:abc"},
        {"account_status": "suspended"},
        {"deleted_at": START},
    ],
)
async def test_staff_only_revocation_hides_historical_bell(db, admin, changed):
    await subscribe(db, admin)
    await new_file(db)
    await alerts.queue_lead_alerts(now=START + timedelta(minutes=1))
    assert len(await all_rows(Notification)) == 1
    for key, value in changed.items():
        setattr(admin, key, value)
    await db.commit()
    async with api(db, admin) as client:
        assert (await client.get(PATH)).status_code == 403
        assert (await client.put(PATH, json=BOTH)).status_code == 403
        assert (await client.get("/notifications")).json()["items"] == []
    await db.commit()
    await alerts.queue_lead_alerts(now=DUE)
    assert len(await all_rows(Notification)) == 1


@pytest.mark.parametrize(
    ("campaign", "creative", "pmax", "search"),
    [("ultraflex_pmax", "asset_en", 1, 0), ("ultraflex_search", "core_en", 0, 1)],
)
async def test_repeat_poll_closed_day_files_contact_and_bell_link(db, admin, campaign, creative, pmax, search):
    await new_file(db, START - timedelta(minutes=1))
    await subscribe(db, admin)
    first = await new_file(db, intake_state={"blueprint": {}, "secret": "do not send"})
    second = await new_file(
        db, DUE - timedelta(seconds=1), intake_state={
            "experience_mode": "ultraflex_staged",
            "signup_attribution": {
                "utm_source": "google", "utm_medium": "cpc", "utm_campaign": campaign, "utm_content": creative,
            },
        }
    )
    db.add(
        Activity(
            client_id=uuid4(),
            kind="resource.lead_received",
            summary="do not send",
            occurred_at=START,
        )
    )
    await db.commit()
    await alerts.queue_lead_alerts(now=DUE - timedelta(seconds=30))
    assert len(await all_rows(Delivery)) == 2
    await subscribe(db, admin, now=DUE - timedelta(seconds=2))
    await alerts.queue_lead_alerts(now=DUE)
    await alerts.queue_lead_alerts(now=DUE + timedelta(minutes=2))
    queued = await all_rows(Delivery)
    assert len(queued) == 4 and all(
        row.email_state == "pending" and row.notification_id for row in queued
    )
    (daily,) = [row for row in queued if row.kind == "daily"]
    assert "New files 3" in daily.body and "Contact requests without files 1" in daily.body
    assert "1 Playbook" in daily.body and "1 UltraFlex" in daily.body
    assert f"New UltraFlex files tagged Google Performance Max · {pmax}" in daily.body
    assert f"New UltraFlex files tagged Google Search · {search}" in daily.body
    assert "Dec 2, 6 PM" in daily.body and "Dec 3, 6 PM ET" in daily.body
    html = lead_alert_mail._daily_summary(daily.body, "https://desk.example.test" + daily.deep_link)
    assert "Dec 2, 6 PM" in html and "Dec 3, 6 PM ET" in html
    assert ">3</div>New files" in html
    assert html.index("View lead activity") < html.index("UltraFlex campaigns")
    assert "Google Search" in html and "Google Performance Max" in html
    assert "Contact requests without files" in html and "Confirmed funding" in html
    assert "do not send" not in html
    async with api(db, admin) as client:
        response = await client.get("/notifications?group=general")
        assert response.status_code == 200 and response.json()["unread_count"] == 4
        assert (
            "do not send" not in response.text
            and "Synthetic business" not in response.text
            and "@" not in response.text
        )
        items = response.json()["items"]
        assert {f"/files/{first.id}", f"/files/{second.id}", "/admin/ai-underwriter-leads"} <= {
            item["deep_link"] for item in items
        }
        assert (await client.post("/notifications/" + items[0]["id"] + "/read")).status_code == 200
        assert (await client.get("/notifications")).json()["unread_count"] == 3
        latest = (await client.get(PATH)).json()
        assert (
            latest["email_status"] == "pending"
            and latest["last_report_at"]
            and latest["last_alert_at"]
        )
    await db.commit()
    await alerts.queue_lead_alerts(now=DUE + timedelta(days=1))
    totals = await all_rows(Delivery)
    assert len(totals) == 5 and "New files 0" in totals[-1].body


async def test_stale_start_claim_uses_separate_receipt_and_waits_for_absent_start(db, admin):
    await subscribe(db, admin)
    for recipient in (admin.id, uuid4()):
        await new_file(
            db,
            source_detail="Dealer intake form",
            intake_state={
                "notification_delivery_audit": {"intake_started": {"status": "dispatching"}},
                "super_admin_intake_started_email": {
                    "deliveries": [
                        {
                            "user_id": str(recipient),
                            "email_enabled": True,
                            "in_app_notification_id": str(uuid4()),
                        }
                    ]
                },
            },
        )
    await new_file(
        db,
        source_detail="Equipment Financing intake form",
        intake_state={"notification_delivery_audit": {"file_uploaded": {"status": "completed"}}},
    )
    await alerts.queue_lead_alerts(now=START + timedelta(minutes=1))
    rows = await all_rows(Delivery)
    assert sorted((d.email_state, bool(d.notification_id)) for d in rows) == [
        ("off", False),
        ("pending", True),
    ]
    assert len(await all_rows(Notification)) == 1


async def test_respects_legacy_channel_ownership(db, admin):
    await subscribe(db, admin)
    record = {
        "status": "completed",
        "deliveries": [{"user_id": str(admin.id), "email_enabled": True, "email_ok": True}],
    }
    await new_file(db, intake_state={"notification_delivery_audit": {"intake_started": record}})
    await new_file(
        db,
        intake_state={"notification_delivery_audit": {"intake_started": {"status": "dispatching"}}},
    )
    await alerts.queue_lead_alerts(now=START + timedelta(minutes=1))
    (row,) = await all_rows(Delivery)
    assert row.email_state == "off" and row.notification_id
    await alerts.queue_lead_alerts(now=START + timedelta(minutes=11))
    assert len(await all_rows(Delivery)) == 2
    assert all(d.email_state == "off" for d in await all_rows(Delivery))


async def test_no_backfill_after_toggle_no_spam_and_scoped_channels(db, admin):
    await subscribe(db, admin, channel="email")
    await new_file(db)
    await alerts.queue_lead_alerts(now=START + timedelta(minutes=1))
    assert not await all_rows(Notification)
    await subscribe(db, admin, now=START + timedelta(minutes=2), new_leads=False)
    assert (await all_rows(Delivery))[0].email_state == "skipped"
    await new_file(db, START + timedelta(minutes=3))
    await subscribe(db, admin, now=START + timedelta(minutes=4), channel="bell")
    await new_file(db, START + timedelta(minutes=5))
    await alerts.queue_lead_alerts(now=START + timedelta(minutes=7))
    assert len(await all_rows(Delivery)) == 2 and len(await all_rows(Notification)) == 1
    assert (await all_rows(Delivery))[-1].email_state == "off"


@pytest.mark.parametrize(
    "day,hours", [(date(2026, 3, 8), 23), (date(2026, 11, 1), 25), (date(2026, 12, 3), 24)]
)
def test_report_window_dst(day, hours):
    due, start, end = alerts.report_window(day, 18)
    assert due == end and end - start == timedelta(hours=hours)
    assert alerts.report_window(day - timedelta(days=1), 18)[2] == start
    morning, start, end = alerts.report_window(day + timedelta(days=1), 8)
    assert end - start == timedelta(hours=hours)
    assert morning.astimezone(alerts.ET).hour == 8 and end.astimezone(alerts.ET).hour == 0


def test_schedule_is_bounded(monkeypatch):
    from app.services import scheduler

    fake = Mock(running=False)
    fake.get_jobs.return_value = []
    monkeypatch.setattr(scheduler, "scheduler", fake)
    scheduler.start_scheduler()
    jobs = {call.kwargs["id"]: call.kwargs for call in fake.add_job.call_args_list}
    assert jobs["lead_activity"]["seconds"] == 60 and jobs["lead_activity_mail"]["seconds"] == 15
    assert all(
        jobs[key]["max_instances"] == 1 and jobs[key]["coalesce"]
        for key in ("lead_activity", "lead_activity_mail")
    )
