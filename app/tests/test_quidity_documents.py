"""Real ORM coverage of scoped selections, durable uploads and uncertain outcomes."""

import asyncio
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.application_profile import (
    ApplicationRequirementEvidence,
    ApplicationRequirementState,
)
from app.models.bucket import Bucket, BucketFile, BucketFileAnalysis, BucketRequestedDocument
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.quidity_submission import (
    QuidityDocumentManifest,
    QuidityDocumentTransfer,
    QuiditySubmission,
)
from app.schemas.quidity_documents import DocumentSelectionWrite
from app.schemas.quidity_submission import QuidityApplication
from app.services import quidity_documents as docs
from app.services import quidity_prefill, quidity_submissions
from app.tests import test_quidity_prefill as prefill_helpers
from app.tests import test_quidity_submissions as helpers

database, db = helpers.database, helpers.db


@pytest.fixture(autouse=True)
def document_clock(monkeypatch):
    monkeypatch.setattr(docs, "firm_today", lambda: date(2026, 12, 10))


@pytest.fixture
async def document_db(db, monkeypatch):
    monkeypatch.setattr(docs, "SessionLocal", lambda: AsyncSession(db.bind, expire_on_commit=False))
    yield db


async def profile_on(db):
    profile, bucket, owner = await prefill_helpers.canonical_profile(db)
    intake = PublicUnderwritingIntake(
        bucket_id=bucket.id,
        token_hash=str(uuid4()),
        full_name=owner.full_name,
        email="test@example.com",
        business_name="Synthetic Test Company",
    )
    db.add(intake)
    await db.flush()
    profile.intake_id = intake.id
    state = ApplicationRequirementState(
        profile_id=profile.id,
        requirement_key="business_bank_statements_6_months",
        label="Bank statements",
        category="banking",
    )
    db.add(state)
    await db.flush()
    return profile, bucket, state


async def statement(
    db,
    bucket,
    state,
    month="2026-09",
    *,
    bank="Synthetic Bank",
    last4="1234",
    business="Synthetic Test Company",
    classification="bank_statement",
    content=None,
    status="completed",
    accepted=True,
    months=None,
):
    content = content or b"%PDF-1.7\n" + str(uuid4()).encode()
    file = BucketFile(
        bucket_id=bucket.id,
        file_name="Synthetic bank statement.pdf",
        s3_key="test/private.pdf",
        content_hash=hashlib.sha256(content).hexdigest(),
        content_type="application/pdf",
        size_bytes=len(content),
        statement_period=month,
    )
    db.add(file)
    await db.flush()
    facts = {
        "account_holder": business,
        "bank": bank,
        "account_last4": last4,
        "statement_period": month,
    }
    if months is not None:
        facts["months"] = [{"month": value} for value in months]
    analysis = BucketFileAnalysis(
        bucket_file_id=file.id,
        bucket_id=bucket.id,
        content_hash=file.content_hash,
        status=status,
        classification=classification,
        confidence="high",
        analysis={"key_facts": facts},
    )
    db.add(analysis)
    if accepted:
        db.add(
            ApplicationRequirementEvidence(
                requirement_state_id=state.id,
                file_id=file.id,
                source="operator",
                verified_at=datetime.now(UTC),
            )
        )
    await db.flush()
    return file, analysis, content


async def submitted(db, profile):
    row = await quidity_submissions.enqueue(
        db, profile, QuidityApplication.model_validate(helpers.application()), source="test"
    )
    row.status, row.reference_id, row.submitted_at = "submitted", "QDS-SYNTHETIC", datetime.now(UTC)
    # Existing received applications are not newly authorized to upload documents.
    manifest = await db.scalar(
        select(QuidityDocumentManifest).where(QuidityDocumentManifest.profile_id == profile.id)
    )
    manifest.selection = {"mode": "automatic"}
    await db.commit()
    return row


def selection(view, indices=None):
    items = view["items"] if indices is None else [view["items"][index] for index in indices]
    return DocumentSelectionWrite(
        expected_revision=view["revision"],
        items=[
            {key: item[key] for key in ("item_id", "document_type", "statement_month")}
            for item in items
            if item["eligible"]
        ],
    )


def provider_data(row, documents=None):
    return {
        "reference_id": row.reference_id,
        "external_reference_id": row.external_reference_id,
        "environment": row.environment,
        "status": "pending_info_docs",
        "documents_received": documents or [],
        "documents_outstanding": ["Driver's License"],
        "underwriting": {"submitted": False},
        "underwriting_readiness": {
            "ready": True,
            "missing_required": [],
            "recommended": ["Driver's License"],
        },
    }


def test_default_months_and_corporation_alias_do_not_rewrite_address():
    assert docs.expected_months(date(2026, 1, 2)) == ["2025-12", "2025-11", "2025-10"]
    assert quidity_prefill.entity_type("Corporation (Inc)") == "corporation"
    assert quidity_prefill.entity_type("Partnership") == "partnership"


@pytest.mark.parametrize(
    "facts,complete",
    [
        ({"start_date": "2026-09-01", "end_date": "2026-09-30"}, True),
        ({"start_date": "2026-09-15", "end_date": "2026-09-30"}, False),
        ({"statement_period": "2026-09-01 to 2026-09-30"}, True),
        ({"statement_period": "2026-09-01 to 2026-09-15"}, False),
        ({"is_partial": True}, False),
        ({"months": [{"start_date": "2026-09-15", "end_date": "2026-09-30"}]}, False),
    ],
)
def test_partial_ranges_cannot_masquerade_as_complete_month(facts, complete):
    assert docs.complete_statement_month(facts, "2026-09", "bank_statement") is complete


async def test_latest_three_per_account_dedup_and_honest_stale_months(document_db):
    db = document_db
    profile, bucket, state = await profile_on(db)
    content = None
    for bank in ("Bank Alpha", "Bank Beta"):
        for month in range(4, 10):
            _file, _analysis, content = await statement(
                db, bucket, state, f"2026-{month:02}", bank=bank
            )
    await statement(db, bucket, state, "2026-09", bank="Bank Beta", content=content)
    view = await docs.state(db, profile)
    assert len(view["items"]) == 13 and view["internal_unique_files_count"] == 12
    assert sum(item["selected"] for item in view["items"]) == 6
    groups = view["coverage"]["accounts"]
    assert len(groups) == 2 and groups[0]["account_key"] != groups[1]["account_key"]
    assert all(group["account_last_four"] == "1234" for group in groups)
    assert all(group["selected_months"] == ["2026-09", "2026-08", "2026-07"] for group in groups)
    assert all(
        group["missing_months"] == ["2026-11", "2026-10"] and group["stale"] for group in groups
    )
    assert view["provider_received_count"] is None and not view["can_send"]
    serialized = json.dumps(view)
    assert "s3_key" not in serialized and "Bank Alpha" not in serialized
    assert "duplicate_content" in serialized


async def test_dedup_prefers_eligible_copy_and_account_reanalysis_changes_revision(document_db):
    db = document_db
    profile, bucket, requirement = await profile_on(db)
    _bad, _analysis, content = await statement(db, bucket, requirement, accepted=False)
    good, analysis, _content = await statement(db, bucket, requirement, content=content)
    view = await docs.state(db, profile)
    assert [item["file_id"] for item in view["items"] if item["eligible"]] == [str(good.id)]
    analysis.analysis = {
        "key_facts": {
            "account_holder": "Synthetic Test Company",
            "bank": "New Bank",
            "account_last4": "5678",
            "statement_period": "2026-09",
        }
    }
    await db.flush()
    updated = await docs.state(db, profile)
    assert updated["revision"] > view["revision"]


async def test_related_business_association_waiver_does_not_authorize_export(
    document_db, monkeypatch
):
    db = document_db
    profile, bucket, state = await profile_on(db)
    await statement(db, bucket, state, business="Different Related Company")
    original = docs.document_associations.load_context

    async def accepted_association(*args, **kwargs):
        result = await original(*args, **kwargs)
        for item in result.values():
            item.update(status="accepted", allows_financial_use=True)
        return result

    monkeypatch.setattr(docs.document_associations, "load_context", accepted_association)
    view = await docs.state(db, profile)
    assert not view["items"][0]["eligible"] and "business_unconfirmed" in view["items"][0]["issues"]


@pytest.mark.parametrize(
    "changes,issue",
    [
        ({"business": "Different Business"}, "business_unconfirmed"),
        ({"accepted": False}, "not_accepted"),
        ({"month": None}, "month_unknown"),
        ({"last4": ""}, "account_unknown"),
        ({"month": "2026-12"}, "incomplete_month"),
        ({"classification": "bank_statement_mtd"}, "incomplete_month"),
        ({"months": ["2026-08", "2026-09"]}, "multiple_months"),
    ],
)
async def test_unsafe_bank_mapping_cannot_be_selected(document_db, changes, issue):
    db = document_db
    profile, bucket, state = await profile_on(db)
    await statement(db, bucket, state, **changes)
    view = await docs.state(db, profile)
    item = view["items"][0]
    assert issue in item["issues"] and not item["eligible"] and not item["selected"]
    with pytest.raises(HTTPException) as error:
        await docs.save_selection(
            db,
            profile,
            DocumentSelectionWrite(
                expected_revision=view["revision"],
                items=[{key: item[key] for key in ("item_id", "document_type", "statement_month")}],
            ),
        )
    assert error.value.status_code == 422


async def test_matching_product_labels_cannot_identify_an_owner_on_a_license(document_db):
    from app.services import application_profiles

    profile, bucket, state = await profile_on(document_db)
    (owner,) = await application_profiles.owner_rows(document_db, profile)
    owner.first_name, owner.last_name = "UltraFlex", "applicant"
    _, analysis, _ = await statement(document_db, bucket, state, classification="identity")
    analysis.analysis = {
        "key_facts": {"document_type": "drivers_license", "full_name": owner.full_name}
    }
    await document_db.flush()
    item = (await docs.state(document_db, profile))["items"][0]
    assert "owner_unconfirmed" in item["issues"] and not item["eligible"]


async def test_certificate_identity_is_not_license_and_real_named_license_can_be_eligible(
    document_db,
):
    db = document_db
    profile, bucket, state = await profile_on(db)
    file, analysis, _ = await statement(db, bucket, state, classification="identity")
    requested = BucketRequestedDocument(
        bucket_id=bucket.id,
        name="Credit authorization",
        requires_signature=True,
        signature_kind="credit_authorization",
    )
    db.add(requested)
    await db.flush()
    file.requested_document_id = requested.id
    analysis.analysis = {
        "key_facts": {"document_type": "drivers_license", "full_name": "Avery Middle Reed"}
    }
    await db.flush()
    view = await docs.state(db, profile)
    assert view["items"][0]["document_type"] is None
    assert "certificate_not_license" in view["items"][0]["issues"]
    file.requested_document_id = None
    await db.flush()
    view = await docs.state(db, profile)
    assert view["items"][0]["document_type"] == "drivers_license" and view["items"][0]["eligible"]


async def test_empty_selection_persists_before_application_and_after_late_upload(document_db):
    db = document_db
    profile, bucket, state = await profile_on(db)
    initial = await docs.state(db, profile)
    await docs.save_selection(
        db, profile, DocumentSelectionWrite(expected_revision=initial["revision"], items=[])
    )
    row = await submitted(db, profile)
    # submitted helper intentionally represents a historical row; restore explicit choice.
    view = await docs.state(db, profile, row)
    await docs.save_selection(
        db, profile, DocumentSelectionWrite(expected_revision=view["revision"], items=[])
    )
    await statement(db, bucket, state)
    await db.commit()
    view = await docs.state(db, profile, row)
    assert view["mode"] == "manual" and not any(item["selected"] for item in view["items"])
    assert await docs.queue_selected(db, profile, expected_revision=view["revision"]) == []
    await db.commit()
    await docs.drain_pending()
    assert await db.scalar(select(func.count()).select_from(QuidityDocumentTransfer)) == 0


async def test_public_empty_bound_scope_does_not_expand_to_later_portal_uploads(document_db):
    db = document_db
    profile, bucket, state = await profile_on(db)
    row = await quidity_submissions.enqueue(
        db,
        profile,
        QuidityApplication.model_validate(helpers.application()),
        source="public_fast_working_capital",
    )
    row.status, row.reference_id = "submitted", "QDS-SYNTHETIC"
    await db.commit()
    await statement(db, bucket, state)
    await db.commit()
    assert await docs.process_initial(row.id) == []
    view = await docs.state(db, profile, row)
    assert view["items"][0]["selected"] and view["can_send"]
    assert await db.scalar(select(func.count()).select_from(QuidityDocumentTransfer)) == 0


async def test_selection_revision_and_source_replacement_prevent_stale_send(document_db):
    db = document_db
    profile, bucket, state = await profile_on(db)
    file, _analysis, _ = await statement(db, bucket, state)
    row = await submitted(db, profile)
    view = await docs.state(db, profile, row)
    file.content_hash = "f" * 64
    await db.flush()
    with pytest.raises(HTTPException) as error:
        await docs.save_selection(db, profile, selection(view))
    assert error.value.status_code == 409
    foreign = Bucket(name="Foreign", bucket_type="main_street_intake")
    db.add(foreign)
    await db.flush()
    file.bucket_id = foreign.id
    await db.flush()
    assert not (await docs.state(db, profile, row))["items"]


async def queued_document(db):
    profile, bucket, state = await profile_on(db)
    file, analysis, content = await statement(db, bucket, state)
    submission = await submitted(db, profile)
    view = await docs.state(db, profile, submission)
    await docs.save_selection(db, profile, selection(view))
    view = await docs.state(db, profile, submission)
    identifiers = await docs.queue_selected(db, profile, expected_revision=view["revision"])
    await db.commit()
    return profile, submission, file, analysis, content, identifiers[0]


@pytest.mark.parametrize("provider_renames", [False, True])
async def test_upload_uses_existing_reference_exact_bytes_and_received_is_immutable(
    document_db, monkeypatch, provider_renames
):
    db = document_db
    profile, submission, file, _analysis, content, identifier = await queued_document(db)
    before = submission.payload_hash
    monkeypatch.setattr(docs, "_read_source", lambda source: content)

    async def upload(ref, env, **kwargs):
        assert ref == submission.reference_id and env == "sandbox" and kwargs["content"] == content
        receipt = {
            "document_type": "bank_statement",
            "category": "Bank Statement",
            "file_name": "Bank Statement September 2026.pdf"
            if provider_renames
            else kwargs["file_name"],
            "size_bytes": len(content),
            "statement_month": "2026-09",
            "received_at": "2026-12-10T10:00:00Z",
        }
        return {
            "request_id": "req_docs",
            "data": {"document": receipt, "application": provider_data(submission, [receipt])},
        }

    send = AsyncMock(side_effect=upload)
    create = AsyncMock()
    monkeypatch.setattr(docs.quidity_client, "upload_document", send)
    monkeypatch.setattr(docs.quidity_client, "create_application", create)
    await asyncio.gather(docs.dispatch(identifier), docs.dispatch(identifier))
    await db.refresh(submission)
    transfer = await db.get(QuidityDocumentTransfer, identifier)
    assert transfer.status == "received" and transfer.attempts == 1
    assert transfer.receipt["file_name"] == (
        "Bank Statement September 2026.pdf" if provider_renames else transfer.file_name
    )
    assert send.await_count == 1 and submission.payload_hash == before
    create.assert_not_awaited()
    view = await docs.state(db, profile, submission)
    assert view["provider_received_count"] == 1 and view["items"][0]["locked"]
    await docs.save_selection(
        db, profile, DocumentSelectionWrite(expected_revision=view["revision"], items=[])
    )
    assert (await docs.state(db, profile, submission))["items"][0]["selected"]
    file.deleted_at = datetime.now(UTC)
    await db.flush()
    assert (await docs.state(db, profile, submission))["history"][0]["status"] == "received"


@pytest.mark.parametrize(
    "failure,status",
    [
        (docs.quidity_client.QuidityError("upload_outcome_unknown", ambiguous=True), "uncertain"),
        (docs.quidity_client.QuidityError("rate_limited", retryable=True), "retry_pending"),
        (docs.quidity_client.QuidityError("document_rejected"), "failed"),
    ],
)
async def test_upload_outcomes_are_not_blindly_replayed(document_db, monkeypatch, failure, status):
    db = document_db
    profile, submission, _file, _analysis, content, identifier = await queued_document(db)
    monkeypatch.setattr(docs, "_read_source", lambda source: content)
    send = AsyncMock(side_effect=failure)
    monkeypatch.setattr(docs.quidity_client, "upload_document", send)
    await docs.dispatch(identifier)
    transfer = await db.get(QuidityDocumentTransfer, identifier)
    assert transfer.status == status
    view = await docs.state(db, profile, submission)
    if status != "failed":
        assert await docs.queue_selected(db, profile, expected_revision=view["revision"]) == []
    await db.commit()
    await docs.drain_pending()
    assert send.await_count == 1


async def test_source_changed_or_hash_mismatch_never_reaches_provider(document_db, monkeypatch):
    db = document_db
    _profile, _submission, _file, _analysis, _content, identifier = await queued_document(db)
    monkeypatch.setattr(docs, "_read_source", lambda source: b"%PDF-1.7 wrong source")
    send = AsyncMock()
    monkeypatch.setattr(docs.quidity_client, "upload_document", send)
    await docs.dispatch(identifier)
    transfer = await db.get(QuidityDocumentTransfer, identifier)
    assert transfer.status == "failed" and transfer.error_code == "source_changed"
    send.assert_not_awaited()


@pytest.mark.parametrize("change", ["delete", "business", "lease", "account"])
async def test_revocation_during_storage_read_is_revalidated_before_upload(
    document_db, monkeypatch, change
):
    db = document_db
    profile, _submission, file, _analysis, content, identifier = await queued_document(db)
    entered, release = asyncio.Event(), asyncio.Event()
    original = docs.asyncio.to_thread

    async def paused_read(function, *args, **kwargs):
        if function is docs._read_source:
            entered.set()
            await release.wait()
            return content
        return await original(function, *args, **kwargs)

    monkeypatch.setattr(docs.asyncio, "to_thread", paused_read)
    send = AsyncMock()
    monkeypatch.setattr(docs.quidity_client, "upload_document", send)
    task = asyncio.create_task(docs.dispatch(identifier))
    await entered.wait()
    async with docs.SessionLocal() as other:
        if change == "delete":
            current = await other.get(BucketFile, file.id)
            current.deleted_at = datetime.now(UTC)
        elif change == "business":
            intake = await other.get(PublicUnderwritingIntake, profile.intake_id)
            intake.business_name = "A Different Company"
        elif change == "lease":
            transfer = await other.get(QuidityDocumentTransfer, identifier)
            transfer.claimed_at = datetime.now(UTC) - timedelta(minutes=6)
        else:
            analysis = await other.get(BucketFileAnalysis, _analysis.id)
            analysis.analysis = {
                "key_facts": {
                    "account_holder": "Synthetic Test Company",
                    "bank": "Changed Bank",
                    "account_last4": "5678",
                    "statement_period": "2026-09",
                }
            }
        await other.commit()
    release.set()
    await task
    send.assert_not_awaited()


async def test_accepted_target_identity_drift_blocks_selection_send(document_db):
    db = document_db
    profile, submission, _file, _analysis, _content, _identifier = await queued_document(db)
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
    intake.business_name = "A Different Company"
    await db.flush()
    view = await docs.state(db, profile, submission)
    assert not view["target_matches"] and view["target_identity_issue"] and not view["can_send"]
    with pytest.raises(HTTPException) as error:
        await docs.queue_selected(db, profile, expected_revision=view["revision"])
    assert error.value.status_code == 409


async def test_definitively_failed_same_bytes_can_bind_replacement_without_touching_receipts(
    document_db,
):
    db = document_db
    profile, submission, old, _analysis, content, identifier = await queued_document(db)
    row = await db.get(QuidityDocumentTransfer, identifier)
    row.status, row.error_code = "failed", "source_changed"
    old.deleted_at = datetime.now(UTC)
    bucket = await db.get(Bucket, profile.primary_bucket_id)
    requirement = await db.scalar(
        select(ApplicationRequirementState).where(
            ApplicationRequirementState.profile_id == profile.id
        )
    )
    new, _analysis, _content = await statement(db, bucket, requirement, content=content)
    view = await docs.state(db, profile, submission)
    await docs.save_selection(db, profile, selection(view))
    view = await docs.state(db, profile, submission)
    assert await docs.queue_selected(db, profile, expected_revision=view["revision"]) == [
        identifier
    ]
    assert row.file_id == new.id and row.source_stamp == view["items"][0]["content_version"]


async def test_new_manual_application_honors_pre_saved_empty_and_bound_pending_analysis(
    document_db,
):
    db = document_db
    profile, bucket, state = await profile_on(db)
    await statement(db, bucket, state)
    view = await docs.state(db, profile)
    await docs.save_selection(
        db, profile, DocumentSelectionWrite(expected_revision=view["revision"], items=[])
    )
    row = await quidity_submissions.enqueue(
        db,
        profile,
        QuidityApplication.model_validate(helpers.application()),
        source="underwriting_action",
    )
    row.status, row.reference_id = "submitted", "QDS-SYNTHETIC"
    await db.commit()
    assert await docs.process_initial(row.id) == []
    assert not any(item["selected"] for item in (await docs.state(db, profile, row))["items"])


async def test_expired_sending_becomes_uncertain_and_sparse_get_cannot_reconcile(
    document_db, monkeypatch
):
    db = document_db
    profile, submission, _file, _analysis, _content, identifier = await queued_document(db)
    row = await db.get(QuidityDocumentTransfer, identifier)
    row.status, row.claimed_at = "sending", datetime.now(UTC) - timedelta(minutes=6)
    await db.commit()
    send = AsyncMock()
    monkeypatch.setattr(docs.quidity_client, "upload_document", send)
    await docs.drain_pending()
    await db.refresh(row)
    assert row.status == "uncertain"
    receipt = {
        "file_name": row.file_name,
        "category": "Bank Statement",
        "received_at": "2026-12-10T10:00:00Z",
    }
    get = AsyncMock(
        return_value={"request_id": "req_get", "data": provider_data(submission, [receipt])}
    )
    monkeypatch.setattr(docs.quidity_client, "get_application", get)
    await docs.refresh_provider(db, profile)
    assert row.status == "uncertain" and submission.provider_checked_at
    receipt.update(document_type=row.document_type, size_bytes=row.size_bytes)
    await docs.refresh_provider(db, profile)
    assert row.status == "received"
    send.assert_not_awaited()


async def test_generated_month_labels_cannot_reconcile_two_uncertain_account_uploads(
    document_db, monkeypatch
):
    db = document_db
    profile, bucket, requirement = await profile_on(db)
    for bank, tail in (("Bank One", "1234"), ("Bank Two", "5678")):
        await statement(db, bucket, requirement, bank=bank, last4=tail)
    submission = await submitted(db, profile)
    original_hash = submission.payload_hash
    view = await docs.state(db, profile, submission)
    await docs.save_selection(db, profile, selection(view))
    view = await docs.state(db, profile, submission)
    identifiers = await docs.queue_selected(db, profile, expected_revision=view["revision"])
    assert len(identifiers) == 2
    for identifier in identifiers:
        transfer = await db.get(QuidityDocumentTransfer, identifier)
        transfer.status, transfer.attempts = "uncertain", 1
        transfer.next_attempt_at = None
    await db.commit()
    # The provider's list collapses different accounts into the same month label.
    # Neither list position nor the shared label proves which request was received.
    received = [
        {
            "file_name": "Bank Statement September 2026.pdf",
            "category": "Business Bank Statements",
            "received_at": "2026-12-10T10:00:00Z",
        },
        {
            "file_name": "Bank Statement September 2026.pdf",
            "category": "Business Bank Statements",
            "received_at": "2026-12-10T10:00:01Z",
        },
    ]
    monkeypatch.setattr(
        docs.quidity_client,
        "get_application",
        AsyncMock(
            return_value={
                "request_id": "req_display_labels",
                "data": provider_data(submission, received),
            }
        ),
    )
    send = AsyncMock()
    monkeypatch.setattr(docs.quidity_client, "upload_document", send)
    await docs.refresh_provider(db, profile)
    view = await docs.state(db, profile, submission)
    assert view["provider_received_count"] == 2
    assert all(
        item["transfer"]["status"] == "uncertain" and item["locked"] for item in view["items"]
    )
    assert not view["can_send"] and submission.payload_hash == original_hash
    assert await docs.queue_selected(db, profile, expected_revision=view["revision"]) == []
    await db.commit()
    await docs.drain_pending()
    for identifier in identifiers:
        transfer = await db.get(QuidityDocumentTransfer, identifier)
        assert transfer.status == "uncertain" and transfer.attempts == 1 and transfer.receipt == {}
    send.assert_not_awaited()


async def test_provider_refresh_failure_retains_last_snapshot_and_no_ref_is_not_checked(
    document_db, monkeypatch
):
    db = document_db
    profile, _bucket, _state = await profile_on(db)
    get = AsyncMock(side_effect=docs.quidity_client.QuidityError("network_error"))
    monkeypatch.setattr(docs.quidity_client, "get_application", get)
    await docs.refresh_provider(db, profile)
    get.assert_not_awaited()
    submission = await submitted(db, profile)
    submission.provider_snapshot = provider_data(submission)
    before = submission.provider_snapshot.copy()
    await docs.refresh_provider(db, profile)
    assert submission.provider_snapshot == before and submission.provider_last_checked_at
    assert submission.provider_checked_at is None and submission.provider_refresh_error


async def test_old_get_finishing_after_upload_cannot_overwrite_confirmed_snapshot(
    document_db, monkeypatch
):
    db = document_db
    profile, submission, _file, _analysis, _content, _identifier = await queued_document(db)
    entered, release = asyncio.Event(), asyncio.Event()
    old = provider_data(submission)

    async def delayed_get(*args, **kwargs):
        entered.set()
        await release.wait()
        return {"request_id": "req_old", "data": old}

    monkeypatch.setattr(docs.quidity_client, "get_application", delayed_get)

    async def refresh_in_own_session():
        async with docs.SessionLocal() as other:
            current_profile = await other.get(type(profile), profile.id)
            await docs.refresh_provider(other, current_profile)
            await other.commit()

    task = asyncio.create_task(refresh_in_own_session())
    await entered.wait()
    receipt = {
        "file_name": "QC-confirmed.pdf",
        "document_type": "bank_statement",
        "size_bytes": 50,
        "received_at": "2026-12-10T10:00:00Z",
    }
    async with docs.SessionLocal() as other:
        current = await other.get(QuiditySubmission, submission.id)
        await docs._record_application(
            other, current, provider_data(submission, [receipt]), datetime.now(UTC), "req_new"
        )
        await other.commit()
    release.set()
    await task
    await db.refresh(submission)
    assert len(submission.provider_snapshot["documents_received"]) == 1
    assert submission.request_id == "req_new"


async def test_get_started_during_upload_is_superseded_by_upload_confirmation(
    document_db, monkeypatch
):
    db = document_db
    profile, submission, _file, _analysis, content, identifier = await queued_document(db)
    entered, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(docs, "_read_source", lambda source: content)

    async def delayed_upload(*args, **kwargs):
        entered.set()
        await release.wait()
        receipt = {
            "document_type": "bank_statement",
            "category": "Bank Statement",
            "file_name": kwargs["file_name"],
            "size_bytes": len(content),
            "received_at": "2026-12-10T10:00:00Z",
        }
        return {
            "request_id": "req_upload",
            "data": {"document": receipt, "application": provider_data(submission, [receipt])},
        }

    monkeypatch.setattr(docs.quidity_client, "upload_document", delayed_upload)
    task = asyncio.create_task(docs.dispatch(identifier))
    await entered.wait()
    monkeypatch.setattr(
        docs.quidity_client,
        "get_application",
        AsyncMock(return_value={"request_id": "req_during", "data": provider_data(submission)}),
    )
    await docs.refresh_provider(db, profile)
    await db.commit()
    release.set()
    await task
    await db.refresh(submission)
    assert len(submission.provider_snapshot["documents_received"]) == 1
    assert (await db.get(QuidityDocumentTransfer, identifier)).status == "received"


async def test_send_route_returns_committed_queue_without_waiting_for_upload(
    document_db, monkeypatch
):
    from app.enums import Role
    from app.routers import quidity_submissions as routes

    db = document_db
    profile, submission, _file, _analysis, _content, _identifier = await queued_document(db)
    view = await docs.state(db, profile, submission)
    await db.commit()
    monkeypatch.setattr(
        routes.application_profiles, "load_profile", AsyncMock(return_value=profile)
    )
    send = AsyncMock()
    monkeypatch.setattr(docs, "dispatch", send)
    async with AsyncClient(
        transport=ASGITransport(
            helpers.manual_app(db, SimpleNamespace(role=Role.LOAN_EXEC, id=uuid4()))
        ),
        base_url="http://test",
    ) as browser:
        result = await browser.post(
            f"/application-profiles/{profile.id}/quidity/documents/send",
            json={"expected_revision": view["revision"]},
        )
    assert (
        result.status_code == 200
        and result.json()["documents"]["items"][0]["transfer"]["status"] == "queued"
    )
    send.assert_not_awaited()


async def test_document_routes_enforce_underwriter_and_file_scope_before_provider(
    document_db, monkeypatch
):
    from app.enums import Role
    from app.routers import quidity_submissions as routes

    db = document_db
    profile, _bucket, _state = await profile_on(db)
    calls = [
        ("PUT", "/documents/selection", {"expected_revision": 0, "items": []}),
        ("POST", "/documents/send", {"expected_revision": 0}),
        ("POST", "/refresh", {}),
        ("POST", "/documents/reconcile", {}),
    ]
    remote = AsyncMock()
    monkeypatch.setattr(docs.quidity_client, "get_application", remote)
    for user in (None, SimpleNamespace(role=Role.CLIENT, id=uuid4())):
        async with AsyncClient(
            transport=ASGITransport(helpers.manual_app(db, user)), base_url="http://test"
        ) as browser:
            for method, suffix, body in calls:
                result = await browser.request(
                    method, f"/application-profiles/{profile.id}/quidity{suffix}", json=body
                )
                assert result.status_code in {401, 403}
    monkeypatch.setattr(
        routes.application_profiles,
        "load_profile",
        AsyncMock(side_effect=HTTPException(404, "Application file not found")),
    )
    async with AsyncClient(
        transport=ASGITransport(
            helpers.manual_app(db, SimpleNamespace(role=Role.LOAN_EXEC, id=uuid4()))
        ),
        base_url="http://test",
    ) as browser:
        for method, suffix, body in calls:
            result = await browser.request(
                method, f"/application-profiles/{profile.id}/quidity{suffix}", json=body
            )
            assert result.status_code == 404
    remote.assert_not_awaited()
