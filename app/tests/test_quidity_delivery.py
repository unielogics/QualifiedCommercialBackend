"""Synthetic ORM evidence for safe observations, receipt truth and lightweight reads."""

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select

from app.enums import Role
from app.models.quidity_submission import QuidityDeliveryEvent, QuidityDocumentTransfer
from app.services import quidity_client as client
from app.services import quidity_delivery as delivery
from app.services import quidity_documents as docs
from app.services import quidity_submissions as applications
from app.tests import test_quidity_documents as fixtures
from app.tests import test_quidity_submissions as helpers

database, db = fixtures.database, fixtures.db
document_db, document_clock = fixtures.document_db, fixtures.document_clock


def observation(operation="upload_document", *, status=201, reason=None, metadata=None):
    return {
        "operation": operation,
        "request_started_at": "2026-12-10T13:11:58Z",
        "request_finished_at": "2026-12-10T13:11:59Z",
        "http_status": status,
        "request_id": "req_synthetic_observation",
        "response_received": status is not None,
        "validation_stage": "receipt_match" if reason else "confirmed",
        "validation_reason": reason,
        "document_metadata": metadata or {},
    }


async def events(db, profile_id):
    return list(
        await db.scalars(
            select(QuidityDeliveryEvent)
            .where(QuidityDeliveryEvent.profile_id == profile_id)
            .order_by(QuidityDeliveryEvent.occurred_at, QuidityDeliveryEvent.id)
        )
    )


def upload_result(submission, content, *, status=201):
    receipt = {
        "file_name": "Bank Statement September 2026.pdf",
        "document_type": "bank_statement",
        "size_bytes": len(content),
        "received_at": "2026-12-10T13:11:59Z",
    }
    return {
        "request_id": "req_synthetic_observation",
        "data": {
            "document": receipt,
            "application": fixtures.provider_data(submission, [receipt]),
        },
        "observation": observation(status=status, metadata=receipt),
    }


@pytest.mark.parametrize("http_status", [200, 201])
async def test_upload_receipt_and_one_terminal_event_commit_together(
    document_db, monkeypatch, http_status
):
    db = document_db
    profile, submission, _file, _analysis, content, identifier = await fixtures.queued_document(db)
    monkeypatch.setattr(docs, "_read_source", lambda file: content)
    send = AsyncMock(return_value=upload_result(submission, content, status=http_status))
    monkeypatch.setattr(client, "upload_document", send)
    await docs.dispatch(identifier)
    await db.refresh(submission)
    transfer = await db.get(QuidityDocumentTransfer, identifier)
    rows = await events(db, profile.id)
    assert len(rows) == 2
    assert [row.event_type for row in rows] == ["started", "finished"]
    assert rows[0].attempt_id == rows[1].attempt_id
    assert rows[0].http_status is None
    assert rows[1].http_status == http_status and rows[1].outcome == "accepted"
    assert rows[1].request_id == "req_synthetic_observation"
    assert rows[1].document_metadata["size_bytes"] == len(content)
    assert "category" not in rows[1].document_metadata
    assert transfer.status == "received" and transfer.claim_token is None
    assert submission.provider_snapshot["documents_received"] == [transfer.receipt]
    summary = await delivery.status_summary(db, profile.id)
    assert summary["confirmed_upload_count"] == 1 and summary["status"] == "documents_confirmed"
    await docs.dispatch(identifier)
    assert len(await events(db, profile.id)) == 2 and send.await_count == 1


@pytest.mark.parametrize(
    "http_status,code,reason,retryable,ambiguous,status,outcome",
    [
        (
            201,
            "upload_outcome_unknown",
            "file_name_mismatch",
            False,
            True,
            "uncertain",
            "uncertain",
        ),
        (200, "upload_outcome_unknown", "invalid_envelope", False, True, "uncertain", "uncertain"),
        (
            429,
            "rate_limited",
            "unexpected_http_status",
            True,
            False,
            "retry_pending",
            "retry_scheduled",
        ),
        (422, "document_rejected", "provider_rejected", False, False, "failed", "rejected"),
        (
            None,
            "document_unavailable",
            "connect_error",
            True,
            False,
            "retry_pending",
            "retry_scheduled",
        ),
    ],
)
async def test_rejected_receipt_retains_actual_http_evidence_without_replay(
    document_db, monkeypatch, http_status, code, reason, retryable, ambiguous, status, outcome
):
    db = document_db
    profile, _submission, _file, _analysis, content, identifier = await fixtures.queued_document(db)
    monkeypatch.setattr(docs, "_read_source", lambda file: content)
    failure = client.QuidityError(
        code,
        retryable=retryable,
        ambiguous=ambiguous,
        observation=observation(status=http_status, reason=reason),
    )
    send = AsyncMock(side_effect=failure)
    monkeypatch.setattr(client, "upload_document", send)
    await docs.dispatch(identifier)
    transfer = await db.get(QuidityDocumentTransfer, identifier)
    terminal = (await events(db, profile.id))[-1]
    assert transfer.status == status and not transfer.receipt
    assert terminal.http_status == http_status and terminal.reason == reason
    assert terminal.outcome == outcome
    await docs.dispatch(identifier)
    assert send.await_count == 1


async def test_atomic_receipt_persistence_failure_keeps_observed_status_as_uncertain(
    document_db, monkeypatch
):
    db = document_db
    profile, submission, _file, _analysis, content, identifier = await fixtures.queued_document(db)
    monkeypatch.setattr(docs, "_read_source", lambda file: content)
    monkeypatch.setattr(
        client, "upload_document", AsyncMock(return_value=upload_result(submission, content))
    )
    original = delivery.record
    rejected = False

    async def record(*args, **kwargs):
        nonlocal rejected
        if kwargs["outcome"] == "accepted" and not rejected:
            rejected = True
            raise RuntimeError("synthetic persistence interruption")
        return await original(*args, **kwargs)

    monkeypatch.setattr(delivery, "record", record)
    await docs.dispatch(identifier)
    await db.refresh(submission)
    transfer = await db.get(QuidityDocumentTransfer, identifier)
    assert transfer.status == "uncertain" and not transfer.receipt
    assert not submission.provider_snapshot
    rows = await events(db, profile.id)
    assert len(rows) == 2 and rows[-1].http_status == 201 and rows[-1].outcome == "uncertain"


@pytest.mark.parametrize(
    "change",
    [
        {"received_at": ""},
        {"received_at": None},
        {"file_name": ""},
        {"document_type": "voided_check"},
        {"size_bytes": "1433"},
    ],
)
async def test_header_never_confirms_malformed_or_mismatched_receipt(document_db, change):
    db = document_db
    profile, submission, _file, _analysis, content, identifier = await fixtures.queued_document(db)
    transfer = await db.get(QuidityDocumentTransfer, identifier)
    transfer.status, transfer.received_at = "received", datetime.now(UTC)
    transfer.receipt = {**upload_result(submission, content)["data"]["document"], **change}
    await db.commit()
    summary = await delivery.status_summary(db, profile.id)
    assert not docs._receipt_confirmed(transfer)
    assert summary["confirmed_upload_count"] == 0 and summary["uncertain_upload_count"] == 1
    assert summary["last_received_at"] is None


async def test_superseded_upload_response_keeps_observation_without_receipt_or_lease_change(
    document_db, monkeypatch
):
    db = document_db
    profile, submission, _file, _analysis, content, identifier = await fixtures.queued_document(db)
    monkeypatch.setattr(docs, "_read_source", lambda file: content)
    new_token = uuid4()

    async def late_result(*args):
        async with docs.SessionLocal() as other:
            transfer = await other.get(QuidityDocumentTransfer, identifier)
            transfer.claim_token = new_token
            await other.commit()
        return upload_result(submission, content, status=200)

    monkeypatch.setattr(docs, "_send_current", late_result)
    await docs.dispatch(identifier)
    transfer = await db.get(QuidityDocumentTransfer, identifier)
    terminal = (await events(db, profile.id))[-1]
    assert terminal.http_status == 200 and terminal.outcome == "superseded"
    assert transfer.claim_token == new_token and transfer.status == "sending"
    assert not transfer.receipt


async def test_legacy_provider_aggregate_is_not_individual_confirmation_or_fake_history(
    document_db, monkeypatch
):
    db = document_db
    profile, bucket, requirement = await fixtures.profile_on(db)
    for bank in ("Synthetic Alpha", "Synthetic Beta"):
        for month in ("2026-07", "2026-08", "2026-09"):
            await fixtures.statement(db, bucket, requirement, month, bank=bank)
    submission = await fixtures.submitted(db, profile)
    items, _files, _analyses = await docs.discover(db, profile)
    for index, item in enumerate(items):
        db.add(
            QuidityDocumentTransfer(
                submission_id=submission.id,
                file_id=item["_file"].id,
                content_hash=item["_hash"],
                source_stamp=item["content_version"],
                document_type=item["document_type"],
                statement_month=item["statement_month"],
                file_name=f"QC-{uuid4()}.pdf",
                content_type="application/pdf",
                size_bytes=item["_file"].size_bytes,
                status="uncertain",
                attempts=1,
                request_id=f"req_historical_{index}",
            )
        )
    submission.provider_snapshot = fixtures.provider_data(
        submission,
        [
            {
                "category": "Bank Statement",
                "file_name": "Bank Statement September 2026.pdf",
                "received_at": f"2026-12-10T13:12:{index:02}Z",
            }
            for index in range(6)
        ],
    )
    await db.commit()
    monkeypatch.setattr(
        applications, "decrypt", AsyncMock(side_effect=AssertionError("no decrypt"))
    )
    monkeypatch.setattr(docs, "discover", AsyncMock(side_effect=AssertionError("no discovery")))
    monkeypatch.setattr(client, "get_application", AsyncMock(side_effect=AssertionError("no HTTP")))
    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _executemany):
        statements.append(statement)

    event.listen(db.bind.sync_engine, "before_cursor_execute", capture)
    try:
        summary = await delivery.status_summary(db, profile.id)
    finally:
        event.remove(db.bind.sync_engine, "before_cursor_execute", capture)
    assert summary["app_acknowledged"] and summary["provider_received_count"] == 6
    assert summary["provider_last_received_at"] == "2026-12-10T13:12:05+00:00"
    assert summary["confirmed_upload_count"] == 0 and summary["uncertain_upload_count"] == 6
    assert summary["last_attempt_at"] is None and summary["last_queued_at"] is None
    assert summary["status"] == "receipt_unconfirmed"
    assert not await events(db, profile.id)
    assert not any(
        "encrypted_payload" in sql or "bucket_file_analyses" in sql for sql in statements
    )


@pytest.mark.parametrize("rejected", [False, True])
async def test_refresh_records_read_http200_without_claiming_upload_receipts(
    document_db, monkeypatch, rejected
):
    db = document_db
    profile, bucket, _requirement = await fixtures.profile_on(db)
    submission = await fixtures.submitted(db, profile)
    old = fixtures.provider_data(submission, [{"received_at": "2026-12-10T13:00:00Z"}])
    submission.provider_snapshot = old
    await db.commit()
    observed = observation(
        "get_application", status=200, reason="invalid_json" if rejected else None
    )
    get = AsyncMock(
        side_effect=client.QuidityError("invalid_response", observation=observed)
        if rejected
        else None,
        return_value={"data": fixtures.provider_data(submission, []), "observation": observed},
    )
    monkeypatch.setattr(client, "get_application", get)
    attempt = await docs.begin_refresh(db, profile)
    await db.commit()
    async with docs.SessionLocal() as other:
        assert await other.scalar(select(func.count()).select_from(QuidityDeliveryEvent)) == 1
    await docs.refresh_provider(db, profile, attempt_id=attempt)
    await db.commit()
    rows = await events(db, profile.id)
    assert len(rows) == 2 and rows[-1].http_status == 200
    assert rows[-1].operation == "get_application"
    assert rows[-1].outcome == ("rejected" if rejected else "checked")
    assert rows[-1].attempt_number is None
    summary = await delivery.status_summary(db, profile.id)
    assert summary["confirmed_upload_count"] == 0
    assert summary["provider_received_count"] == (1 if rejected else 0)


async def test_expired_upload_lease_logs_unknown_http_and_never_reuploads(document_db, monkeypatch):
    db = document_db
    profile, _submission, _file, _analysis, _content, identifier = await fixtures.queued_document(
        db
    )
    transfer = await db.get(QuidityDocumentTransfer, identifier)
    transfer.status, transfer.claim_token = "sending", uuid4()
    transfer.claimed_at, transfer.attempts = datetime.now(UTC) - timedelta(minutes=6), 1
    await db.commit()
    send = AsyncMock()
    monkeypatch.setattr(client, "upload_document", send)
    await docs.drain_pending()
    await db.refresh(transfer)
    rows = await events(db, profile.id)
    assert transfer.status == "uncertain" and len(rows) == 1
    assert rows[0].event_type == "lease_expired" and rows[0].http_status is None
    assert rows[0].reason == "worker_lease_expired" and not rows[0].response_received
    send.assert_not_awaited()


async def test_application_acceptance_records_actual_response_atomically(db, monkeypatch):
    profile, submission = await helpers.queued(db)
    await db.commit()
    result = helpers.accepted()
    result["observation"] = observation("create_application")
    monkeypatch.setattr(client, "create_application", AsyncMock(return_value=result))
    await applications.dispatch(submission.id)
    await db.refresh(submission)
    rows = await events(db, profile.id)
    assert submission.status == "submitted"
    assert [row.outcome for row in rows] == ["started", "accepted"]
    assert rows[-1].http_status == 201 and rows[-1].reference_id == submission.reference_id


async def test_late_application_response_is_logged_without_overwriting_newer_claim(db, monkeypatch):
    profile, submission = await helpers.queued(db)
    await db.commit()
    entered, release = asyncio.Event(), asyncio.Event()

    async def create(*args):
        entered.set()
        await release.wait()
        return {**helpers.accepted(), "observation": observation("create_application")}

    monkeypatch.setattr(client, "create_application", create)
    task = asyncio.create_task(applications.dispatch(submission.id))
    await asyncio.wait_for(entered.wait(), 5)
    new_token = uuid4()
    newer_start = datetime.now(UTC)
    async with applications.SessionLocal() as other:
        row = await other.get(type(submission), submission.id)
        row.claim_token = new_token
        await delivery.record(
            other,
            row,
            attempt_id=new_token,
            operation="create_application",
            event_type="started",
            outcome="started",
            attempt_number=2,
            occurred_at=newer_start,
        )
        await other.commit()
    release.set()
    await task
    await db.refresh(submission)
    rows = await events(db, profile.id)
    terminal = next(row for row in rows if row.event_type == "finished")
    assert terminal.outcome == "superseded" and terminal.http_status == 201
    assert submission.status == "sending" and submission.claim_token == new_token
    assert not submission.reference_id
    summary = await delivery.status_summary(db, profile.id)
    assert summary["last_attempt_at"] == newer_start.isoformat()


def test_observation_sanitizer_never_persists_raw_identity_or_body():
    unsafe = "qd_test_do_not_store"
    result = delivery.safe_observation(
        {
            **observation(),
            "request_id": unsafe,
            "body": {"ssn": "123456789"},
            "validation_reason": ["raw"],
            "validation_stage": {"raw": "unsafe"},
            "document_metadata": {
                "file_name": "Private Person 123456789.pdf",
                "category": unsafe,
                "document_type": "bank_statement",
                "size_bytes": 1433,
                "received_at": "2026-12-10T13:11:59Z",
                "statement_month": "2026-09",
                "source_url": "https://private.invalid/token",
                "ssn": "123456789",
            },
        }
    )
    serialized = json.dumps(result, default=str)
    assert unsafe not in serialized and "123456789" not in serialized
    assert "private.invalid" not in serialized and "Private Person" not in serialized
    assert result["request_id"] is None and result["validation_stage"] is None
    assert result["document_metadata"]["size_bytes"] == 1433


async def test_event_append_idempotency_and_scoped_cursor(db):
    profile, submission = await helpers.queued(db)
    other_profile, other_submission = await helpers.queued(db)
    attempt = uuid4()
    first = await delivery.record(
        db,
        submission,
        attempt_id=attempt,
        operation="get_application",
        event_type="finished",
        outcome="checked",
        observation=observation("get_application", status=200),
    )
    await db.flush()
    duplicate = await delivery.record(
        db,
        submission,
        attempt_id=attempt,
        operation="get_application",
        event_type="finished",
        outcome="rejected",
        observation=observation(status=500),
    )
    assert duplicate.id == first.id and duplicate.http_status == 200
    for row in (submission, submission, other_submission):
        await delivery.record(
            db,
            row,
            attempt_id=uuid4(),
            operation="get_application",
            event_type="started",
            outcome="started",
        )
    await db.commit()
    page = await delivery.log_page(db, profile.id, limit=2)
    following = await delivery.log_page(db, profile.id, limit=2, cursor=page["next_cursor"])
    assert len(page["events"]) == 2 and len(following["events"]) == 1
    assert {row["id"] for row in page["events"]}.isdisjoint(
        row["id"] for row in following["events"]
    )
    assert len((await delivery.log_page(db, other_profile.id))["events"]) == 1
    invalid = base64.urlsafe_b64encode(json.dumps(["2026-12-10T00:00:00Z", {}]).encode()).decode()
    with pytest.raises(HTTPException) as error:
        await delivery.log_page(db, profile.id, cursor=invalid)
    assert error.value.status_code == 422


async def test_status_and_log_routes_require_staff_and_profile_acl_and_no_store(db, monkeypatch):
    from app.routers import quidity_submissions as routes

    profile, _submission = await helpers.queued(db)
    await db.commit()
    for role in (None, Role.CLIENT, Role.BROKER):
        user = SimpleNamespace(role=role, id=uuid4()) if role else None
        async with AsyncClient(
            transport=ASGITransport(helpers.manual_app(db, user)), base_url="http://test"
        ) as browser:
            for suffix in ("status", "delivery-log"):
                response = await browser.get(f"/application-profiles/{profile.id}/quidity/{suffix}")
                assert response.status_code in (401, 403)
    user = SimpleNamespace(role=Role.LOAN_EXEC, id=uuid4())
    guard = AsyncMock(return_value=profile)
    monkeypatch.setattr(routes.application_profiles, "load_profile", guard)
    async with AsyncClient(
        transport=ASGITransport(helpers.manual_app(db, user)), base_url="http://test"
    ) as browser:
        for suffix in ("status", "delivery-log"):
            response = await browser.get(f"/application-profiles/{profile.id}/quidity/{suffix}")
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        guard.side_effect = HTTPException(404, "Application file not found")
        for suffix in ("status", "delivery-log"):
            response = await browser.get(f"/application-profiles/{uuid4()}/quidity/{suffix}")
            assert response.status_code == 404
