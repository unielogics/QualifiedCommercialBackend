"""Fictional protected application banking phases with no provider calls."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from sqlalchemy import select

from app.models.application_profile import (
    ApplicationPlaidItem,
    ApplicationProfile,
    PlaidAssetReport,
)
from app.models.bucket import BucketFile, BucketRequestedDocument
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import ultraflex_application as routes
from app.tests.test_ultraflex_sessions import (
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
