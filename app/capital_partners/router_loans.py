"""Investor reads and superadmin controls for explicitly assigned funded loans."""

from datetime import date
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models.bucket import Bucket, BucketFile
from app.schemas.bucket import (
    BucketEvidenceUploadInit,
    BucketFileUploadInit,
    BucketFileUploadInitResponse,
    BucketUploadComplete,
)

from .deps import ClearedMember, CpAdmin, MemberCtx
from .loan_models import CpLoanFile
from .services import loans


def no_store(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/capital/loans", tags=["capital-loans"], dependencies=[Depends(no_store)])
admin_router = APIRouter(prefix="/capital/admin/loans", tags=["capital-loan-admin"], dependencies=[Depends(no_store)])
Db = Annotated[AsyncSession, Depends(get_db)]
PortfolioStatus = Literal["all", "current", "overdue", "paid_in_full", "refinanced", "needs_schedule"]


async def real_investor(ctx: ClearedMember) -> MemberCtx:
    if ctx.preview or ctx.member is None:
        raise HTTPException(403, "Investor loan records require an approved investor login")
    return ctx


Investor = Annotated[MemberCtx, Depends(real_investor)]


class ActiveWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool = Field(strict=True)


@router.get("")
async def list_assigned_loans(ctx: Investor, db: Db, q: Annotated[str, Query(max_length=180)] = "",
    status: PortfolioStatus = "all", offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50):
    return await loans.list_loans(db, ctx.member.id, q, status, offset, limit)


@router.get("/{loan_id}")
async def assigned_loan(loan_id: UUID, ctx: Investor, db: Db):
    facility, _ = await loans.load_facility(db, loan_id, member_id=ctx.member.id)
    return await loans.detail(db, facility)


@router.get("/{loan_id}/payments")
async def assigned_loan_payments(loan_id: UUID, ctx: Investor, db: Db):
    facility, _ = await loans.load_facility(db, loan_id, member_id=ctx.member.id)
    return await loans.payments(db, facility)


@router.get("/{loan_id}/report.pdf")
async def assigned_loan_report(loan_id: UUID, ctx: Investor, db: Db,
                               from_date: date | None = None, to_date: date | None = None):
    from app.services import loan_investor_reports
    facility, _ = await loans.load_facility(db, loan_id, member_id=ctx.member.id)
    return await loan_investor_reports.pdf_response(db, facility, ctx.user.id,
        from_date=from_date, to_date=to_date, member_id=ctx.member.id)


@router.get("/{loan_id}/documents")
async def assigned_loan_documents(loan_id: UUID, ctx: Investor, db: Db):
    facility, _ = await loans.load_facility(db, loan_id, member_id=ctx.member.id)
    return {"items": await loans.documents(db, facility)}


@router.post("/{loan_id}/documents/{document_key}/url")
async def assigned_document_url(loan_id: UUID, document_key: str, request: Request, ctx: Investor, db: Db, download: bool = False):
    facility, _ = await loans.load_facility(db, loan_id, member_id=ctx.member.id)
    result = await loans.document_url(db, facility, document_key, download)
    loans.audit(db, ctx.user.id, facility.id, "document_accessed", member_id=ctx.member.id,
                document_key=document_key, download=download)
    return result


def pdf_response(data, filename):
    from urllib.parse import quote
    return Response(data, media_type="application/pdf", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(filename, safe='')}",
    })


@router.get("/{loan_id}/documents/{document_key}/content")
async def assigned_document_content(loan_id: UUID, document_key: str, ctx: Investor, db: Db):
    facility, _ = await loans.load_facility(db, loan_id, member_id=ctx.member.id)
    content, filename = await loans.document_content(db, facility, document_key)
    loans.audit(db, ctx.user.id, facility.id, "document_accessed", member_id=ctx.member.id, document_key=document_key)
    return pdf_response(content, filename)


@admin_router.get("/{loan_id}/investors")
async def admin_investors(loan_id: UUID, admin: CpAdmin, db: Db, q: Annotated[str, Query(max_length=180)] = ""):
    await loans.load_facility(db, loan_id)
    return {"items": await loans.investors(db, loan_id, q)}


@admin_router.put("/{loan_id}/investors/{member_id}")
async def admin_set_investor(loan_id: UUID, member_id: UUID, body: ActiveWrite, admin: CpAdmin, db: Db):
    facility, _ = await loans.load_facility(db, loan_id, lock=True)
    return await loans.set_investor(db, facility, member_id, body.active, admin.id)


@admin_router.get("/{loan_id}/documents")
async def admin_documents(loan_id: UUID, admin: CpAdmin, db: Db):
    facility, profile = await loans.load_facility(db, loan_id)
    bucket = await db.get(Bucket, profile.primary_bucket_id) if profile.primary_bucket_id else None
    return {"items": await loans.documents(db, facility, admin=True),
            "bucket": {"id": bucket.id, "name": bucket.name} if bucket else None}


@admin_router.get("/{loan_id}/document-candidates")
async def admin_document_candidates(loan_id: UUID, admin: CpAdmin, db: Db,
    q: Annotated[str, Query(max_length=180)] = "", offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50, sort: Literal["newest", "oldest"] = "newest"):
    facility, profile = await loans.load_facility(db, loan_id)
    return await loans.candidates(db, facility, profile, q, offset, limit, sort)


@admin_router.put("/{loan_id}/documents/{file_id}")
async def admin_link_document(loan_id: UUID, file_id: UUID, body: ActiveWrite, admin: CpAdmin, db: Db):
    facility, profile = await loans.load_facility(db, loan_id, lock=True)
    await loans.set_file(db, facility, profile, file_id, body.active, admin.id)
    return {"ok": True}


@admin_router.post("/{loan_id}/documents/upload-init", response_model=BucketFileUploadInitResponse)
async def admin_upload_init(loan_id: UUID, body: BucketEvidenceUploadInit, request: Request, admin: CpAdmin, db: Db):
    from app.routers.buckets import admin_upload_init as bucket_upload_init
    facility, profile = await loans.load_facility(db, loan_id, lock=True)
    if not profile.primary_bucket_id:
        raise HTTPException(409, "Attach a document bucket before uploading loan files")
    if (not body.idempotency_key or body.replaces_file_id or body.requested_document_id
        or body.expected_document_version or not 0 < body.size_bytes <= 100 * 1024 * 1024
        or body.file_name.lower().endswith(".zip") or "zip" in body.content_type.lower()):
        raise HTTPException(422, "Upload a new non-ZIP document up to 100 MB with an upload retry key")
    fields = body.model_dump()
    fields.update(idempotency_key=uuid5(NAMESPACE_URL, f"investor-loan-upload:{loan_id}:{body.idempotency_key}"),
                  uploader_name=admin.name or admin.email, uploader_email=admin.email)
    result = await bucket_upload_init(profile.primary_bucket_id, BucketFileUploadInit.model_validate(fields), request, admin, db)
    # The bucket initializer commits the upload row. This association is persisted before returning the URL.
    facility, profile = await loans.load_facility(db, loan_id, lock=True)
    await loans.set_file(db, facility, profile, result.file_id, True, admin.id, upload=True)
    return result


@admin_router.post("/{loan_id}/documents/upload-complete")
async def admin_upload_complete(loan_id: UUID, body: BucketUploadComplete, request: Request,
                                background: BackgroundTasks, admin: CpAdmin, db: Db):
    from app.routers.buckets import admin_upload_complete as bucket_upload_complete
    facility, profile = await loans.load_facility(db, loan_id, lock=True)
    link = await db.scalar(select(CpLoanFile).where(CpLoanFile.facility_id == loan_id,
        CpLoanFile.bucket_file_id == body.file_id, CpLoanFile.active.is_(True), CpLoanFile.upload_created.is_(True)))
    file = await db.get(BucketFile, body.file_id)
    if (not link or not file or file.bucket_id != profile.primary_bucket_id or file.deleted_at is not None
        or file.uploaded_by_user_id != admin.id):
        raise HTTPException(404, "Loan upload not found")
    await bucket_upload_complete(profile.primary_bucket_id, body, background, request, admin, db)
    return {"ok": True, "file_id": body.file_id}


@admin_router.post("/{loan_id}/documents/{document_key}/url")
async def admin_document_url(loan_id: UUID, document_key: str, admin: CpAdmin, db: Db, download: bool = False):
    facility, _ = await loans.load_facility(db, loan_id)
    result = await loans.document_url(db, facility, document_key, download)
    loans.audit(db, admin.id, loan_id, "document_accessed", document_key=document_key, staff=True, download=download)
    return result


@admin_router.get("/{loan_id}/documents/{document_key}/content")
async def admin_document_content(loan_id: UUID, document_key: str, admin: CpAdmin, db: Db):
    facility, _ = await loans.load_facility(db, loan_id)
    content, filename = await loans.document_content(db, facility, document_key)
    loans.audit(db, admin.id, loan_id, "document_accessed", document_key=document_key, staff=True)
    return pdf_response(content, filename)
