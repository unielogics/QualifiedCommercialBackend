"""Fictional protected application banking phases with no provider calls."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import func, select

from app.models.application_profile import (
    ApplicationPlaidItem,
    ApplicationProfile,
    PlaidAssetReport,
)
from app.models.bucket import Bucket, BucketFile, BucketRequestedDocument, BucketUploadLink
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.ultraflex_draft import UltraFlexDraft
from app.routers import ultraflex_application as routes
from app.services import ultraflex_tax_id
from app.tests.test_ultraflex_sessions import (
    CONTACT,
    PIN,
    URL,
    browser,
    database,  # noqa: F401
    staged_app,  # noqa: F401
    start,
    verify,
)


def banking_client(staged, monkeypatch):
    app, _, _, _ = staged
    app.include_router(routes.router, prefix="/api/v1/public/small-business-loans")
    monkeypatch.setattr(routes, "get_settings", lambda: SimpleNamespace(ultraflex_soft_pull_confirmed=False))
    monkeypatch.setattr(routes.plaid_client, "enabled", lambda: True)
    monkeypatch.setattr(routes.plaid_client, "environment", lambda: "sandbox")
    monkeypatch.setattr(routes.quidity_submissions, "latest", AsyncMock(return_value=None))
    assess = AsyncMock(return_value=(
        "review_needed", {"assessment": {"selected_account_key": None}},
    ))
    monkeypatch.setattr(routes, "_check_bank", assess)
    return browser(app), assess


async def connect_banking(client, deliveries):
    assert (await start(client)).status_code == 200
    assert (await client.get(f"{URL}/status")).status_code == 403
    await verify(client, deliveries, "email")
    await verify(client, deliveries, "sms")
    assert (await client.post(f"{URL}/pin", json={"pin": PIN})).status_code == 200


def evidence_file(intake, digest, **kwargs):
    identifier = uuid4()
    return BucketFile(
        id=identifier, bucket_id=intake.bucket_id, file_name=f"fixture-{identifier}.pdf",
        s3_key=f"synthetic/{identifier}.pdf", content_type="application/pdf",
        content_hash=digest, size_bytes=128, status="uploaded", **kwargs,
    )


async def test_waits_for_current_environment_plaid_report_before_bank_screen(staged_app, monkeypatch):  # noqa: F811
    _, db, _, deliveries = staged_app
    client, assess = banking_client(staged_app, monkeypatch)
    async with client:
        await connect_banking(client, deliveries)
        intake = await db.scalar(select(PublicUnderwritingIntake))
        profile = await db.scalar(select(ApplicationProfile))
        unrelated = ApplicationPlaidItem(profile_id=profile.id, item_id="test-other-env", environment="production")
        db.add(unrelated)
        await db.commit()
        first = await client.get(f"{URL}/status")
        assert first.json()["plaid_stage"] == "not_connected"
        assert first.json()["can_continue"] is False

        item = ApplicationPlaidItem(profile_id=profile.id, item_id="test-sandbox", environment="sandbox",
            last_pulled_at=datetime.now(UTC))
        db.add(item)
        await db.flush()
        report = PlaidAssetReport(profile_id=profile.id, asset_report_id="test-report", environment="sandbox",
            source_item_ids=[str(item.id)], status="pending")
        db.add(report)
        await db.commit()
        pending = await client.post(f"{URL}/bank-screen", json={})
        assert pending.json() == {"bank_outcome": "pending", "can_continue": False,
            "plaid_stage": "importing", "manual_statement_count": 0}
        assess.assert_not_awaited()

        report_file = evidence_file(intake, "a" * 64, source_kind="plaid")
        db.add(report_file)
        await db.flush()
        report.status = "ingested"
        report.bucket_file_id = report_file.id
        await db.commit()
        imported = await client.get(f"{URL}/status")
        assert imported.json()["plaid_stage"] == "ready"
        assert imported.json()["can_continue"] is False

        screened = await client.post(f"{URL}/bank-screen", json={})
        assert screened.json()["bank_outcome"] == "review_needed"
        assert screened.json()["can_continue"] is True
        assert (await client.get(f"{URL}/status")).json()["can_continue"] is True
        assess.assert_awaited_once()


async def test_manual_bank_screen_requires_three_distinct_receipts(staged_app, monkeypatch):  # noqa: F811
    _, db, _, deliveries = staged_app
    client, assess = banking_client(staged_app, monkeypatch)
    async with client:
        await connect_banking(client, deliveries)
        intake = await db.scalar(select(PublicUnderwritingIntake))
        slot = BucketRequestedDocument(bucket_id=intake.bucket_id, name="Original statements",
            category="bank_statement", requirement_key=routes.STATEMENT, allow_multiple_files=True)
        db.add(slot)
        await db.flush()
        for digest in ("a", "a", "b"):
            db.add(evidence_file(intake, digest * 64, requested_document_id=slot.id,
                source_kind="public_form", source_detail=routes.SOURCE))
        await db.commit()
        missing = (await client.post(f"{URL}/bank-screen", json={})).json()
        assert missing["can_continue"] is False
        assert missing["manual_statement_count"] == 2
        assess.assert_not_awaited()

        db.add(evidence_file(intake, "c" * 64, requested_document_id=slot.id,
            source_kind="public_form", source_detail=routes.SOURCE))
        await db.commit()
        assert (await client.post(f"{URL}/bank-screen", json={})).json()["can_continue"] is True
        assess.assert_awaited_once()


@pytest.mark.parametrize(("role", "outcome"), [("owner", "review_needed"), ("representative", "not_matched")])
async def test_banking_first_keeps_one_file_and_restores_applicant_step(staged_app, monkeypatch, role, outcome):  # noqa: F811
    app, db, _, deliveries = staged_app
    client, assess = banking_client(staged_app, monkeypatch)
    assess.return_value = (outcome, {"assessment": {"selected_account_key": None}})
    cipher = AESGCM(AESGCM.generate_key(bit_length=128))
    monkeypatch.setattr(ultraflex_tax_id, "_cipher", AsyncMock(return_value=cipher))
    contact = {key: value for key, value in CONTACT.items() if key != "full_name"}
    request = {"contact": contact, "privacy_acknowledged": True, "verification_flow": "sms_first"}
    applicant = {"first_name": "María José", "last_name": "Del Río", "role": role, "confirm_contact": True}
    async with client, browser(app) as reopened:
        assert (await client.post(f"{URL}/start", json=request)).status_code == 422
        request["application_flow"] = "banking_first"
        started = await client.post(f"{URL}/start", json=request)
        assert started.status_code == 200, started.text
        assert started.json()["application_flow"] == "banking_first"
        assert started.json()["contact"]["full_name"] is None
        assert started.json()["applicant_role"] is None
        assert started.json()["banking_complete"] is False
        assert "applicant" not in started.json()
        assert (await client.post(f"{URL}/start", json=request)).status_code == 200
        assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 1
        intake = await db.scalar(select(PublicUnderwritingIntake))
        draft = await db.scalar(select(UltraFlexDraft))
        original_ids = (draft.id, draft.intake_id, draft.profile_id, draft.bucket_id)
        assert intake.full_name == "UltraFlex applicant"

        await verify(client, deliveries, "sms", code_length=4)
        pin = await client.post(f"{URL}/pin", json={"pin": PIN})
        assert pin.status_code == 200, pin.text
        assert pin.json()["verification"]["email_verified"] is False
        assert (await client.post(f"{URL}/plaid")).status_code == 409
        confirmed = await client.patch(URL, json={"revision": pin.json()["revision"], "tax_id": "987654324",
            "business_confirmed": True, "business": {"legal_name": "Fictional Sample LLC", "entity_type": "llc",
                "address": {"line1": "100 Sample Way", "city": "Seattle", "state": "WA", "zip": "98101"}}})
        assert confirmed.status_code == 200, confirmed.text
        revision = confirmed.json()["revision"]
        link_id = draft.room_link_id
        plaid = await client.post(f"{URL}/plaid")
        assert plaid.status_code == 200, plaid.text
        assert plaid.json()["room_url"].endswith("?tab=banking")
        premature = await client.patch(URL, json={"revision": revision, "applicant": applicant})
        assert premature.status_code == 409
        assert premature.json()["detail"]["code"] == "ultraflex_banking_complete_required"
        assert (await client.patch(URL, json={"revision": revision, "applicant_role": role})).status_code == 422
        assert (await client.patch(URL, json={"revision": revision, "owners": []})).status_code == 409

        slot = BucketRequestedDocument(bucket_id=intake.bucket_id, name="Original statements",
            category="bank_statement", requirement_key=routes.STATEMENT, allow_multiple_files=True)
        db.add(slot)
        await db.flush()
        for digest in ("a", "b", "c"):
            db.add(evidence_file(intake, digest * 64, requested_document_id=slot.id,
                source_kind="public_form", source_detail=routes.SOURCE))
        await db.commit()
        screened = await client.post(f"{URL}/bank-screen", json={})
        assert screened.status_code == 200, screened.text
        assert screened.json()["bank_outcome"] == outcome
        assert screened.json()["can_continue"] == (outcome == "review_needed")
        assert (await client.get(URL)).json()["banking_complete"] is True
        assert (await client.get(URL)).json()["bank_outcome"] == outcome
        invite = await client.post(f"{URL}/owners/{uuid4()}/invite")
        assert invite.status_code == 409
        assert invite.json()["detail"]["code"] == "ultraflex_applicant_confirmation_required"

        issued = await reopened.post(f"{URL}/resume", json={"email": CONTACT["email"]})
        restored = await reopened.post(f"{URL}/resume/confirm", json={"challenge": issued.json()["challenge"],
            "code": deliveries.call_args.args[-1], "pin": PIN})
        assert restored.status_code == 200, restored.text
        assert restored.json()["banking_complete"] is True
        assert restored.json()["bank_outcome"] == outcome
        assert "applicant" not in restored.json()
        revision = restored.json()["revision"]
        edited = {**contact, "email": "direct-applicant@example.com"}
        locked = await reopened.patch(URL, json={"revision": revision, "applicant": applicant,
            "contact": {**edited, "phone": "2025550186"}})
        assert locked.status_code == 409

        saved = await reopened.patch(URL, json={"revision": revision, "applicant": applicant, "contact": edited})
        assert saved.status_code == 200, saved.text
        result = saved.json()
        assert result["applicant"] == {"first_name": "María José", "last_name": "Del Río"}
        assert result["applicant_role"] == role
        assert result["contact"] == {"full_name": "María José Del Río", "email": edited["email"], "phone": "2025550104"}
        assert (await reopened.get(URL)).json()["applicant"] == result["applicant"]
        assert (draft.id, draft.intake_id, draft.profile_id, draft.bucket_id) == original_ids
        assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 1
        assert intake.full_name == "María José Del Río" and intake.email == edited["email"]
        client_row = await db.get(Client, intake.client_id)
        bucket = await db.get(Bucket, draft.bucket_id)
        link = await db.get(BucketUploadLink, link_id)
        assert bucket.client_name == client_row.name == link.recipient_name == intake.full_name
        assert client_row.email == link.recipient_email == edited["email"]
        assert intake.bucket_upload_link_id == draft.room_link_id == link_id

        resaved = await reopened.patch(URL, json={"revision": result["revision"], "tax_id": "987654324"})
        assert resaved.status_code == 200, resaved.text
        assert resaved.json()["banking_complete"] is True
        assert resaved.json()["bank_outcome"] == outcome
        enhanced = await reopened.post(f"{URL}/enhanced", json={"program_key": "small_business_ez_term"})
        assert enhanced.status_code == 403
        assert enhanced.json()["detail"]["code"] == "ultraflex_final_email_required"
        assert deliveries.await_count == 2  # Only the mocked first code and secure resume.
        assess.assert_awaited_once()
