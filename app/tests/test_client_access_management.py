"""Real ownership checks for client rights, legacy Audit links and new invitations."""

# ruff: noqa: B008
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from app.dealer_os import router as dealer_api
from app.dealer_os.deps import resolve_dealer_scope
from app.dealer_os.models import DealerBusiness, DealerMessage
from app.dealer_os.services import client_room
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationBankConsent, ApplicationOwner
from app.models.bucket import BucketUploadLink
from app.models.client import Client
from app.models.file_event import FileEvent
from app.models.file_team_member import FileTeamMember
from app.models.user import User
from app.models.user_access import UserAccessEvent, UserProductAccess
from app.routers import client_access as access
from app.routers import communications, operator_files
from app.services import application_profiles, file_events
from app.services.user_access import is_audit_client, is_funding_client
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_file_clients import _file
from app.tests.test_readiness_plaid_monitoring import _bank

URL = "/admin/client-access"
REASON = "Review business responsibilities"


def login(name, role, *products):
    return User(
        name=name,
        email=f"{name}@example.com",
        clerk_id=f"user_{name}",
        role=role,
        product_accesses=[UserProductAccess(product=p) for p in products],
    )


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "client_access_management")


@pytest.fixture
async def desk(template_database, tmp_path, monkeypatch):
    async with sqlite_session(template_database, tmp_path) as db:
        sessions = async_sessionmaker(db.bind, expire_on_commit=False)
        admin = login("admin", Role.SUPER_ADMIN)
        dealer = login("audit", Role.DEALER, "audit")
        borrower = login("fund", Role.CLIENT, "funding")
        db.add_all([admin, dealer, borrower])
        await db.flush()
        client = Client(name="Client", user_id=borrower.id, phone="+12025550123")
        legacy = DealerBusiness(name="Standalone LLC", dealer_user_id=dealer.id)
        db.add_all([client, legacy])
        await db.commit()
        app = FastAPI()
        app.include_router(access.router)
        app.add_api_route(
            "/dealer-os/dealers/{dealer_id}/invite",
            dealer_api.invite_dealer_login,
            methods=["POST"],
            status_code=201,
        )
        context = SimpleNamespace(
            admin=admin,
            actor=admin.id,
            db=db,
            dealer=dealer,
            legacy=legacy,
            borrower=borrower,
            client=client,
            sessions=sessions,
        )

        async def local_db():
            async with sessions() as session:
                yield session

        async def actor(db=Depends(access.get_db)):
            return await db.get(User, context.actor)

        app.dependency_overrides[access.get_db] = local_db
        app.dependency_overrides[get_current_user] = actor
        for method in (
            "invite_user",
            "update_user_access_metadata",
            "revoke_user_sessions",
            "set_user_suspended",
        ):
            monkeypatch.setattr(access.clerk_service, method, AsyncMock(return_value=True))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test"
        ) as api:
            context.api = api
            yield context


async def edit(desk, user, products, **fields):
    return await desk.api.patch(
        f"{URL}/users/{user.id}",
        json={
            "reason": REASON,
            "account_types": products,
            **fields,
        },
    )


async def reloaded(db, user):
    return await db.scalar(
        select(User).where(User.id == user.id).options(selectinload(User.client))
    )


async def test_legacy_audit_only_can_gain_funding_and_restore_audit_without_claiming_shared_email(
    desk,
):
    user = desk.dealer
    orphan = Client(name="Different customer", email=user.email)
    desk.db.add(orphan)
    await desk.db.commit()
    details = f"{URL}/subjects/user/{user.id}"
    (scope,) = (await desk.api.get(details)).json()["audit_scopes"]
    assert scope["profile_id"] is None and scope["dealer_id"] == str(desk.legacy.id)
    result = await edit(desk, user, ["funding", "audit"], audit_profile_ids=[])
    assert result.status_code == 200, result.text
    assert result.json()["audit_dealer_ids"] == [str(desk.legacy.id)]
    async with desk.sessions() as db:
        target = await reloaded(db, user)
        assert target.role == Role.CLIENT and is_audit_client(target) and is_funding_client(target)
        assert target.client.user_id == user.id and target.client.id != orphan.id
        assert (await db.get(Client, orphan.id)).user_id is None
        await resolve_dealer_scope(db, target, desk.legacy.id)
    row = (await desk.api.get(details)).json()["subject"]
    assert row["subject_kind"] == "client" and row["businesses"] == [desk.legacy.name]
    assert (await edit(desk, user, ["funding"])).status_code == 200
    async with desk.sessions() as db:
        target = await reloaded(db, user)
        assert is_funding_client(target) and not is_audit_client(target)
        with pytest.raises(HTTPException) as denied:
            await resolve_dealer_scope(db, target, desk.legacy.id)
        assert denied.value.status_code == 403
    assert (await edit(desk, user, ["audit"])).status_code == 200
    async with desk.sessions() as db:
        target = await reloaded(db, user)
        assert target.role == Role.DEALER and not is_funding_client(target)
        await resolve_dealer_scope(db, target, desk.legacy.id)


async def test_selecting_profiles_and_legacy_businesses_cannot_take_another_login(desk):
    user = desk.borrower
    first, _, a = await _file(desk.db, business="First", client=desk.client)
    _, _, b = await _file(desk.db, business="Second", client=desk.client)
    b.client_id = None  # Legacy profile carries ownership through its intake.
    _, _, foreign = await _file(desk.db, business="Unrelated", email=user.email)
    raw = DealerBusiness(name="Existing", dealer_user_id=user.id)
    desk.db.add(raw)
    await desk.db.commit()
    both = ["funding", "audit"]
    assert (await edit(desk, user, both, audit_profile_ids=[str(foreign.id)])).status_code == 404
    assert (await edit(desk, user, both, audit_dealer_ids=[str(desk.legacy.id)])).status_code == 409
    details = f"{URL}/subjects/client/{desk.client.id}"
    scopes = (await desk.api.get(details)).json()["audit_scopes"]
    assert {s["business_name"] for s in scopes} == {"First", "Second", "Existing"}
    selected = await edit(desk, user, both, audit_profile_ids=[str(a.id), str(b.id)])
    assert selected.status_code == 200, selected.text
    assert set(selected.json()["audit_scope_ids"]) == {str(a.id), str(b.id)}
    assert selected.json()["audit_dealer_ids"] == [str(raw.id)]
    scopes = (await desk.api.get(details)).json()["audit_scopes"]
    links = {s["business_name"]: UUID(s["dealer_id"]) for s in scopes}
    assert (
        await edit(desk, user, both, audit_profile_ids=[str(a.id)], audit_dealer_ids=[])
    ).status_code == 200
    async with desk.sessions() as db:
        target = await reloaded(db, user)
        await resolve_dealer_scope(db, target, links["First"])
        for name in ("Second", "Existing"):
            with pytest.raises(HTTPException) as denied:
                await resolve_dealer_scope(db, target, links[name])
            assert denied.value.status_code == 404
        assert (await db.get(access.ApplicationProfile, a.id)).intake_id == first.id
        assert (await db.get(access.ApplicationProfile, foreign.id)).dealer_id is None
        assert (await db.get(DealerBusiness, desk.legacy.id)).dealer_user_id == desk.dealer.id
    cleared = await edit(desk, user, both, audit_profile_ids=[], audit_dealer_ids=[])
    assert cleared.status_code == 422
    restored = await edit(desk, user, both, audit_profile_ids=[str(a.id), str(b.id)])
    assert restored.status_code == 200
    assert {s["dealer_id"] for s in (await desk.api.get(details)).json()["audit_scopes"]} == {
        str(links["First"]),
        str(links["Second"]),
    }


async def test_mca_owner_can_audit_two_companies_without_moving_funding_evidence(desk, monkeypatch):
    monkeypatch.setattr(dealer_api.plaid_client, "environment", lambda: "production")
    user, products = desk.borrower, ["funding", "audit"]
    intake, bucket, profile = await _file(
        desk.db, business="MCA LLC", variant="mca_refi_v1", email=user.email, client=desk.client,
    )
    profile.vertical, profile.funding_category = "mca", "working_capital"
    owner = ApplicationOwner(profile_id=profile.id, first_name="Dana", last_name="Ruiz", is_primary=True)
    consent = ApplicationBankConsent(
        profile_id=profile.id, method="self_web", disclosure_version="test",
        granted=True, disclosure_text="fixture", disclosure_hash="A" * 64, product_scope=["assets"],
    )
    other = DealerBusiness(name="Another LLC", email=user.email)
    desk.db.add_all([owner, consent, other])
    await desk.db.flush()
    second_room = await client_room.initialize_room(desk.db, other, "104293")
    _bank(desk.db, other, dealer=True)
    await desk.db.commit()
    profile_ids = [str(profile.id)]
    result = await edit(desk, user, products, audit_profile_ids=profile_ids)
    assert result.status_code == 200, result.text
    details = f"{URL}/subjects/client/{desk.client.id}"
    (scope,) = (await desk.api.get(details)).json()["audit_scopes"]
    assert scope["enabled_for_user"] and scope["profile_id"] == str(profile.id)
    audit_id = UUID(scope["dealer_id"])
    url = f"/dealer-os/dealers/{other.id}/invite"
    confirm = await desk.api.post(url, json={"email": user.email})
    assert confirm.status_code == 409 and confirm.json()["detail"]["user_id"] == str(user.id)
    linked = await desk.api.post(url, json={"email": user.email, "confirmed_existing_user_id": str(user.id)})
    assert linked.status_code == 201 and linked.json()["status"] == "linked"
    async with desk.sessions() as db:
        target = await reloaded(db, user)
        rows = {r.id: r for r in await dealer_api.list_dealers(target, db)}
        assert set(rows) == {audit_id, other.id}
        assert rows[other.id].bank_linked and not rows[audit_id].bank_linked
        assert all(r.dealer_user_id is None for r in rows.values())
        staff = {r.id: r for r in await dealer_api.list_dealers(desk.admin, db)}
        assert staff[other.id].dealer_user_id == staff[audit_id].dealer_user_id == user.id
        audit = await db.get(DealerBusiness, audit_id)
        assert audit.funding_intent == "mca_refinance" and audit.lead_type == "main_street"
        assert audit.handoff_intake_id is None
        assert await access.handoff.start_handoff(db, audit, desk.admin, None) == intake.id
        assert await access.handoff.find_existing_handoff(db, audit) is None
        room = await client_room.ensure_room(db, audit)
        assert len({bucket.id, room.link.bucket_id, second_room.link.bucket_id}) == 3
        audit_profile = await access.resolve_profile(db, "dealer", audit_id, desk.admin)
        assert audit_profile.intake_id is None and audit_profile.primary_bucket_id == room.link.bucket_id
        funding = await access.resolve_profile(db, "intake", intake.id, desk.admin)
        assert funding.id == profile.id and funding.dealer_id is None and funding.primary_bucket_id == bucket.id
        assert [row.id for row in await application_profiles.owner_rows(db, funding)] == [owner.id]
        assert (await db.get(ApplicationBankConsent, consent.id)).profile_id == funding.id
        await db.commit()
    summary = (await desk.api.get(details)).json()
    assert summary["subject"]["file_count"] == 2
    assert {s["dealer_id"] for s in summary["audit_scopes"]} == {str(audit_id), str(other.id)}
    # Select just the second business. The first remains tied to the original
    # Funding identity, including while it has no active Audit assignment.
    assert (await edit(desk, user, products, audit_profile_ids=[])).status_code == 200
    stolen = await desk.api.post(f"/dealer-os/dealers/{audit_id}/invite", json={
        "email": desk.dealer.email, "confirmed_existing_user_id": str(desk.dealer.id),
    })
    assert stolen.status_code == 409
    assert (await edit(desk, user, products, audit_profile_ids=profile_ids)).status_code == 200
    async with desk.sessions() as db:
        restored = await db.get(DealerBusiness, audit_id)
        assert restored.dealer_user_id == user.id
        assert (await client_room.get_room(db, restored)).link.id == room.link.id
        assert (await db.get(DealerBusiness, other.id)).dealer_user_id == user.id
    access.clerk_service.invite_user.assert_not_awaited()


async def test_same_email_never_reuses_other_business_room_or_changes_pin(desk):
    user = desk.borrower
    _, bucket, _ = await _file(desk.db, business="Funding LLC", email=user.email, client=desk.client)
    original = BucketUploadLink(
        token="original", bucket_id=bucket.id, recipient_name="Owner", passcode_hash="original-pin",
    )
    second = DealerBusiness(name="Second LLC", dealer_user_id=user.id, email=user.email)
    third = DealerBusiness(name="Third LLC", dealer_user_id=user.id, email=user.email)
    desk.db.add_all([original, second, third])
    await desk.db.flush()
    room = await client_room.initialize_room(desk.db, second, "104293")
    another = await client_room.ensure_room(desk.db, third)
    assert len({bucket.id, room.link.bucket_id, another.link.bucket_id}) == 3
    assert original.passcode_hash == "original-pin"
    with pytest.raises(ValueError, match="already has a PIN"):
        await client_room.initialize_room(desk.db, second, "345768")
    assert client_room.verify_passcode("104293", room.link.passcode_hash)
    with pytest.raises(HTTPException) as unmatched:
        await dealer_api.match_bucket_by_email(second.id, BackgroundTasks(), desk.admin, desk.db)
    assert unmatched.value.status_code == 404
    for fields, expected in [
        ({"bucket_id": bucket.id}, 409),
        ({"bucket_id": third.bucket_id}, 409),
        ({"dealer_user_id": desk.dealer.id}, 403),
    ]:
        with pytest.raises(HTTPException) as denied:
            await dealer_api.update_dealer(
                second.id, dealer_api.DealerUpdate(**fields), BackgroundTasks(), desk.admin, desk.db,
            )
        assert denied.value.status_code == expected
    assert second.bucket_id == room.link.bucket_id and second.dealer_user_id == user.id


async def test_suspension_and_changes_while_suspended_cannot_restore_authority(desk):
    result = await edit(desk, desk.dealer, ["audit"], account_status="suspended")
    assert result.json()["sessions_revoked"] and result.json()["login_state"] == "suspended"
    result = await edit(desk, desk.dealer, ["funding", "audit"])
    assert result.json()["account_status"] == "suspended"
    async with desk.sessions() as db:
        target = await reloaded(db, desk.dealer)
        assert not is_funding_client(target) and not is_audit_client(target)
        with pytest.raises(HTTPException):
            await resolve_dealer_scope(db, target, desk.legacy.id)
    result = await edit(desk, desk.dealer, ["funding", "audit"], account_status="active")
    assert result.json()["account_status"] == "active"
    assert access.clerk_service.set_user_suspended.await_count == 2
    history = (await desk.api.get(f"{URL}/subjects/user/{desk.dealer.id}")).json()["access_history"]
    assert len(history) == 3 and all(row["actor_user_id"] == str(desk.admin.id) for row in history)


async def test_invite_orphan_in_own_scope_rejects_existing_email_without_auto_link(desk):
    intake, _, profile = await _file(desk.db, email=desk.dealer.email)
    await desk.db.commit()
    body = {
        "subject_kind": "intake",
        "subject_id": str(intake.id),
        "reason": REASON,
        "account_types": ["funding", "audit"],
        "audit_profile_ids": [str(profile.id)],
        "email": desk.dealer.email,
    }
    assert (await desk.api.post(URL + "/invite", json=body)).status_code == 409
    access.clerk_service.invite_user.assert_not_awaited()
    async with desk.sessions() as db:
        assert (await db.get(access.PublicUnderwritingIntake, intake.id)).client_id is None
    body["email"] = "new-owner@example.com"
    result = await desk.api.post(URL + "/invite", json=body)
    assert result.status_code == 201, result.text
    assert result.json()["invitation_sent"]
    login_id = UUID(result.json()["user_id"])
    reopened = (await desk.api.get(f"{URL}/subjects/intake/{intake.id}")).json()["subject"]
    assert reopened["subject_kind"] == "client" and reopened["user_id"] == str(login_id)
    async with desk.sessions() as db:
        new = await db.get(User, login_id)
        assert is_audit_client(new) and is_funding_client(new)
        created = await db.get(access.ApplicationProfile, profile.id)
        assert (await db.get(Client, created.client_id)).user_id == new.id
        assert created.dealer_id is None
        audit_id = access.handoff.audit_business_id(created.id)
        assert (await db.get(DealerBusiness, audit_id)).dealer_user_id == new.id
        event = await db.scalar(select(UserAccessEvent).where(UserAccessEvent.user_id == new.id))
        assert event.after_state["account_types"] == ["audit", "funding"]
    assert (await desk.api.post(URL + "/invite", json=body)).status_code == 409
    target = SimpleNamespace(id=login_id)
    assert (
        await edit(desk, target, ["funding", "audit"], account_status="suspended")
    ).status_code == 200
    blocked = await desk.api.post(f"{URL}/users/{login_id}/resend-invite", json={"reason": REASON})
    assert blocked.status_code == 409
    access.clerk_service.invite_user.assert_awaited_once()


async def test_directory_client_rights_has_all_rows_only_for_super_admin(desk):
    desk.db.add_all(Client(name=f"Record {i}") for i in range(205))
    await desk.db.commit()
    endpoint = URL + "/client-rights"
    rows = (await desk.api.get(endpoint)).json()
    assert len(rows) == 206
    own = next(row for row in rows if row["client_id"] == str(desk.client.id))
    assert own == {
        "client_id": str(desk.client.id),
        "phone": desk.client.phone,
        "login_state": "active",
        "account_types": ["funding"],
    }
    assert sum(row["login_state"] == "no_login" for row in rows) == 205
    desk.actor = desk.borrower.id
    assert (await desk.api.get(endpoint)).status_code == 403
    assert (await edit(desk, desk.borrower, ["audit"])).status_code == 403


async def test_archived_or_training_businesses_cannot_be_granted_or_opened(desk):
    desk.legacy.archived_at = datetime.now(UTC)
    training = DealerBusiness(name="Training", dealer_user_id=desk.dealer.id, is_training=True)
    desk.db.add(training)
    await desk.db.commit()
    assert not (await desk.api.get(f"{URL}/subjects/user/{desk.dealer.id}")).json()["audit_scopes"]
    for row in (desk.legacy, training):
        assert (
            await edit(desk, desk.dealer, ["audit"], audit_dealer_ids=[str(row.id)])
        ).status_code == 409
        with pytest.raises(HTTPException):
            await resolve_dealer_scope(desk.db, desk.dealer, row.id)


async def test_dual_login_feeds_only_show_current_assigned_businesses_and_funding(desk):
    db, user = desk.db, desk.borrower
    user.product_accesses.append(UserProductAccess(product="audit"))
    _, _, funding = await _file(db, client=desk.client)
    active = DealerBusiness(name="Current", dealer_user_id=user.id)
    archived = DealerBusiness(name="Archive", dealer_user_id=user.id, archived_at=datetime.now(UTC))
    training = DealerBusiness(name="Demo", dealer_user_id=user.id, is_training=True)
    db.add_all([active, archived, training])
    await db.flush()
    profiles = {}
    for business in [active, archived, training, desk.legacy]:
        profile = access.ApplicationProfile(dealer_id=business.id)
        db.add_all([profile, DealerMessage(dealer_id=business.id, author_user_id=desk.admin.id, body=business.name)])
        profiles[business.id] = profile
    db.add(DealerMessage(dealer_id=active.id, author_user_id=desk.admin.id, body="Staff", internal=True))
    db.add(DealerMessage(dealer_id=active.id, author_user_id=desk.admin.id, body="Desk", channel="desk"))
    await db.flush()
    for profile in [funding, *profiles.values()]:
        db.add(FileEvent(profile_id=profile.id, kind="upload", title="Uploaded", visibility="client"))
    db.add(FileTeamMember(user_id=desk.admin.id, profile_id=profiles[archived.id].id, seat="agent"))
    await db.commit()
    events = await file_events.list_events_for_user(db, user)
    assert {e.profile_id for e in events} == {funding.id, profiles[active.id].id}
    assert {r.dealer_id for r in await operator_files._dealer_rows(user, db)} == {active.id}
    (thread,) = await communications._dealer_threads(db, user)
    assert thread.source_id == str(active.id) and thread.message_count == 1
    assert (await dealer_api.unread_summary(user, db)).per_file == {str(active.id): 1}
    assert {d.id for d in await communications._visible_dealers(db, desk.admin)} == {
        active.id, archived.id, desk.legacy.id,
    }
    assert await file_events.profile_ids_for_user(db, desk.admin) == {profiles[archived.id].id}
    assert await dealer_api.messages_unread_count(active.id, user, db) == {"unread": 1}
    active.dealer_user_id = None
    await db.flush()
    assert await file_events.profile_ids_for_user(db, user) == {funding.id}
    assert not await communications._dealer_threads(db, user)
    assert (await dealer_api.unread_summary(user, db)).total == 0
    active.dealer_user_id = user.id
    next(row for row in user.product_accesses if row.product == "audit").enabled = False
    await db.flush()
    assert await file_events.profile_ids_for_user(db, user) == {funding.id}


async def test_dealer_invite_requires_review_without_reviving_or_replacing_a_login(desk):
    company = DealerBusiness(name="Warehouse")
    executive = login("operator", Role.LOAN_EXEC)
    suspended = login("suspended", Role.CLIENT, "funding")
    suspended.account_status = "suspended"
    removed = login("removed", Role.CLIENT, "funding")
    removed.deleted_at = datetime.now(UTC)
    desk.db.add_all([company, executive, suspended, removed])
    await desk.db.commit()
    url = f"/dealer-os/dealers/{company.id}/invite"
    request = {"email": desk.borrower.email}
    confirmation = {**request, "confirmed_existing_user_id": str(desk.borrower.id)}
    desk.actor = executive.id
    conflict = await desk.api.post(url, json=request)
    assert conflict.status_code == 409 and str(desk.borrower.id) not in conflict.text
    assert (await desk.api.post(url, json=confirmation)).status_code == 403
    desk.actor = desk.admin.id
    for other in (suspended, removed, executive):
        result = await desk.api.post(
            url, json={"email": other.email, "confirmed_existing_user_id": str(other.id)}
        )
        assert result.status_code == 409 and str(other.id) not in result.text
    result = await desk.api.post(url, json=request)
    assert result.status_code == 409
    assert result.json()["detail"]["code"] == "confirm_existing_login"
    assert result.json()["detail"]["user_id"] == str(desk.borrower.id)
    stale = {**confirmation, "email": "someone-else@example.com"}
    assert (await desk.api.post(url, json=stale)).status_code == 409
    async with desk.sessions() as db:
        assert (await db.get(DealerBusiness, company.id)).dealer_user_id is None
        assert not is_audit_client(await reloaded(db, desk.borrower))
        assert (await db.get(User, removed.id)).deleted_at
    linked = await desk.api.post(url, json=confirmation)
    assert linked.status_code == 201 and linked.json()["status"] == "linked"
    assert (await desk.api.post(url, json={"email": "new-login@example.com"})).status_code == 409
    async with desk.sessions() as db:
        target = await reloaded(db, desk.borrower)
        assert is_funding_client(target) and is_audit_client(target)
        await resolve_dealer_scope(db, target, company.id)
    assert (await edit(desk, desk.borrower, ["funding"])).status_code == 200
    assert (await desk.api.post(url, json=confirmation)).status_code == 409
    access.clerk_service.invite_user.assert_not_awaited()


async def test_dealer_invite_respects_funding_owner_and_allows_new_account_for_loan_exec(desk):
    company = DealerBusiness(name="New Business")
    executive = login("exec", Role.LOAN_EXEC)
    desk.db.add_all([company, executive])
    await desk.db.flush()
    _, _, owned = await _file(desk.db, client=desk.client)
    attached = DealerBusiness(name="Funding Company")
    desk.db.add(attached)
    await desk.db.flush()
    owned.dealer_id = attached.id
    await desk.db.commit()
    desk.actor = executive.id
    request = {"email": "vendor@example.com"}
    reply = await desk.api.post(f"/dealer-os/dealers/{attached.id}/invite", json=request)
    assert reply.status_code == 409
    response = await desk.api.post(f"/dealer-os/dealers/{company.id}/invite", json=request)
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "invited" and response.json()["clerk_sent"]
    access.clerk_service.invite_user.assert_awaited_once()
    async with desk.sessions() as db:
        created = await db.get(User, UUID(response.json()["user_id"]))
        assert (
            created.role == Role.DEALER
            and is_audit_client(created)
            and not is_funding_client(created)
        )
        await resolve_dealer_scope(db, created, company.id)
        assert (await db.get(DealerBusiness, attached.id)).dealer_user_id is None
