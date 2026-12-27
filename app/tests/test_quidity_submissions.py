import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.quidity_submission import QuiditySubmission
from app.schemas.quidity_submission import ManualSubmission, QuidityApplication, SafeValidationRoute
from app.services import quidity_client as client
from app.services import quidity_submissions as service
from app.tests._sqlite_schema import sqlite_session, sqlite_template


def application(**changes):
    address = {"line1": "100 Example Street", "city": "Austin", "state": "TX", "zip": "78701"}
    data = {
        "business": {
            "legal_name": "Synthetic Test Company",
            "tax_id": "12-3456789",
            "entity_type": "llc",
            "address": address,
            "phone": "+1 (202) 555-0104",
            "email": "test@example.com",
        },
        "contact": {"first_name": "Test", "last_name": "Applicant", "phone": "2025550104"},
        "loan": {
            "amount_requested": 25000,
            "annual_revenue": 500000,
            "purpose": "purchase_inventory",
        },
        "owners": [
            {
                "first_name": "Test",
                "last_name": "Applicant",
                "ownership_percentage": 100,
                "date_of_birth": "1980-01-01",
                "ssn": "123-45-6789",
                "email": "test@example.com",
                "phone": "2025550104",
                "home_address": {**address, "line1": "10 Private Home Lane"},
            }
        ],
    }
    data.update(changes)
    return data


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "quidity_submissions")


@pytest.fixture
async def db(database, tmp_path, monkeypatch):
    from app.services import quidity_prefill

    async with sqlite_session(database, tmp_path) as session:
        monkeypatch.setattr(
            service, "SessionLocal", lambda: AsyncSession(session.bind, expire_on_commit=False)
        )
        cipher = AESGCM(AESGCM.generate_key(bit_length=256))
        monkeypatch.setattr(service.secure_ssns, "_file_cipher", lambda *args, **kwargs: cipher)
        monkeypatch.setattr(service.secure_ssns, "configured", lambda: True)
        monkeypatch.setattr(
            quidity_prefill,
            "get_settings",
            lambda: SimpleNamespace(
                resource_token_secret="synthetic-quidity-prefill-reference-key-for-tests",
                clerk_secret_key="",
            ),
        )
        monkeypatch.setattr(
            client,
            "get_settings",
            lambda: SimpleNamespace(
                quidity_flex_api_key="qd_test_synthetic",
                quidity_partner_base_url=client.SANDBOX_URL,
            ),
        )
        yield session


async def queued(db):
    profile = ApplicationProfile(vertical="main_street")
    db.add(profile)
    await db.flush()
    row = await service.enqueue(
        db, profile, QuidityApplication.model_validate(application()), source="test"
    )
    return profile, row


def accepted(reference="QDS-SYNTHETIC"):
    return {
        "request_id": "req_synthetic",
        "data": {
            "reference_id": reference,
            "environment": "sandbox",
            "status": "pending_info_docs",
            "underwriting_readiness": {
                "ready": False,
                "missing_required": ["At least one business bank statement"],
                "recommended": ["Driver's License", "Voided Check"],
            },
        },
    }


def test_validation_identifiers_and_vendor_limits():
    model = QuidityApplication.model_validate(application())
    assert model.business.phone == "2025550104"
    assert "123456789" not in repr(model) and "123-45-6789" not in model.model_dump_json()
    assert model.wire()["owners"][0]["ssn"] == "123456789"
    changed = application()
    changed["owners"][0]["ssn"] = "987654321"
    assert service.application_hash(model) != service.application_hash(
        QuidityApplication.model_validate(changed)
    )
    for bad in (4999, 250001):
        data = application()
        data["loan"]["amount_requested"] = bad
        with pytest.raises(ValidationError):
            QuidityApplication.model_validate(data)
    data = application()
    data["owners"][0]["ownership_percentage"] = 49
    with pytest.raises(ValidationError, match="Combined owner"):
        QuidityApplication.model_validate(data)
    data["owners"][0]["ownership_percentage"] = 100
    data["owners"][0]["date_of_birth"] = "2020-01-01"
    with pytest.raises(ValidationError, match="18 years"):
        QuidityApplication.model_validate(data)


@pytest.mark.asyncio
async def test_validation_response_never_echoes_rejected_sensitive_input():
    app = FastAPI()
    app.router.route_class = SafeValidationRoute

    @app.post("/test")
    async def submit(payload: ManualSubmission):
        return {"ok": True}

    data = application()
    data["owners"][0]["ssn"] = "123-45-6789-INVALID"
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        response = await browser.post("/test", json={"application": data, "consent": True})
        assert response.status_code == 422
        assert "123-45-6789" not in response.text and '"input"' not in response.text
        response = await browser.post("/test", json={"application": application()})
        assert response.status_code == 422 and "123-45-6789" not in response.text
        data = application()
        data["business"]["tax_id"] = "000000000"
        response = await browser.post("/test", json={"application": data, "consent": True})
        assert (
            response.status_code == 422
            and "000000000" not in response.text
            and '"input"' not in response.text
        )


@pytest.mark.asyncio
async def test_snapshot_is_encrypted_and_does_not_dispatch_before_commit(db, monkeypatch):
    send = AsyncMock(return_value=accepted())
    monkeypatch.setattr(client, "create_application", send)
    profile, row = await queued(db)
    assert send.await_count == 0
    encrypted = row.encrypted_payload
    assert (
        b"123456789" not in encrypted
        and b"date_of_birth" not in encrypted
        and b"Test Applicant" not in encrypted
    )
    plaintext = await service.decrypt(profile.id, row.id, encrypted)
    assert plaintext["owners"][0]["ssn"] == "123456789"
    assert plaintext["external_reference_id"] == "QC-" + str(profile.id)
    identifier = row.id
    await db.rollback()
    await service.dispatch(identifier)
    send.assert_not_awaited()
    assert await db.scalar(select(func.count()).select_from(QuiditySubmission)) == 0


@pytest.mark.asyncio
async def test_concurrent_dispatch_and_public_retry_deliver_once(db, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def provider(*args):
        entered.set()
        await release.wait()
        return accepted()

    send = AsyncMock(side_effect=provider)
    monkeypatch.setattr(client, "create_application", send)
    profile, row = await queued(db)
    identifier, key = row.id, row.idempotency_key
    await db.commit()
    first = asyncio.create_task(service.dispatch(identifier))
    await asyncio.wait_for(entered.wait(), timeout=5)
    await service.dispatch(identifier)  # Already leased by the first sender.
    assert send.await_count == 1
    release.set()
    await first
    await db.refresh(row)
    assert row.status == "submitted" and row.reference_id == "QDS-SYNTHETIC"
    replay = await service.enqueue(
        db, profile, QuidityApplication.model_validate(application()), source="test"
    )
    assert replay.id == identifier and replay.idempotency_key == key
    await db.commit()
    await service.dispatch(identifier)
    assert send.await_count == 1
    assert service.summary(row)["missing_required"] == ["At least one business bank statement"]


@pytest.mark.asyncio
async def test_timeout_retry_keeps_frozen_payload_and_provider_key(db, monkeypatch):
    send = AsyncMock(side_effect=[client.QuidityError("network_error", True), accepted()])
    monkeypatch.setattr(client, "create_application", send)
    profile, row = await queued(db)
    identifier, key, fingerprint = row.id, row.idempotency_key, row.payload_hash
    await db.commit()
    await service.dispatch(identifier)
    await db.refresh(row)
    assert row.status == "retry_pending" and service.summary(row)["can_retry"]
    altered = application()
    altered["loan"]["amount_requested"] = 26000
    with pytest.raises(HTTPException, match="saved Quidity"):
        await service.enqueue(
            db, profile, QuidityApplication.model_validate(altered), source="test"
        )
    await service.retry(db, profile)
    await db.commit()
    await service.dispatch(identifier)
    await db.refresh(row)
    assert (
        row.status == "submitted" and row.idempotency_key == key and row.payload_hash == fingerprint
    )
    assert send.await_args_list[0].args == send.await_args_list[1].args


@pytest.mark.asyncio
async def test_permanent_validation_allows_explicit_correction_but_duplicates_do_not(
    db, monkeypatch
):
    send = AsyncMock(side_effect=client.QuidityError("validation_error", False, "req_bad"))
    monkeypatch.setattr(client, "create_application", send)
    profile, row = await queued(db)
    key = row.idempotency_key
    await db.commit()
    await service.dispatch(row.id)
    await db.refresh(row)
    assert row.status == "needs_attention" and service.summary(row)["can_correct"]
    with pytest.raises(HTTPException, match="correct"):
        await service.retry(db, profile)
    altered = application()
    altered["loan"]["purpose"] = "expansion"
    await service.enqueue(db, profile, QuidityApplication.model_validate(altered), source="test")
    assert row.idempotency_key != key and row.status == "queued"
    await db.commit()
    send.side_effect = client.QuidityError("duplicate_application", False, "req_duplicate")
    await service.dispatch(row.id)
    await db.refresh(row)
    assert row.status == "needs_attention" and not service.summary(row)["can_correct"]
    await service.drain_pending()
    assert send.await_count == 2
    with pytest.raises(HTTPException, match="saved Quidity"):
        await service.enqueue(
            db, profile, QuidityApplication.model_validate(application()), source="test"
        )


@pytest.mark.asyncio
async def test_expired_worker_claim_recovers_using_same_snapshot(db, monkeypatch):
    send = AsyncMock(return_value=accepted())
    monkeypatch.setattr(client, "create_application", send)
    _, row = await queued(db)
    row.status, row.claimed_at = "sending", datetime.now(UTC) - timedelta(minutes=6)
    await db.commit()
    await service.drain_pending()
    await db.refresh(row)
    assert row.status == "submitted" and send.await_count == 1


@pytest.mark.asyncio
async def test_transport_classifies_safe_errors_and_never_follows_redirects(monkeypatch):
    monkeypatch.setattr(
        client,
        "get_settings",
        lambda: SimpleNamespace(
            quidity_flex_api_key="qd_test_synthetic", quidity_partner_base_url=client.SANDBOX_URL
        ),
    )
    actual = httpx.AsyncClient
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers["Idempotency-Key"] == "fixed-key"
        return httpx.Response(
            429,
            headers={"Retry-After": "120", "X-Request-Id": "req_safe"},
            json={
                "success": False,
                "error": {"code": "rate_limited", "message": "sensitive 123456789"},
            },
        )

    monkeypatch.setattr(
        client.httpx,
        "AsyncClient",
        lambda **kwargs: actual(transport=httpx.MockTransport(handler), **kwargs),
    )
    with pytest.raises(client.QuidityError) as error:
        await client.create_application({"synthetic": True}, "fixed-key", "sandbox")
    assert (
        error.value.retryable
        and error.value.retry_after == 120
        and error.value.request_id == "req_safe"
    )
    assert "123456789" not in str(error.value) and len(requests) == 1
    monkeypatch.setattr(
        client,
        "get_settings",
        lambda: SimpleNamespace(
            quidity_flex_api_key="qd_live_synthetic", quidity_partner_base_url=client.SANDBOX_URL
        ),
    )
    assert not client.configured()
    with pytest.raises(client.QuidityError, match="not_configured"):
        await client.create_application({}, "fixed-key", "sandbox")


def public_application(**changes):
    data = application(**changes)
    for person in (data["contact"], data["owners"][0]):
        person.update(first_name="Avery", last_name="Reed")
    return data


def public_form(program="small_business_fast_working_capital"):
    data = {
        "program_key": program,
        "requested_amount": 25000,
        "full_name": "Avery Reed",
        "business_name": "Synthetic Test Company",
        "email": "test@example.com",
        "phone": "2025550104",
        "email_consent": True,
        "sms_consent": True,
        "industry_description": "Engineering services",
        "naics_code": "541330",
        "idempotency_key": str(uuid4()),
    }
    if program == "small_business_fast_working_capital":
        capture = public_application()
        capture["loan"]["amount_requested"] = 50000
        data.update(requested_amount=50000, quidity_application=capture, quidity_consent=True)
    return data


def public_app(db, monkeypatch, enabled=True):
    from app.routers import small_business_loans as loans

    monkeypatch.setattr(
        loans, "get_settings", lambda: SimpleNamespace(quidity_public_enabled=enabled)
    )
    loans._STARTS.clear()
    app = FastAPI()
    app.include_router(loans.router)
    app.dependency_overrides[loans.get_db] = lambda: db
    return app


@pytest.mark.asyncio
async def test_public_capture_uses_advertised_range_and_does_not_require_industry(db, monkeypatch):
    from app.tests.test_small_business_catalog_seed import migrate

    await db.run_sync(migrate)
    await db.commit()
    app = public_app(db, monkeypatch)
    send = AsyncMock(return_value=accepted())
    monkeypatch.setattr(client, "create_application", send)
    url = "/public/small-business-loans/reviews"
    data = public_form()
    del data["industry_description"], data["naics_code"]
    other_program = public_form("small_business_ez_term")
    del other_program["industry_description"], other_program["naics_code"]

    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        for amount in (49999, 250001):
            data["requested_amount"] = data["quidity_application"]["loan"]["amount_requested"] = amount
            assert (await browser.post(url, json=data)).status_code == 422
        assert (await browser.post(url, json=other_program)).status_code == 422
        send.assert_not_awaited()
        assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 0

    for client_net, amount in enumerate((50000, 250000), start=1):
        data["idempotency_key"] = str(uuid4())
        data["email"] = f"applicant-{amount}@example.com"
        data["requested_amount"] = data["quidity_application"]["loan"]["amount_requested"] = amount
        transport = ASGITransport(app, client=(f"192.0.2.{client_net}", 50000))
        async with AsyncClient(transport=transport, base_url="http://test") as browser:
            result = await browser.post(url, json=data)
            assert result.status_code == 201, result.text

    assert send.await_count == 2


@pytest.mark.asyncio
async def test_public_submission_commits_file_and_ciphertext_before_provider_and_replays(
    db, monkeypatch
):
    from app.models.application_profile import ApplicationOwner
    from app.routers import small_business_loans as loans
    from app.tests.test_small_business_catalog_seed import migrate

    await db.run_sync(migrate)
    await db.commit()
    app = public_app(db, monkeypatch)

    async def provider(payload, key, environment):
        # A separate connection sees all four records before the external request.
        async with service.SessionLocal() as other:
            for model in (
                Client,
                Bucket,
                PublicUnderwritingIntake,
                ApplicationProfile,
                QuiditySubmission,
            ):
                assert await other.scalar(select(func.count()).select_from(model)) == 1
        assert payload["product"] == "two_year_term_loan" and environment == "sandbox"
        assert payload["owners"][0]["ssn"] == "123456789"
        return accepted()

    send = AsyncMock(side_effect=provider)
    monkeypatch.setattr(client, "create_application", send)
    data = public_form()
    data["requested_amount"] = data["quidity_application"]["loan"]["amount_requested"] = 25000
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        with monkeypatch.context() as previous_terms:
            previous_terms.setattr(loans, "ULTRAFLEX_PUBLIC_MIN_AMOUNT", 25000)
            response = await browser.post("/public/small-business-loans/reviews", json=data)
        assert response.status_code == 201, response.text
        receipt = response.json()
        assert receipt["quidity_submission"]["status"] == "submitted"
        assert receipt["quidity_submission"]["reference_id"] == "QDS-SYNTHETIC"
        assert "123456789" not in response.text and "date_of_birth" not in response.text
        replay = await browser.post("/public/small-business-loans/reviews", json=data)
        assert replay.status_code == 201 and replay.json() == receipt
        assert send.await_count == 1
        changed = deepcopy(data)
        changed["quidity_application"]["owners"][0]["ssn"] = "987654321"
        conflict = await browser.post("/public/small-business-loans/reviews", json=changed)
        assert conflict.status_code == 409 and send.await_count == 1
    intake = await db.scalar(select(PublicUnderwritingIntake))
    assert "quidity_application" not in intake.intake_state["small_business_loan_facts"]
    assert "quidity_consent" not in intake.intake_state["small_business_loan_facts"]
    assert "123456789" not in json.dumps(intake.intake_state)
    activities = list(await db.scalars(select(Activity)))
    assert "123456789" not in json.dumps([a.payload for a in activities])
    owner = await db.scalar(select(ApplicationOwner))
    assert owner.first_name == "Avery" and owner.ownership_pct == 100
    assert (
        owner.dob is None
        and owner.street is None
        and owner.city is None
        and owner.state is None
        and owner.zip is None
    )
    assert "1980-01-01" not in json.dumps(intake.intake_state)
    assert "10 Private Home Lane" not in json.dumps(intake.intake_state)
    assert loans._request_values(loans.LoanReviewRequest.model_validate(data))[
        "quidity_application_hash"
    ]


@pytest.mark.asyncio
async def test_public_provider_failure_preserves_internal_file_and_retry_status(db, monkeypatch):
    from app.tests.test_small_business_catalog_seed import migrate

    await db.run_sync(migrate)
    await db.commit()
    app = public_app(db, monkeypatch)
    monkeypatch.setattr(
        client,
        "create_application",
        AsyncMock(side_effect=client.QuidityError("network_error", True)),
    )
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        response = await browser.post("/public/small-business-loans/reviews", json=public_form())
        assert response.status_code == 201
        assert response.json()["quidity_submission"]["status"] == "retry_pending"
    assert await db.scalar(select(func.count()).select_from(ApplicationProfile)) == 1
    assert await db.scalar(select(func.count()).select_from(QuiditySubmission)) == 1


@pytest.mark.asyncio
async def test_public_flag_legacy_scope_and_sensitive_validation(db, monkeypatch):
    from app.tests.test_small_business_catalog_seed import migrate

    await db.run_sync(migrate)
    await db.commit()
    send = AsyncMock(return_value=accepted())
    monkeypatch.setattr(client, "create_application", send)
    app = public_app(db, monkeypatch, enabled=False)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        disabled = await browser.post("/public/small-business-loans/reviews", json=public_form())
        assert disabled.status_code == 503
        legacy = public_form()
        legacy.pop("quidity_application")
        legacy.pop("quidity_consent")
        accepted_legacy = await browser.post("/public/small-business-loans/reviews", json=legacy)
        assert (
            accepted_legacy.status_code == 201
            and accepted_legacy.json()["quidity_submission"] is None
        )
    app = public_app(db, monkeypatch, enabled=True)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        missing = await browser.post("/public/small-business-loans/reviews", json=legacy)
        assert missing.status_code == 422
        wrong = public_form()
        wrong["program_key"] = "small_business_jumbo_term"
        response = await browser.post("/public/small-business-loans/reviews", json=wrong)
        assert response.status_code == 422 and "123-45-6789" not in response.text
        no_consent = public_form()
        del no_consent["quidity_consent"]
        response = await browser.post("/public/small-business-loans/reviews", json=no_consent)
        assert response.status_code == 422 and "123-45-6789" not in response.text
        other = await browser.post(
            "/public/small-business-loans/reviews", json=public_form("small_business_jumbo_term")
        )
        assert other.status_code == 201 and other.json()["quidity_submission"] is None
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_public_internal_transaction_failure_never_calls_provider(db, monkeypatch):
    from app.routers import small_business_loans as loans
    from app.tests.test_small_business_catalog_seed import migrate

    await db.run_sync(migrate)
    await db.commit()
    app = public_app(db, monkeypatch)
    send = AsyncMock(return_value=accepted())
    monkeypatch.setattr(client, "create_application", send)
    monkeypatch.setattr(
        loans.application_profiles,
        "provision_profile_for_intake",
        AsyncMock(side_effect=RuntimeError("synthetic failure")),
    )
    async with AsyncClient(
        transport=ASGITransport(app, raise_app_exceptions=False), base_url="http://test"
    ) as browser:
        response = await browser.post("/public/small-business-loans/reviews", json=public_form())
        assert response.status_code == 500
    await db.rollback()  # The production get_db dependency performs this rollback.
    send.assert_not_awaited()
    for model in (Client, Bucket, PublicUnderwritingIntake, ApplicationProfile, QuiditySubmission):
        assert await db.scalar(select(func.count()).select_from(model)) == 0


def manual_app(db, user=None):
    from app.deps import get_current_user
    from app.routers import quidity_submissions as routes

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_db] = lambda: db
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    return app


@pytest.mark.asyncio
async def test_manual_routes_require_underwriter_and_file_access(db, monkeypatch):
    from app.enums import Role
    from app.routers import quidity_submissions as routes

    profile = ApplicationProfile(vertical="main_street")
    db.add(profile)
    await db.commit()
    send = AsyncMock(return_value=accepted())
    monkeypatch.setattr(client, "create_application", send)
    for user in (
        None,
        SimpleNamespace(role=Role.CLIENT, id=uuid4()),
        SimpleNamespace(role=Role.BROKER, id=uuid4()),
    ):
        async with AsyncClient(
            transport=ASGITransport(manual_app(db, user)), base_url="http://test"
        ) as browser:
            for method in ("GET", "POST"):
                response = await browser.request(
                    method,
                    f"/application-profiles/{profile.id}/quidity",
                    json={} if method == "POST" else None,
                )
                assert response.status_code in {401, 403}
    user = SimpleNamespace(role=Role.LOAN_EXEC, id=uuid4())
    guard = AsyncMock(side_effect=HTTPException(404, "Application file not found"))
    monkeypatch.setattr(routes.application_profiles, "load_profile", guard)
    async with AsyncClient(
        transport=ASGITransport(manual_app(db, user)), base_url="http://test"
    ) as browser:
        response = await browser.post(
            f"/application-profiles/{profile.id}/quidity",
            json={"application": public_application(), "consent": True},
        )
        assert response.status_code == 404
    assert guard.await_args.args == (db, profile.id, user)
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_submit_reads_safe_draft_and_retries_frozen_snapshot(db, monkeypatch):
    from app.enums import Role

    profile = ApplicationProfile(vertical="main_street")
    db.add(profile)
    await db.commit()
    user = SimpleNamespace(role=Role.LOAN_EXEC, id=uuid4())
    app = manual_app(db, user)
    send = AsyncMock(side_effect=[client.QuidityError("network_error", True), accepted()])
    monkeypatch.setattr(client, "create_application", send)
    url = f"/application-profiles/{profile.id}/quidity"
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        draft = await browser.get(url)
        assert draft.status_code == 200 and draft.headers["cache-control"] == "no-store"
        assert (
            draft.json()["submission"] is None
            and "business.tax_id" in draft.json()["missing_fields"]
        )
        no_saved = await browser.post(url, json={})
        assert no_saved.status_code == 422
        bad = await browser.post(url, json={"application": public_application()})
        assert bad.status_code == 422 and "123-45-6789" not in bad.text
        for source in ("contact", "owners"):
            invalid = public_application()
            person = invalid["owners"][0] if source == "owners" else invalid["contact"]
            person.update(first_name="UltraFlex", last_name="applicant")
            denied = await browser.post(url, json={"application": invalid, "consent": True})
            assert denied.status_code == 422
            assert "123-45-6789" not in denied.text and "UltraFlex" not in denied.text
            assert (await browser.get(url)).json()["submission"] is None
            send.assert_not_awaited()
        response = await browser.post(url, json={"application": public_application(), "consent": True})
        assert response.status_code == 200, response.text
        assert response.json()["submission"]["status"] == "retry_pending"
        assert response.json()["draft"]["owners"][0]["ssn"] == ""
        assert response.json()["draft"]["business"]["tax_id"] == "123456789"
        retry = await browser.post(url, json={})
        assert retry.status_code == 200 and retry.json()["submission"]["status"] == "submitted"
        assert retry.json()["submission"]["reference_id"] == "QDS-SYNTHETIC"
        replay = await browser.post(url, json={})
        assert replay.status_code == 200 and send.await_count == 2
    assert send.await_args_list[0].args == send.await_args_list[1].args


@pytest.mark.asyncio
async def test_manual_prefill_uses_guarded_canonical_ein_without_revealing_ssns(db, monkeypatch):
    from app.models.application_profile import ApplicationExtractedFact
    from app.services import business_ein

    profile = ApplicationProfile(vertical="main_street")
    db.add(profile)
    await db.flush()
    db.add(
        ApplicationExtractedFact(
            profile_id=profile.id,
            field_key=business_ein.FIELD,
            extraction_method=business_ein.MANUAL_METHOD,
            status="accepted",
            value={"value": "12-3456789"},
            normalized_value="12-3456789",
            reviewed_at=datetime.now(UTC),
        )
    )
    await db.commit()
    state = await service.state(db, profile)
    assert state["draft"]["business"]["tax_id"] == "12-3456789"
    assert state["draft"]["owners"] == []


@pytest.mark.asyncio
async def test_delivery_migration_up_down_has_ciphertext_and_unique_file_environment(db):
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect

    path = Path(__file__).resolve().parents[2] / "alembic/versions/0316_quidity_submissions.py"
    spec = importlib.util.spec_from_file_location("quidity_delivery_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    def verify(session):
        connection = session.connection()
        QuiditySubmission.__table__.drop(connection)
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        columns = {c["name"]: c for c in inspect(connection).get_columns("quidity_submissions")}
        assert "encrypted_payload" in columns and not columns["encrypted_payload"]["nullable"]
        assert "payload" not in columns and "ssn" not in columns
        uniques = inspect(connection).get_unique_constraints("quidity_submissions")
        assert any(set(c["column_names"]) == {"profile_id", "environment"} for c in uniques)
        assert any(c["column_names"] == ["idempotency_key"] for c in uniques)
        migration.downgrade()
        assert "quidity_submissions" not in inspect(connection).get_table_names()
        migration.upgrade()

    await db.run_sync(verify)
