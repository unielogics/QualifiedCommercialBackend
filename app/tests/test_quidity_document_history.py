"""Batch authorizations freeze selected sources; receipts remain separate evidence."""

import copy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.models.quidity_submission import QuidityDocumentSendBatch, QuidityDocumentTransfer
from app.schemas.quidity_submission import QuidityApplication
from app.services import quidity_documents as docs
from app.services import quidity_submissions
from app.tests import test_quidity_documents as fixtures
from app.tests import test_quidity_submissions as helpers

database, db = fixtures.database, fixtures.db
document_db, document_clock = fixtures.document_db, fixtures.document_clock


def received(row, *, timestamp="2026-12-10T11:00:00+00:00"):
    row.status, row.received_at = "received", datetime.fromisoformat(timestamp)
    row.receipt = {
        "file_name": "Bank Statement September 2026.pdf",
        "document_type": row.document_type,
        "size_bytes": row.size_bytes,
        "received_at": timestamp,
    }


async def test_batch_records_exact_sources_once_and_queue_time_is_not_receipt_time(document_db):
    db = document_db
    profile, submission, file, _analysis, _content, identifier = await fixtures.queued_document(db)
    row = await db.get(QuidityDocumentTransfer, identifier)
    batches = list(await db.scalars(select(QuidityDocumentSendBatch)))
    assert len(batches) == 1
    batch = batches[0]
    assert batch.source == "staff_documents" and batch.authorized_at and batch.queued_at
    assert batch.items[0]["transfer_id"] == str(identifier) and batch.items[0]["file_id"] == str(
        file.id
    )
    assert batch.items[0]["content_version"] == row.source_stamp
    assert (
        batch.items[0]["statement_month"] == "2026-09"
        and batch.items[0]["account_last_four"] == "1234"
    )
    view = await docs.state(db, profile, submission)
    assert view["last_queued_at"] and view["last_received_at"] is None
    item = view["batches"][0]["items"][0]
    assert item["matches_captured_source"] and not item["receipt_confirmed"]
    assert item["transfer"]["status"] == "queued" and item["transfer"]["received_at"] is None
    assert not view["ungrouped_transfers"]
    assert await docs.queue_selected(db, profile, expected_revision=view["revision"]) == []
    assert await db.scalar(select(func.count()).select_from(QuidityDocumentSendBatch)) == 1


async def test_batch_snapshot_does_not_follow_portal_rename_or_returned_dto_edits(document_db):
    db = document_db
    profile, submission, file, _analysis, _content, _identifier = await fixtures.queued_document(db)
    batch = await db.scalar(select(QuidityDocumentSendBatch))
    original = copy.deepcopy(batch.items)
    file.file_name = "Renamed source after authorization.pdf"
    await db.flush()
    view = await docs.state(db, profile, submission)
    assert view["batches"][0]["items"][0]["file_name"] == original[0]["file_name"]
    view["batches"][0]["items"][0]["file_name"] = "Edited response value"
    await db.flush()
    await db.refresh(batch)
    assert batch.items == original


async def test_batch_and_outbox_rollback_together(document_db):
    db = document_db
    profile, bucket, requirement = await fixtures.profile_on(db)
    await fixtures.statement(db, bucket, requirement)
    submission = await fixtures.submitted(db, profile)
    view = await docs.state(db, profile, submission)
    assert await docs.queue_selected(db, profile, expected_revision=view["revision"])
    assert await db.scalar(select(func.count()).select_from(QuidityDocumentSendBatch)) == 1
    await db.rollback()
    assert await db.scalar(select(func.count()).select_from(QuidityDocumentSendBatch)) == 0
    assert await db.scalar(select(func.count()).select_from(QuidityDocumentTransfer)) == 0


async def test_definitive_retry_records_authorization_but_automatic_retry_does_not(
    document_db, monkeypatch
):
    db = document_db
    profile, submission, _file, _analysis, content, identifier = await fixtures.queued_document(db)
    row = await db.get(QuidityDocumentTransfer, identifier)
    first_queued_at = docs._iso_time(row.created_at)
    row.status = "failed"
    await db.flush()
    actor = uuid4()
    view = await docs.state(db, profile, submission)
    assert await docs.queue_selected(
        db, profile, expected_revision=view["revision"], actor_id=actor
    ) == [identifier]
    await db.commit()
    batches = list(
        await db.scalars(
            select(QuidityDocumentSendBatch).order_by(QuidityDocumentSendBatch.queued_at)
        )
    )
    assert len(batches) == 2 and batches[-1].actor_id == actor
    monkeypatch.setattr(docs, "_read_source", lambda file: content)
    monkeypatch.setattr(
        docs.quidity_client,
        "upload_document",
        AsyncMock(side_effect=docs.quidity_client.QuidityError("rate_limited", retryable=True)),
    )
    await docs.dispatch(identifier)
    await db.refresh(row)
    assert row.status == "retry_pending"
    assert await db.scalar(select(func.count()).select_from(QuidityDocumentSendBatch)) == 2
    assert docs._iso_time(row.created_at) == first_queued_at


async def test_old_batch_cannot_inherit_receipt_after_failed_source_rebinding(document_db):
    db = document_db
    profile, submission, old, _analysis, content, identifier = await fixtures.queued_document(db)
    transfer = await db.get(QuidityDocumentTransfer, identifier)
    first_batch = await db.scalar(select(QuidityDocumentSendBatch))
    frozen = copy.deepcopy(first_batch.items)
    transfer.status = "failed"
    old.deleted_at = datetime.now(UTC)
    bucket = await db.get(fixtures.Bucket, profile.primary_bucket_id)
    requirement = await db.scalar(
        select(fixtures.ApplicationRequirementState).where(
            fixtures.ApplicationRequirementState.profile_id == profile.id
        )
    )
    replacement, _analysis, _content = await fixtures.statement(
        db, bucket, requirement, month="2026-08", content=content
    )
    replacement.s3_version_id = "synthetic-new-version"
    await db.flush()
    view = await docs.state(db, profile, submission)
    await docs.save_selection(db, profile, fixtures.selection(view))
    view = await docs.state(db, profile, submission)
    await docs.queue_selected(db, profile, expected_revision=view["revision"], actor_id=uuid4())
    received(transfer)
    await db.flush()
    view = await docs.state(db, profile, submission)
    assert len(view["batches"]) == 2
    older = next(batch for batch in view["batches"] if batch["id"] == str(first_batch.id))
    newer = next(batch for batch in view["batches"] if batch["id"] != str(first_batch.id))
    assert not older["items"][0]["matches_captured_source"]
    assert not older["items"][0]["receipt_confirmed"]
    assert newer["items"][0]["matches_captured_source"] and newer["items"][0]["receipt_confirmed"]
    assert first_batch.items == frozen and older["items"][0]["statement_month"] == "2026-09"
    assert newer["items"][0]["statement_month"] == "2026-08"


async def test_legacy_uncertain_transfer_is_ungrouped_without_fabricated_batch(document_db):
    db = document_db
    profile, bucket, requirement = await fixtures.profile_on(db)
    file, _analysis, _content = await fixtures.statement(db, bucket, requirement)
    submission = await fixtures.submitted(db, profile)
    view = await docs.state(db, profile, submission)
    item = view["items"][0]
    legacy = QuidityDocumentTransfer(
        submission_id=submission.id,
        file_id=file.id,
        content_hash=file.content_hash,
        source_stamp=item["content_version"],
        source_version_id=file.s3_version_id,
        document_type="bank_statement",
        statement_month="2026-09",
        account_key=item["account_key"],
        account_last_four="1234",
        file_name=f"QC-{uuid4()}.pdf",
        content_type=file.content_type,
        size_bytes=file.size_bytes,
        status="uncertain",
        attempts=1,
        receipt={},
    )
    db.add(legacy)
    await db.flush()
    view = await docs.state(db, profile, submission)
    assert (
        view["batches"] == []
        and view["last_queued_at"] is None
        and view["last_received_at"] is None
    )
    assert len(view["ungrouped_transfers"]) == 1
    old = view["ungrouped_transfers"][0]
    assert old["first_queued_at"] == docs._iso_time(legacy.created_at)
    assert old["status"] == "uncertain" and not old["receipt_confirmed"]


async def test_current_candidate_does_not_inherit_green_after_later_reclassification(document_db):
    db = document_db
    profile, submission, file, analysis, _content, identifier = await fixtures.queued_document(db)
    row = await db.get(QuidityDocumentTransfer, identifier)
    received(row)
    await db.flush()
    view = await docs.state(db, profile, submission)
    assert (
        view["items"][0]["receipt_confirmed"]
        and view["batches"][0]["items"][0]["receipt_confirmed"]
    )
    file.statement_period = "2026-08"
    analysis.analysis = {
        "key_facts": {
            "account_holder": "Synthetic Test Company",
            "bank": "Synthetic Bank",
            "account_last4": "1234",
            "statement_period": "2026-08",
        }
    }
    await db.flush()
    view = await docs.state(db, profile, submission)
    item = view["items"][0]
    assert item["transfer"]["status"] == "received" and item["transfer"]["receipt_confirmed"]
    assert not item["matches_captured_source"] and not item["receipt_confirmed"]
    assert item["statement_month"] == "2026-08" and item["transfer"]["statement_month"] == "2026-09"
    assert view["batches"][0]["items"][0]["receipt_confirmed"]


async def test_initial_application_batch_uses_original_authorization_source(document_db):
    db = document_db
    profile, bucket, requirement = await fixtures.profile_on(db)
    await fixtures.statement(db, bucket, requirement)
    actor = uuid4()
    row = await quidity_submissions.enqueue(
        db,
        profile,
        QuidityApplication.model_validate(helpers.application()),
        source="underwriting_action",
        actor_id=actor,
    )
    row.status, row.reference_id = "submitted", "QDS-SYNTHETIC"
    consent_date = row.consent["authorized_at"]
    await db.commit()
    identifiers = await docs.process_initial(row.id)
    assert len(identifiers) == 1
    batch = await db.scalar(select(QuidityDocumentSendBatch))
    assert batch.source == "initial_application" and batch.actor_id == actor
    assert docs._iso_time(batch.authorized_at) == docs._iso_time(
        datetime.fromisoformat(consent_date)
    )


async def test_explicit_empty_selection_and_malformed_receipt_never_create_confirmation(
    document_db,
):
    db = document_db
    profile, bucket, requirement = await fixtures.profile_on(db)
    await fixtures.statement(db, bucket, requirement)
    submission = await fixtures.submitted(db, profile)
    view = await docs.state(db, profile, submission)
    await docs.save_selection(
        db, profile, fixtures.DocumentSelectionWrite(expected_revision=view["revision"], items=[])
    )
    view = await docs.state(db, profile, submission)
    assert await docs.queue_selected(db, profile, expected_revision=view["revision"]) == []
    assert await db.scalar(select(func.count()).select_from(QuidityDocumentSendBatch)) == 0
    await docs.save_selection(db, profile, fixtures.selection(view))
    view = await docs.state(db, profile, submission)
    identifiers = await docs.queue_selected(db, profile, expected_revision=view["revision"])
    row = await db.get(QuidityDocumentTransfer, identifiers[0])
    row.status, row.received_at, row.receipt = (
        "received",
        datetime.now(UTC),
        {"file_name": "Bank Statement September 2026.pdf"},
    )
    await db.flush()
    view = await docs.state(db, profile, submission)
    assert (
        view["last_received_at"] is None and not view["batches"][0]["items"][0]["receipt_confirmed"]
    )


async def test_send_route_passes_authorized_staff_actor_to_batch_queue(document_db, monkeypatch):
    from app.enums import Role
    from app.routers import quidity_submissions as routes

    db = document_db
    profile, _bucket, _requirement = await fixtures.profile_on(db)
    user = SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC)
    monkeypatch.setattr(
        routes.application_profiles, "load_profile", AsyncMock(return_value=profile)
    )
    queue = AsyncMock(return_value=[])
    monkeypatch.setattr(docs, "queue_selected", queue)
    monkeypatch.setattr(routes.service, "state", AsyncMock(return_value={"documents": {}}))
    async with AsyncClient(
        transport=ASGITransport(helpers.manual_app(db, user)), base_url="http://test"
    ) as browser:
        response = await browser.post(
            f"/application-profiles/{profile.id}/quidity/documents/send",
            json={"expected_revision": 4},
        )
    assert response.status_code == 200
    assert queue.await_args.kwargs == {"expected_revision": 4, "actor_id": user.id}
