"""Production Verify routing, identity binding, order replay and result boundaries."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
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
from app.models.middesk_sandbox import MiddeskSandboxRun
from app.models.middesk_verify import MiddeskVerifyAccess, MiddeskVerifyRun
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
    # This fixture omits the staff and alert tables covered by test_middesk_verify_alerts.
    monkeypatch.setattr("app.services.middesk_verify_alerts.notify_completion", AsyncMock())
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
    profile = SimpleNamespace(id=profile_id, intake_id=uuid4(), dealer_id=None)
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
        assert user is operator
        if requested_id != profile_id:
            return SimpleNamespace(id=requested_id, dealer_id=None, intake_id=None)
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
        elif request.url.path.endswith("/connections"):
            assert request.url.params["per_page"] == "50"
            return httpx.Response(200, json={"object": "list", "data": [], "total_count": 0})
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
            await connection.run_sync(MiddeskVerifyAccess.__table__.create)
            await connection.run_sync(MiddeskSandboxRun.__table__.create)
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
                "intake_id": str(profile.intake_id),
                "enabled": True, "products_enabled": True, "block_reason": None,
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
            if provider_outcome == "accepted":
                request["products"] = ["ucc_liens", "litigations"]
            create = await client.post(path + "/runs", json=request)
            assert create.status_code == 200, create.text
            run = create.json()
            expected_status = {"accepted": "pending", "timeout": "submission_unconfirmed", "rejected": "failed"}
            assert run["status"] == expected_status[provider_outcome]
            if provider_outcome == "accepted":
                assert run["sync"]["state"] == "pending" and run["sync"]["next_sync_at"]
            else:
                assert run["sync"] is None
            assert run["suggested_products"] == request.get("products", [])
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
                assert refreshed.pop("provider_business_id") == str(business_id)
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
                    ("GET", f"/v1/businesses/{business_id}/connections"),
                    ("GET", f"/v1/businesses/{business_id}"),
                    # The stale pending response must not trigger another connections fetch.
                    ("GET", f"/v1/businesses/{business_id}/pdf"),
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

@pytest.mark.parametrize("outcome", ["accepted", "already_ordered", "timeout", "rejected", "invalid_order"])
async def test_ucc_search_reuses_verify_and_keeps_exactly_one_reviewed_order(configured, monkeypatch, tmp_path, outcome):
    profile_id, _settings = configured
    operator = SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN)
    profile = SimpleNamespace(id=profile_id, intake_id=uuid4(), dealer_id=None)
    business_id, run_id, order_id = uuid4(), uuid4(), uuid4()
    provider_path = f"/v1/businesses/{business_id}"
    requests = []
    provider_order = None
    expose_filings = False
    order_seen = asyncio.Event()
    allow_response = asyncio.Event()

    async def load_profile(db, requested_id, user):
        assert requested_id == profile_id and user is operator
        return profile

    async def respond(request):
        nonlocal provider_order
        assert request.url.host == "api.middesk.com"
        assert request.headers["authorization"] == f"Bearer {KEY}"
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            assert request.url.path == provider_path + "/orders"
            assert json.loads(request.content) == {"product": "ucc_liens"}
            if outcome == "timeout":
                raise httpx.ReadTimeout("order outcome unknown")
            if outcome == "rejected":
                return httpx.Response(403)
            order_seen.set()
            await allow_response.wait()
            provider_order = {
                "object": "order", "id": str(order_id), "status": "created",
                "product": "ucc_liens", "business_id": str(business_id),
            }
            return httpx.Response(201, json=provider_order)
        if request.url.path == provider_path + "/connections":
            return httpx.Response(200, json={
                "object": "list", "total_count": 1, "has_more": False,
                "data": [{"name": "Connected Fixture LLC", "confidence": 0.8,
                          "connecting_people": [{"name": "Fictional Officer"}]}],
            })
        assert request.url.path == provider_path
        registration = {"type": "registration", "metadata": {"state": "NJ", "sensitive": "omit registry raw data"}}
        linked_lien = {"type": "lien", "metadata": {"state": "NJ"}}
        data = {
            "object": "business", "id": str(business_id), "external_id": f"qc-verify-{run_id}",
            "name": BUSINESS["legal_name"], "status": "in_review",
            "orders": [{"product": "business_verification_verify", "status": "completed", "business_id": str(business_id)}],
            "tin": {"tin": "12-3456789"},
            "review": {"tasks": [
                {"key": "sos_active", "category": "sos", "status": "success", "label": "Active registration", "sub_label": "Good standing"},
                {"key": "business_connections", "category": "business_connections", "status": "failure", "label": "Possible connections"},
                {"key": "tin_error", "category": "tin", "status": "warning", "label": "TIN 12-3456789", "message": "12-3456789"},
            ]},
            "names": [{"name": BUSINESS["legal_name"], "submitted": True, "sources": [registration, linked_lien]}],
            "addresses": [{**BUSINESS["address"], "sources": [linked_lien], "rating": {"risk_rating": "low"},
                           "location_count": 4, "deliverable": True}],
            "people": [{"name": "Fictional Officer", "titles": [{"title": "Manager"}], "sources": [registration],
                        "kyc": {"result": "omit KYC raw data"}}],
            "formation": {"formation_date": "2012-01-09", "formation_state": "NJ", "entity_type": "LLC"},
            "registrations": [{"name": BUSINESS["legal_name"], "state": "NJ", "sub_status": "GOOD_STANDING",
                               "registration_date": "2012-01-09", "file_number": "NJ-REG-1"}],
            "watchlist": {"hit_count": 0, "people": [{"match": "omit unselected watchlist evidence"}]},
        }
        if provider_order:
            data["orders"].append(provider_order)
        if not provider_order or expose_filings:
            data["liens"] = [{"type": "federal", "file_number": "tax-only"}]
        if expose_filings:
            data["liens"].append({
                "type": "ucc", "state": "NJ", "status": "open", "file_number": "UCC-FIXTURE-1",
                "filing_date": "2024-05-15", "lapse_date": "2029-05-15", "collateral_type": "Blanket",
                "secured_parties": [{"name": "Fixture Bank"}], "documents": [{"url": "https://example.test/private"}],
            })
        return httpx.Response(200, json=data)

    monkeypatch.setattr(routes.profiles, "load_profile", load_profile)
    monkeypatch.setattr(service, "MiddeskVerifyClient", lambda: provider.MiddeskVerifyClient(transport=httpx.MockTransport(respond)))
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'ucc.db').as_posix()}")
    session = async_sessionmaker(engine, expire_on_commit=False)

    async def db_dependency():
        async with session() as db:
            yield db

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: operator
    app.dependency_overrides[get_db] = db_dependency
    path = f"/application-profiles/{profile_id}/middesk/production"
    run_path = path + f"/runs/{run_id}"
    request_path = run_path + "/ucc"
    confirm = {"confirmed": True}
    provider_request = ("POST", provider_path + "/orders")

    try:
        async with engine.begin() as connection:
            await connection.run_sync(MiddeskVerifyAccess.__table__.create)
            await connection.run_sync(MiddeskSandboxRun.__table__.create)
            await connection.run_sync(MiddeskVerifyRun.__table__.create)
        async with session.begin() as db:
            db.add(MiddeskVerifyRun(id=run_id, profile_id=profile_id, requested_by_user_id=operator.id,
                                  request_id=uuid4(), reviewed_digest="0" * 64, status="complete", findings=[],
                                  provider_business_id=business_id))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            legacy = (await client.get(path)).json()["run"]
            assert legacy["details"] is None and legacy["ucc"] is None
            assert legacy["provider_business_id"] == str(business_id)
            operator.role = Role.DEALER_PARTNER
            assert (await client.post(request_path, json=confirm)).status_code == 403
            operator.role = Role.SUPER_ADMIN
            assert (await client.post(request_path, json={"confirmed": False})).status_code == 422
            assert requests == []

            refreshed = (await client.post(run_path + "/refresh")).json()
            assert refreshed["ucc"] == {"status": "not_ordered", "can_request": True, "filing_count": None, "filings": []}
            details = refreshed["details"]
            assert details["names"][0]["lien_source_states"] == ["NJ"]
            assert details["addresses"][0]["lien_source_count"] == 1
            assert details["addresses"][0]["risk_rating"] == "low" and details["addresses"][0]["location_count"] == 4
            assert details["people"][0]["titles"] == ["Manager"]
            assert details["registrations"][0]["sub_status"] == "GOOD_STANDING"
            assert details["watchlist_hit_count"] == 0 and details["connections_count"] == 1
            assert details["connections"][0]["people"] == ["Fictional Officer"]
            assert next(check for check in details["checks"] if check["category"] == "business_connections")["status"] == "review"
            assert "12-3456789" not in json.dumps(refreshed) and "omit " not in json.dumps(refreshed)
            assert provider_request not in requests

            ucc_order = {"object": "order", "id": str(order_id), "status": "completed",
                         "product": "ucc_liens", "business_id": str(business_id)}
            if outcome == "already_ordered":
                provider_order = {**ucc_order, "product": "liens"}
            elif outcome == "invalid_order":
                provider_order = {**ucc_order, "business_id": str(uuid4())}
            if outcome == "accepted":
                first = asyncio.create_task(client.post(request_path, json=confirm))
                try:
                    await asyncio.wait_for(order_seen.wait(), 5)
                    replay = await client.post(request_path, json=confirm)
                    assert replay.json()["ucc"]["status"] == "submitting"
                finally:
                    allow_response.set()
                response = await first
            else:
                response = await client.post(request_path, json=confirm)
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "private, no-store"
            expected = {"accepted": "pending", "already_ordered": "complete", "timeout": "submission_unconfirmed",
                        "rejected": "failed", "invalid_order": "unavailable"}[outcome]
            assert response.json()["ucc"]["status"] == expected
            assert response.json()["ucc"]["can_request"] is False
            assert (await client.post(request_path, json=confirm)).json()["ucc"]["status"] == expected
            assert requests.count(provider_request) == (0 if outcome in {"already_ordered", "invalid_order"} else 1)

            if outcome in {"accepted", "already_ordered", "timeout"}:
                provider_order = {**ucc_order, "product": "liens"} if outcome == "already_ordered" else ucc_order
                incomplete = (await client.post(run_path + "/refresh")).json()["ucc"]
                assert incomplete["status"] == "complete" and incomplete["filing_count"] is None
                expose_filings = True
                refreshed = (await client.post(run_path + "/refresh")).json()["ucc"]
                assert refreshed["status"] == "complete" and refreshed["filing_count"] == 1
                filing = refreshed["filings"][0]
                assert filing["filing_number"] == "UCC-FIXTURE-1" and filing["secured_parties"] == ["Fixture Bank"]
                assert filing["document_count"] == 1 and "https://" not in json.dumps(refreshed)
                expose_filings = False
                retained = (await client.post(run_path + "/refresh")).json()["ucc"]
                assert retained == refreshed
        async with session() as db:
            run = await db.get(MiddeskVerifyRun, run_id)
            expected_operator = None if outcome in {"already_ordered", "invalid_order"} else operator.id
            assert run.ucc_requested_by_user_id == expected_operator
            assert await db.scalar(select(func.count(MiddeskVerifyRun.id))) == 1
    finally:
        await engine.dispose()
