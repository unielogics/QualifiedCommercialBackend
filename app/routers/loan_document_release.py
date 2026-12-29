"""Super-admin review of exact documents before customer publication."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.services import loan_document_release as release
from app.services import loan_portal_records as records
from app.services.payments import require_super_admin
from app.services.servicing_portfolio import load_servicing_file


def no_store(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(dependencies=[Depends(no_store)])
DB = Annotated[AsyncSession, Depends(get_db)]


class ShareDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    shared: bool
    version: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.get("/staff/{facility_id}/customer-documents")
async def customer_documents(facility_id: UUID, user: CurrentUser, db: DB):
    require_super_admin(user)
    facility, _ = await load_servicing_file(db, facility_id, user)
    return await release.staff_list(db, facility)


@router.get("/staff/{facility_id}/customer-documents/{key}")
async def preview_document(facility_id: UUID, key: str, user: CurrentUser, db: DB):
    require_super_admin(user)
    facility, _ = await load_servicing_file(db, facility_id, user)
    return records.download(await release.staff_pdf(db, facility, key), "loan-document-review.pdf")


@router.put("/staff/{facility_id}/customer-documents/{key}")
async def share_document(
    facility_id: UUID, key: str, payload: ShareDocument, user: CurrentUser, db: DB
):
    require_super_admin(user)
    facility, _ = await load_servicing_file(db, facility_id, user, for_update=True)
    return await release.set_shared(db, facility, user, key, **payload.model_dump())
