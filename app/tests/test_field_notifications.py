"""Field Desk keeps the shared recipient ledger but only exposes its personal slice."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.db import get_db
from app.dealer_os.models import (
    DealerBusiness,
    DealerRepAppointment,
    DealerRepInboxMessage,
    DealerRepInboxThread,
)
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.dealer_prospect import DealerProspect
from app.models.email_message import EmailMessage
from app.models.field_desk_handoff import FieldDeskHandoff
from app.models.file_event import FileEvent
from app.models.file_team_member import FileTeamMember
from app.models.notification import Notification
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import communications, notifications
from app.tests.test_field_desk_handoff import ROOT, payload
from app.tests.test_field_desk_handoff import database as database
from app.tests.test_field_desk_handoff import setup as setup

SCOPE = {"scope": "field_desk"}
NOW = datetime(2026, 12, 29, tzinfo=UTC)


@pytest.fixture
async def bell(setup):
    _, db, actor, user, other, _ = setup
    app = FastAPI()
    app.include_router(notifications.router)
    app.include_router(communications.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: actor[0]
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://local.test"
    ) as client:
        yield SimpleNamespace(client=client, db=db, user=user, other=other)


def notice(user, kind, target, event="account_change", **extra):
    return Notification(
        id=uuid4(),
        recipient_user_id=user.id,
        event_type=event,
        title=event,
        body="Synthetic",
        category="messages" if event.endswith("_received") else "system",
        target_type=kind,
        target_id=str(target) if target else None,
        deep_link="/admin/ai-underwriter-leads",
        created_at=NOW,
        **extra,
    )


async def feed(bell, **params):
    response = await bell.client.get(
        "/notifications", params={**SCOPE, "status": "unread", **params}
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("role", [Role.FIELD_REP, Role.LOAN_EXEC, Role.SUPER_ADMIN, Role.BROKER])
async def test_personal_list_counts_and_reads_use_one_scope_before_pagination(bell, role):
    user, db, other, client = bell.user, bell.db, bell.other, bell.client
    user.role = role
    if role == Role.BROKER:
        user.account_access_types = ["field_desk"]
    account = notice(user, "user", user.id)
    account.created_at = NOW - timedelta(days=1)
    thread = DealerRepInboxThread(id=uuid4(), owner_user_id=user.id, subject="My contact")
    received = notice(user, "communication_thread", f"rep:{thread.id}", "email_received")
    hidden = [
        notice(user, "lead_activity", uuid4(), "qc_daily_activity"),
        notice(user, "working_capital_alert", uuid4(), "pipeline_reminder"),
        notice(user, None, None, "credit.links_connected"),
        notice(user, "account", other.id),
        notice(other, "user", other.id),
        notice(user, "communication_thread", f"rep:{uuid4()}", "email_received"),
        *(notice(user, "sms_message", uuid4(), "sms_delivery_failed") for _ in range(56)),
    ]
    for row in hidden:
        row.created_at = NOW + timedelta(days=1)
    db.add_all([account, thread, received, *hidden])
    await db.commit()
    result = await feed(bell, limit=1)
    assert result["total"] == result["unread_count"] == 2
    assert result["unread_counts"] == {"email": 1, "sms": 0, "general": 1}
    assert result["items"][0]["deep_link"] == f"/inbox?thread=rep%3A{thread.id}"
    assert (await feed(bell, limit=1, offset=1))["items"][0]["deep_link"] == "/account"
    sync = await client.get("/communications/sync-state", params=SCOPE)
    assert sync.json()["unread_notifications"] == 2
    denied = await client.post(f"/notifications/{hidden[0].id}/read", params=SCOPE)
    assert denied.status_code == 404
    assert (await client.post("/notifications/read-all?scope=typo")).status_code == 422
    assert (
        await client.post("/notifications/read-all", params={**SCOPE, "group": "email"})
    ).status_code == 204
    assert (await feed(bell))["unread_count"] == 1
    assert (await client.post("/notifications/read-all", params=SCOPE)).status_code == 204
    assert (await feed(bell))["unread_count"] == 0
    remaining = set(await db.scalars(select(Notification.id).where(Notification.read_at.is_(None))))
    assert remaining == {row.id for row in hidden}
    general = (await client.get("/notifications?status=unread")).json()
    if role == Role.SUPER_ADMIN:
        assert general["unread_count"] == len(hidden) - 1
    if role == Role.FIELD_REP:
        assert general["unread_count"] == 0


async def test_file_reassignment_tier_and_link_repair(bell):
    user, db = bell.user, bell.db
    dealer = DealerBusiness(id=uuid4(), name="Local fixture", owner_user_id=user.id)
    profile = ApplicationProfile(id=uuid4(), dealer_id=dealer.id)
    event = FileEvent(
        id=uuid4(), profile_id=profile.id, visibility="team", kind="upload", title="Uploaded"
    )
    file = notice(user, "file_event", profile.id, "file.upload", meta={"event_id": str(event.id)})
    precall = notice(user, "dealer", dealer.id, "precall_ready")
    db.add_all([dealer, profile, event, file, precall])
    await db.commit()
    items = (await feed(bell))["items"]
    assert len(items) == 2 and {row["deep_link"] for row in items} == {f"/applications/{dealer.id}"}
    event.visibility = "desk"
    await db.flush()
    assert (await feed(bell))["total"] == 1
    event.visibility = "team"
    for key, value in [
        ("is_training", True),
        ("archived_at", NOW),
        ("owner_user_id", bell.other.id),
    ]:
        prev = getattr(dealer, key)
        setattr(dealer, key, value)
        await db.flush()
        assert (await feed(bell))["unread_count"] == 0
        setattr(dealer, key, prev)
    dealer.owner_user_id = bell.other.id
    await db.flush()
    assert (
        await bell.client.post(f"/notifications/{file.id}/read", params=SCOPE)
    ).status_code == 404
    await bell.client.post("/notifications/read-all", params=SCOPE)
    dealer.owner_user_id = user.id
    await db.flush()
    opened = await bell.client.post(f"/notifications/{file.id}/read", params=SCOPE)
    assert opened.json()["deep_link"] == f"/applications/{dealer.id}"
    assert (await feed(bell))["unread_count"] == 1


async def test_only_active_direct_staff_assignment_counts_outside_the_reps_own_book(bell):
    user, db = bell.user, bell.db
    dealer = DealerBusiness(id=uuid4(), name="Assigned", owner_user_id=bell.other.id)
    profile = ApplicationProfile(id=uuid4(), dealer_id=dealer.id)
    seat = FileTeamMember(profile_id=profile.id, user_id=user.id, seat="underwriter")
    event = FileEvent(
        id=uuid4(), profile_id=profile.id, visibility="desk", kind="upload", title="Received"
    )
    item = notice(user, "file_event", profile.id, "file.upload", meta={"event_id": str(event.id)})
    db.add_all([dealer, profile, seat, event, item])
    await db.commit()
    assert not (await feed(bell))["items"]
    user.role = Role.LOAN_EXEC
    result = (await feed(bell))["items"]
    assert result[0]["deep_link"] == f"/applications/{dealer.id}" and not result[0]["meta"]
    await db.delete(seat)
    await db.flush()
    assert not (await feed(bell))["items"]
    user.role = Role.BROKER
    db.add(notice(user, "user", user.id))
    await db.flush()
    assert not (await feed(bell))["items"]


async def test_handoffs_and_bookings_follow_current_prospect_access(bell, setup):
    user, db = bell.user, bell.db
    created = await setup[0].post(ROOT, json=payload())
    visit = await db.get(FieldDeskHandoff, UUID(created.json()["id"]))
    prospect = await db.get(DealerProspect, visit.prospect_id)
    intake = PublicUnderwritingIntake(
        id=uuid4(),
        bucket_id=uuid4(),
        token_hash="local",
        full_name="Fixture",
        email="fixture@example.test",
    )
    visit.intake_id = intake.id
    booking = DealerRepAppointment(
        id=uuid4(),
        prospect_id=prospect.id,
        booked_by_user_id=user.id,
        title="Visit",
        invitee_name="Fixture",
        starts_at=NOW,
    )
    db.add_all(
        [
            intake,
            booking,
            notice(user, "field_handoff", visit.id, "field.application"),
            notice(user, "dealer_rep_appointment", booking.id, "appointment_created"),
            notice(user, "dealer_prospect", prospect.id, "dealer_prospect_email_reply"),
        ]
    )
    await db.commit()
    assert {row["deep_link"] for row in (await feed(bell))["items"]} == {
        f"/applications/field/{visit.id}",
        f"/calendar?appointment={booking.id}",
        f"/marketing/prospects/{prospect.id}",
    }
    intake.archived_at = NOW
    await db.flush()
    assert (await feed(bell))["total"] == 2
    user.dealer_prospect_pipeline_enabled = False
    assert (await feed(bell))["total"] == 1
    user.dealer_prospect_pipeline_enabled = True
    prospect.owner_user_id = bell.other.id
    await db.flush()
    assert (await feed(bell))["total"] == 0


async def test_inbox_messages_require_exact_live_owner_and_never_follow_stored_admin_links(bell):
    user, db = bell.user, bell.db
    thread = DealerRepInboxThread(id=uuid4(), owner_user_id=user.id, subject="Test", channel="sms")
    msg = DealerRepInboxMessage(
        id=uuid4(),
        thread_id=thread.id,
        channel="sms",
        direction="inbound",
        owner_user_id=user.id,
        body="Test",
    )
    email = EmailMessage(
        id=uuid4(),
        owner_user_id=user.id,
        mailbox="test@example.test",
        gmail_thread_id="test-key",
        gmail_message_id="fixture",
    )
    db.add_all(
        [
            thread,
            msg,
            email,
            notice(
                user,
                "communication_thread",
                "sms:phone:+12025550144",
                "sms_received",
                meta={"message_id": str(msg.id)},
            ),
            notice(
                user,
                "communication_thread",
                "email:test-key",
                "email_received",
                meta={"message_id": str(email.id)},
            ),
            notice(
                user,
                "communication_thread",
                "email:unrelated",
                "email_received",
                meta={"message_id": str(email.id)},
            ),
            notice(
                user,
                "communication_thread",
                "sms:phone:+12025550144",
                "sms_received",
                meta={"message_id": str(uuid4())},
            ),
        ]
    )
    await db.commit()
    assert {row["deep_link"] for row in (await feed(bell))["items"]} == {
        "/inbox",
        "/inbox?thread=email%3Atest-key",
    }
    thread.owner_user_id = email.owner_user_id = bell.other.id
    await db.flush()
    assert (await feed(bell))["unread_count"] == 0
