"""Start, save and recover a protected UltraFlex application."""

# ruff: noqa: B008

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.schemas.ultraflex_draft import (
    ConfirmResume,
    ConfirmVerification,
    ResumeDraft,
    SaveDraft,
    SendVerification,
    SetPin,
    StartDraft,
)
from app.services import ultraflex_sessions as service

_NO_CACHE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_BODY_LIMIT = 65536


class PrivateDraftRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request: Request):
            try:
                service.require_enabled()
                service.require_origin(request)
                if request.method in {"POST", "PATCH"}:
                    limit = _BODY_LIMIT
                    receive = request.receive

                    async def limited_receive():
                        nonlocal limit
                        message = await receive()
                        limit -= len(message.get("body", b""))
                        if limit < 0:
                            raise HTTPException(413, "The request is too large.")
                        return message

                    request = Request(request.scope, receive=limited_receive)
                response = await handler(request)
            except RequestValidationError:
                response = JSONResponse({"detail": "Check the application fields and try again."}, status_code=422)
            except HTTPException as exc:
                response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
            response.headers.update(_NO_CACHE)
            return response

        return guarded


router = APIRouter(prefix="/draft", tags=["ultraflex-draft"], route_class=PrivateDraftRoute)


class FieldHandoffConsent(BaseModel):
    handoff_id: UUID
    share_progress: Literal[True]


@router.post("/field-handoff")
async def field_handoff(payload: FieldHandoffConsent, request: Request, db: AsyncSession = Depends(get_db)):
    from app.dealer_os.field_desk_router import link_verified_visit
    from app.program_display import ULTRAFLEX_PROGRAM_KEY

    draft = await service.authorize(db, request, lock=True)
    if not draft.email_verified_at or not draft.sms_verified_at:
        raise HTTPException(403, "Verify your email and phone before sharing progress.")
    intake = await service._active_intake(db, draft, lock=True)
    linked = await link_verified_visit(db, payload.handoff_id, intake,
        email=draft.email, phone=draft.phone, program_key=ULTRAFLEX_PROGRAM_KEY)
    await db.commit()
    return {"linked": linked}


class SessionDiscoveryRoute(PrivateDraftRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def discover(request: Request):
            response = await handler(request)
            response.headers["Cache-Control"] = "private, no-store"
            response.headers.add_vary_header("Origin")
            response.headers.add_vary_header("Cookie")
            return response

        return discover


async def session(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, bool]:
    """Discover an authorized browser session without exposing the saved draft."""
    try:
        await service.authorize(db, request)
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        return {"has_session": False}
    return {"has_session": True}


router.add_api_route("/session", session, methods=["GET"], route_class_override=SessionDiscoveryRoute)


@router.post("/start")
async def start(payload: StartDraft, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    draft = await service.start(db, request, response, payload)
    await db.commit()
    return service.public_state(draft)


@router.get("")
async def status(request: Request, db: AsyncSession = Depends(get_db)):
    return await service.protected_state(db, await service.authorize(db, request))


@router.patch("")
async def save(payload: SaveDraft, request: Request, db: AsyncSession = Depends(get_db)):
    draft = await service.save(db, await service.authorize(db, request, lock=True), payload)
    await db.commit()
    return service.public_state(draft)


@router.post("/verification/send")
async def send_code(payload: SendVerification, request: Request, db: AsyncSession = Depends(get_db)):
    draft = await service.authorize(db, request, lock=True)
    return await service.send_code(db, request, draft, payload.channel, code_length=payload.code_length)


@router.post("/verification/confirm")
async def confirm_code(payload: ConfirmVerification, request: Request, db: AsyncSession = Depends(get_db)):
    draft = await service.authorize(db, request, lock=True)
    await service.confirm_code(db, draft, payload.channel, payload.challenge, payload.code)
    await db.commit()
    return service.public_state(draft)


@router.post("/pin")
async def setup_pin(payload: SetPin, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    draft = await service.authorize(db, request, lock=True)
    first_setup = draft.pin_configured_at is None
    await service.setup_pin(db, draft, response, payload.pin.get_secret_value())
    await db.commit()
    return await service.protected_state(db, draft) if first_setup else service.public_state(draft)


@router.post("/resume")
async def resume(payload: ResumeDraft, request: Request, background: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    return {"challenge": await service.resume(db, request, payload.email, background)}


@router.post("/resume/confirm")
async def confirm_resume(payload: ConfirmResume, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    draft, resume_base_revision = await service.confirm_resume(
        db, request, response, payload.challenge, payload.code,
        payload.pin.get_secret_value() if payload.pin is not None else None,
    )
    await db.commit()
    state = service.public_state(draft)
    if resume_base_revision is not None:
        state["resume_base_revision"] = resume_base_revision
    return state
