"""Authenticated per-client staging; no delivery or client-signature side effects."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.schemas.tax_partner_application import (
    AuthorityRevoke,
    ConsentReview,
    DraftCreate,
    DraftPatch,
    DraftSubmit,
    FileUpload,
    ProfileConsent,
    SourceReview,
)
from app.services import tax_partner_applications as service

Db = Annotated[AsyncSession, Depends(get_db)]

router = APIRouter(prefix="/partner-workspace", tags=["partner-application-drafts"])


@router.get("/application-drafts")
async def drafts(user: CurrentUser, db: Db, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    return await service.list_drafts(db, user, offset=offset, limit=limit)


@router.post("/application-drafts", status_code=201)
async def create(payload: DraftCreate, user: CurrentUser, db: Db):
    result = await service.create(db, user, payload)
    await db.commit()
    return result


@router.get("/application-drafts/{draft_id}")
@router.get("/application-drafts/{draft_id}/status")
async def read(draft_id: UUID, user: CurrentUser, db: Db):
    return await service.read(db, user, draft_id)


@router.patch("/application-drafts/{draft_id}")
async def patch(draft_id: UUID, payload: DraftPatch, user: CurrentUser, db: Db):
    result = await service.patch(db, user, draft_id, payload)
    await db.commit()
    return result


@router.post("/application-drafts/{draft_id}/files/upload-init")
async def upload_init(draft_id: UUID, payload: FileUpload, user: CurrentUser, db: Db):
    result = await service.upload_init(db, user, draft_id, payload)
    await db.commit()
    return result


@router.post("/application-drafts/{draft_id}/files/{file_id}/complete")
async def complete(draft_id: UUID, file_id: UUID, user: CurrentUser, background: BackgroundTasks, db: Db):
    result = await service.complete(db, user, draft_id, file_id)
    await db.commit()
    background.add_task(service.drain_pending, limit=1)
    return result


@router.get("/application-drafts/{draft_id}/files/{file_id}/preview")
async def preview(draft_id: UUID, file_id: UUID, user: CurrentUser, db: Db):
    return await service.preview_file(db, user, draft_id, file_id)


@router.post("/application-drafts/{draft_id}/files/{file_id}/abandon")
async def abandon(draft_id: UUID, file_id: UUID, user: CurrentUser, db: Db):
    result = await service.abandon_upload(db, user, draft_id, file_id)
    await db.commit()
    return result


@router.post("/application-drafts/{draft_id}/prefill", status_code=202)
async def prefill(draft_id: UUID, user: CurrentUser, background: BackgroundTasks, db: Db):
    result = await service.queue_prefill(db, user, draft_id)
    await db.commit()
    background.add_task(service.drain_pending, limit=1)
    return result


@router.post("/application-drafts/{draft_id}/review")
async def review(draft_id: UUID, payload: SourceReview, user: CurrentUser, db: Db):
    result = await service.review_sources(db, user, draft_id, payload)
    await db.commit()
    return result


@router.post("/application-drafts/{draft_id}/submit")
async def submit(draft_id: UUID, payload: DraftSubmit, user: CurrentUser, request: Request, db: Db):
    result = await service.submit(db, user, draft_id, payload, request)
    await db.commit()
    return result


@router.post("/application-drafts/{draft_id}/cancel")
async def cancel(draft_id: UUID, user: CurrentUser, db: Db):
    result = await service.cancel(db, user, draft_id)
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
async def revoke_consent(consent_id: UUID, payload: AuthorityRevoke, user: CurrentUser, db: Db):
    result = await service.revoke_consent(db, user, consent_id, payload.reason)
    await db.commit()
    return result
