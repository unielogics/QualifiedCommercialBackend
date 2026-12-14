"""The partner's compact submission record and supplemental evidence."""

from pathlib import PurePosixPath
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import or_, select

from app.models.application_profile import ApplicationProfile
from app.models.bucket import PROTECTED_RETENTION_CLASSES, BucketFile
from app.models.partner_workspace import PartnerFileLink
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.referral_partner_company import ReferralPartnerCompany
from app.models.tax_partner_application import TaxPartnerApplicationDraft
from app.schemas.bucket import BucketFileUrl
from app.schemas.partner_files import (
    PartnerFileDocument,
    PartnerFileSubmission,
    PartnerFileUploadInit,
    PartnerSubmittedFile,
)
from app.services import (
    application_profiles,
    arf_channel,
    document_versions,
    file_events,
    funding_requests,
    partner_client_authority,
    partner_cockpit,
    partner_file_comments,
    partner_files,
    partner_workspace,
    provenance,
    tax_application_storage,
    tax_partner_applications,
)

UPLOAD_SCOPE = "upload_financial_documents"
VIEW_SCOPE = "view_financial_documents"
SUPPLEMENT_EXTENSIONS = tax_application_storage.EXTENSIONS - {".zip"}
PREVIEW_TTL_SECONDS = 60


async def file_row(db, user, intake_id, company_id=None):
    row = (await db.execute(
        partner_files.submitted_files(user, company_id)
        .where(Intake.id == intake_id)
        .add_columns(ReferralPartnerCompany.id.label("company_id"), ReferralPartnerCompany.name.label("company_name"))
    )).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Submitted file not found")
    return row


def supplement_source(intake_id, company_id):
    return f"{provenance.PARTNER_FILE_SUPPLEMENT_PREFIX}{intake_id}:{company_id}"


def _tax_source(source):
    return f"{source}:tax"


def _is_previewable_pdf(file):
    content_type = (file.content_type or "").partition(";")[0].strip().casefold()
    if file.retention_class in PROTECTED_RETENTION_CLASSES or not file.s3_key:
        return False
    return content_type == "application/pdf" or (
        content_type in {"", "application/octet-stream"} and file.file_name.casefold().endswith(".pdf")
    )


def document(file):
    return PartnerFileDocument(
        id=file.id,
        file_name=file.file_name,
        content_type=file.content_type,
        size_bytes=file.size_bytes,
        received_at=file.updated_at if provenance.is_manual_partner_supplement(file) else file.created_at,
        preview_available=_is_previewable_pdf(file),
    )


def _uuid(value):
    try:
        return UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None


async def _receipt_draft(db, intake, company_id):
    receipt = (intake.intake_state or {}).get("partner_application_submission")
    draft_id = _uuid(receipt.get("draft_id")) if isinstance(receipt, dict) else None
    if draft_id is None:
        return None
    draft = await db.get(TaxPartnerApplicationDraft, draft_id)
    if draft and draft.company_id == company_id and (draft.submission or {}).get("intake_id") == str(intake.id):
        return draft
    return None


def submission_snapshot(intake, fields):
    programs = funding_requests.requested_programs_for_display(intake)
    names = [item["name"] for item in programs if isinstance(item.get("name"), str) and item["name"].strip()]
    return PartnerFileSubmission(
        contact_name=fields.get("full_name") or intake.full_name,
        email=fields.get("email") or intake.email,
        phone=fields.get("phone") or intake.phone,
        program_name=", ".join(names) or None,
        requested_amount=fields.get("requested_amount") or intake.requested_loan_amount,
        loan_purpose=fields.get("loan_purpose") or intake.loan_purpose,
    )


def _submitted_document_rows(intake, company_id, draft):
    source = supplement_source(intake.id, company_id)
    provenance = BucketFile.source_detail.in_((source, _tax_source(source)))
    if draft is not None:
        # Legacy draft archive children carry an additional transport reference.
        draft_source = f"tax_application:{draft.id}"
        provenance = or_(
            provenance,
            BucketFile.source_detail == draft_source,
            BucketFile.source_detail.startswith(f"{draft_source};archive:", autoescape=True),
        )
    return select(BucketFile).where(
        BucketFile.bucket_id == intake.bucket_id,
        BucketFile.source_kind == "dealer_partner",
        BucketFile.status == "uploaded",
        BucketFile.deleted_at.is_(None),
        provenance,
    )


async def _submitted_documents(db, intake, company_id, draft):
    rows = _submitted_document_rows(intake, company_id, draft)
    files = await db.scalars(rows.order_by(BucketFile.created_at, BucketFile.id))
    return [document(file) for file in files]


async def _exact_profile(db, row, intake):
    profile = await db.get(ApplicationProfile, row["profile_id"]) if row["profile_id"] else None
    if profile and profile.intake_id == intake.id and profile.primary_bucket_id == intake.bucket_id:
        return profile
    return None


async def detail(db, user, intake_id, company_id=None):
    if company_id is None:
        await partner_workspace.require_workspace(db, user)
    else:
        await partner_cockpit.require_company(db, user, company_id)
    row = await file_row(db, user, intake_id, company_id)
    intake = await db.get(Intake, intake_id)
    profile = await _exact_profile(db, row, intake)
    draft = await _receipt_draft(db, intake, row["company_id"])
    receipt = (intake.intake_state or {}).get("partner_application_submission", {}) if draft else {}
    draft_values = {**(draft.client or {}), **(draft.fields or {})} if draft else {}
    submitted_copy = receipt.get("submitted_copy")
    submission = (
        PartnerFileSubmission.model_validate(submitted_copy) if isinstance(submitted_copy, dict)
        else submission_snapshot(intake, draft_values)
    )
    scopes = set()
    if profile is not None and await application_profiles._profile_is_visible(db, profile, user):
        if company_id is not None:
            scopes = await partner_client_authority.active_company_scopes(db, profile, company_id)
        elif user.role in partner_workspace.DESK:
            scopes.add(VIEW_SCOPE)
        else:
            scopes = set((await partner_client_authority.state(db, profile, user))["active_scopes"])
    documents = await _submitted_documents(db, intake, row["company_id"], draft) if VIEW_SCOPE in scopes else []
    notes = await partner_file_comments.read_for_company(db, intake.id, row["company_id"])
    return PartnerSubmittedFile(
        id=intake.id,
        reference=str(intake.id),
        business_name=receipt.get("submitted_business_name") or draft_values.get("business_name") or row["business_name"],
        company_name=row["company_name"],
        status=row["status"],
        approved_amount=row["approved_amount"],
        submitted_at=(draft.submission or {}).get("submitted_at", intake.created_at) if draft else intake.created_at,
        submission=submission,
        documents=documents,
        qc_comments=[note for note in notes if note.author_kind == "qc"],
        notes=notes,
        can_upload_documents=company_id is None and UPLOAD_SCOPE in scopes,
    )


async def preview_document(db, user, intake_id, file_id, request, company_id=None):
    from app.routers.buckets import _download_url, _log

    if company_id is None:
        await partner_workspace.require_workspace(db, user)
    else:
        await partner_cockpit.require_company(db, user, company_id)
    row = await file_row(db, user, intake_id, company_id)
    intake = await db.get(Intake, intake_id)
    profile = await _exact_profile(db, row, intake)
    if profile is None:
        raise HTTPException(404, "Submitted document not found")
    if user.role not in partner_workspace.DESK:
        await partner_client_authority.require_scope(db, profile, user, VIEW_SCOPE)
    elif not await application_profiles._profile_is_visible(db, profile, user):
        raise HTTPException(404, "Submitted document not found")
    if company_id is not None and VIEW_SCOPE not in await partner_client_authority.active_company_scopes(db, profile, company_id):
        raise HTTPException(403, "Current client authorization is required to preview the firm's documents")
    await arf_channel.require_profile_hosted_permission(db, profile, capability="document_sharing")
    company_id = row["company_id"]
    draft = await _receipt_draft(db, intake, company_id)
    file = await db.scalar(_submitted_document_rows(intake, company_id, draft).where(BucketFile.id == file_id))
    if file is None or not _is_previewable_pdf(file):
        raise HTTPException(404, "Submitted PDF not found")
    if file.source_detail == _tax_source(supplement_source(intake.id, company_id)):
        await tax_partner_applications.require_supplement_tax_consent(db, intake, profile, company_id)
    elif (file.source_detail or "").startswith("tax_application:") and not await tax_partner_applications.staged_promoted_source_authorized(db, file):
        raise HTTPException(403, "Current client authorization is required to preview this document")
    url = _download_url(
        file.s3_key, file_name=file.file_name, content_type="application/pdf", force_content_type=True,
        version_id=file.s3_version_id, ttl=PREVIEW_TTL_SECONDS,
    )
    await _log(
        db, intake.bucket_id, "file_preview_url_created", request=request, user=user,
        target_type="file", target_id=str(file.id), detail=file.file_name,
    )
    await db.commit()
    return BucketFileUrl(url=url, expires_in=PREVIEW_TTL_SECONDS)


async def _upload_context(db, user, intake_id):
    company = await partner_workspace.require_workspace(db, user)
    if company is None:
        raise HTTPException(403, "A partner firm member must add documents to the submission")
    row = await file_row(db, user, intake_id)
    intake = await db.get(Intake, intake_id)
    profile = await _exact_profile(db, row, intake)
    if profile is None:
        raise HTTPException(409, "The submitted file has no matching application room")
    # The authority lock takes bucket then profile. Serialize the exact intake
    # against partner reassignment and archive in the same transaction.
    await partner_client_authority.require_scope(db, profile, user, UPLOAD_SCOPE)
    intake = await db.get(Intake, intake_id, with_for_update=True, populate_existing=True)
    await db.scalar(select(PartnerFileLink.intake_id).where(PartnerFileLink.intake_id == intake_id).with_for_update())
    row = await file_row(db, user, intake_id)
    if row["company_id"] != company.id or row["profile_id"] != profile.id or profile.primary_bucket_id != intake.bucket_id:
        raise HTTPException(409, "The submitted file changed. Reload before uploading")
    return intake, profile, company.id


def _owns_supplement(file, intake, user, sources):
    return (
        file is not None
        and file.bucket_id == intake.bucket_id
        and file.upload_link_id == intake.bucket_upload_link_id
        and file.source_kind == "dealer_partner"
        and file.source_detail in sources
        and file.uploaded_by_user_id == user.id
        and file.deleted_at is None
    )


async def start_upload(db, user, intake_id, payload, request):
    from app.routers.buckets import (
        _bucket_storage_config,
        _log,
        _safe_filename,
        _sanitize_upload_content_type,
        _upload_url,
    )

    extension = PurePosixPath(payload.file_name.replace("\\", "/")).suffix.lower()
    if extension not in SUPPLEMENT_EXTENSIONS:
        raise HTTPException(422, "Upload a supported individual document")
    if "/" in payload.file_name or "\\" in payload.file_name or any(ord(char) < 32 for char in payload.file_name):
        raise HTTPException(422, "Use a file name without a path or control characters")
    intake, profile, company_id = await _upload_context(db, user, intake_id)
    source = supplement_source(intake.id, company_id)
    if payload.includes_tax_information:
        await tax_partner_applications.require_supplement_tax_consent(db, intake, profile, company_id)
        source = _tax_source(source)
    content_type = _sanitize_upload_content_type(payload.content_type)
    file_id = uuid4()
    _, prefix, _ = _bucket_storage_config()
    file = BucketFile(
        id=file_id,
        bucket_id=intake.bucket_id,
        upload_link_id=intake.bucket_upload_link_id,
        file_name=payload.file_name,
        s3_key=f"{prefix}/uploads/{intake.bucket_id}/{file_id}-{_safe_filename(payload.file_name)}",
        content_type=content_type,
        size_bytes=payload.size_bytes,
        uploaded_by_user_id=user.id,
        uploaded_by_name=user.name,
        uploaded_by_email=user.email,
        source_kind="dealer_partner",
        source_detail=source,
        status="uploading",
    )
    retry = await document_versions.prepare_upload(
        db, file, replaces_file_id=None, expected_document_version=None, idempotency_key=payload.idempotency_key,
    )
    if retry is not None:
        if not _owns_supplement(retry, intake, user, (source,)) or retry.status not in {"uploading", "uploaded"}:
            raise HTTPException(409, "The upload retry key is reserved. Start a new upload for this document")
        if retry.status == "uploaded":
            return PartnerFileUploadInit(file_id=retry.id, upload_url="", required_headers={}, already_uploaded=True)
        file = retry
    else:
        db.add(file)
        await _log(db, intake.bucket_id, "dealer_ai_file_upload_started", request=request, user=user,
                   target_type="file", target_id=str(file.id), detail=payload.file_name)
    url, headers = _upload_url(file.s3_key, file.content_type, size_bytes=file.size_bytes)
    await db.commit()
    return PartnerFileUploadInit(file_id=file.id, upload_url=url, required_headers=headers)


async def complete_upload(db, user, intake_id, file_id, request):
    from app.routers.buckets import _log, _validate_completed_bucket_file

    intake, profile, company_id = await _upload_context(db, user, intake_id)
    source = supplement_source(intake.id, company_id)
    file = await db.get(BucketFile, file_id, with_for_update=True, populate_existing=True)
    if not _owns_supplement(file, intake, user, (source, _tax_source(source))):
        raise HTTPException(404, "Uploaded document not found")
    if file.source_detail == _tax_source(source):
        await tax_partner_applications.require_supplement_tax_consent(db, intake, profile, company_id)
    if file.status == "uploaded":
        return document(file)
    if file.status not in {"uploading", "rejected"}:
        raise HTTPException(409, "The document upload is no longer pending")
    await _validate_completed_bucket_file(
        db, file, request, action="dealer_ai_file_upload_rejected", user=user, actor_role="dealer_partner",
    )
    file.status = "uploaded"
    # A supplemental source remains in the room for QC review. The compact
    # route does not treat a general upload grant as automatic processing consent.
    file.is_current_document_version = True
    file.document_version_status = "current"
    await document_versions.mark_received(db, file)
    await _log(db, intake.bucket_id, "dealer_ai_file_uploaded", request=request, user=user,
               target_type="file", target_id=str(file.id), detail=file.file_name)
    await file_events.emit(
        db, intake_id=intake.id, kind="document.received", visibility=file_events.VISIBILITY_TEAM,
        title=f"{file.file_name} was received", actor=user.id, actor_label=user.name, target_type="file", target_id=file.id,
    )
    await db.commit()
    await db.refresh(file)
    return document(file)
