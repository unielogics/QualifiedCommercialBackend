from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import event, func, select

from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketActivityLog, BucketUploadLink
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.routers import application_profiles as routes
from app.schemas.application_profile import RoomReminderCreate
from app.services import invitation_access
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "invitation_access")


@pytest.mark.parametrize("access", ["never", "account", "room", "other_room", "prior_room", "pin"])
async def test_sign_in_history_uses_client_and_canonical_room(template_database, tmp_path, access):
    async with sqlite_session(template_database, tmp_path) as db:
        user = User(email="owner@example.com", name="Example Owner", role=Role.CLIENT,
                    last_seen_at=datetime.now(UTC) if access == "account" else None)
        db.add(user)
        await db.flush()
        client = Client(name="Example Owner", email=user.email, user_id=user.id)
        bucket = Bucket(name="Example room")
        db.add_all([client, bucket])
        await db.flush()
        link = BucketUploadLink(bucket_id=bucket.id, token=uuid4().hex, recipient_name="Example Owner",
                                recipient_email=user.email,
                                passcode_set_by_client_at=datetime.now(UTC) if access == "pin" else None)
        intake = PublicUnderwritingIntake(bucket_id=bucket.id, client_id=client.id, token_hash=uuid4().hex,
                                         full_name="Example Owner", email=user.email)
        db.add_all([link, intake])
        await db.flush()
        profile = ApplicationProfile(primary_bucket_id=bucket.id, intake_id=intake.id, client_id=client.id)
        db.add(profile)
        if access in {"room", "other_room", "prior_room"}:
            db.add(BucketActivityLog(bucket_id=bucket.id, action="upload_link_accessed", actor_role="uploader",
                                    target_type="upload_link", target_id=str(link.id if access == "room" else uuid4()),
                                    actor_email=user.email if access == "prior_room" else None,
                                    created_at=datetime.now(UTC)))
        await db.flush()
        assert await invitation_access.client_has_signed_in(db, profile, link) is (access in {"account", "room", "prior_room", "pin"})


@pytest.mark.parametrize(("signed_in", "recent", "payload", "expected"), [
    (True, False, {}, 409),
    (False, False, {"recipient_email": "other@example.com"}, 422),
    (False, False, {"sms_reminder": True}, 422),
    (False, True, {}, 429),
])
async def test_invitation_send_rechecks_access_and_never_contacts_wrong_recipient(monkeypatch, signed_in, recent, payload, expected):
    profile = SimpleNamespace(id=uuid4(), intake_id=None, primary_bucket_id=uuid4())
    link = SimpleNamespace(recipient_email="owner@example.com", status="active")
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: uuid4() if recent else None)))
    monkeypatch.setattr(routes.profiles, "load_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(routes, "_profile_room_link", AsyncMock(return_value=link))
    monkeypatch.setattr(invitation_access, "client_has_signed_in", AsyncMock(return_value=signed_in))
    delivery = AsyncMock()
    monkeypatch.setattr(routes, "_deliver_room_request", delivery)
    with pytest.raises(HTTPException) as error:
        await routes.send_application_room_reminder(profile.id, RoomReminderCreate(purpose="invitation", **payload),
                                                   SimpleNamespace(), SimpleNamespace(role=Role.SUPER_ADMIN), db)
    assert error.value.status_code == expected
    delivery.assert_not_awaited()


@pytest.fixture
async def room_routes(template_database, tmp_path, monkeypatch):
    async with sqlite_session(template_database, tmp_path) as db:
        owner = User(email="owner@example.com", name="Example Owner", role=Role.CLIENT)
        bucket = Bucket(name="Example room")
        db.add_all([owner, bucket])
        await db.flush()
        client = Client(name="Example Owner", email=owner.email, user_id=owner.id)
        db.add(client)
        await db.flush()
        intake = PublicUnderwritingIntake(bucket_id=bucket.id, client_id=client.id, token_hash=uuid4().hex,
            full_name=owner.name, email=owner.email)
        link = BucketUploadLink(bucket_id=bucket.id, token=uuid4().hex, recipient_name=owner.name,
            recipient_email="previous@example.com")
        db.add_all([intake, link])
        await db.flush()
        profile = ApplicationProfile(primary_bucket_id=bucket.id, intake_id=intake.id, client_id=client.id)
        db.add(profile)
        await db.flush()
        staff = SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN)
        viewer = {"user": staff}
        delivery = AsyncMock()
        monkeypatch.setattr(routes, "_deliver_room_request", delivery)
        provisioning = [AsyncMock() for _ in range(3)]
        for name, mock in zip(("ensure_room", "initialize_room", "rotate_passcode"), provisioning, strict=True):
            monkeypatch.setattr(routes.client_room, name, mock)
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: viewer["user"]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            yield SimpleNamespace(db=db, profile=profile, link=link, intake=intake, owner=owner,
                client=client, staff=staff, viewer=viewer, http=http, delivery=delivery, provisioning=provisioning)


@pytest.mark.parametrize("state", ["no_bucket", "no_link", "inactive", "expired", "consumed", "usable", "signed_in", "no_email"])
async def test_invitation_status_reports_unavailable_rooms_without_writes_or_new_credentials(room_routes, state):
    env = room_routes
    if state == "no_bucket":
        env.profile.primary_bucket_id = None
    elif state == "no_link":
        await env.db.delete(env.link)
    elif state == "inactive":
        env.link.status = "revoked"
    elif state == "expired":
        env.link.expires_at = datetime.now(UTC) - timedelta(days=1)
    elif state == "consumed":
        env.link.completed_at, env.link.allow_multiple_sessions = datetime.now(UTC), False
    elif state == "signed_in":
        env.link.passcode_set_by_client_at = datetime.now(UTC)
    elif state == "no_email":
        env.intake.email = ""
    await env.db.flush()
    before = (await env.db.execute(select(func.count()).select_from(BucketUploadLink))).scalar_one()
    mutations = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            mutations.append(statement)

    event.listen(env.db.bind.sync_engine, "before_cursor_execute", capture)
    try:
        response = await env.http.get(f"/application-profiles/{env.profile.id}/room/invitation")
    finally:
        event.remove(env.db.bind.sync_engine, "before_cursor_execute", capture)
    assert response.status_code == 200, response.text
    result = response.json()
    available = state in {"usable", "signed_in", "no_email"}
    assert result["room_available"] is available
    assert result["can_resend"] is (state == "usable")
    assert result["client_has_signed_in"] is (state == "signed_in")
    assert bool(result["unavailable_reason"]) is not available
    assert result["recipient_email"] == (None if state == "no_email" else "owner@example.com")
    assert "token" not in result and "passcode" not in result
    assert mutations == [] and not env.db.new and not env.db.dirty and not env.db.deleted
    after = (await env.db.execute(select(func.count()).select_from(BucketUploadLink))).scalar_one()
    assert after == before
    env.delivery.assert_not_awaited()
    for mock in env.provisioning:
        mock.assert_not_awaited()


@pytest.mark.parametrize("actor,expected", [("client", 403), ("unscoped_broker", 404), ("missing_profile", 404)])
async def test_invitation_status_preserves_staff_and_exact_profile_access(room_routes, actor, expected, monkeypatch):
    env = room_routes
    if actor == "client":
        env.viewer["user"] = SimpleNamespace(id=env.owner.id, role=Role.CLIENT, client=env.client)
    elif actor == "unscoped_broker":
        env.viewer["user"] = SimpleNamespace(id=uuid4(), role=Role.BROKER, broker=None)
    resolver = AsyncMock()
    monkeypatch.setattr(routes.client_room, "active_link", resolver)
    target = uuid4() if actor == "missing_profile" else env.profile.id
    response = await env.http.get(f"/application-profiles/{target}/room/invitation")
    assert response.status_code == expected, response.text
    resolver.assert_not_awaited()
    env.delivery.assert_not_awaited()


@pytest.mark.parametrize("state", ["no_bucket", "no_link", "expired", "consumed"])
async def test_invitation_send_rejects_missing_or_unusable_room_before_delivery(room_routes, state):
    env = room_routes
    if state == "no_bucket":
        env.profile.primary_bucket_id = None
    elif state == "no_link":
        env.link.status = "revoked"
    elif state == "expired":
        env.link.expires_at = datetime.now(UTC) - timedelta(days=1)
    else:
        env.link.completed_at, env.link.allow_multiple_sessions = datetime.now(UTC), False
    await env.db.flush()
    response = await env.http.post(f"/application-profiles/{env.profile.id}/room/reminders", json={"purpose": "invitation"})
    assert response.status_code == 409, response.text
    env.delivery.assert_not_awaited()
    for mock in env.provisioning:
        mock.assert_not_awaited()
