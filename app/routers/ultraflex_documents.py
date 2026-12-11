"""Write-only document intake for a newly submitted public UltraFlex file."""

from __future__ import annotations

import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import PurePath
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models.bucket import Bucket, BucketFile, BucketRequestedDocument, BucketUploadLink
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.schemas.quidity_submission import SafeValidationRoute

_UPLOAD_ONLY = "ultraflex_upload_only"
_UPLOAD_LINK_KEY = "ultraflex_document_upload_link_id"
_SOURCE = "UltraFlex application documents"
_LINK_DURATION = timedelta(hours=24)
_MAX_FILE_BYTES = 25 * 1024 * 1024
_MAX_FILES = 24
_NO_STORE = {"Cache-Control": "no-store"}
_DOCUMENTS = {
    "bank_statement": ("ultraflex_bank_statements", "Business bank statements", "bank_statement"),
    "drivers_license": ("ultraflex_drivers_license", "Owner driver's licenses", "identity"),
}
_DOCUMENT_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".heic": "image/heic",
    ".heif": "image/heif",
}

router = APIRouter(prefix="/reviews/{reference}/documents", route_class=SafeValidationRoute)
UploadToken = Annotated[str | None, Header(alias="X-Document-Upload-Token")]


class UploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Literal["bank_statement", "drivers_license"]
    file_name: str = Field(min_length=1, max_length=255)
    content_type: str = Field(default="", max_length=100)
    size_bytes: int = Field(gt=0, le=_MAX_FILE_BYTES)
    idempotency_key: UUID

    @model_validator(mode="after")
    def validate_document_type(self):
        if re.search(r"[/\\\x00-\x1f\x7f]", self.file_name):
            raise ValueError("Choose a file with a valid name.")
        expected = _DOCUMENT_CONTENT_TYPES.get(PurePath(self.file_name).suffix.lower())
        declared = self.content_type.lower()
        if declared == "image/jpg":
            declared = "image/jpeg"
        if not expected or declared not in {"", "application/octet-stream", expected}:
            raise ValueError("Choose a PDF, JPEG, PNG, TIFF, or HEIC file.")
        self.content_type = expected
        return self


class UploadStart(BaseModel):
    file_id: UUID
    upload_url: str
    required_headers: dict[str, str]
    already_uploaded: bool = False


class CompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: UUID


class UploadReceipt(BaseModel):
    file_id: UUID
    status: Literal["uploaded"] = "uploaded"


def provision(db: AsyncSession, intake: PublicUnderwritingIntake) -> None:
    """Set up the reserved link and document requests in the intake transaction."""
    link = BucketUploadLink(
        id=uuid4(),
        bucket_id=intake.bucket_id,
        token=secrets.token_urlsafe(32),
        recipient_name=intake.full_name,
        recipient_email=intake.email,
        expires_at=datetime.now(UTC) + _LINK_DURATION,
        status=_UPLOAD_ONLY,
        allow_notes=False,
        can_use_ai_chat=False,
        can_view_ai_tasks=False,
    )
    db.add(link)
    intake.intake_state = {**(intake.intake_state or {}), _UPLOAD_LINK_KEY: str(link.id)}
    for requirement_key, name, category in _DOCUMENTS.values():
        db.add(
            BucketRequestedDocument(
                bucket_id=intake.bucket_id,
                name=name,
                category=category,
                requirement_key=requirement_key,
                required=True,
                allow_multiple_files=True,
                is_custom=True,
            )
        )


def _token(reference: UUID, link: BucketUploadLink | None) -> str | None:
    if link is None or link.status != _UPLOAD_ONLY or link.expires_at is None:
        return None
    if link.expires_at.replace(tzinfo=link.expires_at.tzinfo or UTC) <= datetime.now(UTC):
        return None
    # The general room token is never issued to the applicant. Scope this
    # capability to write operations for this one application reference.
    return hmac.digest(link.token.encode(), f"ultraflex:document-upload:{reference}".encode(), "sha256").hex()


async def _reserved_link(
    db: AsyncSession, intake: PublicUnderwritingIntake, *, lock: bool = False
) -> BucketUploadLink | None:
    stored_id = (intake.intake_state or {}).get(_UPLOAD_LINK_KEY)
    if not isinstance(stored_id, str) or intake.archived_at is not None:
        return None
    try:
        link_id = UUID(stored_id)
    except ValueError:
        return None
    statement = (
        select(BucketUploadLink)
        .join(Bucket, Bucket.id == BucketUploadLink.bucket_id)
        .where(
            BucketUploadLink.id == link_id,
            BucketUploadLink.bucket_id == intake.bucket_id,
            BucketUploadLink.status == _UPLOAD_ONLY,
            Bucket.archived_at.is_(None),
        )
    )
    return await db.scalar(statement.with_for_update(of=BucketUploadLink) if lock else statement)


async def receipt_token(db: AsyncSession, intake: PublicUnderwritingIntake) -> str | None:
    return _token(intake.id, await _reserved_link(db, intake))


def _unavailable() -> HTTPException:
    return HTTPException(404, "Document uploads are unavailable for this application.", headers=_NO_STORE)


async def _upload_scope(
    db: AsyncSession, reference: UUID, provided_token: str | None
) -> tuple[PublicUnderwritingIntake, BucketUploadLink]:
    if provided_token is None or not re.fullmatch(r"[0-9a-f]{64}", provided_token):
        raise _unavailable()
    intake = await db.get(PublicUnderwritingIntake, reference)
    if intake is None:
        raise _unavailable()
    link = await _reserved_link(db, intake, lock=True)
    expected = _token(reference, link)
    if link is None or expected is None or not hmac.compare_digest(expected, provided_token):
        raise _unavailable()
    return intake, link


@router.post("/upload-init", response_model=UploadStart)
async def start_upload(
    reference: UUID,
    payload: UploadRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    upload_token: UploadToken = None,
) -> UploadStart:
    from app.routers.dealer_ai_intake import DealerFileUploadInit, _start_upload

    response.headers.update(_NO_STORE)
    intake, link = await _upload_scope(db, reference, upload_token)
    requirement_key = _DOCUMENTS[payload.kind][0]
    requested_id = await db.scalar(
        select(BucketRequestedDocument.id).where(
            BucketRequestedDocument.bucket_id == intake.bucket_id,
            BucketRequestedDocument.requirement_key == requirement_key,
            BucketRequestedDocument.closed_at.is_(None),
            BucketRequestedDocument.status != "not_applicable",
        )
    )
    if requested_id is None:
        raise _unavailable()
    existing = await db.scalar(
        select(BucketFile).where(
            BucketFile.bucket_id == intake.bucket_id,
            BucketFile.upload_idempotency_key == payload.idempotency_key,
        )
    )
    if existing is not None:
        if (
            existing.upload_link_id != link.id
            or existing.requested_document_id != requested_id
            or existing.file_name != payload.file_name
            or existing.content_type != payload.content_type
            or existing.size_bytes != payload.size_bytes
            or existing.deleted_at is not None
            or existing.status not in {"uploading", "uploaded"}
        ):
            raise HTTPException(409, "Choose the file again for a new upload.", headers=_NO_STORE)
        if existing.status == "uploaded":
            return UploadStart(file_id=existing.id, upload_url="", required_headers={}, already_uploaded=True)
    else:
        file_count = await db.scalar(
            select(func.count()).select_from(BucketFile).where(
                BucketFile.upload_link_id == link.id,
                BucketFile.status.in_(("uploading", "uploaded")),
                BucketFile.deleted_at.is_(None),
            )
        )
        if file_count >= _MAX_FILES:
            raise HTTPException(409, "This application has reached its upload limit.", headers=_NO_STORE)
    started = await _start_upload(
        db,
        intake,
        DealerFileUploadInit(
            requested_document_id=requested_id,
            idempotency_key=payload.idempotency_key,
            file_name=payload.file_name,
            content_type=payload.content_type,
            size_bytes=payload.size_bytes,
        ),
        request,
        actor_name=intake.full_name,
        actor_email=intake.email,
        source_kind="public_form",
        source_detail=_SOURCE,
        bind_size=True,
        upload_link=link,
    )
    return UploadStart(
        file_id=started.file_id,
        upload_url=started.upload_url,
        required_headers=started.required_headers,
        already_uploaded=started.already_uploaded,
    )


@router.post("/complete", response_model=UploadReceipt)
async def complete_upload(
    reference: UUID,
    payload: CompleteRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    upload_token: UploadToken = None,
) -> UploadReceipt:
    from app.routers.dealer_ai_intake import DealerUploadComplete, _complete_upload

    response.headers.update(_NO_STORE)
    intake, link = await _upload_scope(db, reference, upload_token)
    file = await db.scalar(
        select(BucketFile)
        .join(BucketRequestedDocument, BucketRequestedDocument.id == BucketFile.requested_document_id)
        .where(
            BucketFile.id == payload.file_id,
            BucketFile.bucket_id == intake.bucket_id,
            BucketFile.upload_link_id == link.id,
            BucketFile.source_kind == "public_form",
            BucketFile.source_detail == _SOURCE,
            BucketFile.deleted_at.is_(None),
            BucketRequestedDocument.bucket_id == intake.bucket_id,
            BucketRequestedDocument.requirement_key.in_([item[0] for item in _DOCUMENTS.values()]),
        )
    )
    if file is None:
        raise _unavailable()
    if file.status != "uploaded":
        await _complete_upload(
            db,
            intake,
            DealerUploadComplete(file_id=file.id),
            request,
            actor_name=intake.full_name,
            actor_email=intake.email,
            upload_link=link,
        )
    return UploadReceipt(file_id=payload.file_id)
