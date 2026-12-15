"""File-scoped activation never changes the submitted business or orders a report."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db import get_db
from app.dealer_os.models import DealerBusiness
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.middesk_sandbox import MiddeskSandboxRun
from app.models.middesk_verify import MiddeskVerifyAccess, MiddeskVerifyRun
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import dealer_ai_intake as core
from app.routers import middesk_verify as routes
from app.routers.dealer_ai_intake_routes import admin
from app.services import middesk_verify as service
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "verify_access")


def intake():
    return PublicUnderwritingIntake(
        id=uuid4(), bucket_id=uuid4(), token_hash=str(uuid4()), full_name="Test Contact",
        email="private@example.test", business_name="Fixture Widgets LLC",
        intake_state={"business_profile": {"city": "Newark"}, "unrelated": "private"},
    )


def path(profile):
    return f"/application-profiles/{profile.id}/middesk/production"


@pytest.fixture
async def file(template_database, tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None, middesk_verify_enabled=True, middesk_verify_profile_ids="",
        middesk_production_key="mk_live_noncredential_fixture", middesk_sandbox_profile_ids="",
    )
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(service, "MiddeskVerifyClient", lambda: pytest.fail("Unexpected provider request"))
    user = SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN)
    async with sqlite_session(template_database, tmp_path) as db:
        linked = intake()
        profile = ApplicationProfile(id=uuid4(), intake_id=linked.id)
        db.add_all([profile, linked])
        await db.commit()

        async def database():
            async with AsyncSession(db.bind, expire_on_commit=False) as session:
                yield session
                await session.commit()

        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_db] = database
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://qc.test") as client:
            yield SimpleNamespace(
                db=db, user=user, settings=settings, profile=profile, intake=linked, client=client, path=path(profile),
                accept={"confirmed": True, "intake_id": str(linked.id)},
            )


async def test_contact_corrections_flow_into_setup_and_review_without_an_order(file, monkeypatch):
    # Use the real contact patch and a second session for reads, without needing a full file workspace.
    monkeypatch.setattr(core, "_load_admin_dealer_lead", AsyncMock(return_value=file.intake))
    monkeypatch.setattr(core, "_log", AsyncMock())
    monkeypatch.setattr(core, "_response", AsyncMock())
    edit = core.AdminLeadContactUpdate(
        business_name="Fixture Trading LLC", business_street="12 Example Rd", business_state="nj", business_zip="07102",
    )
    await admin.update_lead_contact(file.intake.id, edit, SimpleNamespace(), file.user, file.db)
    before = (await file.client.get(file.path)).json()
    assert before["activation"]["state"] == "can_enable"
    assert before["business"]["legal_name"] == "Fixture Trading LLC"
    assert before["business"]["address"] == {
        "address_line1": "12 Example Rd", "city": "Newark", "state": "NJ", "postal_code": "07102",
    }
    ready = (await file.client.post(file.path + "/access", json=file.accept)).json()
    assert ready["enabled"] and ready["business"] == before["business"] and ready["run"] is None
    await file.db.refresh(file.intake)
    assert (file.intake.full_name, file.intake.email) == ("Test Contact", "private@example.test")
    assert file.intake.intake_state["business_profile"] == {"city": "Newark"}
    assert await file.db.scalar(select(func.count()).select_from(MiddeskVerifyRun)) == 0


async def test_admin_enables_once_with_no_order_and_no_changes(file):
    client, db = file.client, file.db
    before = (await client.get(file.path)).json()
    assert before["activation"] == {"state": "can_enable", "intake_id": str(file.intake.id)}
    assert before["block_reason"] == "pilot_file_required"
    assert before["business"]["legal_name"] == "Fixture Widgets LLC"
    assert before["business"]["address_defaults"] == {"city": "Newark"}
    assert "private" not in str(before) and "mk_live" not in str(before)
    url = file.path + "/access"
    for change in ({"confirmed": False}, {"confirmed": 1}, {"confirmed": "true"}, {"business": {}}):
        assert (await client.post(url, json={**file.accept, **change})).status_code == 422
    assert (await client.post(url, json={**file.accept, "intake_id": str(uuid4())})).status_code == 409
    assert (await client.post(path(ApplicationProfile(id=uuid4())) + "/access", json=file.accept)).status_code == 404
    assert await db.scalar(select(func.count()).select_from(MiddeskVerifyAccess)) == 0
    response = await client.post(url, json=file.accept)
    assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
    ready = response.json()
    assert ready["enabled"] and ready["products_enabled"] and "activation" not in ready
    assert ready["intake_id"] == str(file.intake.id) and ready["business"] == before["business"]
    assert len(ready["identity_revision"]) == 64 and ready["run"] is None
    first_actor = file.user.id
    file.user.id = uuid4()
    assert (await client.post(url, json=file.accept)).json() == ready
    file.user.role = Role.LOAN_EXEC
    assert (await client.get(file.path)).json() == ready
    assert (await client.post(url, json=file.accept)).status_code == 403
    grant = (await db.scalars(select(MiddeskVerifyAccess))).one()
    assert grant.enabled_at and grant.enabled_by_user_id == first_actor
    assert grant.intake_id == file.intake.id and grant.profile_id == file.profile.id
    await db.refresh(file.intake)
    assert file.intake.business_name == "Fixture Widgets LLC"
    assert file.intake.intake_state == {"business_profile": {"city": "Newark"}, "unrelated": "private"}
    assert await db.scalar(select(func.count()).select_from(MiddeskVerifyRun)) == 0


async def test_missing_details_do_not_allow_a_loan_exec_to_grant_or_save_a_name(file):
    file.intake.business_name = None
    file.intake.intake_state = None
    await file.db.commit()
    for role in (Role.DEALER_PARTNER, Role.LOAN_EXEC):
        file.user.role = role
        response = await file.client.get(file.path)
        if role == Role.LOAN_EXEC:
            assert response.json()["activation"]["state"] == "admin_required"
        else:
            assert response.status_code == 403
        assert (await file.client.post(file.path + "/access", json=file.accept)).status_code == 403
    file.user.role = Role.SUPER_ADMIN
    ready = (await file.client.post(file.path + "/access", json=file.accept)).json()
    assert ready["enabled"] and ready["business"]["legal_name"] is None
    file.user.role = Role.LOAN_EXEC
    state = (await file.client.get(file.path)).json()
    assert not state["enabled"] and state["block_reason"] == "business_identity_required"
    assert await file.db.scalar(select(func.count()).select_from(MiddeskVerifyRun)) == 0


async def test_invalid_legacy_identity_is_never_overwritten(file):
    file.intake.business_name = "Legacy\x01Name"
    await file.db.commit()
    before = (await file.client.get(file.path)).json()
    assert before["business"] is None and before["activation"]["state"] == "can_enable"
    result = (await file.client.post(file.path + "/access", json=file.accept)).json()
    assert result["block_reason"] == "business_identity_required" and result["intake_id"] == str(file.intake.id)
    assert result["business"] is None and not result["enabled"]
    request = {"confirmed": True, "request_id": str(uuid4()), "business": {
        "legal_name": "Different LLC",
        "address": {"address_line1": "123 Example St", "city": "Newark", "state": "NJ", "postal_code": "07102"},
    }}
    assert (await file.client.post(file.path + "/runs", json=request)).status_code == 409
    await file.db.refresh(file.intake)
    assert file.intake.business_name == "Legacy\x01Name"


async def test_grant_unlocks_only_a_separately_confirmed_review(file, monkeypatch):
    runs = file.path + "/runs"
    business = {
        "legal_name": "Fixture Widgets LLC",
        "address": {"address_line1": "123 Example St", "city": "Newark", "state": "NJ", "postal_code": "07102"},
    }
    request = {"business": business, "request_id": str(uuid4()), "confirmed": True}
    assert (await file.client.post(runs, json=request)).status_code == 404
    ready = (await file.client.post(file.path + "/access", json=file.accept)).json()
    request["identity_revision"] = ready["identity_revision"]
    assert (await file.client.post(runs, json={**request, "confirmed": False})).status_code == 422
    stale = {**request, "identity_revision": "0" * 64}
    assert (await file.client.post(runs, json=stale)).status_code == 409
    calls = []

    class FakeClient:
        async def create(self, reviewed, external_id):
            calls.append(reviewed.model_dump())
            return {"id": str(uuid4()), "external_id": external_id, "status": "pending"}

    monkeypatch.setattr(service, "MiddeskVerifyClient", FakeClient)
    receipt = (await file.client.post(runs, json=request)).json()
    assert receipt["status"] == "pending"
    assert (await file.client.post(runs, json=request)).json()["id"] == receipt["id"]
    assert (await file.client.post(file.path + "/access", json=file.accept)).json()["run"]["id"] == receipt["id"]
    assert calls == [business]
    file.intake.archived_at = datetime.now(UTC)
    await file.db.commit()
    assert (await file.client.get(file.path)).json()["activation"]["state"] == "restricted"
    assert (await file.client.post(runs, json=request)).status_code == 404


async def test_relink_cannot_move_or_reuse_a_grant_and_all_order_paths_are_closed(file):
    assert (await file.client.post(file.path + "/access", json=file.accept)).json()["enabled"]
    other = intake()
    file.profile.intake_id = other.id
    file.db.add(other)
    await file.db.flush()
    moved = ApplicationProfile(id=uuid4(), intake_id=file.intake.id)
    file.db.add(moved)
    await file.db.commit()
    for profile in (file.profile, moved):
        url = path(profile)
        response = (await file.client.get(url)).json()
        assert not response["enabled"] and response["activation"]["state"] == "restricted"
        assert response["activation"]["reason"] == "relinked"
        assert (await file.client.post(url + "/access", json=file.accept)).status_code == 409
        payload = {"confirmed": True, "intake_id": str(profile.intake_id)}
        assert (await file.client.post(url + "/access", json=payload)).status_code == 409
        run = url + "/runs/" + str(uuid4())
        assert (await file.client.post(run + "/refresh")).status_code == 404
        assert (await file.client.get(run + "/report.pdf")).status_code == 404
        assert (await file.client.post(run + "/ucc", json={"confirmed": True})).status_code == 404
        selection = {"confirmed": True, "products": ["ucc_liens"]}
        assert (await file.client.post(run + "/orders", json=selection)).status_code == 404
        request = {"confirmed": True, "request_id": str(uuid4()), "business": {
            "legal_name": "Fixture Widgets LLC",
            "address": {"address_line1": "123 Example St", "city": "Newark", "state": "NJ", "postal_code": "07102"},
        }}
        assert (await file.client.post(url + "/runs", json=request)).status_code == 404
    assert await file.db.scalar(select(func.count()).select_from(MiddeskVerifyAccess)) == 1


@pytest.mark.parametrize("granted", [False, True])
async def test_global_controls_and_sandbox_take_precedence(file, granted):
    if granted:
        assert (await file.client.post(file.path + "/access", json=file.accept)).json()["enabled"]
    settings = file.settings
    settings.middesk_verify_enabled = False
    assert (await file.client.get(file.path)).json()["block_reason"] == "production_disabled"
    assert (await file.client.post(file.path + "/access", json=file.accept)).status_code == 503
    settings.middesk_verify_enabled = True
    key = settings.middesk_production_key
    settings.middesk_production_key = None
    assert (await file.client.get(file.path)).json()["block_reason"] == "credential_required"
    assert (await file.client.post(file.path + "/access", json=file.accept)).status_code == 503
    settings.middesk_production_key = key
    settings.middesk_verify_profile_ids = "invalid"
    assert (await file.client.get(file.path)).json()["activation"]["reason"] == "configuration"
    assert (await file.client.post(file.path + "/access", json=file.accept)).status_code == 409
    settings.middesk_verify_profile_ids = str(file.profile.id)
    settings.middesk_sandbox_profile_ids = str(file.profile.id)
    state = (await file.client.get(file.path)).json()
    assert state["block_reason"] == "pilot_file_required" and "activation" not in state
    assert (await file.client.post(file.path + "/access", json=file.accept)).status_code == 409
    assert await file.db.scalar(select(func.count()).select_from(MiddeskVerifyAccess)) == int(granted)


@pytest.mark.parametrize("reason", ["unlinked", "archived", "deleting", "training", "handoff", "sandbox_history"])
async def test_unavailable_files_cannot_be_enabled(file, reason):
    if reason == "unlinked":
        file.profile.intake_id = None
    elif reason == "archived":
        file.intake.archived_at = datetime.now(UTC)
    elif reason == "deleting":
        file.intake.delete_requested_at = datetime.now(UTC)
    elif reason == "handoff":
        file.db.add(DealerBusiness(handoff_intake_id=file.intake.id, is_training=True, name="Handoff Demo"))
    elif reason == "training":
        file.profile.dealer_id = uuid4()
        file.db.add(DealerBusiness(id=file.profile.dealer_id, is_training=True, name="Demo Co"))
    else:
        file.db.add(MiddeskSandboxRun(
            id=uuid4(), profile_id=file.profile.id, request_id=uuid4(), requested_by_user_id=file.user.id,
            external_id=str(uuid4()), fixture="corporation", include_ein=False,
        ))
    await file.db.commit()
    state = (await file.client.get(file.path)).json()
    assert state["activation"]["state"] == ("intake_required" if reason == "unlinked" else "restricted")
    if reason != "unlinked":
        expected = {"training": "dealer", "handoff": "dealer", "deleting": "archived"}.get(reason, reason)
        assert state["activation"]["reason"] == expected
    assert state["business"] is None and not state["enabled"]
    assert (await file.client.post(file.path + "/access", json=file.accept)).status_code == 409
    assert await file.db.scalar(select(func.count()).select_from(MiddeskVerifyAccess)) == 0
