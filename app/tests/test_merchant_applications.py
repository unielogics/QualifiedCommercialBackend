"""Merchant submissions require owned, completed reports, without loan paperwork."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import func, select

from app.models.activity import Activity
from app.models.application_profile import ApplicationOwner, ApplicationProfile
from app.models.bucket import BucketFile, BucketRequestedDocument
from app.models.client import Client
from app.models.file_team_member import FileTeamMember
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import buckets
from app.routers import dealer_ai_intake as core
from app.routers import merchant_applications as router
from app.schemas.merchant_application import MerchantApplicationFields, MerchantApplicationStart
from app.services import application_programs, business_profile, email_marketing
from app.services import merchant_public_intake as service
from app.services.main_street_programs import compute_main_street_program_fit, documents_for
from app.tests._sqlite_schema import sqlite_session, sqlite_template

BASE = "/api/v1/public/merchant-processing/applications"
TOKEN_HEADER = "X-Merchant-Application-Token"


def form(**updates):
    return {"idempotency_key": str(uuid4()), "full_name": "Morgan Merchant", "business_name": "Example Shop",
            "industry": "Retail", "email": "merchant@example.com", "phone": "2025550104", "consent": True,
            "business_status": "existing", "report_basis": "monthly", "locale": "en", **updates}


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "merchant_applications")


@pytest.fixture
async def setup(database, tmp_path, monkeypatch):
    async with sqlite_session(database, tmp_path) as db:
        service._STARTS.clear()
        monkeypatch.setattr(service, "now", lambda: datetime(2026, 12, 14, 12, tzinfo=UTC))
        owner = SimpleNamespace(id=uuid4())
        monkeypatch.setattr("app.services.payment_authorization.primary_super_admin", AsyncMock(return_value=owner))
        events = AsyncMock()
        monkeypatch.setattr(service.file_events, "emit", events)
        enroll = AsyncMock()
        monkeypatch.setattr(email_marketing, "enroll", enroll)
        def storage():
            return ("synthetic-private", "evidence", "synthetic-kms")
        monkeypatch.setattr(core, "_bucket_storage_config", storage)
        monkeypatch.setattr(buckets, "_bucket_storage_config", storage)
        presign = Mock(return_value="https://storage.example.test/put")
        monkeypatch.setattr(buckets, "_s3_client", lambda: SimpleNamespace(generate_presigned_url=presign))
        connection = await db.connection()
        raw = await connection.get_raw_connection()
        await raw.driver_connection.create_function("pg_advisory_xact_lock", 1, lambda _: 0)
        validate = AsyncMock()
        monkeypatch.setattr(core, "_validate_completed_bucket_file", validate)
        monkeypatch.setattr(core, "_reconcile_completed_bucket_file", AsyncMock())
        monkeypatch.setattr(core, "_record_file_uploaded_notification", AsyncMock())
        app = FastAPI()
        app.include_router(router.router, prefix="/api/v1")
        app.dependency_overrides[router.get_db] = lambda: db
        async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
            yield SimpleNamespace(db=db, browser=browser, events=events, enroll=enroll, presign=presign,
                                  validate=validate, owner=owner)


async def start(setup, **updates):
    payload = form(**updates)
    response = await setup.browser.post(f"{BASE}/start", json=payload)
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    receipt = response.json()
    headers = {TOKEN_HEADER: receipt["application_token"]}
    intake = await setup.db.get(PublicUnderwritingIntake, UUID(receipt["reference"]))
    return payload, receipt, headers, intake


async def upload(setup, receipt, headers, *, complete=True, **updates):
    payload = {"file_name": "processing.pdf", "content_type": "application/pdf", "size_bytes": 6000,
               "idempotency_key": str(uuid4()), **updates}
    route = f"{BASE}/{receipt['reference']}/documents"
    response = await setup.browser.post(f"{route}/upload-init", headers=headers, json=payload)
    assert response.status_code == 200, response.text
    file = response.json()
    if complete:
        result = await setup.browser.post(f"{route}/complete", headers=headers, json={"file_id": file["file_id"]})
        assert result.status_code == 200, result.text
    return payload, file


@pytest.mark.parametrize("updates", [{"phone": ""}, {"email": "bad"}, {"full_name": ""}, {"business_name": ""},
    {"industry": ""}, {"consent": False}, {"years_in_business": -1}, {"monthly_volume": -1},
    {"number_of_terminals": 1.5}, {"business_website": "javascript:alert(1)"},
    {"business_status": "new", "report_basis": "annual"}, {"report_basis": None}])
def test_merchant_boundary_requires_only_merchant_fields(updates):
    with pytest.raises(ValidationError):
        MerchantApplicationStart.model_validate(form(**updates))


async def test_draft_is_reviewable_and_retries_do_not_create_submitted_file(setup):
    payload, first, headers, intake = await start(setup, monthly_volume=45000, pos_software_name="Example POS",
        business_website="https://example.com/shop", years_in_business=4)
    replay = await setup.browser.post(f"{BASE}/start", json=payload)
    assert replay.json() == first
    assert first["status"] == "draft" and first["required_periods"] == ["2026-10", "2026-11"]
    assert intake.status == "collecting" and intake.outcome_status == "screening"
    assert intake.bucket_upload_link_id is None
    profile = await setup.db.scalar(select(ApplicationProfile).where(ApplicationProfile.intake_id == intake.id))
    assert profile.vertical == "main_street" and profile.funding_category == "merchant_services"
    assert profile.underwriting_status == "screening" and profile.forecast_fee_points is None
    assert not profile.deal_budget
    assert await setup.db.scalar(select(func.count()).select_from(ApplicationOwner).where(
        ApplicationOwner.profile_id == profile.id)) == 0
    assert await setup.db.scalar(select(FileTeamMember.user_id).where(FileTeamMember.profile_id == profile.id)) == setup.owner.id
    required = list(await setup.db.scalars(select(BucketRequestedDocument).where(
        BucketRequestedDocument.bucket_id == intake.bucket_id, BucketRequestedDocument.required.is_(True))))
    assert [doc.requirement_key for doc in required] == [service.REQUIREMENT_KEY]
    readiness = await application_programs.get_program_readiness(setup.db, profile)
    assert readiness.lending_applicable is False and readiness.requirements == []
    assert readiness.selections == [] and readiness.automatic_stage_status == "not_applicable"
    setup.events.assert_not_awaited()
    setup.enroll.assert_not_awaited()
    assert await setup.db.scalar(select(func.count()).select_from(Client)) == 1
    conflict = await setup.browser.post(f"{BASE}/start", json={**payload, "full_name": "Changed Applicant"})
    assert conflict.status_code == 409
    missing = await setup.browser.post(f"{BASE}/{first['reference']}/submit", headers=headers, json={})
    assert missing.status_code == 422
    public = core._client_safe_intake_state(intake.intake_state)
    assert not public or "merchant_application" not in public
    staff = core._staff_intake_state({**intake.intake_state,
        "merchant_application": {**service.application_of(intake), "application_token": "secret"}})
    assert staff["merchant_application"]["monthly_volume"] == 45000
    assert staff["merchant_application"]["pos_software_name"] == "Example POS"
    contact = business_profile.apply_read(SimpleNamespace(), intake)
    assert contact.industry == "Retail" and contact.business_website == "https://example.com/shop"
    assert intake.intake_state["years_in_business"] == 4
    assert "secret" not in str(staff) and service._LINK_KEY not in str(staff)


async def test_monthly_combined_file_is_owned_completed_and_submitted_once(setup):
    _, receipt, headers, intake = await start(setup, email_marketing_consent=True)
    payload, file = await upload(setup, receipt, headers, complete=False)
    route = f"{BASE}/{receipt['reference']}"
    coverage = {"report_coverage": [{"file_id": file["file_id"], "periods": receipt["required_periods"]}],
                "coverage_confirmed": True}
    early = await setup.browser.post(f"{route}/submit", headers=headers, json=coverage)
    assert early.status_code == 422
    complete = await setup.browser.post(f"{route}/documents/complete", headers=headers, json={"file_id": file["file_id"]})
    assert complete.status_code == 200
    for periods in (["2026-10"], ["2026-10", "2026-10"], ["2026-09", "2026-10"]):
        incomplete = await setup.browser.post(f"{route}/submit", headers=headers, json={
            **coverage, "report_coverage": [{"file_id": file["file_id"], "periods": periods}]})
        assert incomplete.status_code == 422
    unchecked = await setup.browser.post(f"{route}/submit", headers=headers, json={**coverage, "coverage_confirmed": False})
    assert unchecked.status_code == 422
    retry = await setup.browser.post(f"{route}/documents/upload-init", headers=headers, json=payload)
    assert retry.json()["already_uploaded"] is True and retry.json()["file_id"] == file["file_id"]
    submitted = await setup.browser.post(f"{route}/submit", headers=headers, json=coverage)
    repeated = await setup.browser.post(f"{route}/submit", headers=headers, json=coverage)
    assert submitted.status_code == 200 and submitted.json() == repeated.json()
    assert submitted.json()["status"] == "submitted"
    await setup.db.refresh(intake)
    assert intake.outcome_status == "submitted" and service.application_of(intake)["report_verification"] == "not_reviewed"
    profile = await setup.db.scalar(select(ApplicationProfile).where(ApplicationProfile.intake_id == intake.id))
    assert profile.underwriting_status == "submitted"
    assert await setup.db.scalar(select(func.count()).select_from(Activity).where(
        Activity.kind == "merchant.application_submitted")) == 1
    assert setup.events.await_count == 2  # One actual receipt event and one final submission.
    assert setup.events.await_args.kwargs["kind"] == "merchant.application_submitted"
    setup.enroll.assert_awaited_once()
    assert setup.enroll.await_args.kwargs["consent"] is True
    setup.validate.assert_awaited_once()
    assert setup.presign.call_args.kwargs["Params"]["ContentLength"] == 6000
    locked = await setup.browser.patch(route, headers=headers, json=form(idempotency_key=None))
    assert locked.status_code == 422  # Idempotency keys are not accepted by draft update.
    valid_update = {key: value for key, value in form().items() if key != "idempotency_key"}
    locked = await setup.browser.patch(route, headers=headers, json=valid_update)
    assert locked.status_code == 409


async def test_annual_or_new_business_switch_recomputes_requirements(setup):
    payload, receipt, headers, intake = await start(setup)
    _, file = await upload(setup, receipt, headers)
    route = f"{BASE}/{receipt['reference']}"
    annual = {key: value for key, value in payload.items() if key != "idempotency_key"}
    annual.update(report_basis="annual", full_name="Corrected Contact", phone="9735550105", terminal_brand_model="Example Terminal")
    saved = await setup.browser.patch(route, headers=headers, json=annual)
    assert saved.status_code == 200 and saved.json()["required_periods"] == ["2025"]
    assert intake.full_name == "Corrected Contact" and intake.phone == "+19735550105"
    assert service.application_of(intake)["report_coverage"] == []
    old_periods = await setup.browser.post(f"{route}/submit", headers=headers, json={"coverage_confirmed": True,
        "report_coverage": [{"file_id": file["file_id"], "periods": ["2026-10", "2026-11"]}]})
    assert old_periods.status_code == 422
    saved = await setup.browser.patch(route, headers=headers, json={**annual, "business_status": "new", "report_basis": None})
    assert saved.status_code == 200 and saved.json()["required_periods"] == []
    document = await setup.db.scalar(select(BucketRequestedDocument).where(
        BucketRequestedDocument.bucket_id == intake.bucket_id, BucketRequestedDocument.requirement_key == service.REQUIREMENT_KEY))
    assert not document.required and document.status == "not_applicable"
    submitted = await setup.browser.post(f"{route}/submit", headers=headers, json={})
    assert submitted.status_code == 200
    assert await setup.db.get(BucketFile, UUID(file["file_id"])) is not None


async def test_annual_report_is_sufficient_and_new_business_never_needs_upload(setup):
    _, receipt, headers, _ = await start(setup, report_basis="annual")
    _, file = await upload(setup, receipt, headers)
    submitted = await setup.browser.post(f"{BASE}/{receipt['reference']}/submit", headers=headers,
        json={"coverage_confirmed": True, "report_coverage": [{"file_id": file["file_id"], "periods": ["2025"]}]})
    assert submitted.status_code == 200
    service._STARTS.clear()
    _, fresh, new_headers, intake = await start(setup, business_status="new", report_basis=None)
    blocked = await setup.browser.post(f"{BASE}/{fresh['reference']}/documents/upload-init", headers=new_headers,
        json={"file_name": "not-needed.pdf", "size_bytes": 1000, "idempotency_key": str(uuid4())})
    assert blocked.status_code == 422
    submitted = await setup.browser.post(f"{BASE}/{fresh['reference']}/submit", headers=new_headers, json={})
    assert submitted.status_code == 200
    context = core._main_street_context(intake)
    assert context["intent_kind"] == "non_lending"
    assert context["baseline_document_policy"]["allowed_document_categories"] == []
    assert context["merchant_report_policy"]["required"] is False
    assert compute_main_street_program_fit(intent="merchant_services", details={"merchant_business_status": "new"}) == {}
    assert "last three" not in context["custom_instructions"]
    assert "latest 2" in documents_for("merchant_services")[0]["name"]


async def test_capability_cannot_cross_application_or_revive_expired_archived_files(setup):
    payload, receipt, headers, intake = await start(setup)
    route = f"{BASE}/{receipt['reference']}"
    fields = {key: value for key, value in payload.items() if key != "idempotency_key"}
    for target, current_headers in ((route, {}), (route, {TOKEN_HEADER: "0" * 64}), (f"{BASE}/{uuid4()}", headers)):
        denied = await setup.browser.patch(target, headers=current_headers, json=fields)
        assert denied.status_code == 404 and denied.headers["cache-control"] == "no-store"
    service._STARTS.clear()
    _, other, other_headers, _ = await start(setup, email="other@example.com")
    _, file = await upload(setup, receipt, headers)
    foreign = await setup.browser.post(f"{BASE}/{other['reference']}/submit", headers=other_headers,
        json={"coverage_confirmed": True, "report_coverage": [{"file_id": file["file_id"], "periods": receipt["required_periods"]}]})
    assert foreign.status_code == 422
    wrong_complete = await setup.browser.post(f"{BASE}/{other['reference']}/documents/complete", headers=other_headers,
                                              json={"file_id": file["file_id"]})
    assert wrong_complete.status_code == 404
    link = await service.reserved_link(setup.db, intake)
    link.expires_at = service.now() - timedelta(seconds=1)
    await setup.db.commit()
    expired = await setup.browser.patch(route, headers=headers, json=fields)
    assert expired.status_code == 404
    link.expires_at = service.now() + timedelta(hours=1)
    intake.archived_at = service.now()
    await setup.db.commit()
    archived = await setup.browser.patch(route, headers=headers, json=fields)
    assert archived.status_code == 404


@pytest.mark.parametrize("file_name,content_type,size", [("payload.zip", "application/zip", 10),
    ("../statement.pdf", "application/pdf", 10), ("statement.pdf", "text/html", 10),
    ("statement.pdf", "application/pdf", 26 * 1024 * 1024)])
def test_upload_type_and_size_are_checked(file_name, content_type, size):
    with pytest.raises(ValidationError):
        router.MerchantUploadRequest.model_validate({"file_name": file_name, "content_type": content_type,
            "size_bytes": size, "idempotency_key": uuid4()})


def test_periods_use_completed_months_and_calendar_year_in_new_york():
    at = datetime(2027, 1, 1, 3, tzinfo=UTC)  # Still December 31 in New York.
    assert service.required_periods({"business_status": "existing", "report_basis": "annual"}, at=at) == ["2025"]
    assert service.required_periods({"business_status": "existing", "report_basis": "monthly"}, at=at) == ["2026-10", "2026-11"]
    assert service.required_periods({"business_status": "existing", "report_basis": "monthly"},
        at=datetime(2027, 1, 1, 12, tzinfo=UTC)) == ["2026-11", "2026-12"]
    assert MerchantApplicationFields.model_validate({key: value for key, value in form().items()
        if key != "idempotency_key"}).phone == "+12025550104"
