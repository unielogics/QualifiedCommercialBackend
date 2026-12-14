"""Explicit firm operations and manual earnings records; never money movement."""
# ruff: noqa: B008
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.models.funding_program import FundingProgramCatalog
from app.models.referral_partner_company import KIND_REFERRAL_PARTNER, ReferralPartnerCompany
from app.schemas.bucket import BucketFileUrl
from app.schemas.partner_files import (
    PartnerFileDocument,
    PartnerFileFilter,
    PartnerFilePage,
    PartnerFileUpload,
    PartnerFileUploadComplete,
    PartnerFileUploadInit,
    PartnerSubmittedFile,
)
from app.schemas.partner_workspace import (
    AgreementCreate,
    CollectionBindingCreate,
    FileCompensationPreview,
    FileCompensationWrite,
    Input,
    LeadPatch,
    LeadRead,
    MemberInvite,
    MemberPatch,
    ProspectCreate,
    ProspectPatch,
    ProspectRead,
    Reconcile,
    Settlement,
)
from app.services import partner_cockpit, partner_submitted_files
from app.services import partner_workspace as service
from app.services.partner_files import list_files

router = APIRouter(prefix="/partner-workspace", tags=["partner-workspace"])


@router.get("/me")
async def me(user: CurrentUser, db: AsyncSession = Depends(get_db)):
    company = await service.require_workspace(db, user)
    admin = user.role in service.DESK or bool(user.referral_partner_company_admin)
    company_info = (
        {"id": company.id, "name": company.name, "portal_type": await service.portal_type(db, company.id)}
        if company else None
    )
    return {"company": company_info,
        "is_admin": admin, "can_manage_team": admin, "can_manage_compensation": user.role in service.DESK}


@router.get("/companies")
async def companies(user: CurrentUser, db: AsyncSession = Depends(get_db)):
    service.require_desk(user)
    rows = (await db.scalars(select(ReferralPartnerCompany).where(ReferralPartnerCompany.kind == KIND_REFERRAL_PARTNER)
        .order_by(ReferralPartnerCompany.name))).all()
    return {"items": [{"id": row.id, "name": row.name} for row in rows]}


@router.get("/admin/companies")
async def cockpit_companies(
    user: CurrentUser, response: Response, db: AsyncSession = Depends(get_db),
    portal_type: Literal["accountant", "broker", "partner"] | None = None,
):
    response.headers["Cache-Control"] = "private, no-store"
    return await partner_cockpit.companies(db, user, portal_type)


@router.get("/programs")
async def programs(user: CurrentUser, db: AsyncSession = Depends(get_db)):
    service.require_desk(user)
    rows = (await db.scalars(select(FundingProgramCatalog).where(FundingProgramCatalog.status == "active")
        .order_by(FundingProgramCatalog.name))).all()
    return {"items": [{"program_key": row.program_key, "name": row.name} for row in rows]}


@router.get("/members")
async def members(user: CurrentUser, db: AsyncSession = Depends(get_db), company_id: UUID | None = None):
    return await service.members(db, user, company_id)


@router.post("/members", status_code=201)
async def invite_member(payload: MemberInvite, user: CurrentUser, db: AsyncSession = Depends(get_db), company_id: UUID | None = None):
    return await service.invite_member(db, user, payload, company_id)


@router.patch("/members/{identity}")
async def deactivate_member(identity: UUID, payload: MemberPatch, user: CurrentUser,
        db: AsyncSession = Depends(get_db), company_id: UUID | None = None):
    return await service.deactivate_member(db, user, identity, payload, company_id)


@router.get("/files", response_model=PartnerFilePage)
async def files(
    response: Response, user: CurrentUser,
    db: AsyncSession = Depends(get_db), q: str | None = Query(None, max_length=255),
    status: PartnerFileFilter = "all", offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
    company_id: UUID | None = None,
):
    response.headers["Cache-Control"] = "private, no-store"
    return await list_files(db, user, query=q, status=status, offset=offset, limit=limit, company_id=company_id)


@router.get("/files/{intake_id}", response_model=PartnerSubmittedFile)
async def submitted_file(
    intake_id: UUID, user: CurrentUser, response: Response, db: AsyncSession = Depends(get_db), company_id: UUID | None = None,
):
    response.headers["Cache-Control"] = "private, no-store"
    return await partner_submitted_files.detail(db, user, intake_id, company_id)


@router.get("/files/{intake_id}/documents/{document_id}/preview", response_model=BucketFileUrl)
async def submitted_file_document_preview(
    intake_id: UUID,
    document_id: UUID,
    request: Request,
    response: Response,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    company_id: UUID | None = None,
):
    response.headers["Cache-Control"] = "private, no-store"
    return await partner_submitted_files.preview_document(db, user, intake_id, document_id, request, company_id)


@router.post("/files/{intake_id}/files/upload-init", response_model=PartnerFileUploadInit)
async def submitted_file_upload_init(
    intake_id: UUID,
    payload: PartnerFileUpload,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
):
    return await partner_submitted_files.start_upload(db, user, intake_id, payload, request)


@router.post("/files/{intake_id}/files/complete", response_model=PartnerFileDocument)
async def submitted_file_upload_complete(
    intake_id: UUID,
    payload: PartnerFileUploadComplete,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
):
    return await partner_submitted_files.complete_upload(db, user, intake_id, payload.file_id, request)


@router.get("/leads")
async def leads(user: CurrentUser, db: AsyncSession = Depends(get_db), q: str | None = None,
        status: Literal["all", "active", "approved", "denied", "closed", "funded", "archived"] = "all",
        assignee_id: UUID | None = None, program_key: str | None = None,
        follow_up: Literal["due", "upcoming", "none"] | None = None,
        sort: Literal["updated", "follow_up"] = "updated", offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    return await service.leads(db, user, q=q, status=status, assignee_id=assignee_id, program_key=program_key,
        follow_up=follow_up, sort=sort, offset=offset, limit=limit)


@router.get("/leads/{identity}", response_model=LeadRead)
async def lead(identity: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await service.get_lead(db, user, identity)


@router.patch("/leads/{identity}")
async def patch_lead(identity: UUID, payload: LeadPatch, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await service.patch_lead(db, user, identity, payload)


@router.get("/leads/{identity}/compensation")
async def file_compensation(identity: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    from app.services import partner_file_compensation
    return await partner_file_compensation.read(db, user, identity)


@router.post("/leads/{identity}/compensation/preview")
async def preview_file_compensation(identity: UUID, payload: FileCompensationPreview, user: CurrentUser,
        db: AsyncSession = Depends(get_db)):
    from app.services import partner_file_compensation
    return await partner_file_compensation.preview(db, user, identity, payload)


@router.patch("/leads/{identity}/compensation")
async def write_file_compensation(identity: UUID, payload: FileCompensationWrite, user: CurrentUser,
        db: AsyncSession = Depends(get_db)):
    from app.services import partner_file_compensation
    return await partner_file_compensation.write(db, user, identity, payload)


@router.get("/prospects")
async def prospects(user: CurrentUser, db: AsyncSession = Depends(get_db), q: str | None = None,
        status: Literal["all", "prospect", "contacted", "ready", "converted", "archived"] = "all",
        assignee_id: UUID | None = None, program_key: str | None = None,
        follow_up: Literal["due", "upcoming", "none"] | None = None,
        sort: Literal["updated", "follow_up"] = "updated", offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    return await service.prospects(db, user, q=q, status=status, assignee_id=assignee_id, program_key=program_key,
        follow_up=follow_up, sort=sort, offset=offset, limit=limit)


@router.post("/prospects", response_model=ProspectRead, status_code=201)
async def create_prospect(payload: ProspectCreate, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await service.create_prospect(db, user, payload)


@router.patch("/prospects/{identity}", response_model=ProspectRead)
async def patch_prospect(identity: UUID, payload: ProspectPatch, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await service.patch_prospect(db, user, identity, payload)


@router.get("/agreement-evidence")
async def agreement_evidence(company_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db), q: str | None = None):
    return await service.agreement_evidence(db, user, company_id, q)


@router.post("/agreement-evidence/vault")
async def agreement_vault(company_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await service.agreement_vault(db, user, company_id)


@router.get("/agreement-evidence/{identity}/preview")
async def agreement_preview(identity: UUID, company_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    file = await service.evidence_file(db, user, company_id, identity)
    from app.models.bucket import PROTECTED_RETENTION_CLASSES
    from app.routers.buckets import _download_url
    from app.services import ach_fee_workflow
    if file.retention_class in PROTECTED_RETENTION_CLASSES:
        url = await ach_fee_workflow.verified_protected_download_url(file, ttl_seconds=60)
    else:
        url = _download_url(file.s3_key, file_name=file.file_name, content_type=file.content_type,
            version_id=file.s3_version_id, ttl=60)
    return {"url": url, "expires_in": 60, "file": {"id": file.id, "file_name": file.file_name,
        "content_type": file.content_type, "created_at": file.created_at, "content_hash": file.content_hash}}


@router.get("/agreements")
async def agreements(user: CurrentUser, db: AsyncSession = Depends(get_db), company_id: UUID | None = None):
    return await service.agreements(db, user, company_id)


@router.post("/agreements", status_code=201)
async def approve_agreement(payload: AgreementCreate, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await service.approve_agreement(db, user, payload)


class Revoke(Input):
    reason: str


@router.post("/agreements/{identity}/revoke")
async def revoke_agreement(identity: UUID, payload: Revoke, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    from fastapi import HTTPException
    if not 5 <= len(payload.reason) <= 2000:
        raise HTTPException(422, "Explain why compensation approval is revoked")
    return await service.revoke_agreement(db, user, identity, payload.reason)


@router.get("/earnings")
@router.get("/earnings/statement")
async def earnings(user: CurrentUser, response: Response, db: AsyncSession = Depends(get_db), company_id: UUID | None = None,
        offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100), cockpit: bool = False):
    response.headers["Cache-Control"] = "private, no-store"
    return service.public_earnings(await service.earnings(
        db, user, company_id=company_id, offset=offset, limit=limit, exact_company_only=cockpit,
    ))


@router.post("/earnings/{identity}/reconcile")
async def reconcile(identity: UUID, payload: Reconcile, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await service.reconcile(db, user, identity, payload)


@router.get("/earnings/{identity}/collection-evidence")
async def collection_evidence(identity: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await service.collection_evidence(db, user, identity)


@router.post("/earnings/{identity}/collection-evidence")
async def bind_collection(identity: UUID, payload: CollectionBindingCreate, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await service.bind_collection(db, user, identity, payload)


@router.post("/payables/{identity}/settlements")
async def settlement(identity: UUID, payload: Settlement, user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await service.settlement(db, user, identity, payload)
