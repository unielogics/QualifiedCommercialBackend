"""Production Verify routing, identity binding, order replay and result boundaries."""

import json
from copy import deepcopy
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
from app.models.bucket import Bucket
from app.models.middesk_verify import MiddeskVerifyRun
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import middesk_verify as routes
from app.services import middesk_verify as service
from app.services import middesk_verify_client as provider
from app.services.business_profile import of_intake
from app.tests import _sqlite_schema  # noqa: F401  (register SQLite JSONB support)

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
    saved = service._read_identity(await service._load_intake(db, profile))
    assert saved.model_dump(exclude_none=True) == BUSINESS
    assert service._read_identity(await service._load_intake(db, SimpleNamespace(intake_id=None))) is None
    blank_name = service._read_identity(SimpleNamespace(business_name="   ", intake_state=None))
    assert blank_name is not None and blank_name.legal_name is None
    assert service._read_identity(SimpleNamespace(business_name="Known\x00Name", intake_state=None)) is None


@pytest.mark.parametrize(
    ("provider_outcome", "legacy_address", "missing_name"),
    [
        ("accepted", False, False),
        ("timeout", False, False),
        ("accepted", True, False),
        ("timeout", True, False),
        ("rejected", True, False),
        ("accepted", False, True),
        ("accepted", True, True),
        ("rejected", True, True),
    ],
)
async def test_review_order_and_refresh_use_only_the_exact_saved_identity(
    configured, monkeypatch, tmp_path, provider_outcome, legacy_address, missing_name,
):
    profile_id, _settings = configured
    operator = SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN)
    profile = SimpleNamespace(id=profile_id, intake_id=uuid4())
    bucket_id = uuid4()
    business_id = uuid4()
    calls = []
    correlation = None
    complete = False
    stale = False
    saved_address = None if legacy_address else BUSINESS["address"]
    declared = {"street": BUSINESS["address"]["address_line1"]}
    if not legacy_address:
        declared.update(city="Newark", state="NJ", zip="07102")
    original_state = {"business_profile": declared, "desk_facts": {"industry": "other"}, "independent_fact": True}

    async def load_profile(db, requested_id, user):
        assert requested_id == profile_id and user is operator
        return profile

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
            if provider_outcome == "timeout":
                raise httpx.ReadTimeout("provider did not confirm")
            if provider_outcome == "rejected":
                return httpx.Response(403)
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
            await connection.run_sync(PublicUnderwritingIntake.__table__.create)
            await connection.run_sync(Bucket.__table__.create)
        async with session.begin() as db:
            db.add(Bucket(id=bucket_id, name="Fixture room", name_sync_mode="linked"))
            db.add(PublicUnderwritingIntake(
                id=profile.intake_id,
                bucket_id=bucket_id,
                token_hash=str(uuid4()),
                full_name="Fixture owner",
                email="fixture@example.test",
                business_name=None if missing_name else BUSINESS["legal_name"],
                intake_state=deepcopy(original_state),
            ))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            request = {"request_id": str(uuid4()), "confirmed": True, "business": BUSINESS}
            assert (await client.get(other)).json()["block_reason"] == "pilot_file_required"
            assert (await client.post(other + "/runs", json=request)).status_code == 404
            operator.role = Role.DEALER_PARTNER
            assert (await client.get(path)).status_code == 403
            assert (await client.post(path + "/runs", json=request)).status_code == 403
            if missing_name:
                operator.role = Role.LOAN_EXEC
                assert (await client.get(path)).json()["block_reason"] == "business_identity_required"
                assert (await client.post(path + "/runs", json=request)).status_code == 403
            operator.role = Role.SUPER_ADMIN
            state = await client.get(path)
            revision = state.json()["identity_revision"]
            assert len(revision) == 64
            assert state.json() == {
                "enabled": True, "block_reason": None,
                "business": {
                    "legal_name": None if missing_name else BUSINESS["legal_name"],
                    "address": saved_address,
                    "address_defaults": {"address_line1": declared["street"]} if legacy_address else None,
                },
                "identity_revision": revision,
                "run": None,
            }
            assert state.headers["cache-control"] == "private, no-store"
            assert (await client.post(path + "/runs", json={**request, "confirmed": False})).status_code == 422
            if not missing_name:
                assert (await client.post(path + "/runs", json={
                    **request, "business": {**BUSINESS, "legal_name": "An arbitrary other business"},
                })).status_code == 409
            else:
                async with session.begin() as db:
                    intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
                    intake.business_name = "Name saved by another operator"
                assert (await client.post(path + "/runs", json={**request, "identity_revision": revision})).status_code == 409
                async with session.begin() as db:
                    intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
                    assert intake.business_name == "Name saved by another operator"
                    intake.business_name = None
            assert (await client.post(path + "/runs", json={
                **request, "business": {**BUSINESS, "tin": "123456789"},
            })).status_code == 422
            # A complete business address saved after the operator opened the
            # review is authoritative, including on the legacy/manual path.
            async with session.begin() as db:
                intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
                intake.intake_state = {**original_state, "desk_facts": {"business_street": "Different saved address"}}
            assert (await client.post(path + "/runs", json=request)).status_code == 409
            async with session.begin() as db:
                intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
                assert of_intake(intake)["street"] == "Different saved address"
                intake.intake_state = {**original_state, "desk_facts": {"business_street": None}}
            # With a review revision, a deliberate clear is also stale.
            request["identity_revision"] = revision
            assert (await client.post(path + "/runs", json=request)).status_code == 409
            async with session.begin() as db:
                intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
                assert of_intake(intake)["street"] is None
                assert await db.scalar(select(func.count(MiddeskVerifyRun.id))) == 0
                intake.intake_state = deepcopy(original_state)
            assert calls == []

            # Staff who can run Verify may fill missing fields on the scoped
            # file. The same endpoint cannot change already saved components.
            operator.role = Role.SUPER_ADMIN if missing_name else Role.LOAN_EXEC
            if provider_outcome == "rejected":
                # An older dashboard can still claim a verification during rollout.
                del request["identity_revision"]
            create = await client.post(path + "/runs", json=request)
            assert create.status_code == 200, create.text
            run = create.json()
            expected_status = {"accepted": "pending", "timeout": "submission_unconfirmed", "rejected": "failed"}
            assert run["status"] == expected_status[provider_outcome]
            assert run["business_address_saved"] is legacy_address
            assert run["business_name_saved"] is missing_name
            assert (await client.post(path + "/runs", json=request)).json()["id"] == run["id"]
            assert (await client.post(path + "/runs", json={**request, "request_id": str(uuid4())})).status_code == 409
            assert calls == [("POST", "/v1/businesses")]

            run_path = path + f"/runs/{run['id']}"
            assert (await client.get(run_path + "/report.pdf")).status_code == 404
            assert (await client.post(f"{path}/runs/{uuid4()}/refresh")).status_code == 404
            complete = True
            refreshed = (await client.post(run_path + "/refresh")).json()
            if provider_outcome != "accepted":
                assert refreshed["status"] == expected_status[provider_outcome]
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
            intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
            assert intake.business_name == BUSINESS["legal_name"]
            bucket = await db.get(Bucket, bucket_id)
            assert bucket.name == (BUSINESS["legal_name"] if missing_name else "Fixture room")
            assert bucket.client_name == (BUSINESS["legal_name"] if missing_name else None)
            mapped = of_intake(intake)
            assert {key: mapped[key] for key in ("street", "city", "state", "zip")} == {
                "street": BUSINESS["address"]["address_line1"], "city": "Newark", "state": "NJ", "zip": "07102",
            }
            expected_desk = {"industry": "other"}
            if legacy_address:
                expected_desk.update(business_city="Newark", business_state="NJ", business_zip="07102")
            assert intake.intake_state == {**original_state, "desk_facts": expected_desk}
    finally:
        await engine.dispose()