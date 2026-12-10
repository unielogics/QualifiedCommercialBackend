"""Safe diagnostic observations and a DB-only receipt summary for staff headers."""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import HTTPException
from sqlalchemy import String, and_, case, cast, func, or_, select

from app.models.quidity_submission import (
    QuidityDeliveryEvent,
    QuidityDocumentSendBatch,
    QuidityDocumentTransfer,
    QuiditySubmission,
)
from app.services import quidity_client, secure_ssns

SERVICE_REASONS = {
    "snapshot_unavailable",
    "source_changed",
    "document_unavailable",
    "pending_completion",
    "worker_lease_expired",
    "unexpected_error",
    "observation_unavailable",
}
OUTCOMES = {
    "started",
    "accepted",
    "checked",
    "rejected",
    "retry_scheduled",
    "uncertain",
    "not_sent",
    "superseded",
}
EVENT_TYPES = {"started", "finished", "lease_expired"}


def timestamp(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
        if value.tzinfo is None:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def iso(value):
    value = timestamp(value)
    return value.isoformat() if value else None


def _document_metadata(value):
    if not isinstance(value, dict):
        return {}
    result = {}
    if (
        isinstance(value.get("document_type"), str)
        and value["document_type"] in quidity_client.DOCUMENT_TYPES
    ):
        result["document_type"] = value["document_type"]
    size = value.get("size_bytes")
    if type(size) is int and 0 < size <= quidity_client.MAX_DOCUMENT_BYTES:
        result["size_bytes"] = size
    month = value.get("statement_month")
    if isinstance(month, str) and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        result["statement_month"] = month
    if received := timestamp(value.get("received_at")):
        result["received_at"] = received.isoformat()
    name = value.get("file_name")
    safe_name = bool(
        isinstance(name, str)
        and (
            re.fullmatch(
                r"QC-[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}\.(?:pdf|png|jpg|jpeg|tif|tiff)",
                name,
            )
            or re.fullmatch(
                r"Bank Statement (?:January|February|March|April|May|June|July|August|September|October|November|December) \d{4}\.pdf",
                name,
            )
        )
    )
    if safe_name:
        result["file_name"] = name
    fingerprint = value.get("file_name_fingerprint")
    if isinstance(fingerprint, str) and re.fullmatch(r"[a-f0-9]{64}", fingerprint):
        result["file_name_fingerprint"] = fingerprint
    for key in ("file_name_matches_requested", "file_name_matches_known_display"):
        if type(value.get(key)) is bool:
            result[key] = value[key]
    return result


def safe_observation(value):
    value = value if isinstance(value, dict) else {}
    status = value.get("http_status")
    stage, reason = value.get("validation_stage"), value.get("validation_reason")
    return {
        "http_status": status if type(status) is int and 100 <= status <= 599 else None,
        "request_id": quidity_client.safe_request_id(value.get("request_id")),
        "request_started_at": timestamp(value.get("request_started_at")),
        "request_finished_at": timestamp(value.get("request_finished_at")),
        "response_received": value.get("response_received") is True,
        "validation_stage": stage
        if isinstance(stage, str) and stage in quidity_client.OBSERVATION_STAGES
        else None,
        "reason": reason
        if isinstance(reason, str) and reason in quidity_client.OBSERVATION_REASONS
        else None,
        "document_metadata": _document_metadata(value.get("document_metadata")),
    }


async def record(
    db,
    submission,
    *,
    attempt_id,
    operation,
    event_type,
    outcome,
    attempt_number=None,
    transfer=None,
    observation=None,
    reason=None,
    occurred_at=None,
):
    """Append once for this event; callers commit it with the corresponding state."""
    if (
        operation not in quidity_client.OBSERVATION_OPERATIONS
        or event_type not in EVENT_TYPES
        or outcome not in OUTCOMES
    ):
        raise ValueError("Unsupported delivery event")
    identifier = uuid5(NAMESPACE_URL, f"qc-quidity-delivery:{attempt_id}:{event_type}")
    existing = await db.get(QuidityDeliveryEvent, identifier)
    if existing is not None:
        return existing
    observed = safe_observation(observation)
    fixed_reasons = (
        SERVICE_REASONS | quidity_client.OBSERVATION_REASONS | set(quidity_client.ERROR_MESSAGES)
    )
    fixed_reason = observed["reason"] or (
        reason if isinstance(reason, str) and reason in fixed_reasons else None
    )
    if observation is None and event_type == "finished" and fixed_reason is None:
        fixed_reason = "observation_unavailable"
    event = QuidityDeliveryEvent(
        id=identifier,
        profile_id=submission.profile_id,
        submission_id=submission.id,
        transfer_id=transfer.id if transfer else None,
        attempt_id=attempt_id,
        attempt_number=attempt_number,
        operation=operation,
        event_type=event_type,
        occurred_at=occurred_at or datetime.now(UTC),
        environment=submission.environment,
        reference_id=quidity_client.safe_identifier(submission.reference_id, 64),
        request_id=observed["request_id"],
        http_status=observed["http_status"],
        outcome=outcome,
        reason=fixed_reason,
        request_started_at=observed["request_started_at"],
        request_finished_at=observed["request_finished_at"],
        response_received=observed["response_received"],
        validation_stage=observed["validation_stage"],
        document_metadata=observed["document_metadata"],
        document_type=transfer.document_type
        if transfer and transfer.document_type in quidity_client.DOCUMENT_TYPES
        else None,
        statement_month=transfer.statement_month if transfer else None,
        account_last_four=transfer.account_last_four if transfer else None,
    )
    db.add(event)
    return event


async def finished(db, attempt_id):
    identifier = uuid5(NAMESPACE_URL, f"qc-quidity-delivery:{attempt_id}:finished")
    return await db.get(QuidityDeliveryEvent, identifier)


def event_read(row):
    return {
        key: getattr(row, key)
        for key in (
            "operation",
            "event_type",
            "environment",
            "reference_id",
            "request_id",
            "http_status",
            "outcome",
            "reason",
            "response_received",
            "validation_stage",
            "document_type",
            "statement_month",
            "account_last_four",
            "document_metadata",
            "attempt_number",
        )
    } | {
        "id": str(row.id),
        "attempt_id": str(row.attempt_id),
        "occurred_at": iso(row.occurred_at),
        "request_started_at": iso(row.request_started_at),
        "request_finished_at": iso(row.request_finished_at),
    }


def _cursor(row):
    return (
        base64.urlsafe_b64encode(json.dumps([iso(row.occurred_at), str(row.id)]).encode())
        .decode()
        .rstrip("=")
    )


async def log_page(db, profile_id, *, limit=20, cursor=None):
    query = select(QuidityDeliveryEvent).where(QuidityDeliveryEvent.profile_id == profile_id)
    if cursor:
        try:
            if len(cursor) > 300:
                raise ValueError
            values = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
            if (
                not isinstance(values, list)
                or len(values) != 2
                or not all(isinstance(value, str) for value in values)
            ):
                raise ValueError
            before, identifier = timestamp(values[0]), UUID(values[1])
            if before is None or len(values) != 2:
                raise ValueError
        except (ValueError, TypeError, IndexError, KeyError):
            raise HTTPException(422, "Invalid delivery-log cursor.") from None
        query = query.where(
            or_(
                QuidityDeliveryEvent.occurred_at < before,
                and_(
                    QuidityDeliveryEvent.occurred_at == before, QuidityDeliveryEvent.id < identifier
                ),
            )
        )
    rows = list(
        await db.scalars(
            query.order_by(
                QuidityDeliveryEvent.occurred_at.desc(), QuidityDeliveryEvent.id.desc()
            ).limit(limit + 1)
        )
    )
    shown = rows[:limit]
    return {
        "events": [event_read(row) for row in shown],
        "next_cursor": _cursor(shown[-1]) if len(rows) > limit and shown else None,
    }


async def status_summary(db, profile_id):
    """One saved header, aggregate ledgers and safe provider metadata; no decrypt/discover."""
    row = (
        await db.execute(
            select(
                QuiditySubmission.id,
                QuiditySubmission.environment,
                QuiditySubmission.status,
                QuiditySubmission.reference_id,
                QuiditySubmission.submitted_at,
                QuiditySubmission.provider_snapshot,
                QuiditySubmission.provider_checked_at,
                QuiditySubmission.provider_last_checked_at,
                QuiditySubmission.provider_refresh_error,
                QuiditySubmission.updated_at,
            )
            .where(QuiditySubmission.profile_id == profile_id)
            .order_by(QuiditySubmission.created_at.desc(), QuiditySubmission.id.desc())
            .limit(1)
        )
    ).first()
    counts = {
        "confirmed_upload_count": 0,
        "pending_upload_count": 0,
        "uncertain_upload_count": 0,
        "failed_upload_count": 0,
    }
    last_received, last_queued, transfer_activity = None, None, None
    if row:
        transfer = QuidityDocumentTransfer
        confirmed = and_(
            transfer.status == "received",
            transfer.received_at.is_not(None),
            transfer.receipt["document_type"].as_string() == transfer.document_type,
            cast(transfer.receipt["size_bytes"], String) == cast(transfer.size_bytes, String),
            transfer.receipt["file_name"].as_string().is_not(None),
            transfer.receipt["file_name"].as_string() != "",
            transfer.receipt["received_at"].as_string().is_not(None),
            transfer.receipt["received_at"].as_string() != "",
        )
        confirmed_case = case((confirmed, 1), else_=0)
        result = (
            await db.execute(
                select(
                    func.sum(confirmed_case),
                    func.sum(
                        case(
                            (transfer.status.in_(["queued", "sending", "retry_pending"]), 1),
                            else_=0,
                        )
                    ),
                    func.sum(
                        case(
                            (
                                or_(
                                    transfer.status == "uncertain",
                                    and_(transfer.status == "received", confirmed_case == 0),
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    func.sum(case((transfer.status == "failed", 1), else_=0)),
                    func.max(case((confirmed, transfer.received_at), else_=None)),
                    func.max(transfer.updated_at),
                ).where(transfer.submission_id == row.id)
            )
        ).one()
        counts = dict(zip(counts, [int(value or 0) for value in result[:4]], strict=True))
        last_received, transfer_activity = result[4:]
        last_queued = await db.scalar(
            select(func.max(QuidityDocumentSendBatch.queued_at)).where(
                QuidityDocumentSendBatch.submission_id == row.id
            )
        )
    last_attempt = await db.scalar(
        select(func.max(QuidityDeliveryEvent.occurred_at)).where(
            QuidityDeliveryEvent.profile_id == profile_id,
            QuidityDeliveryEvent.event_type == "started",
        )
    )
    event_activity = await db.scalar(
        select(func.max(QuidityDeliveryEvent.occurred_at)).where(
            QuidityDeliveryEvent.profile_id == profile_id
        )
    )
    snapshot = row.provider_snapshot if row and isinstance(row.provider_snapshot, dict) else {}
    documents = snapshot.get("documents_received")
    provider_dates = (
        [timestamp(item.get("received_at")) for item in documents if isinstance(item, dict)]
        if isinstance(documents, list)
        else []
    )
    provider_dates = [value for value in provider_dates if value]
    acknowledged = bool(row and row.status == "submitted" and row.reference_id)
    app_status = row.status if row else "not_submitted"
    state = (
        "receipt_unconfirmed"
        if counts["uncertain_upload_count"]
        else "needs_attention"
        if counts["failed_upload_count"] or app_status == "needs_attention"
        else "pending_completion"
        if app_status == "pending_completion"
        else "sending"
        if counts["pending_upload_count"] or app_status in {"queued", "sending", "retry_pending"}
        else "documents_confirmed"
        if acknowledged and counts["confirmed_upload_count"]
        else "application_received"
        if acknowledged
        else "not_submitted"
    )
    activity = [
        timestamp(value)
        for value in (
            event_activity,
            transfer_activity,
            row.updated_at if row else None,
            last_queued,
        )
    ]
    activity = [value for value in activity if value]
    return {
        "configured": quidity_client.configured()
        and secure_ssns.configured()
        and (not row or row.environment == quidity_client.environment()),
        "environment": row.environment if row else quidity_client.environment(),
        "status": state,
        "app_status": app_status,
        "app_acknowledged": acknowledged,
        "app_received_at": iso(row.submitted_at) if row else None,
        "reference_id": row.reference_id if row else None,
        "provider_received_count": len(documents) if isinstance(documents, list) else None,
        "provider_last_received_at": max(provider_dates).isoformat() if provider_dates else None,
        "provider_checked_at": iso(row.provider_checked_at) if row else None,
        "provider_last_checked_at": iso(row.provider_last_checked_at) if row else None,
        "provider_error": bool(row and row.provider_refresh_error),
        **counts,
        "last_queued_at": iso(last_queued),
        "last_received_at": iso(last_received),
        "last_attempt_at": iso(last_attempt),
        "last_activity_at": max(activity).isoformat() if activity else None,
    }
