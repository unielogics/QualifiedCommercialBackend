"""Structured assistance on the existing protected draft and scoped funding desk."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.deps import require_funding_access, require_role
from app.enums import Role
from app.models.concierge import Conversation, Event
from app.models.user import User
from app.schemas.quidity_submission import SafeValidationRoute
from app.services import ultraflex_sessions as sessions
from app.services.ai import agent_settings
from app.services.ai import concierge_progress as program
from app.services.concierge import alerts as routing
from app.services.concierge import (
    automatic_consent,
    desk,
    draft_suggestion,
    followup,
    response_desk,
    social_link,
    state,
    whatsapp_reminder,
)
from app.services.concierge import response as center


def enabled(response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    if not get_settings().concierge_enabled:
        raise HTTPException(404, "Unavailable.")


router = APIRouter(
    tags=["application-assistance"],
    route_class=SafeValidationRoute,
    dependencies=[Depends(enabled)],
)
PUBLIC = sessions.PREFIX + "/concierge"
STAFF = "/communications/concierge"
DB = Annotated[AsyncSession, Depends(get_db)]
Operator = Annotated[User, Depends(require_role(Role.SUPER_ADMIN, Role.LOAN_EXEC))]
Language = Literal["en", "es"]


class Revision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=0)


class RequestHelp(Revision):
    scope: str = Field(pattern="^[a-f0-9]{64}$")
    locale: Language


class Preferences(RequestHelp):
    sms: StrictBool
    whatsapp: StrictBool
    disclosure_version: Literal["uf-assist-v1"]


class AutomaticPreferences(RequestHelp):
    disclosure_version: Literal["uf-assist-auto-v2"]
    channels: list[Literal["sms", "whatsapp", "email"]] = Field(max_length=3)


class WhatsAppReminder(RequestHelp):
    disclosure_version: Literal["uf-wa-reminder-v1"]
    agree: StrictBool


class DraftChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scope: str = Field(pattern="^[a-f0-9]{64}$")
    revision: int = Field(ge=1)
    locale: Language
    action: Literal["review", "accept", "dismiss"]
    disclosure_version: Literal["uf-draft-v1", "uf-draft-v2"]
    pilot_owner: StrictBool = False
    pilot_reminder: StrictBool = False
    review_id: str | None = Field(
        default=None,
        pattern="^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$",
    )

    @model_validator(mode="after")
    def decision(self):
        if self.disclosure_version == draft_suggestion.DETAILS_DISCLOSURE:
            if not self.pilot_owner or (
                self.action != "accept" and "pilot_reminder" in self.model_fields_set
            ):
                raise ValueError("Confirm the owner review before choosing an optional reminder.")
        elif self.model_fields_set & {"pilot_owner", "pilot_reminder"}:
            raise ValueError("These options require an owner review.")
        if self.action == "review":
            if "review_id" in self.model_fields_set:
                raise ValueError("A new review cannot include a previous review ID.")
        elif not self.review_id:
            raise ValueError("Review the suggestion first.")
        return self


class StaffAction(Revision):
    action: Literal[
        "claim",
        "release",
        "handoff",
        "escalate",
        "callback_done",
        "suggest",
        "retry",
        "sms_recorded",
    ]


async def portal(db, request, locale=None, payload=None):
    now = datetime.now(UTC)
    draft = await sessions.authorize(db, request, lock=payload is not None)
    sessions.require_banking_access(draft)
    if not draft.sms_verified_at or not draft.pin_configured_at:
        raise HTTPException(403, "Verify the mobile number first.")
    intake = await sessions._active_intake(db, draft)
    if payload:
        await state.lock_recipient(db, draft.phone)
    row = await db.get(Conversation, intake.id, with_for_update=payload is not None)
    try:
        progress = await program.project(db, draft, intake, inactive=bool(row and row.inactive))
    except ValueError:
        raise HTTPException(404, "Application unavailable.") from None
    scope = state.scope(draft)
    suppressed = await state.blocked(db, row, draft, intake)
    automatic = isinstance(payload, AutomaticPreferences)
    reminder = isinstance(payload, WhatsAppReminder)
    granted = await followup.selections(db, row)
    available = followup.available(draft) if not (
        suppressed or progress.review or progress.submitted
        or (row and (row.handoff or row.owner_id or row.callback_requested))
    ) else set()
    if payload:
        locale = payload.locale
        if scope != payload.scope or payload.version != (row.version if row else 0):
            raise HTTPException(409, "Refresh your application before making a change.")
        revoking = isinstance(payload, Preferences) and (
            (not payload.sms or (row and row.sms))
            and (not payload.whatsapp or (row and row.whatsapp))
        )
        if automatic:
            selected = set(payload.channels)
            if len(selected) != len(payload.channels):
                raise HTTPException(422, "Select each channel once.")
            revoking = selected <= granted
            if selected - granted - available:
                raise HTTPException(409, "Automatic contact is unavailable.")
        if reminder:
            revoking = not payload.agree
            if not revoking and (not row or progress.review):
                raise HTTPException(409, "Reminder unavailable.")
        if not revoking and (suppressed or progress.submitted):
            raise HTTPException(409, "Contact is unavailable.")
        if (
            not revoking
            and await db.scalar(
                select(func.count())
                .select_from(Event)
                .where(
                    Event.intake_id == intake.id,
                    Event.at > now - timedelta(hours=1),
                    Event.kind.in_(("preferences", "callback_requested", "auto_grant",
                                    whatsapp_reminder.GRANT)),
                )
            )
            >= 12
        ):
            raise HTTPException(429, "Too many changes. Please try later.")
        if not row and not revoking:
            row = Conversation(
                intake_id=intake.id,
                recipient_key=state.key(draft.phone),
                locale=locale,
                program=state.PROGRAM,
                last_action="preferences",
                last_action_at=now,
            )
            db.add(row)
            await db.flush()
        if row:
            previous = row.version
            if reminder:
                await whatsapp_reminder.save(db, row, draft, intake, payload.agree, locale, now)
            elif automatic:
                changed = await automatic_consent.save(
                    db, row, draft, intake, selected, locale, now
                )
                if changed:
                    await followup.changed(db, row, selected, now)
                granted = selected
            elif isinstance(payload, Preferences):
                await state.preferences(
                    db, row, payload, now, restricted=suppressed or progress.submitted
                )
            else:
                await state.request_callback(db, row, now)
            await db.flush()
            if row.version != previous and not revoking and not reminder:
                is_callback = not isinstance(payload, (Preferences, AutomaticPreferences))
                lead = await center.ingest(
                    db,
                    intake,
                    kind="callback" if is_callback else "preferences",
                    reference=str(row.version),
                    now=now,
                    conversation=row,
                )
                if lead and (lead.owner_id or lead.status == "closed"):
                    await center.sync_conversation(db, row, lead, now)
    rules = await agent_settings.load_firm_communication_rules(db)
    choice = await whatsapp_reminder.control(
        db, row, draft, intake, datetime.now(UTC), explicit=reminder,
        restricted=(
            suppressed or progress.submitted or progress.review
            or bool(locale and row and locale != row.locale)
        ),
    )
    offer = {} if payload else await draft_suggestion.offer(
        db, draft, intake, row, progress, datetime.now(UTC)
    )
    return {
        "scope": scope,
        **offer,
        **({"whatsapp_reminder": choice} if choice else {}),
        **({"automation": {"channels": sorted(granted), "available": sorted(available)}}
           if available or granted or automatic else {}),
        "version": row.version if row else 0,
        "sms": bool(row and row.sms),
        "whatsapp": bool(row and row.whatsapp),
        "callback_requested": bool(row and row.callback_requested),
        "coverage_open": state.coverage(rules, now),
        "suppressed": suppressed,
        "next_step": progress.next_step,
        "progress": progress.status,
        "guidance": program.explain(progress, locale or draft.locale),
        "checklist": program.secure_checklist(progress, locale or draft.locale),
        "guidance_version": program.GUIDANCE_VERSION,
    }


@router.get(PUBLIC)
async def read(request: Request, db: DB, locale: Language | None = None):
    return await portal(db, request, locale)


@router.post(PUBLIC + "/draft-suggestion")
async def choose_draft_suggestion(payload: DraftChoice, request: Request, db: DB):
    return await draft_suggestion.portal(db, request, payload)


@router.post(PUBLIC + "/preferences")
async def preferences(payload: Preferences, request: Request, db: DB):
    return await portal(db, request, payload=payload)


@router.post(PUBLIC + "/automation")
async def automation(payload: AutomaticPreferences, request: Request, db: DB):
    return await portal(db, request, payload=payload)


@router.post(PUBLIC + "/whatsapp-reminder")
async def reminder_preference(payload: WhatsAppReminder, request: Request, db: DB):
    return await portal(db, request, payload=payload)


@router.post(PUBLIC + "/callback")
async def callback(payload: RequestHelp, request: Request, db: DB):
    return await portal(db, request, payload=payload)


class SocialChannel(RequestHelp):
    channel: Literal["messenger", "instagram"]


class SocialConsent(SocialChannel):
    disclosure_version: Literal["uf-social-v1"]
    agree: StrictBool


def social_enabled():
    if not social_link.enabled():
        raise HTTPException(404, "Unavailable.")


@router.get(PUBLIC + "/social", dependencies=[Depends(social_enabled)])
async def social_status(request: Request, db: DB, locale: Language = "en"):
    return await social_link.portal(db, request, locale=locale)


@router.post(PUBLIC + "/social/pair", dependencies=[Depends(social_enabled)])
async def social_pair(payload: SocialConsent, request: Request, db: DB):
    return await social_link.portal(db, request, locale=payload.locale, payload=payload)


@router.post(PUBLIC + "/social/revoke", dependencies=[Depends(social_enabled)])
async def social_revoke(payload: SocialChannel, request: Request, db: DB):
    return await social_link.portal(
        db, request, locale=payload.locale, payload=payload, revoke=True
    )


@router.get(STAFF, dependencies=[Depends(require_funding_access)])
async def inbox(
    db: DB, user: Operator, intake_id: UUID | None = None, offset: Annotated[int, Query(ge=0)] = 0
):
    return await desk.inbox(db, intake_id, offset, datetime.now(UTC))


@router.get(STAFF + "/alerts", dependencies=[Depends(require_funding_access)])
async def alerts(db: DB, user: Operator):
    return await desk.alerts(db, datetime.now(UTC))


@router.post(STAFF + "/{intake_id}", dependencies=[Depends(require_funding_access)])
async def action(intake_id: UUID, payload: StaffAction, db: DB, user: Operator):
    await desk.action(db, intake_id, user, payload, datetime.now(UTC))
    await db.flush()
    return {"ok": True}


RESPONSE = "/communications/lead-response"


class ResponseAction(Revision):
    action: Literal[
        "claim",
        "takeover",
        "release",
        "attempt",
        "connected",
        "callback_done",
        "close",
        "resume",
        "manual",
    ]


async def duty(db: DB, user: Operator):
    if not center.enabled():
        raise HTTPException(404, "Unavailable.")
    if not await routing.allowed(db, user):
        raise HTTPException(403, "Duty access required.")
    return user


Responder = Annotated[User, Depends(duty)]


@router.get(RESPONSE, dependencies=[Depends(require_funding_access)])
async def response_queue(
    db: DB,
    user: Responder,
    intake_id: UUID | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    view: Literal["open", "closed", "all"] = "open",
):
    return await response_desk.inbox(db, user, intake_id, offset, view, datetime.now(UTC))


@router.get(RESPONSE + "/alerts", dependencies=[Depends(require_funding_access)])
async def response_alerts(db: DB, user: Responder):
    return await response_desk.summary(db, datetime.now(UTC))


@router.post(RESPONSE + "/{intake_id}", dependencies=[Depends(require_funding_access)])
async def response_action(intake_id: UUID, payload: ResponseAction, db: DB, user: Responder):
    await center.action(db, intake_id, user, payload, datetime.now(UTC))
    return {"ok": True}
