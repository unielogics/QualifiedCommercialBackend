"""One delivery vocabulary and durable retry guard for email and SMS."""

from __future__ import annotations

import hashlib
import json
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models.communication_dispatch import CommunicationDispatch


def ambiguous_outcome(detail: str | None) -> bool:
    value = (detail or "").lower()
    return any(word in value for word in (
        "send_failed:", "timeout", "timed out", "connection reset", "unconfirmed",
        "uncertain", "could not confirm", "sent_not_recorded", "sent_but_",
        "relay is unreachable", "remoteprotocolerror", "readerror", "writeerror",
        "connecterror", "networkerror", "protocolerror", "jsondecodeerror",
        "endpointconnectionerror", "connectionclosederror", "http_500", "http_502", "http_503", "http_504",
    ))


def delivery_state(status, detail=None, *, can_send=True, blocked_reason=None,
                   suppressed=False, opted_out=False, has_phone=True,
                   consented=True, provider_available=True, consumed=False,
                   recipient_matches=True):
    status = str(status or "queued").lower()
    reason = str(detail or "").strip() or None
    if status in {"sent", "delivered", "received"}:
        warning = bool(reason and ambiguous_outcome(reason))
        return {"status": status, "label": "Reply received" if status == "received" else status.capitalize(),
                "reason": reason if warning else None, "action": "refresh" if warning else "none", "can_retry": False}
    if status in {"queued", "sending", "uncertain"} or ambiguous_outcome(reason):
        uncertain = status == "uncertain" or ambiguous_outcome(reason)
        return {"status": "uncertain" if uncertain else status,
                "label": "Delivery unconfirmed" if uncertain else "Sending",
                "reason": reason or "Refresh delivery status before sending another copy.",
                "action": "refresh", "can_retry": False}
    if consumed:
        return {"status": status, "label": "Not delivered", "reason": "A newer delivery attempt is recorded in this conversation.", "action": "none", "can_retry": False}
    if not recipient_matches:
        return {"status": "blocked", "label": "Review recipient", "reason": "The original recipient differs from the current file contact. Review the contact and compose a new message.", "action": "review_contact", "can_retry": False}
    if suppressed or opted_out:
        return {"status": "blocked", "label": "Cannot deliver", "reason": blocked_reason or reason or "This contact cannot receive messages.", "action": "contact_support" if suppressed else "review_contact", "can_retry": False}
    if not has_phone:
        return {"status": "blocked", "label": "Cannot deliver", "reason": blocked_reason or "Add a valid contact address or mobile number to the file.", "action": "review_contact", "can_retry": False}
    if not consented:
        return {"status": "blocked", "label": "Consent required", "reason": blocked_reason or "Transactional SMS consent is required.", "action": "resolve_consent", "can_retry": False}
    if not provider_available:
        return {"status": "blocked", "label": "Cannot deliver", "reason": blocked_reason or "The delivery provider is unavailable.", "action": "refresh", "can_retry": False}
    if status in {"bounced", "complained", "undelivered"}:
        return {"status": status, "label": "Cannot deliver", "reason": reason or "Review the recipient before sending another message.", "action": "review_contact", "can_retry": False}
    if not can_send:
        return {"status": "blocked", "label": "Cannot deliver", "reason": blocked_reason or reason or "Sending is unavailable for this contact.", "action": "refresh", "can_retry": False}
    retry = status in {"failed", "blocked"}
    if status == "blocked" and retry:
        reason = "The earlier attempt was blocked before delivery. You can retry now."
    return {"status": status, "label": "Not delivered" if retry else status.replace("_", " ").capitalize(), "reason": reason, "action": "retry" if retry else "none", "can_retry": retry}


def sms_delivery(row, state, *, consumed=False, suppressed=False):
    return delivery_state(row.status, row.detail, can_send=state.can_send,
                          blocked_reason=state.blocked_reason, suppressed=suppressed,
                          opted_out=state.opted_out, has_phone=bool(state.phone),
                          consented=state.transactional_consented,
                          provider_available=state.provider_available, consumed=consumed,
                          recipient_matches=bool(state.phone and row.phone_e164 == state.phone))


async def retry_children(db, kind: str, ids):
    if not ids:
        return {}
    rows = (await db.scalars(select(CommunicationDispatch).where(
        CommunicationDispatch.retry_of_kind == kind,
        CommunicationDispatch.retry_of_id.in_(ids),
    ))).all()
    return {row.retry_of_id: row for row in rows}


async def claim(db, *, channel: str, profile_id: UUID, actor_user_id: UUID,
                subject_kind: str, subject_id: UUID, payload: dict,
                idempotency_key: UUID | None = None, facility_id: UUID | None = None,
                retry_of_kind: str | None = None, retry_of_id: UUID | None = None,
                body_text: str | None = None, to_phone: str | None = None,
                result_thread_id: UUID | None = None):
    key = idempotency_key or uuid4()
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    existing = (await db.scalars(select(CommunicationDispatch).where(
        CommunicationDispatch.idempotency_key == key
    ))).one_or_none()
    if existing:
        if (existing.channel, existing.profile_id, existing.actor_user_id, existing.subject_kind,
            existing.subject_id, existing.facility_id, existing.request_hash) != (
                channel, profile_id, actor_user_id, subject_kind, subject_id, facility_id, digest):
            raise HTTPException(409, "This delivery reference belongs to a different request.")
        return existing, False
    if retry_of_kind and retry_of_id:
        prior = (await db.scalars(select(CommunicationDispatch).where(
            CommunicationDispatch.retry_of_kind == retry_of_kind,
            CommunicationDispatch.retry_of_id == retry_of_id,
        ))).one_or_none()
        if prior:
            raise HTTPException(409, "A retry is already recorded. Refresh this conversation to review its delivery status.")
    row = CommunicationDispatch(id=uuid4(), idempotency_key=key, channel=channel,
        profile_id=profile_id, actor_user_id=actor_user_id, subject_kind=subject_kind,
        subject_id=subject_id, facility_id=facility_id, request_hash=digest,
        retry_of_kind=retry_of_kind, retry_of_id=retry_of_id,
        body_text=body_text, to_phone=to_phone, result_thread_id=result_thread_id,
        status="sending", detail="Provider handoff in progress")
    try:
        async with db.begin_nested():
            db.add(row)
            await db.flush()
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, "This delivery is already being processed. Refresh its status.") from exc
    return row, True


async def finish(db, row, *, ok: bool, detail: str = "", provider_message_id=None,
                 sms_message_id=None, email_message_id=None, blocked=False):
    row.status = "sent" if ok else "uncertain" if ambiguous_outcome(detail) else "blocked" if blocked else "failed"
    row.detail = str(detail or "")[:500]
    row.provider_message_id = provider_message_id
    row.sms_message_id = sms_message_id
    row.email_message_id = email_message_id
    await db.commit()
    return row


async def sms_dispatch_message(db, dispatch_id):
    from app.models.sms_message import SmsMessage

    return (await db.scalars(select(SmsMessage).where(
        SmsMessage.dispatch_id == dispatch_id
    ).order_by(SmsMessage.created_at.desc()).limit(1))).one_or_none()


async def uncertain(db, row_id):
    await db.rollback()
    row = await db.get(CommunicationDispatch, row_id)
    if row and row.status in {"sending", "queued"}:
        row.status = "uncertain"
        row.detail = "Delivery could not be confirmed. Refresh its status before sending another copy."
        await db.commit()
    return row
