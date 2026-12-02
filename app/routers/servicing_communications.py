"""Manual, consent-aware SMS from the funded loan's existing application file."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.dealer_os.services import sms_consent
from app.deps import CurrentUser
from app.routers import application_communications as application
from app.services import application_profiles, servicing_portfolio, sms
from app.services.servicing_communications import file_sms_rows, resolve_collection_recipient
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


class LoanSmsSend(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1600)]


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
    return LoanSmsConversation(
        messages=[LoanSmsMessage.model_validate(row) for row in rows],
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
    loan_id: UUID, payload: LoanSmsSend, user: CurrentUser, db: Db, response: Response
) -> LoanSmsConversation:
    _, profile = await servicing_portfolio.load_servicing_file(db, loan_id, user, for_update=True)
    response.headers["Cache-Control"] = "private, no-store"
    await application._enforce_direct_client_contact(db, profile)
    context = await _context(db, loan_id, profile)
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
        )
