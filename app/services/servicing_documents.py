"""Resolve executed documents through the signing record and its file lineage."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import date
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.dealer_os.models import ContractDocument, ContractEnvelope, ContractEnvelopeDocument
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketDocumentSignature, BucketFile, BucketRequestedDocument
from app.models.coverage_closing import CoverageClosing
from app.models.form_signing import FormSigningSession
from app.models.production_package import ProductionPackage, ProductionPackageRevision
from app.models.servicing_contract import ServicingContract
from app.models.user import User
from app.services import application_profiles
from app.services.loan_dates import firm_today
from app.services.loan_servicing_payments import read_private_pdf
from app.services.payment_authorization import presign_private_s3_object
from app.services.provenance import PACKAGE_READINESS_SOURCE_PREFIX


def _eligible_files(profile: ApplicationProfile):
    return (
        BucketFile.bucket_id == profile.primary_bucket_id,
        BucketFile.status == "uploaded",
        BucketFile.deleted_at.is_(None),
        or_(
            func.lower(BucketFile.content_type) == "application/pdf",
            BucketFile.file_name.ilike("%.pdf"),
        ),
        or_(
            func.coalesce(BucketFile.source_kind, "") != "generated",
            ~func.coalesce(BucketFile.source_detail, "").startswith(
                PACKAGE_READINESS_SOURCE_PREFIX, autoescape=True
            ),
        ),
    )


async def contract_files(
    db: AsyncSession, loan, profile, search: str, offset: int, limit: int, sort: str = "newest"
) -> dict:
    stmt = select(BucketFile.id, BucketFile.file_name, BucketFile.created_at).where(
        *_eligible_files(profile),
        ~select(ServicingContract.id)
        .where(
            ServicingContract.facility_id == loan.id,
            ServicingContract.source_file_id == BucketFile.id,
        )
        .exists(),
    )
    if search.strip():
        stmt = stmt.where(
            func.lower(BucketFile.file_name).contains(search.strip().lower(), autoescape=True)
        )
    rows = (
        await db.execute(
            stmt.order_by(BucketFile.created_at.asc() if sort == "oldest" else BucketFile.created_at.desc(),
                          BucketFile.id.asc()).offset(offset).limit(limit + 1)
        )
    ).all()
    return {
        "as_of": firm_today(),
        "has_more": len(rows) > limit,
        "items": [{"id": r.id, "file_name": r.file_name, "created_at": r.created_at,
                   "preview_path": f"/application-profiles/{profile.id}/evidence/files/{r.id}/url"}
                  for r in rows[:limit]],
    }


async def file_contract(
    db: AsyncSession,
    loan,
    profile: ApplicationProfile,
    user: User,
    file_id: UUID,
    title: str,
    executed_on: date,
) -> dict:
    # The caller holds the facility lock. Replays cannot create a second filing or audit event.
    previous = await db.scalar(
        select(ServicingContract).where(
            ServicingContract.facility_id == loan.id, ServicingContract.source_file_id == file_id
        )
    )
    if previous:
        if previous.title != title or previous.executed_on != executed_on:
            raise HTTPException(
                409, "This PDF has already been filed with a different title or execution date"
            )
        return {"id": previous.id}
    if executed_on > firm_today():
        raise HTTPException(422, "The execution date cannot be in the future")
    file = await db.scalar(
        select(BucketFile)
        .where(BucketFile.id == file_id, *_eligible_files(profile))
        .with_for_update()
    )
    if file is None:
        raise HTTPException(404, "Choose an uploaded PDF from this business's bucket")
    data, digest, version = await asyncio.to_thread(
        read_private_pdf, file, version_id=file.s3_version_id, expected_hash=file.content_hash
    )
    record = ServicingContract(
        facility_id=loan.id,
        source_file_id=file.id,
        title=title,
        executed_on=executed_on,
        sha256=digest,
        source_version_id=version,
        document_bytes=data,
        filed_by_user_id=user.id,
    )
    db.add(record)
    await db.flush()
    await application_profiles.log_profile_action(
        db,
        profile,
        user,
        "servicing.contract_filed",
        f"Filed executed agreement {title}",
        target_type="servicing_contract",
        target_id=record.id,
        metadata={
            "loan_id": str(loan.id),
            "bucket_file_id": str(file.id),
            "executed_on": executed_on.isoformat(),
            "sha256": digest,
        },
    )
    return {"id": record.id}


async def filed_contract_pdf(db: AsyncSession, loan_id: UUID, contract_id: UUID) -> bytes:
    row = (
        await db.execute(
            select(ServicingContract.document_bytes, ServicingContract.sha256).where(
                ServicingContract.id == contract_id, ServicingContract.facility_id == loan_id
            )
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "Executed contract not found on this loan")
    if hashlib.sha256(row.document_bytes).hexdigest() != row.sha256:
        raise HTTPException(409, "This copy differs from its recorded agreement")
    return row.document_bytes


def _dealer_documents(dealer_id: UUID):
    doc, envelope = ContractDocument, ContractEnvelope
    return (
        select(
            doc.id,
            func.coalesce(ContractEnvelopeDocument.title_snapshot, doc.template_key).label("title"),
            doc.signed_at,
            doc.executed_s3_key.label("storage_key"),
        )
        .outerjoin(envelope, envelope.id == doc.envelope_id)
        .outerjoin(
            ContractEnvelopeDocument,
            and_(
                ContractEnvelopeDocument.contract_document_id == doc.id,
                ContractEnvelopeDocument.envelope_id == doc.envelope_id,
            ),
        )
        .where(
            doc.dealer_id == dealer_id,
            doc.status == "executed",
            doc.signed_at.is_not(None),
            doc.executed_s3_key.is_not(None),
            or_(
                doc.envelope_id.is_(None),
                and_(
                    envelope.dealer_id == dealer_id,
                    envelope.status == "executed",
                    envelope.voided_at.is_(None),
                ),
            ),
        )
    )


def _bundles(dealer_id: UUID):
    e = ContractEnvelope
    return select(
        e.id, e.title, e.completed_at.label("signed_at"), e.bundle_s3_key.label("storage_key")
    ).where(
        e.dealer_id == dealer_id,
        e.status == "executed",
        e.voided_at.is_(None),
        e.completed_at.is_not(None),
        e.bundle_s3_key.is_not(None),
    )


async def dealer_document_url(
    db: AsyncSession, profile: ApplicationProfile, kind: str, document_id: UUID
) -> dict:
    if not profile.dealer_id:
        raise HTTPException(404, "Executed document not found")
    if kind == "dealer-document":
        statement = _dealer_documents(profile.dealer_id).where(ContractDocument.id == document_id)
    elif kind == "dealer-package":
        statement = _bundles(profile.dealer_id).where(ContractEnvelope.id == document_id)
    else:
        raise HTTPException(404, "Executed document not found")
    row = (await db.execute(statement)).one_or_none()
    if row is None:
        raise HTTPException(404, "Executed document not found")
    url = await run_in_threadpool(
        presign_private_s3_object,
        row.storage_key,
        ttl_seconds=900,
        download_filename=f"{row.title}-executed.pdf",
    )
    if not url:
        raise HTTPException(503, "The executed document is temporarily unavailable")
    return {"url": url}


async def executed_documents(
    db: AsyncSession, loan: CoverageClosing, profile: ApplicationProfile
) -> list[dict]:
    def entry(doc_id, title, signed_at, path, scope="file"):
        return {
            "id": doc_id,
            "title": title,
            "signed_at": signed_at,
            "download_path": path,
            "scope": scope,
            "download_kind": "signed_url",
        }

    p, r = ProductionPackage, ProductionPackageRevision
    production = (
        select(p.id, p.term_sheet_id, r.id.label("revision_id"), r.document_title, p.executed_at)
        .join(r, and_(r.id == p.frozen_revision_id, r.package_id == p.id))
        .where(
            p.profile_id == profile.id,
            p.status == "executed",
            p.voided_at.is_(None),
            p.executed_at.is_not(None),
            p.executed_pdf_s3_key.is_not(None),
        )
    )
    # A final agreement that identifies a specific term sheet belongs only to that facility.
    sheets = [p.term_sheet_id.is_(None)]
    if loan.term_kind == "production_term_sheet":
        sheets.append(p.term_sheet_id == loan.term_sheet_id)
    elif loan.servicing_agreement_id:
        sheets.append(
            and_(
                p.term_sheet_id == loan.servicing_agreement_id,
                r.id == loan.servicing_agreement_package_revision_id,
                func.lower(p.executed_pdf_sha256) == loan.servicing_agreement_sha256,
            )
        )
    production = production.where(or_(*sheets))
    documents = [
        entry(
            row.id,
            row.document_title,
            row.executed_at,
            f"/production-packages/{row.id}/revisions/{row.revision_id}/document?phase=executed",
            "loan" if row.term_sheet_id else "file",
        )
        for row in (await db.execute(production)).all()
    ]
    if profile.dealer_id:
        for kind, stmt in (
            ("dealer-package", _bundles(profile.dealer_id)),
            ("dealer-document", _dealer_documents(profile.dealer_id)),
        ):
            for row in (await db.execute(stmt)).all():
                title = row.title.replace("_", " ").title() if "_" in row.title else row.title
                documents.append(
                    entry(
                        row.id,
                        title,
                        row.signed_at,
                        f"/servicing/loans/{loan.id}/contracts/{kind}/{row.id}",
                    )
                )

    if profile.primary_bucket_id:
        file, sig, form = BucketFile, BucketDocumentSignature, FormSigningSession
        stmt = (
            select(
                file.id,
                file.file_name,
                func.coalesce(form.executed_at, sig.signed_at).label("signed_at"),
            )
            .outerjoin(
                form,
                and_(
                    form.executed_file_id == file.id,
                    form.profile_id == profile.id,
                    form.status == "executed",
                    form.voided_at.is_(None),
                ),
            )
            .outerjoin(
                BucketRequestedDocument,
                and_(
                    BucketRequestedDocument.id == file.requested_document_id,
                    BucketRequestedDocument.bucket_id == profile.primary_bucket_id,
                ),
            )
            .outerjoin(
                sig,
                and_(
                    sig.result_file_id == file.id,
                    sig.requested_document_id == BucketRequestedDocument.id,
                ),
            )
            .where(
                file.bucket_id == profile.primary_bucket_id,
                file.status == "uploaded",
                file.deleted_at.is_(None),
                or_(form.executed_at.is_not(None), sig.signed_at.is_not(None)),
            )
        )
        for row in (await db.execute(stmt)).all():
            documents.append(
                entry(
                    row.id,
                    row.file_name,
                    row.signed_at,
                    f"/application-profiles/{profile.id}/evidence/files/{row.id}/url?download=true",
                )
            )
    filed = await db.execute(
        select(ServicingContract.id, ServicingContract.title, ServicingContract.executed_on).where(
            ServicingContract.facility_id == loan.id
        )
    )
    for record in filed.all():
        documents.append(
            {
                "id": record.id,
                "title": record.title,
                "signed_at": record.executed_on,
                "scope": "loan",
                "download_kind": "pdf",
                "download_path": f"/servicing/loans/{loan.id}/filed-contracts/{record.id}/document",
            }
        )
    return sorted(
        documents, key=lambda row: (row["signed_at"].isoformat(), str(row["id"])), reverse=True
    )
