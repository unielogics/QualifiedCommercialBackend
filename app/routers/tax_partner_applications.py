"""Authenticated per-client staging; no delivery or client-signature side effects."""
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from app.db import get_db
from app.deps import CurrentUser
from app.schemas.tax_partner_application import (
    AuthorityRevoke,
    ConsentReview,
    DraftBusinessEinRead,
    DraftBusinessPrefill,
    DraftCreate,
    DraftFirmHandoff,
    DraftPatch,
    DraftSubmit,
    FileUpload,
    ProfileConsent,
    SourceReview,
)
from app.services import tax_partner_applications as service
from app.services.middesk_prefill import PrefillAvailability, PrefillResult

Db = Annotated[AsyncSession, Depends(get_db)]

_BUSINESS_PREFILL = "/application-drafts/{draft_id}/business-prefill"
_NO_STORE = {"Cache-Control": "no-store"}
_MAX_PREFILL_BODY = 512


class DraftPrivateRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def private(request: Request):
            try:
                response = await handle(request)
            except RequestValidationError:
                raise HTTPException(422, "Check the application draft details", headers=_NO_STORE) from None
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), **_NO_STORE}
                raise
            response.headers.update(_NO_STORE)
            return response

        return private


router = APIRouter(
    prefix="/partner-workspace", tags=["partner-application-drafts"], route_class=DraftPrivateRoute,
)


@router.get("/application-drafts")
async def drafts(user: CurrentUser, db: Db, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100), company_id: UUID | None = None):
    return await service.list_drafts(db, user, offset=offset, limit=limit, cockpit_company_id=company_id)


@router.post("/application-drafts", status_code=201)
async def create(payload: DraftCreate, user: CurrentUser, db: Db, company_id: UUID | None = None):
    result = await service.create(db, user, payload, cockpit_company_id=company_id)
    await db.commit()
    return result


@router.get("/application-drafts/{draft_id}")
@router.get("/application-drafts/{draft_id}/status")
async def read(draft_id: UUID, user: CurrentUser, db: Db, company_id: UUID | None = None):
    return await service.read(db, user, draft_id, cockpit_company_id=company_id)


@router.patch("/application-drafts/{draft_id}")
async def patch(draft_id: UUID, payload: DraftPatch, user: CurrentUser, db: Db, company_id: UUID | None = None):
    result = await service.patch(db, user, draft_id, payload, cockpit_company_id=company_id)
    await db.commit()
    return result


@router.get("/application-drafts/{draft_id}/business-ein", response_model=DraftBusinessEinRead)
async def read_business_ein(draft_id: UUID, user: CurrentUser, db: Db, response: Response, company_id: UUID | None = None):
    response.headers.update(_NO_STORE)
    return await service.read_business_ein(db, user, draft_id, cockpit_company_id=company_id)


@router.get(_BUSINESS_PREFILL, response_model=PrefillAvailability)
async def business_prefill_availability(draft_id: UUID, user: CurrentUser, db: Db, response: Response, company_id: UUID | None = None):
    response.headers.update(_NO_STORE)
    return await service.business_prefill_availability(db, user, draft_id, cockpit_company_id=company_id)


@router.post(_BUSINESS_PREFILL, response_model=PrefillResult)
async def business_prefill(draft_id: UUID, user: CurrentUser, db: Db, request: Request, response: Response, company_id: UUID | None = None):
    response.headers.update(_NO_STORE)
    if request.headers.get("content-type", "").partition(";")[0].strip().casefold() != "application/json":
        raise HTTPException(415, "Invalid business lookup request", headers=_NO_STORE)
    try:
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_PREFILL_BODY:
                raise HTTPException(413, "Invalid business lookup request", headers=_NO_STORE)
            body.extend(chunk)
        payload = DraftBusinessPrefill.model_validate(json.loads(body))
    except (ValueError, ClientDisconnect, RecursionError):
        # Do not reflect an identifier in FastAPI's default validation body.
        raise HTTPException(
            422, "Enter a valid business EIN and confirm authorized use for this draft", headers=_NO_STORE
        ) from None
    return await service.business_prefill(db, user, draft_id, payload, cockpit_company_id=company_id)


@router.post("/application-drafts/{draft_id}/files/upload-init")
async def upload_init(draft_id: UUID, payload: FileUpload, user: CurrentUser, db: Db, company_id: UUID | None = None):
    result = await service.upload_init(db, user, draft_id, payload, cockpit_company_id=company_id)
    await db.commit()
    return result


@router.post("/application-drafts/{draft_id}/files/{file_id}/complete")
async def complete(draft_id: UUID, file_id: UUID, user: CurrentUser, background: BackgroundTasks, db: Db, company_id: UUID | None = None):
    result = await service.complete(db, user, draft_id, file_id, cockpit_company_id=company_id)
    await db.commit()
    background.add_task(service.drain_pending, limit=1)
    return result


@router.get("/application-drafts/{draft_id}/files/{file_id}/preview")
async def preview(draft_id: UUID, file_id: UUID, user: CurrentUser, db: Db, company_id: UUID | None = None):
    return await service.preview_file(db, user, draft_id, file_id, cockpit_company_id=company_id)


@router.post("/application-drafts/{draft_id}/files/{file_id}/abandon")
async def abandon(draft_id: UUID, file_id: UUID, user: CurrentUser, db: Db, company_id: UUID | None = None):
    result = await service.abandon_upload(db, user, draft_id, file_id, cockpit_company_id=company_id)
    await db.commit()
    return result


@router.post("/application-drafts/{draft_id}/prefill", status_code=202)
async def prefill(draft_id: UUID, user: CurrentUser, background: BackgroundTasks, db: Db, company_id: UUID | None = None):
    result = await service.queue_prefill(db, user, draft_id, cockpit_company_id=company_id)
    await db.commit()
    background.add_task(service.drain_pending, limit=1)
    return result


@router.post("/application-drafts/{draft_id}/review")
async def review(draft_id: UUID, payload: SourceReview, user: CurrentUser, db: Db, company_id: UUID | None = None):
    result = await service.review_sources(db, user, draft_id, payload, cockpit_company_id=company_id)
    await db.commit()
    return result


@router.post("/application-drafts/{draft_id}/handoff")
async def handoff(draft_id: UUID, payload: DraftFirmHandoff, user: CurrentUser, db: Db, company_id: UUID):
    result = await service.handoff(db, user, draft_id, payload, cockpit_company_id=company_id)
    await db.commit()
    return result


@router.post("/application-drafts/{draft_id}/submit")
async def submit(draft_id: UUID, payload: DraftSubmit, user: CurrentUser, request: Request, db: Db, company_id: UUID | None = None):
    if company_id is not None:
        raise HTTPException(403, "Only an authorized firm member can submit an application")
    result = await service.submit(db, user, draft_id, payload, request)
    await db.commit()
    return result


@router.post("/application-drafts/{draft_id}/cancel")
async def cancel(draft_id: UUID, user: CurrentUser, db: Db, company_id: UUID | None = None):
    result = await service.cancel(db, user, draft_id, cockpit_company_id=company_id)
    await db.commit()
    return result


@router.post("/client-consents", status_code=201)
async def record_consent(payload: ProfileConsent, user: CurrentUser, db: Db):
    result = await service.record_profile_consent(db, user, payload)
    await db.commit()
    return result


@router.get("/client-consents")
async def consents(profile_id: UUID, user: CurrentUser, db: Db):
    return await service.profile_consents(db, user, profile_id)


@router.post("/client-consents/{consent_id}/review")
async def review_consent(consent_id: UUID, payload: ConsentReview, user: CurrentUser, db: Db):
    result = await service.review_consent(db, user, consent_id, payload)
    await db.commit()
    return result


@router.post("/client-consents/{consent_id}/revoke")
async def revoke_consent(consent_id: UUID, payload: AuthorityRevoke, user: CurrentUser, db: Db, company_id: UUID | None = None):
    result = await service.revoke_consent(db, user, consent_id, payload.reason, cockpit_company_id=company_id)
    await db.commit()
    return result
