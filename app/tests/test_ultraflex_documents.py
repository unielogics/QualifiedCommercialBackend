"""Public application uploads use scoped synthetic storage and never call the lender."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketFile, BucketRequestedDocument, BucketUploadLink
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import (
    application_profiles,
    buckets,
    dealer_ai_intake,
    small_business_loans,
    ultraflex_documents,
)
from app.services import partner_room
from app.tests import test_quidity_submissions as helpers
from app.tests.test_small_business_catalog_seed import migrate

database, db = helpers.database, helpers.db

_REVIEWS = "/public/small-business-loans/reviews"
_TOKEN_HEADER = "X-Document-Upload-Token"


def _form():
    payload = helpers.public_form()
    payload["requested_amount"] = 75_000
    payload["quidity_application"]["loan"]["amount_requested"] = 75_000
    return payload


async def _create_review(browser, payload):
    response = await browser.post(_REVIEWS, json=payload)
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


async def test_receipt_reissues_only_the_same_short_lived_write_token(db, monkeypatch):
    await db.run_sync(migrate)
    await db.commit()
    monkeypatch.setattr(helpers.client, "create_application", AsyncMock(return_value=helpers.accepted()))
    app = helpers.public_app(db, monkeypatch)
    payload = _form()
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        first = await _create_review(browser, payload)
        replay = await _create_review(browser, payload)
        assert first["document_upload_token"] == replay["document_upload_token"]
        intake = await db.get(PublicUnderwritingIntake, UUID(first["reference"]))
        assert intake.bucket_upload_link_id is None
        link = await ultraflex_documents._reserved_link(db, intake)
        assert link.token != first["document_upload_token"]
        assert not buckets._is_active(link.status, link.expires_at)
        requested = await db.scalars(
            select(BucketRequestedDocument.requirement_key).where(
                BucketRequestedDocument.bucket_id == intake.bucket_id,
                BucketRequestedDocument.requirement_key.startswith("ultraflex_"),
            )
        )
        assert set(requested) == {"ultraflex_bank_statements", "ultraflex_drivers_license"}

        changed = {**payload, "full_name": "Changed Applicant"}
        conflict = await browser.post(_REVIEWS, json=changed)
        assert conflict.status_code == 409 and first["document_upload_token"] not in conflict.text
        link.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
        expired = await _create_review(browser, payload)
        assert expired["document_upload_token"] is None

        small_business_loans._STARTS.clear()
        comparison = _form()
        comparison["program_key"] = "small_business_ez_term"
        comparison["program_keys"] = [comparison["program_key"], small_business_loans.QUIDITY_PROGRAM]
        compared = await _create_review(browser, comparison)
        assert compared["document_upload_token"] and compared["document_upload_token"] != first["document_upload_token"]

        small_business_loans._STARTS.clear()
        separate_program = await _create_review(browser, helpers.public_form("small_business_ez_term"))
        assert separate_program["document_upload_token"] is None


async def test_scoped_uploads_bind_bytes_and_retry_without_duplicates(db, monkeypatch):
    await db.run_sync(migrate)
    await db.commit()
    connection = await db.connection()
    raw = await connection.get_raw_connection()
    await raw.driver_connection.create_function("pg_advisory_xact_lock", 1, lambda _: 0)
    existing_application = AsyncMock(return_value=helpers.accepted())
    monkeypatch.setattr(helpers.client, "create_application", existing_application)
    storage_config = lambda: ("synthetic-private", "evidence", "synthetic-kms")  # noqa: E731
    monkeypatch.setattr(dealer_ai_intake, "_bucket_storage_config", storage_config)
    monkeypatch.setattr(buckets, "_bucket_storage_config", storage_config)
    presign = Mock(return_value="https://storage.example.test/put")
    monkeypatch.setattr(buckets, "_s3_client", lambda: SimpleNamespace(generate_presigned_url=presign))
    app = helpers.public_app(db, monkeypatch)
    validate_received = AsyncMock()
    monkeypatch.setattr(dealer_ai_intake, "_validate_completed_bucket_file", validate_received)
    monkeypatch.setattr(dealer_ai_intake, "_reconcile_completed_bucket_file", AsyncMock())
    monkeypatch.setattr(dealer_ai_intake, "_record_file_uploaded_notification", AsyncMock())
    monkeypatch.setattr(dealer_ai_intake.file_events, "emit", AsyncMock())
    monkeypatch.setattr(partner_room.client_room, "_store_passcode", Mock())
    app.include_router(application_profiles.router)

    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        form = _form()
        review = await _create_review(browser, form)
        resource = f"{_REVIEWS}/{review['reference']}/documents"
        headers = {_TOKEN_HEADER: review["document_upload_token"]}
        statement = {
            "kind": "bank_statement",
            "file_name": "test-statement.pdf",
            "content_type": "application/pdf",
            "size_bytes": 6000,
            "idempotency_key": str(uuid4()),
        }
        blocked = await browser.post(f"{resource}/upload-init", json=statement)
        assert blocked.status_code == 404 and blocked.headers["cache-control"] == "no-store"
        unrelated = await browser.post(f"{_REVIEWS}/{uuid4()}/documents/upload-init", json=statement, headers=headers)
        assert unrelated.status_code == 404
        tax = await browser.post(f"{resource}/upload-init", json={**statement, "kind": "tax_return"}, headers=headers)
        assert tax.status_code == 422
        invalid = await browser.post(
            f"{resource}/upload-init", json={**statement, "file_name": "document.zip"}, headers=headers
        )
        assert invalid.status_code == 422
        first = await browser.post(f"{resource}/upload-init", json=statement, headers=headers)
        assert first.status_code == 200, first.text
        assert first.json()["upload_url"] == "https://storage.example.test/put"
        assert presign.call_args.kwargs["Params"]["ContentLength"] == 6000
        retry = await browser.post(f"{resource}/upload-init", json=statement, headers=headers)
        assert retry.json()["file_id"] == first.json()["file_id"]
        changed_category = await browser.post(
            f"{resource}/upload-init", json={**statement, "kind": "drivers_license"}, headers=headers
        )
        assert changed_category.status_code == 409

        license_photo = {
            "kind": "drivers_license",
            "file_name": "camera.jpg",
            "content_type": "image/jpeg",
            "size_bytes": 8500,
            "idempotency_key": str(uuid4()),
        }
        license_start = await browser.post(f"{resource}/upload-init", json=license_photo, headers=headers)
        assert license_start.status_code == 200, license_start.text
        intake = await db.get(PublicUnderwritingIntake, UUID(review["reference"]))
        profile = await db.scalar(select(ApplicationProfile).where(ApplicationProfile.intake_id == intake.id))
        invite = SimpleNamespace(id=uuid4(), recipient_email="verified-bank-recipient@example.test")
        monkeypatch.setattr(application_profiles, "_public_bank_invitation", AsyncMock(return_value=(invite, profile)))
        bank_uploads = "/application-profiles/public/bank-verification/bank.synthetic/files"
        bank_init = await browser.post(f"{bank_uploads}/upload-init", json={
            "file_name": "bank.pdf", "content_type": "application/pdf", "size_bytes": 6000,
        })
        assert bank_init.status_code == 409

        room = await partner_room.reissue(db, profile, actor=SimpleNamespace(id=uuid4()), idempotency_key=uuid4())
        await db.commit()
        active_room = await db.get(BucketUploadLink, intake.bucket_upload_link_id)
        reserved = await ultraflex_documents._reserved_link(db, intake)
        assert room["room_url"].endswith(active_room.token) and active_room.id != reserved.id
        assert buckets._is_active(active_room.status, active_room.expires_at)
        replay = await _create_review(browser, form)
        assert replay["document_upload_token"] == review["document_upload_token"]

        unrelated_license = await browser.post(
            f"{bank_uploads}/complete", json={"file_id": license_start.json()["file_id"]}
        )
        assert unrelated_license.status_code == 404
        validate_received.assert_not_awaited()
        unknown = await browser.post(f"{resource}/complete", json={"file_id": str(uuid4())}, headers=headers)
        assert unknown.status_code == 404
        for started in (first, license_start):
            receipt = {"file_id": started.json()["file_id"]}
            completed = await browser.post(f"{resource}/complete", json=receipt, headers=headers)
            duplicate = await browser.post(f"{resource}/complete", json=receipt, headers=headers)
            assert completed.status_code == duplicate.status_code == 200
            assert completed.json() == duplicate.json() == {**receipt, "status": "uploaded"}
        safe_resume = await browser.post(f"{resource}/upload-init", json=statement, headers=headers)
        assert safe_resume.json()["already_uploaded"] is True and safe_resume.json()["upload_url"] == ""

    rows = list(await db.scalars(select(BucketFile)))
    assert len(rows) == 2 and len({row.bucket_id for row in rows}) == 1
    assert len({row.requested_document_id for row in rows}) == 2
    assert {row.upload_link_id for row in rows} == {reserved.id}
    assert {row.status for row in rows} == {"uploaded"}
    assert validate_received.await_count == 2
    existing_application.assert_awaited_once()
