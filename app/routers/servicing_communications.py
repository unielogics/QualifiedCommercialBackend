"""Manual, consent-aware SMS from the funded loan's existing application file."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.dealer_os.services import sms_consent
from app.deps import CurrentUser
from app.models.communication_dispatch import CommunicationDispatch
from app.models.sms_message import SmsMessage
from app.routers import application_communications as application
from app.services import application_profiles, communication_delivery, servicing_portfolio, sms
from app.services.servicing_communications import (
    file_sms_clause,
    file_sms_rows,
    resolve_collection_recipient,
)
from app.services.sms import ledger

router = APIRouter(prefix="/servicing/loans", tags=["loan-communications"])
Db = Annotated[AsyncSession, Depends(get_db)]
log = logging.getLogger(__name__)
SMS_CONTEXT = "servicing_loan_sms"


class LoanCommunicationRecipient(BaseModel):
    name: str | None = None
    email: str | None = None
    phone: str | None = None
    client_id: UUID | None = None


class LoanCommunicationContext(BaseModel):
    loan_id: UUID
    profile_id: UUID
    intake_id: UUID | None = None
    client_id: UUID | None = None
    direct_client_contact_suppressed: bool
    suppression_reason: str | None = None
    recipient: LoanCommunicationRecipient
    sms_state: application.ApplicationSmsState


class LoanSmsMessage(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    direction: str
    phone_e164: str
    body: str | None = None
    provider: str
    provider_message_id: str
    status: str
    detail: str
    context: str
    portal_message_id: UUID | None = None
    created_at: datetime
    dispatch_id: UUID | None = None
    delivery: dict | None = None
    retry_of_message_id: UUID | None = None


class LoanSmsSend(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1600)]
    idempotency_key: UUID | None = None


class LoanSmsRetry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: UUID | None = None


class LoanSmsDeliveryResult(BaseModel):
    ok: bool
    detail: str = ""
    provider: str = ""
    message_id: str = ""


class LoanSmsConversation(BaseModel):
    messages: list[LoanSmsMessage] = Field(default_factory=list)
    sms_state: application.ApplicationSmsState
    delivery_warning: str | None = None
    delivery_result: LoanSmsDeliveryResult | None = None
    delivery: dict | None = None
    dispatch_id: UUID | None = None


async def _context(db, loan_id, profile) -> LoanCommunicationContext:
    recipient = await resolve_collection_recipient(db, profile)
    state = await application._sms_state(db, profile)
    # Application communications predates dealer-only facilities. Use its
    # established state and grants, while checking the actual fallback number.
    phone = recipient["phone"]
    if phone != state.phone:
        opted_out = bool(phone and await sms.is_opted_out(db, phone))
        grant = (
            await sms_consent.consent_for(db, phone_e164=phone, kind="transactional")
            if phone
            else None
        )
        marketing = (
            await sms_consent.consent_for(db, phone_e164=phone, kind="marketing") if phone else None
        )
        ready = sms.sms_available()
        reason = (
            "No mobile number is on this file."
            if not phone
            else "This number opted out of text messages."
            if opted_out
            else "Transactional SMS consent is required."
            if grant is None
            else (sms.unavailable_reason() or "SMS delivery is not configured.")
            if not ready
            else None
        )
        state = state.model_copy(
            update={
                "phone": phone,
                "can_send": bool(phone and grant and not opted_out and ready),
                "transactional_consented": grant is not None,
                "marketing_consented": marketing is not None,
                "opted_out": opted_out,
                "provider_available": ready,
                "blocked_reason": reason,
            }
        )
    suppressed = await application._direct_client_contact_suppressed(db, profile)
    reason = application.DIRECT_CONTACT_SUPPRESSION_REASON if suppressed else None
    if suppressed:
        state = state.model_copy(update={"can_send": False, "blocked_reason": reason})
    return LoanCommunicationContext(
        loan_id=loan_id,
        profile_id=profile.id,
        intake_id=profile.intake_id,
        client_id=recipient["client_id"],
        direct_client_contact_suppressed=suppressed,
        suppression_reason=reason,
        recipient=LoanCommunicationRecipient(**recipient),
        sms_state=state,
    )


async def _conversation(db, profile, context, **extra) -> LoanSmsConversation:
    rows = await file_sms_rows(db, profile, context.client_id)
    children = await communication_delivery.retry_children(db, "sms_message", [row.id for row in rows])
    dispatch_ids = [row.dispatch_id for row in rows if getattr(row, "dispatch_id", None)]
    dispatches = {}
    if dispatch_ids:
        dispatches = {row.id: row for row in (await db.scalars(select(CommunicationDispatch).where(
            CommunicationDispatch.id.in_(dispatch_ids)
        ))).all()}
    messages = []
    for row in rows:
        dispatch = dispatches.get(getattr(row, "dispatch_id", None))
        delivery = communication_delivery.sms_delivery(row, context.sms_state,
            consumed=row.id in children,
            suppressed=context.direct_client_contact_suppressed)
        if dispatch and dispatch.subject_kind == "loan_collection":
            delivery.update(can_retry=False, action="none", reason="Review this payment notice in Reminders & late fees.")
        if delivery["can_retry"] and dispatch and dispatch.facility_id and dispatch.facility_id != context.loan_id:
            delivery.update(can_retry=False, action="none", reason="Review this delivery from its originating loan.")
        if delivery["can_retry"] and row.portal_message_id:
            delivery.update(can_retry=False, action="none", reason="Retry this text from the Files conversation to preserve its attachments.")
        elif delivery["can_retry"] and (not dispatch or dispatch.facility_id != context.loan_id):
            delivery.update(can_retry=False, action="none", reason="Review this delivery from its original conversation before composing another message.")
        messages.append(LoanSmsMessage.model_validate(row).model_copy(update={
            "delivery": delivery,
            "retry_of_message_id": dispatch.retry_of_id if dispatch and dispatch.retry_of_kind == "sms_message" else None,
        }))
    return LoanSmsConversation(
        messages=messages,
        sms_state=context.sms_state,
        **extra,
    )


@router.get("/{loan_id}/communications/context", response_model=LoanCommunicationContext)
async def get_loan_communications_context(
    loan_id: UUID, user: CurrentUser, db: Db, response: Response
) -> LoanCommunicationContext:
    _, profile = await servicing_portfolio.load_servicing_file(db, loan_id, user)
    response.headers["Cache-Control"] = "private, no-store"
    return await _context(db, loan_id, profile)


@router.get("/{loan_id}/communications/sms", response_model=LoanSmsConversation)
async def get_loan_sms(
    loan_id: UUID, user: CurrentUser, db: Db, response: Response
) -> LoanSmsConversation:
    _, profile = await servicing_portfolio.load_servicing_file(db, loan_id, user)
    response.headers["Cache-Control"] = "private, no-store"
    context = await _context(db, loan_id, profile)
    return await _conversation(db, profile, context)


@router.post("/{loan_id}/communications/sms", response_model=LoanSmsConversation)
async def send_loan_sms(
    loan_id: UUID, payload: LoanSmsSend, user: CurrentUser, db: Db, response: Response,
    request: Request = None,
) -> LoanSmsConversation:
    if payload.idempotency_key is not None:
        return await _send_claimed_loan_sms(loan_id, payload, user, db, response, request)
    return await _send_legacy_loan_sms(loan_id, payload, user, db, response, request)


async def _training_gate(db, profile, user, request, phone):
    if request is not None:
        await application.profile_routes._require_training_live_action(
            db, profile=profile, user=user, request=request,
            action="Send a client loan text", provider="SMS", recipient=phone or "",
            effect="Send a live SMS from the funded loan's application file",
        )


async def _send_legacy_loan_sms(loan_id, payload, user, db, response, request=None):
    _, profile = await servicing_portfolio.load_servicing_file(db, loan_id, user, for_update=True)
    response.headers["Cache-Control"] = "private, no-store"
    await application._enforce_direct_client_contact(db, profile)
    context = await _context(db, loan_id, profile)
    if context.sms_state.can_send:
        await _training_gate(db, profile, user, request, context.sms_state.phone)
    result = None
    try:
        if not context.sms_state.can_send:
            detail = context.sms_state.blocked_reason or "SMS delivery is unavailable."
            await ledger.record(
                db,
                direction="outbound",
                phone_e164=context.sms_state.phone or "",
                body=payload.body,
                status="blocked",
                detail=detail,
                context=SMS_CONTEXT,
                client_id=context.client_id,
                profile_id=profile.id,
                intake_id=profile.intake_id,
            )
            result = sms.SmsResult(False, "", detail=detail)
        else:
            result = await sms.send_sms_checked(
                db,
                to_phone=context.sms_state.phone,
                body=payload.body,
                require_consent_kind="transactional",
                client_id=context.client_id,
                profile_id=profile.id,
                intake_id=profile.intake_id,
                context=SMS_CONTEXT,
            )
        await application_profiles.log_profile_action(
            db,
            profile,
            user,
            "servicing.sms_sent" if result.ok else "servicing.sms_failed",
            "Composed an SMS from the loan workspace",
            target_type="serviced_loan",
            target_id=loan_id,
            metadata={
                "loan_id": str(loan_id),
                "provider": result.provider,
                "provider_message_id": result.message_id,
                "ok": result.ok,
                "detail": result.detail,
            },
        )
        await db.commit()
        warning = (
            "The text was sent, but its delivery history could not be saved. Do not resend automatically."
            if result.ok and result.detail.startswith("sent_not_recorded")
            else None
        )
        return await _conversation(
            db,
            profile,
            context,
            delivery_result=LoanSmsDeliveryResult(**result.__dict__),
            delivery_warning=warning,
            delivery=communication_delivery.delivery_state("sent" if result.ok else "blocked" if not context.sms_state.can_send else "failed", result.detail,
                can_send=context.sms_state.can_send, blocked_reason=context.sms_state.blocked_reason,
                opted_out=context.sms_state.opted_out, consented=context.sms_state.transactional_consented,
                provider_available=context.sms_state.provider_available,
                suppressed=context.direct_client_contact_suppressed),
        )
    except Exception:
        await db.rollback()
        if result is None or not result.ok:
            raise
        log.exception("Loan SMS accepted by provider but history could not be saved or reloaded")
        return LoanSmsConversation(
            sms_state=context.sms_state,
            delivery_result=LoanSmsDeliveryResult(**result.__dict__),
            delivery_warning="The text was sent, but its conversation history could not be saved or reloaded. Do not resend automatically.",
            delivery=communication_delivery.delivery_state("sent", "sent_not_recorded"),
        )


async def _dispatch_response(db, profile, context, dispatch):
    accepted = dispatch.status in {"sent", "delivered"}
    warning = dispatch.detail if accepted and communication_delivery.ambiguous_outcome(dispatch.detail) else None
    return await _conversation(db, profile, context,
        dispatch_id=dispatch.id,
        delivery=communication_delivery.delivery_state(dispatch.status, dispatch.detail,
            can_send=context.sms_state.can_send, blocked_reason=context.sms_state.blocked_reason,
            opted_out=context.sms_state.opted_out, has_phone=bool(context.sms_state.phone),
            consented=context.sms_state.transactional_consented,
            provider_available=context.sms_state.provider_available,
            suppressed=context.direct_client_contact_suppressed,
            recipient_matches=dispatch.to_phone == context.sms_state.phone),
        delivery_result=LoanSmsDeliveryResult(ok=accepted, detail=dispatch.detail or "", message_id=dispatch.provider_message_id or ""),
        delivery_warning=warning)


async def _perform_sms_dispatch(db, loan_id, profile, context, user, dispatch, body):
    result = None
    try:
        if not context.sms_state.can_send:
            detail = context.sms_state.blocked_reason or "SMS delivery is unavailable."
            await ledger.record(db, direction="outbound", phone_e164=context.sms_state.phone or "",
                body=body, status="blocked", detail=detail, context=SMS_CONTEXT,
                client_id=context.client_id, profile_id=profile.id, intake_id=profile.intake_id,
                dispatch_id=dispatch.id)
            result = sms.SmsResult(False, "", detail=detail)
        else:
            result = await sms.send_sms_checked(db, to_phone=dispatch.to_phone, body=body,
                require_consent_kind="transactional", client_id=context.client_id,
                profile_id=profile.id, intake_id=profile.intake_id, context=SMS_CONTEXT,
                dispatch_id=dispatch.id)
        message = await communication_delivery.sms_dispatch_message(db, dispatch.id)
        await application_profiles.log_profile_action(db, profile, user,
            "servicing.sms_sent" if result.ok else "servicing.sms_failed", "Composed an SMS from the loan workspace",
            target_type="serviced_loan", target_id=loan_id,
            metadata={"dispatch_id": str(dispatch.id), "retry_of_message_id": str(dispatch.retry_of_id) if dispatch.retry_of_id else None, "ok": result.ok})
        await communication_delivery.finish(db, dispatch, ok=result.ok,
            detail=result.detail or "", provider_message_id=result.message_id,
            sms_message_id=message.id if message else None, blocked=not context.sms_state.can_send)
        return await _dispatch_response(db, profile, context, dispatch)
    except Exception:
        log.exception("Loan SMS dispatch response could not be confirmed dispatch=%s", dispatch.id)
        if result and result.ok:
            await db.rollback()
            current = await db.get(CommunicationDispatch, dispatch.id)
            if current:
                await communication_delivery.finish(db, current, ok=True, detail="sent_not_recorded", provider_message_id=result.message_id)
            return LoanSmsConversation(sms_state=context.sms_state, dispatch_id=dispatch.id,
                delivery_result=LoanSmsDeliveryResult(ok=True, detail="sent_not_recorded", message_id=result.message_id),
                delivery=communication_delivery.delivery_state("sent", "sent_not_recorded"),
                delivery_warning="The text was accepted, but its delivery history could not be saved. Check delivery status before sending another copy.")
        current = await communication_delivery.uncertain(db, dispatch.id)
        return LoanSmsConversation(sms_state=context.sms_state, dispatch_id=dispatch.id,
            delivery=communication_delivery.delivery_state(current.status if current else "uncertain", current.detail if current else None),
            delivery_result=LoanSmsDeliveryResult(ok=False, detail="Delivery could not be confirmed. Check delivery status before sending another copy."))


async def _send_claimed_loan_sms(loan_id, payload, user, db, response, request):
    _, profile = await servicing_portfolio.load_servicing_file(db, loan_id, user, for_update=True)
    response.headers["Cache-Control"] = "private, no-store"
    await application._enforce_direct_client_contact(db, profile)
    context = await _context(db, loan_id, profile)
    if context.sms_state.can_send:
        await _training_gate(db, profile, user, request, context.sms_state.phone)
    dispatch, created = await communication_delivery.claim(db, channel="sms", profile_id=profile.id,
        actor_user_id=user.id, facility_id=loan_id, subject_kind="loan_sms", subject_id=loan_id,
        payload={"body": payload.body}, idempotency_key=payload.idempotency_key,
        body_text=payload.body, to_phone=context.sms_state.phone)
    if not created:
        return await _dispatch_response(db, profile, context, dispatch)
    return await _perform_sms_dispatch(db, loan_id, profile, context, user, dispatch, payload.body)


@router.post("/{loan_id}/communications/sms/{message_id}/retry", response_model=LoanSmsConversation)
async def retry_loan_sms(loan_id: UUID, message_id: UUID, payload: LoanSmsRetry,
                         request: Request, user: CurrentUser, db: Db, response: Response):
    _, profile = await servicing_portfolio.load_servicing_file(db, loan_id, user, for_update=True)
    response.headers["Cache-Control"] = "private, no-store"
    await application._enforce_direct_client_contact(db, profile)
    context = await _context(db, loan_id, profile)
    message = (await db.scalars(select(SmsMessage).where(
        SmsMessage.id == message_id, SmsMessage.direction == "outbound",
        file_sms_clause(profile, context.client_id),
    ).with_for_update())).one_or_none()
    if message is None:
        raise HTTPException(404, "That text is not on this loan's client file.")
    if message.portal_message_id:
        raise HTTPException(409, "Retry this text from the Files conversation to preserve its attachments.")
    original_dispatch = await db.get(CommunicationDispatch, message.dispatch_id) if message.dispatch_id else None
    if original_dispatch and original_dispatch.subject_kind == "loan_collection":
        raise HTTPException(409, "Retry this payment notice from Reminders & late fees so current payment and policy checks are applied.")
    if original_dispatch and original_dispatch.facility_id not in {None, loan_id}:
        raise HTTPException(404, "That text belongs to another loan.")
    if original_dispatch is None or original_dispatch.facility_id != loan_id:
        raise HTTPException(409, "This text has no verified loan delivery reference. Review its original conversation before composing another message.")
    expected_payload = {"retry_message_id": str(message.id), "body": message.body}
    replay = (await db.scalars(select(CommunicationDispatch).where(
        CommunicationDispatch.idempotency_key == payload.idempotency_key
    ))).one_or_none() if payload.idempotency_key else None
    if replay:
        dispatch, _ = await communication_delivery.claim(db, channel="sms", profile_id=profile.id,
            actor_user_id=user.id, facility_id=loan_id, subject_kind="loan_sms_retry", subject_id=loan_id,
            payload=expected_payload, idempotency_key=payload.idempotency_key)
        return await _dispatch_response(db, profile, context, dispatch)
    children = await communication_delivery.retry_children(db, "sms_message", [message.id])
    delivery = communication_delivery.sms_delivery(message, context.sms_state, consumed=message.id in children,
        suppressed=context.direct_client_contact_suppressed)
    if message.phone_e164 != context.sms_state.phone:
        raise HTTPException(409, "The contact's mobile number changed. Review the contact before sending another message.")
    if not delivery["can_retry"]:
        raise HTTPException(409, delivery["reason"] or "That text cannot be retried safely. Refresh delivery status.")
    await _training_gate(db, profile, user, request, context.sms_state.phone)
    dispatch, _ = await communication_delivery.claim(db, channel="sms", profile_id=profile.id,
        actor_user_id=user.id, facility_id=loan_id, subject_kind="loan_sms_retry", subject_id=loan_id,
        payload=expected_payload, idempotency_key=payload.idempotency_key,
        retry_of_kind="sms_message", retry_of_id=message.id,
        body_text=message.body, to_phone=context.sms_state.phone)
    return await _perform_sms_dispatch(db, loan_id, profile, context, user, dispatch, message.body or "")
