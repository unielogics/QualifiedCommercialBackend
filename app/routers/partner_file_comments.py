"""Staff-only API for comments published to an exact partner file."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.schemas.partner_file_comments import (
    PartnerFileCommentCreate,
    PartnerFileCommentHistory,
    PartnerFileCommentRead,
    PartnerFileNoteCreate,
    PartnerFileThread,
)
from app.services import partner_file_comments

router = APIRouter(prefix="/partner-workspace", tags=["partner-file-comments"])
Db = Annotated[AsyncSession, Depends(get_db)]
_PATH = "/files/{intake_id}/qc-comments"
_PARTNER_PATH = "/files/{intake_id}/notes"


@router.get(_PATH, response_model=PartnerFileCommentHistory)
async def history(intake_id: UUID, user: CurrentUser, db: Db, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return await partner_file_comments.history(db, user, intake_id)


@router.post(_PATH, response_model=PartnerFileCommentRead, status_code=201)
async def post(
    intake_id: UUID, payload: PartnerFileCommentCreate, user: CurrentUser, db: Db, response: Response,
):
    response.headers["Cache-Control"] = "private, no-store"
    result = await partner_file_comments.post(db, user, intake_id, payload)
    await db.commit()
    return result


@router.get(_PARTNER_PATH, response_model=PartnerFileThread)
async def partner_history(intake_id: UUID, user: CurrentUser, db: Db, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return await partner_file_comments.partner_history(db, user, intake_id)


@router.post(_PARTNER_PATH, response_model=PartnerFileCommentRead, status_code=201)
async def partner_post(
    intake_id: UUID, payload: PartnerFileNoteCreate, user: CurrentUser, db: Db, response: Response,
):
    response.headers["Cache-Control"] = "private, no-store"
    result = await partner_file_comments.partner_post(db, user, intake_id, payload)
    await db.commit()
    return result
