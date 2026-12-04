from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.deps import CurrentUser
from app.enums import DocStatus, Role
from app.models.activity import Activity
from app.models.client import Client
from app.models.document import Document
from app.models.document_analysis_result import DocumentAnalysisResult
from app.models.document_file_version import DocumentFileVersion
from app.models.loan import Loan
from app.models.payments import ActualFundingConfirmation, BankDirectFeeReceipt
from app.schemas.document import (
    DocumentPatch,
    DocumentRead,
    DocumentRequest,
    DocumentUploadComplete,
    DocumentUploadInit,
    DocumentUploadInitResponse,
    VaultDocumentPage,
    VaultLoanPage,
    VaultLoanSummary,
    VaultTotals,
)
from app.scoping import scope_loan_query
from app.services import calendar_emitter, file_events, upload_validation
from app.services import document_file_versions as file_versions
from app.services.activity_log import mark_loan_dirty
from app.services.ai.vector_store import log_event as vector_log

log = logging.getLogger(__name__)

router = APIRouter(prefix="/documents", tags=["documents"])


async def _can_access_loan(user, loan_id: UUID, db: AsyncSession) -> bool:
    visible = (
        await db.execute(scope_loan_query(user, select(Loan.id).where(Loan.id == loan_id)))
    ).scalar_one_or_none()
    return visible is not None


async def _document_reads(db: AsyncSession, rows: list[Document]) -> list[DocumentRead]:
    """Batch current-binary metadata; request/receipt dates are not upload times."""
    ids = {row.current_file_version_id for row in rows if row.current_file_version_id}
    versions = {row.id: row for row in (await db.execute(select(DocumentFileVersion).where(
        DocumentFileVersion.id.in_(ids), DocumentFileVersion.status.in_(["uploaded", "duplicate"]),
    ))).scalars()} if ids else {}
    result = []
    for row in rows:
        current = versions.get(row.current_file_version_id)
        exact = current is not None and current.document_id == row.id and current.s3_key == row.s3_key
        # A migrated baseline's name/date may describe the request, so retain
        # unknown provenance rather than presenting it as an original upload.
        uploaded = exact and current.source != "legacy_baseline"
        result.append(DocumentRead.model_validate(row).model_copy(update={
            "file_name": current.file_name if uploaded else None,
            "uploaded_at": current.uploaded_at if uploaded else None,
            "content_type": current.content_type if exact else None,
            "preview_path": f"/documents/{row.id}/preview" if row.s3_key and (not row.current_file_version_id or exact) else None,
        }))
    return result


@router.get("", response_model=list[DocumentRead])
async def list_documents(
    loan_id: UUID | None = None,
    client_id: UUID | None = None,
    user: CurrentUser = None,
    db: AsyncSession = Depends(get_db),
) -> list[DocumentRead]:
    """List documents. Filters: by loan (scoped to the loan's client),
    or by client (returns all docs across that client's loans — used by
    the operator-side Vault tab on the client profile page)."""
    stmt = select(Document).join(Loan, Loan.id == Document.loan_id)
    if loan_id is not None:
        stmt = stmt.where(Document.loan_id == loan_id)
    if client_id is not None:
        # Filter across all of a client's loans without round-tripping the
        # loan list first.
        stmt = stmt.where(Loan.client_id == client_id)
    if user.role not in {Role.CLIENT, Role.BROKER, Role.REGIONAL_MANAGER, Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed")
    stmt = scope_loan_query(user, stmt)
    rows = (await db.execute(stmt)).scalars().all()
    return await _document_reads(db, rows)


_VAULT_ROLES = {
    Role.CLIENT,
    Role.BROKER,
    Role.REGIONAL_MANAGER,
    Role.SUPER_ADMIN,
    Role.LOAN_EXEC,
}


def _vault_loan_scope(user, search: str | None = None):
    active_document = exists(
        select(Document.id).where(
            Document.loan_id == Loan.id,
            Document.status != DocStatus.SKIPPED,
        )
    )
    stmt = (
        select(
            Loan.id.label("loan_id"),
            Loan.client_id.label("borrower_id"),
        )
        .join(Client, Client.id == Loan.client_id)
        .where(active_document)
    )
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        document_match = exists(
            select(Document.id).where(
                Document.loan_id == Loan.id,
                Document.status != DocStatus.SKIPPED,
                Document.name.ilike(pattern),
            )
        )
        stmt = stmt.where(
            or_(
                Client.name.ilike(pattern),
                Loan.deal_id.ilike(pattern),
                Loan.entity_name.ilike(pattern),
                Loan.address.ilike(pattern),
                Loan.city.ilike(pattern),
                document_match,
            )
        )
    return scope_loan_query(user, stmt)


def _vault_document_count(*statuses: DocStatus):
    filters = [
        Document.loan_id == Loan.id,
        Document.status != DocStatus.SKIPPED,
    ]
    if statuses:
        filters.append(Document.status.in_(statuses))
    return (
        select(func.count(Document.id))
        .where(*filters)
        .correlate(Loan)
        .scalar_subquery()
    )


@router.get("/vault", response_model=VaultLoanPage)
async def list_vault_loan_files(
    search: str | None = None,
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    user: CurrentUser = None,
    db: AsyncSession = Depends(get_db),
) -> VaultLoanPage:
    """Bounded Vault index: one folder per scoped loan, grouped by borrower in UI."""
    if user.role not in _VAULT_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed")

    filtered_scope = _vault_loan_scope(user, search)
    total = (
        await db.execute(
            select(func.count()).select_from(filtered_scope.order_by(None).subquery())
        )
    ).scalar_one()

    page_scope = (
        filtered_scope
        .order_by(Loan.updated_at.desc(), Loan.id.asc())
        .offset(offset)
        .limit(limit)
        .subquery()
    )
    document_count = _vault_document_count()
    requested_count = _vault_document_count(DocStatus.REQUESTED)
    pending_review_count = _vault_document_count(DocStatus.PENDING, DocStatus.RECEIVED)
    verified_count = _vault_document_count(DocStatus.VERIFIED)
    flagged_count = _vault_document_count(DocStatus.FLAGGED)
    rows = (
        await db.execute(
            select(
                Loan.id.label("loan_id"),
                Loan.deal_id,
                Loan.client_id.label("borrower_id"),
                Client.name.label("borrower_name"),
                Loan.entity_name,
                Loan.address,
                Loan.city,
                Loan.state,
                Loan.stage,
                document_count.label("documents"),
                requested_count.label("requested"),
                pending_review_count.label("pending_review"),
                verified_count.label("verified"),
                flagged_count.label("flagged"),
                Loan.updated_at,
            )
            .join(page_scope, page_scope.c.loan_id == Loan.id)
            .join(Client, Client.id == Loan.client_id)
            .order_by(Loan.updated_at.desc(), Loan.id.asc())
        )
    ).mappings().all()

    visible_scope = _vault_loan_scope(user).subquery()
    stats = (
        await db.execute(
            select(
                func.count(func.distinct(visible_scope.c.borrower_id)).label("borrowers"),
                func.count(func.distinct(visible_scope.c.loan_id)).label("loan_files"),
                func.count(Document.id).label("documents"),
                func.count(Document.id)
                .filter(Document.status.in_((DocStatus.REQUESTED, DocStatus.FLAGGED)))
                .label("need_attention"),
            )
            .select_from(visible_scope)
            .join(Document, Document.loan_id == visible_scope.c.loan_id)
            .where(Document.status != DocStatus.SKIPPED)
        )
    ).mappings().one()

    items = []
    for row in rows:
        values = dict(row)
        stage_value = values["stage"]
        values["stage"] = stage_value.value if hasattr(stage_value, "value") else str(stage_value)
        items.append(VaultLoanSummary(**values))

    return VaultLoanPage(
        items=items,
        totals=VaultTotals(**dict(stats)),
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/vault/{loan_id}", response_model=VaultDocumentPage)
async def list_vault_loan_documents(
    loan_id: UUID,
    section: Literal["all", "attention", "requested", "experience", "active_asset"] = "all",
    search: str | None = None,
    limit: int = Query(default=25, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    user: CurrentUser = None,
    db: AsyncSession = Depends(get_db),
) -> VaultDocumentPage:
    """Return one scoped loan folder at a time; never stream the firm-wide Vault."""
    if user.role not in _VAULT_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed")
    if not await _can_access_loan(user, loan_id, db):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Loan not found")

    filters = [
        Document.loan_id == loan_id,
        Document.status != DocStatus.SKIPPED,
    ]
    if section == "attention":
        filters.append(Document.status.in_((DocStatus.REQUESTED, DocStatus.FLAGGED)))
    elif section == "requested":
        filters.append(Document.status == DocStatus.REQUESTED)
    elif section == "experience":
        filters.extend(
            (
                Document.status != DocStatus.REQUESTED,
                or_(Document.category.is_(None), Document.category != "active_asset"),
            )
        )
    elif section == "active_asset":
        filters.extend(
            (
                Document.status != DocStatus.REQUESTED,
                Document.category == "active_asset",
            )
        )
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        filters.append(
            or_(
                Document.name.ilike(pattern),
                Document.category.ilike(pattern),
                Document.checklist_key.ilike(pattern),
            )
        )

    total = (
        await db.execute(
            select(func.count(Document.id)).where(*filters)
        )
    ).scalar_one()
    documents = (
        await db.execute(
            select(Document)
            .where(*filters)
            .order_by(Document.updated_at.desc(), Document.id.asc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()
    return VaultDocumentPage(
        items=await _document_reads(db, documents),
        total=total,
        limit=limit,
        offset=offset,
    )


class DocAnalysisItem(BaseModel):
    document_id: UUID
    name: str
    status: str
    detected_type: str | None = None
    confidence: float | None = None
    ai_notes: str | None = None
    ai_scan_status: str | None = None
    issues: list[dict] = []


class DocAnalysisSummary(BaseModel):
    total: int
    reviewed: int
    flagged: int
    conflicts: int
    verdict: str  # "clean" | "needs_review" | "pending"
    headline: str


class DocAnalysisResponse(BaseModel):
    summary: DocAnalysisSummary
    documents: list[DocAnalysisItem]


@router.get("/analysis", response_model=DocAnalysisResponse)
async def documents_analysis(
    loan_id: UUID | None = None,
    client_id: UUID | None = None,
    user: CurrentUser = None,
    db: AsyncSession = Depends(get_db),
) -> DocAnalysisResponse:
    """Aggregate the AI's per-file underwriting read for a loan/client:
    detected type + confidence + the AI's plain-language summary
    (ai_notes) + any cross-document conflicts (name mismatches, low
    balances, contradicting amounts). Backs the Documents-tab
    'Underwriting summary'. Same scoping as GET /documents."""
    stmt = select(Document).join(Loan, Loan.id == Document.loan_id)
    if loan_id is not None:
        stmt = stmt.where(Document.loan_id == loan_id)
    if client_id is not None:
        stmt = stmt.where(Loan.client_id == client_id)
    if user.role not in {Role.CLIENT, Role.BROKER, Role.REGIONAL_MANAGER, Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed")
    stmt = scope_loan_query(user, stmt)
    docs = (await db.execute(stmt)).scalars().all()

    # Latest analysis per document.
    latest: dict[UUID, DocumentAnalysisResult] = {}
    if docs:
        doc_ids = [d.id for d in docs]
        ares = (
            await db.execute(
                select(DocumentAnalysisResult)
                .where(DocumentAnalysisResult.document_id.in_(doc_ids), DocumentAnalysisResult.is_current.is_(True))
                .order_by(DocumentAnalysisResult.analyzed_at.asc())
            )
        ).scalars().all()
        for a in ares:
            latest[a.document_id] = a  # asc order → last wins = newest

    items: list[DocAnalysisItem] = []
    conflicts = 0
    flagged = 0
    reviewed = 0
    for d in docs:
        st = d.status.value if hasattr(d.status, "value") else str(d.status)
        if st == DocStatus.FLAGGED.value:
            flagged += 1
        a = latest.get(d.id)
        issues = (a.issues if a and a.issues else []) or []
        conflicts += len(issues)
        if d.ai_scan_status == "scanned" or a is not None:
            reviewed += 1
        items.append(
            DocAnalysisItem(
                document_id=d.id,
                name=d.name,
                status=st,
                detected_type=a.detected_document_type if a else None,
                confidence=float(a.confidence) if a and a.confidence is not None else None,
                ai_notes=d.ai_notes,
                ai_scan_status=d.ai_scan_status,
                issues=issues,
            )
        )

    total = len(items)
    if total == 0:
        verdict, headline = "pending", "No documents uploaded yet."
    elif reviewed == 0:
        verdict, headline = "pending", f"{total} document(s) in — AI review in progress."
    elif flagged == 0 and conflicts == 0:
        verdict, headline = (
            "clean",
            f"All {reviewed} reviewed document(s) look consistent — no conflicts or red flags.",
        )
    else:
        bits = []
        if flagged:
            bits.append(f"{flagged} flagged by the AI")
        if conflicts:
            bits.append(f"{conflicts} cross-document conflict(s) (e.g. name / amount mismatch)")
        verdict, headline = "needs_review", " · ".join(bits) + " — review before funding."

    return DocAnalysisResponse(
        summary=DocAnalysisSummary(
            total=total,
            reviewed=reviewed,
            flagged=flagged,
            conflicts=conflicts,
            verdict=verdict,
            headline=headline,
        ),
        documents=items,
    )


@router.post("/request", response_model=DocumentRead, status_code=status.HTTP_201_CREATED)
async def request_document(
    payload: DocumentRequest, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> DocumentRead:
    if user.role in {Role.CLIENT, Role.REGIONAL_MANAGER}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Clients cannot request docs")
    loan = await db.get(Loan, payload.loan_id)
    if loan is None or not await _can_access_loan(user, loan.id, db):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Loan not found")
    doc = Document(
        loan_id=loan.id,
        name=payload.name,
        category=payload.category,
        status=DocStatus.REQUESTED,
        requested_on=date.today(),
    )
    db.add(doc)
    db.add(
        Activity(
            loan_id=loan.id,
            actor_id=user.id,
            actor_label=user.role,
            kind="document.requested",
            summary=f"Requested: {payload.name}",
        )
    )
    await vector_log(
        db,
        loan_id=loan.id,
        deal_id=loan.deal_id,
        kind="document.requested",
        content=f"Requested document: {payload.name} ({payload.category or 'uncategorized'})",
    )
    await db.flush()
    await db.refresh(doc)
    # File timeline: the client is asked for a document.
    await file_events.emit(
        db,
        loan_id=loan.id,
        kind="document.requested",
        visibility=file_events.VISIBILITY_CLIENT,
        title=f"We asked for {doc.name}",
        actor=user,
        target_type="document",
        target_id=doc.id,
    )
    # Emit a calendar reminder so the borrower / operator sees the
    # doc on their agenda. Default 7-day cadence; Phase 4 swaps the
    # constant for the per-loan-type checklist's first_reminder_days.
    await calendar_emitter.emit_for_document_request(db, doc)
    # Phase 6 — Living Loan File should reflect the new outstanding doc.
    await mark_loan_dirty(db, loan.id)
    await db.flush()
    return DocumentRead.model_validate(doc)


@router.post("/upload-init", response_model=DocumentUploadInitResponse)
async def upload_init(
    payload: DocumentUploadInit, user: CurrentUser, db: AsyncSession = Depends(get_db)
) -> DocumentUploadInitResponse:
    """Returns a presigned S3 URL the client uses to PUT the file directly.

    Three categorization paths (mutually exclusive in payload):
      - `fulfill_document_id`: fill an existing REQUESTED row with
        the new file. Status stays REQUESTED here; flips to RECEIVED
        on `/upload-complete`.
      - `checklist_key`: create a fresh row linked to that
        checklist item (REQUESTED row didn't exist — legacy loan).
      - `is_other=True`: off-checklist upload; the vision scanner
        may auto-link if it recognizes a known type.

    Legacy callers that send only `category` still work — the row
    is created uncategorized (`checklist_key=None, is_other=False`)
    and operators can re-categorize later. The vision scanner skips
    these uncategorized legacy uploads.
    """
    if user.role == Role.REGIONAL_MANAGER:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Regional managers cannot upload documents")
    settings = get_settings()
    loan = await db.get(Loan, payload.loan_id)
    if loan is None or not await _can_access_loan(user, loan.id, db):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Loan not found")

    doc: Document
    if payload.fulfill_document_id is not None and payload.replace_document_id is not None:
        raise HTTPException(422, "Choose a requested document or an existing version to replace")
    from app.services import document_upload_receipts
    receipt = await document_upload_receipts.find(db, payload, user)
    if receipt is not None:
        return document_upload_receipts.response(*receipt, settings)
    target_id = payload.replace_document_id or payload.fulfill_document_id
    initial = target_id is None
    if target_id is not None:
        doc = (await db.execute(select(Document).where(Document.id == target_id)
            .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if doc is None or doc.loan_id != loan.id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "fulfill_document_id doesn't belong to this loan",
            )
        if doc.status == DocStatus.SKIPPED:
            raise HTTPException(409, "This document was set aside. Restore the requirement before uploading a replacement.")
        if payload.replace_document_id and payload.expected_document_version is None:
            raise HTTPException(422, "Reload the version history before uploading a replacement")
        if payload.replace_document_id and await _is_recorded_payment_evidence(db, doc.id):
            raise HTTPException(409, "Recorded payment evidence is immutable. Upload a separate supporting document; its history remains available here.")
        if not payload.replace_document_id and doc.status not in (DocStatus.REQUESTED, DocStatus.PENDING):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Document is already in status={doc.status} — cannot replace via upload-init.",
            )
        # Repoint to the new file. Status stays REQUESTED until the
        # client posts /upload-complete (we treat partial uploads as
        # not-yet-fulfilled).
        if not doc.s3_key and payload.name and payload.name != doc.name:
            # Borrower's chosen filename — keep the checklist label
            # but stash the user-visible filename under the row.
            doc.name = payload.name
        if payload.category and not doc.category:
            doc.category = payload.category
    elif payload.checklist_key is not None:
        doc = Document(
            loan_id=loan.id,
            name=payload.name,
            category=payload.category,
            checklist_key=payload.checklist_key,
            is_other=False,
            status=DocStatus.PENDING,
        )
        db.add(doc)
    elif payload.is_other:
        doc = Document(
            loan_id=loan.id,
            name=payload.name,
            category=payload.category,
            checklist_key=None,
            is_other=True,
            status=DocStatus.PENDING,
        )
        db.add(doc)
    else:
        # Legacy path — keeps existing callers (e.g. mobile vault
        # before this update lands) working. Doc gets no checklist
        # link; vision scanner will skip it.
        doc = Document(
            loan_id=loan.id,
            name=payload.name,
            category=payload.category,
            status=DocStatus.PENDING,
        )
        db.add(doc)

    await db.flush()
    await db.refresh(doc)
    version = await file_versions.reserve(db, doc, payload, user, initial=initial)
    document_upload_receipts.remember(version, payload)
    return document_upload_receipts.response(doc, version, settings)


async def _document_upload_notice_reached(db: AsyncSession, loan: Loan) -> set[UUID]:
    """The seats `notify_document_uploaded` reaches — the loan's agents and,
    for a deal-sourced loan, the desk — so the file timeline does not tell
    them twice."""
    from app.services.notifications import loan_agent_user_ids, users_with_roles

    try:
        reached = await loan_agent_user_ids(db, loan)
        if loan.source_deal_id is not None:
            reached.update(user.id for user in await users_with_roles(db, Role.LOAN_EXEC, Role.SUPER_ADMIN))
        return reached
    except Exception:  # noqa: BLE001
        log.exception("upload_complete: notice recipients failed loan=%s", loan.id)
        return set()


@router.post("/upload-complete", response_model=DocumentRead)
async def upload_complete(
    payload: DocumentUploadComplete,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> DocumentRead:
    """Posted by the client after the S3 PUT succeeds. Flips the doc
    to RECEIVED + queues a vision scan. The scheduler's
    `job_document_scan_drain` picks it up within ~60-120s, writes
    notes back, posts an AI reaction to the loan's chat thread.

    Idempotent — re-calling on an already-received doc is a no-op
    (won't re-queue the scan)."""
    if user.role == Role.REGIONAL_MANAGER:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Regional managers cannot upload documents")
    doc = await db.get(Document, payload.document_id)
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")

    loan = await db.get(Loan, doc.loan_id)
    if loan is None or not await _can_access_loan(user, loan.id, db):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")

    if payload.version_id is not None or (getattr(doc, "latest_file_version_number", 0) or 0) > 0:
        doc = (await db.execute(select(Document).where(Document.id == doc.id)
            .with_for_update().execution_options(populate_existing=True))).scalar_one()
        rows = await file_versions.versions(db, doc)
        version = next((row for row in rows if row.id == payload.version_id), None) if payload.version_id else next(
            (row for row in rows if row.status == "uploading" and (row.uploaded_by_user_id == user.id
             or row.source == "legacy_baseline" and row.uploaded_by_user_id is None)), None)
        if version is None:
            if payload.version_id is None and doc.s3_key and doc.status in {DocStatus.RECEIVED, DocStatus.VERIFIED}:
                return DocumentRead.model_validate(doc)
            raise HTTPException(404, "Document upload not found")
        if version.status == "uploading" and doc.current_file_version_id and await _is_recorded_payment_evidence(db, doc.id):
            raise HTTPException(409, "This document became recorded payment evidence. Preserve it and upload a separate supporting document.")
        first_upload = not (doc.file_version_number or 0) or (doc.received_on is None and doc.status in {DocStatus.REQUESTED, DocStatus.PENDING})
        changed = await file_versions.complete(db, doc, version, user)
        if changed:
            db.add(Activity(loan_id=loan.id, actor_id=user.id, actor_label=user.role,
                kind="document.version_received", summary=f"Received {doc.name} v{version.version_number}",
                payload={"document_id": str(doc.id), "version_id": str(version.id), "version_number": version.version_number}))
            await mark_loan_dirty(db, loan.id)
            await _version_received(db, loan, doc, version, user, first_upload=first_upload)
        await db.flush()
        return DocumentRead.model_validate(doc)

    already_received = doc.status in (DocStatus.RECEIVED, DocStatus.VERIFIED)
    if not already_received and (
        not doc.s3_key
        and doc.ai_scan_status == "failed"
        and doc.ai_notes
        in {
            upload_validation.PASSWORD_PROTECTED_PDF_CODE,
            upload_validation.UPLOAD_TOO_LARGE_CODE,
            upload_validation.UPLOAD_SIZE_MISMATCH_CODE,
        }
    ):
        code = doc.ai_notes
        if code == upload_validation.PASSWORD_PROTECTED_PDF_CODE:
            response_status = status.HTTP_422_UNPROCESSABLE_ENTITY
            message = upload_validation.PASSWORD_PROTECTED_PDF_MESSAGE
        elif code == upload_validation.UPLOAD_TOO_LARGE_CODE:
            response_status = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
            message = upload_validation.UPLOAD_TOO_LARGE_MESSAGE
        else:
            response_status = status.HTTP_409_CONFLICT
            message = upload_validation.UPLOAD_SIZE_MISMATCH_MESSAGE
        raise HTTPException(
            response_status,
            detail={"code": code, "message": message},
        )
    if not already_received and doc.s3_key:
        try:
            await upload_validation.validate_s3_pdf_upload(
                s3_key=doc.s3_key,
                file_name=doc.name,
                content_type=None,
            )
        except upload_validation.UploadInspectionUnavailable as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": upload_validation.UPLOAD_INSPECTION_UNAVAILABLE_CODE,
                    "message": upload_validation.UPLOAD_INSPECTION_UNAVAILABLE_MESSAGE,
                },
            ) from exc
        except (
            upload_validation.PasswordProtectedPDF,
            upload_validation.UploadTooLarge,
            upload_validation.UploadSizeMismatch,
        ) as exc:
            if isinstance(exc, upload_validation.PasswordProtectedPDF):
                response_status = status.HTTP_422_UNPROCESSABLE_ENTITY
                code = upload_validation.PASSWORD_PROTECTED_PDF_CODE
                message = upload_validation.PASSWORD_PROTECTED_PDF_MESSAGE
            elif isinstance(exc, upload_validation.UploadTooLarge):
                response_status = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
                code = upload_validation.UPLOAD_TOO_LARGE_CODE
                message = upload_validation.UPLOAD_TOO_LARGE_MESSAGE
            else:
                response_status = status.HTTP_409_CONFLICT
                code = upload_validation.UPLOAD_SIZE_MISMATCH_CODE
                message = upload_validation.UPLOAD_SIZE_MISMATCH_MESSAGE
            await upload_validation.discard_s3_upload(doc.s3_key)
            doc.s3_key = None
            doc.scan_dirty = False
            doc.ai_scan_status = "failed"
            # Store only the stable reason code. The detailed client-safe text
            # is supplied by the structured response and never includes a
            # password or any content from the PDF.
            doc.ai_notes = code
            await db.commit()
            raise HTTPException(
                response_status,
                detail={"code": code, "message": message},
            ) from exc

    doc.status = DocStatus.RECEIVED
    if doc.received_on is None:
        doc.received_on = date.today()
    # Only flag for scan if we haven't already (and we have an s3 key
    # to actually fetch). Skip uncategorized legacy uploads — the
    # scanner needs at least one of checklist_key / is_other to know
    # what it's checking against.
    if (
        not already_received
        and doc.s3_key
        and (doc.checklist_key is not None or doc.is_other)
    ):
        doc.scan_dirty = True
        doc.ai_scan_status = "queued"

    db.add(
        Activity(
            loan_id=loan.id,
            actor_id=user.id,
            actor_label=user.role,
            kind="document.received",
            summary=f"Received: {doc.name}",
            payload={
                "doc_id": str(doc.id),
                "checklist_key": doc.checklist_key,
                "is_other": doc.is_other,
            },
        )
    )

    # Fire any checklist items anchored on `doc_received:<this name>`
    # — eager event-driven scheduler. e.g. uploading "Bank Statements
    # (2 mo)" might trigger an internal "Order appraisal" AITask
    # with due_offset_days=2. Idempotent: re-firing on a doc that's
    # already RECEIVED is harmless (the dedup keys gate dupes).
    if not already_received and doc.checklist_key:
        try:
            from app.services.checklist_scheduler import fire_anchor_dependents  # local import
            await fire_anchor_dependents(
                db,
                loan=loan,
                anchor_event=f"doc_received:{doc.checklist_key}",
            )
        except Exception:  # noqa: BLE001
            log.exception(
                "upload_complete: anchor scheduler failed loan=%s doc=%s",
                loan.deal_id, doc.id,
            )

    await mark_loan_dirty(db, loan.id)
    if not already_received:
        try:
            from app.services.notifications import notify_document_uploaded

            await notify_document_uploaded(db, loan=loan, document_name=doc.name, actor=user)
        except Exception:  # noqa: BLE001
            log.exception("upload_complete: notification failed loan=%s doc=%s", loan.deal_id, doc.id)
    if not already_received:
        # File timeline: the document landed. The upload notice above already
        # reached the loan's agents and, for a deal-sourced loan, the desk.
        await file_events.emit(
            db,
            loan_id=loan.id,
            kind="document.received",
            visibility=file_events.VISIBILITY_CLIENT,
            title=f"{doc.name} was received",
            actor=user,
            target_type="document",
            target_id=doc.id,
            already_notified=await _document_upload_notice_reached(db, loan),
        )
    await db.flush()
    await db.refresh(doc)
    return DocumentRead.model_validate(doc)


async def _is_recorded_payment_evidence(db: AsyncSession, document_id: UUID) -> bool:
    return bool((await db.execute(select(ActualFundingConfirmation.id).where(
        ActualFundingConfirmation.evidence_document_id == document_id,
    ).limit(1))).scalar_one_or_none() or (await db.execute(select(BankDirectFeeReceipt.id).where(
        BankDirectFeeReceipt.evidence_document_id == document_id,
    ).limit(1))).scalar_one_or_none())


async def _version_received(db, loan, doc, version, user, *, first_upload):
    if first_upload and doc.checklist_key:
        from app.services.checklist_scheduler import fire_anchor_dependents
        try:
            await fire_anchor_dependents(db, loan=loan, anchor_event=f"doc_received:{doc.checklist_key}")
        except Exception:
            log.exception("Document version checklist follow-up failed document=%s", doc.id)
    if first_upload:
        from app.services.notifications import notify_document_uploaded
        try:
            await notify_document_uploaded(db, loan=loan, document_name=doc.name, actor=user)
        except Exception:
            log.exception("Document version upload notice failed document=%s", doc.id)
    await file_events.emit(db, loan_id=loan.id, kind="document.received",
        visibility=file_events.VISIBILITY_CLIENT, title=f"{doc.name} v{version.version_number} was received",
        actor=user, target_type="document", target_id=doc.id,
        already_notified=await _document_upload_notice_reached(db, loan) if first_upload else set())


@router.get("/{document_id}/versions")
async def document_version_history(document_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)) -> dict:
    doc = await db.get(Document, document_id)
    if user.role not in _VAULT_ROLES or doc is None or not await _can_access_loan(user, doc.loan_id, db):
        raise HTTPException(404, "Document not found")
    can_upload = user.role != Role.REGIONAL_MANAGER and doc.status != DocStatus.SKIPPED and not await _is_recorded_payment_evidence(db, doc.id)
    return file_versions.history(doc, await file_versions.versions(db, doc), can_upload=can_upload)


@router.get("/{document_id}/preview")
async def document_preview(document_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)) -> dict:
    """Preview the exact current binary through its existing loan scope."""
    doc = await db.get(Document, document_id)
    if user.role not in _VAULT_ROLES or doc is None or not doc.s3_key or not await _can_access_loan(user, doc.loan_id, db):
        raise HTTPException(404, "Document not found")
    version = await db.get(DocumentFileVersion, doc.current_file_version_id) if doc.current_file_version_id else None
    if doc.current_file_version_id and (version is None or version.document_id != doc.id
        or version.s3_key != doc.s3_key or version.status not in {"uploaded", "duplicate"}):
        raise HTTPException(404, "Document version not found")
    from urllib.parse import quote

    parameters = {"Bucket": get_settings().s3_bucket, "Key": doc.s3_key,
                  "ResponseContentDisposition": "inline; filename*=UTF-8''" + quote(version.file_name if version else doc.name, safe="")}
    if version and version.s3_version_id:
        parameters["VersionId"] = version.s3_version_id
    if version:
        parameters["ResponseContentType"] = version.content_type
    url = await asyncio.to_thread(upload_validation._s3_client().generate_presigned_url,
        "get_object", Params=parameters, ExpiresIn=900)
    return {"url": url, "expires_in": 900, "file": {
        "id": doc.id, "file_name": version.file_name if version else doc.name,
        "content_type": version.content_type if version else None,
        "uploaded_at": version.uploaded_at if version and version.source != "legacy_baseline" else None,
        "content_hash": version.content_hash if version else None,
        "document_version_number": version.version_number if version else doc.document_version_number,
    }}


@router.get("/{document_id}/versions/{version_id}/download")
async def document_version_download(document_id: UUID, version_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db)) -> dict:
    doc = await db.get(Document, document_id)
    if user.role not in _VAULT_ROLES or doc is None or not await _can_access_loan(user, doc.loan_id, db):
        raise HTTPException(404, "Document not found")
    version = await db.get(DocumentFileVersion, version_id)
    if version is None or version.document_id != doc.id or version.status not in {"uploaded", "duplicate"}:
        raise HTTPException(404, "Document version not found")
    from urllib.parse import quote
    settings = get_settings()
    parameters = {"Bucket": settings.s3_bucket, "Key": version.s3_key,
                  "ResponseContentDisposition": "attachment; filename*=UTF-8''" + quote(version.file_name, safe="")}
    if version.s3_version_id:
        parameters["VersionId"] = version.s3_version_id
    url = await asyncio.to_thread(upload_validation._s3_client().generate_presigned_url, "get_object", Params=parameters, ExpiresIn=900)
    return {"url": url, "expires_in": 900}


# ── Conversational doc-collector: re-route an orphan upload ──────────
#
# Hit by the `confirm_document_routing` chat CTA. The borrower
# uploaded a file via the chat composer and the AI proposed a
# checklist slot ("Looks like Bank Statements — file under that?").
# Tapping confirm sends the doc here; the slot is set and any
# pre-existing REQUESTED row is merged into this doc (so anchors
# fire from a single source of truth).


class DocumentRouteRequest(BaseModel):
    checklist_key: str | None = None
    is_other: bool = False


@router.patch("/{document_id}", response_model=DocumentRead)
async def patch_document(
    document_id: UUID,
    payload: DocumentPatch,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> DocumentRead:
    """Partial update. Today only `due_date` is mutable through
    this — set to a date to override the AI's collection schedule
    for this single doc on this loan; pass null in the body to
    clear the override and return to the per-loan-type default.

    The cron honors `due_date` directly when set; the operator can
    accelerate ("collect by Monday") or delay without touching
    settings."""
    doc = await db.get(Document, document_id)
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    loan = await db.get(Loan, doc.loan_id)
    if loan is None or not await _can_access_loan(user, loan.id, db):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    if user.role in {Role.CLIENT, Role.REGIONAL_MANAGER}:
        # Borrowers can't reschedule their own collection — that's
        # an operator workflow lever.
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Borrowers cannot edit due dates",
        )

    sent = payload.model_fields_set
    if "due_date" in sent:
        doc.due_date = payload.due_date
        db.add(
            Activity(
                loan_id=loan.id,
                actor_id=user.id,
                actor_label=user.role,
                kind="document.due_date_changed",
                summary=(
                    f"Due date for {doc.name} → "
                    f"{doc.due_date.isoformat() if doc.due_date else 'default'}"
                ),
                payload={
                    "doc_id": str(doc.id),
                    "due_date": doc.due_date.isoformat() if doc.due_date else None,
                },
            )
        )
    if "status" in sent and payload.status is not None:
        # Operator/agent flips a doc in/out of the AI's collection
        # plan (alembic 0023 added DocStatus.SKIPPED). We only
        # accept the REQUESTED ↔ SKIPPED toggle here — other
        # statuses (RECEIVED, VERIFIED, FLAGGED) are managed by
        # the upload + scan flow and shouldn't be set manually.
        if payload.status not in (DocStatus.REQUESTED, DocStatus.SKIPPED):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Only REQUESTED ↔ SKIPPED transitions are allowed here.",
            )
        old = doc.status
        doc.status = payload.status
        db.add(
            Activity(
                loan_id=loan.id,
                actor_id=user.id,
                actor_label=user.role,
                kind="document.status_changed",
                summary=f"{doc.name}: {old} → {doc.status}",
                payload={
                    "doc_id": str(doc.id),
                    "from": str(old),
                    "to": str(doc.status),
                    "reason": (
                        "skipped_by_operator"
                        if payload.status == DocStatus.SKIPPED
                        else "unskipped_by_operator"
                    ),
                },
            )
        )
    if "name" in sent and payload.name is not None:
        new_name = payload.name.strip()
        if not new_name:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "name cannot be empty")
        doc.name = new_name[:255]

    await db.flush()
    await db.refresh(doc)
    return DocumentRead.model_validate(doc)


@router.post("/{document_id}/route", response_model=DocumentRead)
async def route_document(
    document_id: UUID,
    payload: DocumentRouteRequest,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> DocumentRead:
    """Relink an orphan upload to a checklist slot.

    Used by the chat's `confirm_document_routing` CTA after the
    vision scan proposed a slot. If a REQUESTED row already exists
    on the same loan with the proposed `checklist_key`, the orphan's
    s3_key + scan results merge into that row and the orphan is
    deleted; otherwise we just rewrite this row's checklist_key /
    is_other and let it stand on its own.

    Idempotent — calling twice with the same key is a no-op the
    second time.
    """
    if user.role == Role.REGIONAL_MANAGER:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Regional managers cannot route documents")
    doc = await db.get(Document, document_id)
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    loan = await db.get(Loan, doc.loan_id)
    if loan is None or not await _can_access_loan(user, loan.id, db):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")

    target_key = (payload.checklist_key or "").strip() or None

    if target_key is None:
        # Mark explicitly as off-checklist. Vault still shows it.
        doc.is_other = True
        doc.checklist_key = None
        await db.flush()
        await db.refresh(doc)
        return DocumentRead.model_validate(doc)

    # Look for an existing REQUESTED row on this loan with that key.
    target = (
        await db.execute(
            select(Document).where(
                Document.loan_id == loan.id,
                Document.checklist_key == target_key,
                Document.id != doc.id,
                Document.status == DocStatus.REQUESTED,
            )
        )
    ).scalars().first()

    if target is not None:
        if (getattr(doc, "latest_file_version_number", 0) or 0) > 0:
            # Keep versioned binaries and payment citations on their stable
            # identity; the empty request is merely satisfied by this upload.
            target.status = DocStatus.SKIPPED
            doc.checklist_key = target_key
            doc.is_other = False
            if doc.status == DocStatus.PENDING:
                doc.status = DocStatus.RECEIVED
            await mark_loan_dirty(db, loan.id)
            await db.flush()
            return DocumentRead.model_validate(doc)
        # Merge: move the orphan's blob + scan onto the REQUESTED row,
        # then delete the orphan. Anchor scheduler fires from the
        # surviving (target) row to keep dedup correct.
        target.s3_key = doc.s3_key
        target.status = DocStatus.RECEIVED
        if target.received_on is None:
            target.received_on = date.today()
        target.scan_dirty = True
        target.ai_scan_status = "queued"
        if doc.ai_notes:
            target.ai_notes = doc.ai_notes
        if doc.ai_scan_confidence is not None:
            target.ai_scan_confidence = doc.ai_scan_confidence
        # Payment evidence points at the legacy Document row. Preserve the
        # exact uploaded object while routing by moving those references to the
        # surviving row before the old row is deleted. The transaction keeps
        # the FK updates, target mutation, activity, and delete atomic.
        await db.execute(
            update(ActualFundingConfirmation)
            .where(ActualFundingConfirmation.evidence_document_id == doc.id)
            .values(evidence_document_id=target.id)
        )
        await db.execute(
            update(BankDirectFeeReceipt)
            .where(BankDirectFeeReceipt.evidence_document_id == doc.id)
            .values(evidence_document_id=target.id)
        )
        db.add(
            Activity(
                loan_id=loan.id,
                actor_id=user.id,
                actor_label=user.role,
                kind="document.routed",
                summary=f"Routed: {doc.name} → {target.name}",
                payload={
                    "orphan_doc_id": str(doc.id),
                    "target_doc_id": str(target.id),
                    "checklist_key": target_key,
                },
            )
        )
        await db.delete(doc)
        await db.flush()
        try:
            from app.services.checklist_scheduler import fire_anchor_dependents
            await fire_anchor_dependents(
                db,
                loan=loan,
                anchor_event=f"doc_received:{target_key}",
            )
        except Exception:  # noqa: BLE001
            log.exception(
                "route_document: anchor scheduler failed loan=%s key=%s",
                loan.deal_id, target_key,
            )
        await mark_loan_dirty(db, loan.id)
        await db.refresh(target)
        return DocumentRead.model_validate(target)

    # No pre-existing REQUESTED row — relink in place.
    doc.checklist_key = target_key
    doc.is_other = False
    if doc.status == DocStatus.PENDING:
        doc.status = DocStatus.RECEIVED
    if doc.received_on is None:
        doc.received_on = date.today()
    db.add(
        Activity(
            loan_id=loan.id,
            actor_id=user.id,
            actor_label=user.role,
            kind="document.routed",
            summary=f"Routed: {doc.name} → {target_key}",
            payload={"doc_id": str(doc.id), "checklist_key": target_key},
        )
    )
    await db.flush()
    try:
        from app.services.checklist_scheduler import fire_anchor_dependents
        await fire_anchor_dependents(
            db,
            loan=loan,
            anchor_event=f"doc_received:{target_key}",
        )
    except Exception:  # noqa: BLE001
        log.exception(
            "route_document: anchor scheduler failed loan=%s key=%s",
            loan.deal_id, target_key,
        )
    await mark_loan_dirty(db, loan.id)
    await db.refresh(doc)
    return DocumentRead.model_validate(doc)


# ── Manual mark-complete (operator override) ──────────────────────────
#
# The scanner normally flips RECEIVED → VERIFIED after vision review.
# This endpoint lets operators (and the agent of record) short-circuit
# that flow when they've physically verified the doc out-of-band and
# want it off the open list. Same gate as the upload flow — BROKER /
# LOAN_EXEC / SUPER_ADMIN. Borrowers can never use this.


@router.post("/{document_id}/mark-verified", response_model=DocumentRead)
async def mark_document_verified(
    document_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> DocumentRead:
    """Operator force-mark a document as VERIFIED. Used by the right-
    click "Mark complete" affordance on the Documents + Conditions
    tabs when the operator has reviewed the file out-of-band (email,
    PDF inbox, etc.) and just wants it cleared off the open list."""
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC, Role.BROKER}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Operator role required")
    doc = await db.get(Document, document_id)
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    loan = await db.get(Loan, doc.loan_id)
    if loan is None or not await _can_access_loan(user, loan.id, db):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")

    old = doc.status
    if old == DocStatus.VERIFIED:
        # Idempotent — no-op return so the UI can fire this freely.
        return DocumentRead.model_validate(doc)

    if getattr(doc, "latest_file_version_status", None) == "rejected":
        raise HTTPException(422, "Upload a readable replacement before verifying this version")
    doc.status = DocStatus.VERIFIED
    if doc.received_on is None:
        doc.received_on = date.today()
    if doc.verified_at is None:
        doc.verified_at = datetime.now(UTC)
    doc.verified_by = user.id
    if getattr(doc, "current_file_version_id", None):
        version = await db.get(DocumentFileVersion, doc.current_file_version_id)
        if version is not None and version.status == "uploaded":
            version.analysis_status = "reviewed"
            version.analysis_snapshot = {**(version.analysis_snapshot or {}), **file_versions.scan_snapshot(doc), "review_source": "staff"}
            doc.latest_file_version_status = "current"
    db.add(
        Activity(
            loan_id=loan.id,
            actor_id=user.id,
            actor_label=user.role,
            kind="document.marked_verified",
            summary=f"{doc.name}: {old} → verified (operator override)",
            payload={
                "doc_id": str(doc.id),
                "from": str(old),
                "to": "verified",
                "reason": "operator_manual_override",
            },
        )
    )
    await mark_loan_dirty(db, loan.id)
    await db.flush()
    await db.refresh(doc)
    return DocumentRead.model_validate(doc)
