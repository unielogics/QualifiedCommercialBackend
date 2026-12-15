"""Verify staff UCC planning preferences across the program and financing APIs."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.routers.financing_plan import router as financing_router
from app.routers.funding_programs import admin_router, public_router
from app.tests._sqlite_schema import sqlite_session, sqlite_template

CATALOG = "/admin/funding-programs"


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "funding_program_ucc")


@pytest.fixture
async def staff(database, tmp_path):
    async with sqlite_session(database, tmp_path) as db:
        user = SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN)
        profile = ApplicationProfile(id=uuid4())
        db.add(profile)
        await db.commit()
        app = FastAPI()
        for router in (admin_router, public_router, financing_router):
            app.include_router(router)
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: user
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            yield api, f"/application-profiles/{profile.id}/financing-plan", user


def program(key, **changes):
    return {
        "name": key.title(),
        "public_slug": key,
        "program_key": key,
        "confirmed": True,
        "scopes": [{"vertical": "main_street"}],
        **changes,
    }


@pytest.mark.asyncio
async def test_program_ucc_preference_is_staff_only_and_can_be_cleared(staff):
    api, plan_path, user = staff
    created = await api.post(CATALOG, json=program("equipment", new_loan_ucc=True))
    assert created.status_code == 201, created.text
    assert created.json()[0]["new_loan_ucc"] is True
    created = await api.post(CATALOG, json=program("bridge"))
    assert created.status_code == 201
    assert {item["name"]: item["new_loan_ucc"] for item in created.json()} == {
        "Equipment": True,
        "Bridge": None,
    }
    public = await api.get("/public/funding-programs")
    assert public.status_code == 200
    assert all("new_loan_ucc" not in item for item in public.json())
    path = CATALOG + "/equipment"
    assert (await api.patch(path, json={"name": "Equipment 2", "confirmed": True})).is_success
    assert (await api.get(plan_path)).json()["new_loan_ucc_by_program"] == {"equipment": True}
    for value in (False, None):
        assert (await api.patch(path, json={"new_loan_ucc": value, "confirmed": True})).is_success
        rows = (await api.get(CATALOG)).json()
        assert next(p for p in rows if p["program_key"] == "equipment")["new_loan_ucc"] is value
        expected = {"equipment": False} if value is False else {}
        assert (await api.get(plan_path)).json()["new_loan_ucc_by_program"] == expected
    invalid = await api.patch(path, json={"new_loan_ucc": "yes", "confirmed": True})
    assert invalid.status_code == 422
    user.role = Role.LOAN_EXEC
    denied = await api.patch(path, json={"new_loan_ucc": True, "confirmed": True})
    assert denied.status_code == 403


@pytest.mark.asyncio
async def test_retiring_program_preserves_policy_but_drops_it_from_planner(staff):
    api, plan_path, _ = staff
    assert (await api.post(CATALOG, json=program("capital", new_loan_ucc=False))).is_success
    assert (await api.get(plan_path)).json()["new_loan_ucc_by_program"] == {"capital": False}
    retired = await api.post(
        CATALOG + "/capital/retire",
        json={"retired": True, "confirmed": True, "reason": "Product is no longer available"},
    )
    assert retired.is_success, retired.text
    assert retired.json()[0]["new_loan_ucc"] is False
    assert (await api.get(plan_path)).json()["new_loan_ucc_by_program"] == {}
