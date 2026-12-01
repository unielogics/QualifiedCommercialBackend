"""Staff controls for the payments on a specific closed loan."""

from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.models.bucket import BucketFile
from app.schemas.bucket import (
    BucketEvidenceUploadInit,
    BucketFileRead,
    BucketFileUploadInit,
    BucketFileUploadInitResponse,
    BucketUploadComplete,
)
from app.services import filed_loan_ach, payments
from app.services import loan_servicing_payments as servicing
from app.services.servicing_portfolio import load_servicing_file

router = APIRouter(prefix="/servicing/loans", tags=["loan servicing"])
Database = Annotated[AsyncSession, Depends(get_db)]


class ManualPaymentReport(BaseModel):
    amount_cents: int = Field(strict=True, gt=0, le=9_223_372_036_854_775_807)
    received_on: date
    reference: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
    ]
    pdf_bucket_file_id: UUID
    idempotency_key: UUID


class ExecutedAgreementLink(BaseModel):
    production_term_sheet_id: UUID


@router.get("/{loan_id}/filed-ach-preview")
async def preview_filed_agreement(loan_id: UUID, user: CurrentUser, db: Database):
    from app.routers.payments import _write_gate

    facility, profile = await load_servicing_file(db, loan_id, user)
    payments.require_manager(user)
    result = await filed_loan_ach.preview(db, facility, profile)
    try:
        _write_gate(private=True)
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        result["eligible"] = False
        result["blockers"].append(str(exc.detail))
    return result


@router.post("/{loan_id}/filed-ach-plan")
async def prepare_filed_agreement(
    loan_id: UUID, payload: filed_loan_ach.FiledAgreementReview, user: CurrentUser, db: Database,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=180)] = None,
):
    from app.routers.payments import _write_gate

    _write_gate(private=True)
    if idempotency_key:
        if payload.idempotency_key and payload.idempotency_key != idempotency_key:
            raise HTTPException(409, "Payment request keys must agree.")
        payload = payload.model_copy(update={"idempotency_key": idempotency_key})
    _, profile = await load_servicing_file(db, loan_id, user)
    payments.require_manager(user)
    await payments._lock_profile(db, profile.id)
    facility, profile = await load_servicing_file(db, loan_id, user, for_update=True)
    plan = await filed_loan_ach.prepare(db, facility, profile, payload, user)
    return {"plan_id": plan.id, "status": plan.status, "record_version": plan.record_version}


@router.post("/{loan_id}/receipt-files/upload-init", response_model=BucketFileUploadInitResponse)
async def start_receipt_upload(
    loan_id: UUID,
    payload: BucketEvidenceUploadInit,
    request: Request,
    user: CurrentUser,
    db: Database,
):
    from app.routers.buckets import admin_upload_init

    _, profile = await load_servicing_file(db, loan_id, user)
    payments.require_manager(user)
    if not profile.primary_bucket_id:
        raise HTTPException(409, "Link a business document bucket before uploading a PDF")
    if (
        not payload.file_name.lower().endswith(".pdf")
        or not 0 < payload.size_bytes <= servicing.DEFAULT_MAX_UPLOAD_BYTES
        or payload.requested_document_id
        or payload.replaces_file_id
    ):
        raise HTTPException(422, "Upload a new PDF document of 100 MB or less")
    fields = payload.model_dump()
    fields.update(
        content_type="application/pdf",
        uploader_name=user.name or user.email,
        uploader_email=user.email,
    )
    return await admin_upload_init(
        profile.primary_bucket_id, BucketFileUploadInit.model_validate(fields), request, user, db
    )


@router.post("/{loan_id}/receipt-files/complete", response_model=BucketFileRead)
async def complete_receipt_upload(
    loan_id: UUID,
    payload: BucketUploadComplete,
    request: Request,
    background: BackgroundTasks,
    user: CurrentUser,
    db: Database,
):
    from app.routers.buckets import admin_upload_complete

    _, profile = await load_servicing_file(db, loan_id, user)
    payments.require_manager(user)
    file = await db.get(BucketFile, payload.file_id)
    if (
        not file
        or file.bucket_id != profile.primary_bucket_id
        or file.uploaded_by_user_id != user.id
        or file.requested_document_id
        or file.supersedes_file_id
        or file.content_type != "application/pdf"
    ):
        raise HTTPException(404, "Loan document upload not found")
    return await admin_upload_complete(
        profile.primary_bucket_id, payload, background, request, user, db
    )


@router.post("/{loan_id}/ach-agreement")
async def attach_agreement(
    loan_id: UUID, payload: ExecutedAgreementLink, user: CurrentUser, db: Database
):
    _, profile = await load_servicing_file(db, loan_id, user)
    await payments._lock_profile(db, profile.id)
    facility, profile = await load_servicing_file(db, loan_id, user, for_update=True)
    await servicing.attach_ach_agreement(
        db, facility, profile, payload.production_term_sheet_id, user
    )
    return await servicing.payment_detail(db, facility, profile, user)


@router.get("/{loan_id}/payments")
async def loan_payments(loan_id: UUID, user: CurrentUser, db: Database):
    facility, profile = await load_servicing_file(db, loan_id, user)
    return await servicing.payment_detail(db, facility, profile, user)


@router.post("/{loan_id}/installments/{installment_id}/manual-payments")
async def report_manual(
    loan_id: UUID,
    installment_id: UUID,
    payload: ManualPaymentReport,
    user: CurrentUser,
    db: Database,
):
    facility, profile = await load_servicing_file(db, loan_id, user, for_update=True)
    try:
        await servicing.record_manual(db, facility, profile, installment_id, payload, user)
    except IntegrityError as exc:
        if "uq_servicing_manual_retry" not in str(exc.orig):
            raise
        raise HTTPException(409, "This payment report key has already been used") from exc
    return await servicing.payment_detail(db, facility, profile, user)


@router.get("/{loan_id}/manual-payments/{receipt_id}/proof")
async def download_manual_proof(loan_id: UUID, receipt_id: UUID, user: CurrentUser, db: Database):
    facility, _ = await load_servicing_file(db, loan_id, user)
    return Response(
        await servicing.manual_proof(db, facility, receipt_id),
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="payment-receipt.pdf"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
