"""Production Verify routing, identity binding, order replay and result boundaries."""

import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.middesk_verify import MiddeskVerifyRun
from app.routers import middesk_verify as routes
from app.schemas.middesk_verify import VerifyIdentity
from app.services import middesk_verify as service
from app.services import middesk_verify_client as provider

BUSINESS = {
    "legal_name": "Example Verification Fixture LLC",
    "address": {
        "address_line1": "123 Example Avenue",
        "city": "Newark",
        "state": "NJ",
        "postal_code": "07102",
    },
}
KEY = "mk_live_noncredential_fixture"
PDF = b"%PDF-synthetic-verify-report"


@pytest.fixture
def configured(monkeypatch):
    profile_id = uuid4()
    settings = Settings(
        _env_file=None, middesk_verify_enabled=True,
        middesk_verify_profile_ids=str(profile_id), middesk_production_key=KEY,
    )
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(provider, "get_settings", lambda: settings)
    return profile_id, settings


def test_verify_is_independent_of_prefill_and_rejects_test_keys(configured):
    profile_id, settings = configured
    assert not settings.middesk_prefill_enabled
    assert not settings.middesk_partner_prefill_enabled
    assert service.configuration_issue(profile_id) is None
    settings.middesk_verify_enabled = False
    assert service.configuration_issue(profile_id) == "production_disabled"
    settings.middesk_verify_enabled = True
    settings.middesk_verify_api_key = Settings(middesk_verify_api_key="mk_test_synthetic_only").middesk_verify_api_key
    assert service.configuration_issue(profile_id) == "credential_required"
    settings.middesk_verify_profile_ids += ",invalid"
    assert service.configuration_issue(profile_id) == "pilot_file_required"


async def test_saved_business_favors_neither_a_contact_nor_stale_draft_address():
    class FakeSession:
        async def scalar(self, statement):
            assert "public_underwriting_intakes" in str(statement)
            return SimpleNamespace(
                business_name=BUSINESS["legal_name"], full_name="Do not use the contact",
                intake_state={
                    "business_profile": {"street": "Older street", "city": "Newark", "state": "NJ", "zip": "07102"},
                    "desk_facts": {"business_street": BUSINESS["address"]["address_line1"]},
                },
            )

    db = FakeSession()
    profile = SimpleNamespace(intake_id=uuid4())
    saved = await service.saved_business(db, profile)
    assert saved.model_dump() == BUSINESS
    assert await service.saved_business(db, SimpleNamespace(intake_id=None)) is None


@pytest.mark.parametrize(("uncertain", "legacy_address"), [(False, False), (True, False), (False, True)])
async def test_review_order_and_refresh_use_only_the_exact_saved_identity(
    configured, monkeypatch, tmp_path, uncertain, legacy_address,
):
    profile_id, _settings = configured
    operator = SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN)
    profile = SimpleNamespace(id=profile_id, intake_id=uuid4())
    business_id = uuid4()
    calls = []
    correlation = None
    complete = False
    stale = False
    saved_address = None if legacy_address else BUSINESS["address"]

    async def load_profile(db, requested_id, user):
        assert requested_id == profile_id and user is operator
        return profile

    async def saved_business(db, requested_profile, *, lock=False):
        assert requested_profile is profile
        return VerifyIdentity.model_validate({**BUSINESS, "address": saved_address})

    def respond(request):
        nonlocal correlation
        assert request.url.host == "api.middesk.com"
        assert request.headers["authorization"] == f"Bearer {KEY}"
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            payload = json.loads(request.content)
            correlation = payload["external_id"]
            assert correlation.startswith("qc-verify-")
            assert payload == {
                "external_id": correlation, "unique_external_id": correlation,
                "name": BUSINESS["legal_name"], "addresses": [BUSINESS["address"]],
                "orders": [{"product": "business_verification_verify"}],
            }
            if uncertain:
                raise httpx.ReadTimeout("provider did not confirm")
        elif request.url.path.endswith("/pdf"):
            return httpx.Response(200, content=PDF, headers={"Content-Type": "application/pdf"})
        else:
            assert request.url.path == f"/v1/businesses/{business_id}"
        return httpx.Response(
            201 if request.method == "POST" else 200,
            json={
                "object": "business", "id": str(business_id),
                "external_id": correlation, "unique_external_id": correlation,
                "status": "in_review" if complete else "pending",
                "updated_at": "2026-12-13T12:00:00Z" if stale else "2026-12-14T12:00:00Z",
                "orders": [{
                    "product": "business_verification_verify", "business_id": str(business_id),
                    "status": "completed" if complete else "pending",
                }],
                "review": {"tasks": [
                    {"key": "name", "category": "name", "status": "success", "message": "Do not expose this"},
                    {"key": "address", "category": "address", "status": "success"},
                    {"key": "sos_active", "category": "sos", "status": "success"},
                    {"key": "tin", "category": "tin", "status": "success", "message": "123456789"},
                ]},
            },
        )

    monkeypatch.setattr(routes.profiles, "load_profile", load_profile)
    monkeypatch.setattr(service, "saved_business", saved_business)
    monkeypatch.setattr(
        service, "MiddeskVerifyClient",
        lambda: provider.MiddeskVerifyClient(transport=httpx.MockTransport(respond)),
    )
    dbfile = tmp_path / "production-verify.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{dbfile.as_posix()}")
    session = async_sessionmaker(engine, expire_on_commit=False)

    async def db_dependency():
        async with session() as db:
            yield db

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: operator
    app.dependency_overrides[get_db] = db_dependency
    path = f"/application-profiles/{profile_id}/middesk/production"
    other = f"/application-profiles/{uuid4()}/middesk/production"

    try:
        async with engine.begin() as connection:
            await connection.run_sync(MiddeskVerifyRun.__table__.create)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            request = {"request_id": str(uuid4()), "confirmed": True, "business": BUSINESS}
            assert (await client.get(other)).json()["block_reason"] == "pilot_file_required"
            assert (await client.post(other + "/runs", json=request)).status_code == 404
            operator.role = Role.DEALER_PARTNER
            assert (await client.get(path)).status_code == 403
            assert (await client.post(path + "/runs", json=request)).status_code == 403
            operator.role = Role.SUPER_ADMIN
            state = await client.get(path)
            assert state.json() == {
                "enabled": True, "block_reason": None,
                "business": {**BUSINESS, "address": saved_address}, "run": None,
            }
            assert state.headers["cache-control"] == "private, no-store"
            assert (await client.post(path + "/runs", json={**request, "confirmed": False})).status_code == 422
            assert (await client.post(path + "/runs", json={
                **request, "business": {**BUSINESS, "legal_name": "An arbitrary other business"},
            })).status_code == 409
            assert (await client.post(path + "/runs", json={
                **request, "business": {**BUSINESS, "tin": "123456789"},
            })).status_code == 422
            # A complete business address saved after the operator opened the
            # review is authoritative, including on the legacy/manual path.
            before_review = saved_address
            saved_address = {**BUSINESS["address"], "address_line1": "Different saved address"}
            assert (await client.post(path + "/runs", json=request)).status_code == 409
            saved_address = before_review
            assert calls == []

            create = await client.post(path + "/runs", json=request)
            assert create.status_code == 200, create.text
            run = create.json()
            assert run["status"] == ("submission_unconfirmed" if uncertain else "pending")
            assert (await client.post(path + "/runs", json=request)).json()["id"] == run["id"]
            assert (await client.post(path + "/runs", json={**request, "request_id": str(uuid4())})).status_code == 409
            assert calls == [("POST", "/v1/businesses")]

            run_path = path + f"/runs/{run['id']}"
            assert (await client.get(run_path + "/report.pdf")).status_code == 404
            assert (await client.post(f"{path}/runs/{uuid4()}/refresh")).status_code == 404
            complete = True
            refreshed = (await client.post(run_path + "/refresh")).json()
            if uncertain:
                assert refreshed["status"] == "submission_unconfirmed"
                assert calls == [("POST", "/v1/businesses")]
            else:
                assert refreshed["status"] == "complete"
                assert refreshed["report_available"] is True
                assert {item["category"] for item in refreshed["findings"]} == {"name", "address", "registration"}
                assert all(item["status"] == "match" for item in refreshed["findings"])
                assert "123456789" not in json.dumps(refreshed)
                assert "Do not expose this" not in json.dumps(refreshed)
                assert str(business_id) not in json.dumps(refreshed)
                stale, complete = True, False
                later = await client.post(run_path + "/refresh")
                assert later.json()["status"] == "complete"
                attachment = await client.get(run_path + "/report.pdf")
                assert attachment.status_code == 200 and attachment.content == PDF
                assert attachment.headers["content-disposition"] == 'attachment; filename="middesk-verification.pdf"'
                assert attachment.headers["cache-control"] == "private, no-store"
                assert calls == [
                    ("POST", "/v1/businesses"), ("GET", f"/v1/businesses/{business_id}"),
                    ("GET", f"/v1/businesses/{business_id}"), ("GET", f"/v1/businesses/{business_id}/pdf"),
                ]
        async with session() as db:
            assert await db.scalar(select(func.count(MiddeskVerifyRun.id))) == 1
    finally:
        await engine.dispose()