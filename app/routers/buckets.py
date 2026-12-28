# FastAPI dependency injection intentionally uses callable defaults.
# ruff: noqa: B008

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import time
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import quote
from uuid import UUID, uuid4

import boto3
from botocore.config import Config
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload, with_loader_criteria
from sqlalchemy.orm.attributes import set_committed_value
from starlette.concurrency import run_in_threadpool

import app.services.spreadsheets as spreadsheets
from app.config import get_settings
from app.db import get_db
from app.dealer_os.models import DealerBusiness
from app.dealer_os.services import client_room
from app.dealer_os.services.bucket_ingest import auto_ingest_bucket_files_for_bucket
from app.deps import require_role
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import (
    PROTECTED_RETENTION_CLASSES,
    Bucket,
    BucketActivityLog,
    BucketAIActionItem,
    BucketAIMessage,
    BucketAIReview,
    BucketDocumentTemplate,
    BucketFile,
    BucketFileAnnotation,
    BucketNote,
    BucketPublicShare,
    BucketRequestedDocument,
    BucketShare,
    BucketUploadLink,
    BucketVendorAccess,
)
from app.models.client import Client
from app.models.loan import Loan
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.schemas.application_profile import UnlockedCopyRequestStateRead
from app.schemas.bucket import (
    BucketActivityPage,
    BucketActivityRead,
    BucketAIActionItemCreate,
    BucketAIActionItemPatch,
    BucketAIActionItemQueueRead,
    BucketAIActionItemRead,
    BucketAIChatMessageCreate,
    BucketAIChatResponse,
    BucketAIContextPatch,
    BucketAIMessageRead,
    BucketAIReviewCreate,
    BucketAIReviewRead,
    BucketAISummaryRead,
    BucketCreate,
    BucketDetail,
    BucketDocumentHistoryRead,
    BucketFileAnnotationCreate,
    BucketFileAnnotationRead,
    BucketFileRead,
    BucketFileRemovalBlocked,
    BucketFileReviewRead,
    BucketFileSelection,
    BucketFileSheetsRead,
    BucketFilesRemoveResult,
    BucketFileUploadInit,
    BucketFileUploadInitResponse,
    BucketFileUrl,
    BucketLinkedFileRead,
    BucketNoteCreate,
    BucketNoteRead,
    BucketPublicShareAccessRead,
    BucketPublicShareCreate,
    BucketPublicShareFileRead,
    BucketPublicShareRead,
    BucketRead,
    BucketRequestAccessRead,
    BucketRequestAccessRequest,
    BucketRequestBucketRead,
    BucketRequestedDocumentCreate,
    BucketRequestedDocumentRead,
    BucketRequestInfoRead,
    BucketRequestPasscodeChange,
    BucketRequestPasscodeChanged,
    BucketRequestUploadedFileRead,
    BucketShareAccessRead,
    BucketShareAccessRequest,
    BucketShareCreate,
    BucketSharedDownloadCreate,
    BucketSharedNoteCreate,
    BucketShareEmailRequest,
    BucketShareEmailResponse,
    BucketShareFileRead,
    BucketShareInfoRead,
    BucketSharePasscodeResetRead,
    BucketSharePatch,
    BucketShareRead,
    BucketTemplateRead,
    BucketUpdate,
    BucketUploadComplete,
    BucketUploadLinkCreate,
    BucketUploadLinkPasscodeResetRead,
    BucketUploadLinkRead,
    BucketVendorAccessCreate,
    BucketVendorAccessPatch,
    BucketVendorAccessRead,
    BucketVendorAccessReadResponse,
    BucketVendorBucketRead,
    BucketVendorRead,
    IntakeChatActionExecute,
    IntakeChatActionRead,
    IntakeChatActionResult,
)
from app.schemas.retention import LegalHoldChange, RetentionStatusRead
from app.services import (
    ai_suggestion_closure,
    bucket_archive,
    bucket_file_archive,
    bucket_requests,
    bucket_storage_integrity,
    capital_readiness,
    document_versions,
    file_events,
    intake_retention,
    internal_note_ai,
    locked_file_requests,
    provenance,
    retention_holds,
    secure_ssns,
    upload_validation,
)
from app.services import application_profiles as profiles
from app.services import clerk as clerk_service
from app.services.ai import engagement
from app.services.bucket_ai import (
    CHAT_TURN_ORDER,
    create_chat_reply,
    create_human_message,
    latest_review,
    share_visible_summary,
    upload_link_visible_summary,
    vendor_visible_summary,
    visible_action_items,
)
from app.services.bucket_requests import is_open_request
from app.services.intake_chat_actions import (
    actions_for_messages,
    author_actions_for_message,
    execute_room_action,
    load_action_for_room,
    template_for_action,
)
from app.services.merchant_processing import is_offer_document

router = APIRouter(prefix="/buckets", tags=["buckets"])
logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


def _public_url(path: str) -> str:
    settings = get_settings()
    base = (getattr(settings, "frontend_app_url", "") or "").rstrip("/")
    if settings.app_env.lower() == "production" and (
        not base or "localhost" in base or "127.0.0.1" in base or base.startswith("http://")
    ):
        base = "https://app.qualifiedcommercial.com"
    if not base:
        base = "https://app.qualifiedcommercial.com"
    return f"{base}{path}"


def _s3_client():
    cfg = get_settings()
    kwargs = {
        "region_name": cfg.aws_region,
        "config": Config(signature_version="s3v4"),
    }
    if cfg.aws_access_key_id and cfg.aws_secret_access_key:
        kwargs["aws_access_key_id"] = cfg.aws_access_key_id
        kwargs["aws_secret_access_key"] = cfg.aws_secret_access_key
    return boto3.client("s3", **kwargs)


def _bucket_storage_config() -> tuple[str, str, str]:
    cfg = get_settings()
    if not cfg.s3_bucket:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "S3 bucket is not configured")
    if not cfg.buckets_kms_key_id:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Buckets KMS key is not configured")
    prefix = cfg.buckets_s3_prefix.strip("/")
    return cfg.s3_bucket, prefix, cfg.buckets_kms_key_id


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" .")
    return cleaned[:180] or "upload.bin"


def _hash_passcode(passcode: str) -> str:
    salt = secrets.token_hex(16)
    iterations = 240_000
    digest = hashlib.pbkdf2_hmac("sha256", passcode.encode("utf-8"), salt.encode("utf-8"), iterations).hex()
    return f"pbkdf2_sha256${iterations}${salt}${digest}"


# Brute-force guard for share/upload passcodes. Generated passcodes are only
# 6 digits (900k space) and there is no edge rate limiting, so without this a
# leaked token URL could be cracked by enumerating passcodes. Single-instance
# in-memory counter (same assumption as the public.py throttle), keyed on the
# per-share/link passcode hash so the lock follows the target, not the caller IP.
_PASSCODE_ATTEMPTS: dict[str, tuple[int, float]] = {}
_PASSCODE_MAX_ATTEMPTS = 10
_PASSCODE_LOCKOUT_SECONDS = 900.0


def _passcode_locked(key: str) -> bool:
    entry = _PASSCODE_ATTEMPTS.get(key)
    if not entry:
        return False
    attempts, locked_until = entry
    if attempts < _PASSCODE_MAX_ATTEMPTS:
        return False
    if time.monotonic() >= locked_until:
        _PASSCODE_ATTEMPTS.pop(key, None)  # window elapsed — allow a fresh burst
        return False
    return True


def _verify_passcode(
    passcode: str,
    passcode_hash: str | None,
    *,
    attempt_scope: str | None = None,
) -> bool:
    if not passcode_hash:
        return False
    # Deny (and skip the expensive PBKDF2) while the target is locked out.
    attempt_key = f"{passcode_hash}:{attempt_scope}" if attempt_scope else passcode_hash
    if _passcode_locked(attempt_key):
        return False
    try:
        scheme, raw_iterations, salt, expected = passcode_hash.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iterations = int(raw_iterations)
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", passcode.encode("utf-8"), salt.encode("utf-8"), iterations).hex()
    if hmac.compare_digest(digest, expected):
        _PASSCODE_ATTEMPTS.pop(attempt_key, None)  # success resets the counter
        return True
    attempts = _PASSCODE_ATTEMPTS.get(attempt_key, (0, 0.0))[0] + 1
    _PASSCODE_ATTEMPTS[attempt_key] = (attempts, time.monotonic() + _PASSCODE_LOCKOUT_SECONDS)
    return False


def _generate_passcode() -> str:
    """Canonical six-digit room/share PIN generator."""
    return client_room._generate_passcode()


def _require_upload_passcode(link: BucketUploadLink) -> None:
    if not link.passcode_hash:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This upload invite must be regenerated with an access code")


def _stale_requested_document_error(message: str) -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT,
        detail={"code": "stale_requested_document", "message": message},
    )


def _is_active(status_value: str, expires_at: datetime | None) -> bool:
    if status_value != "active":
        return False
    if expires_at and expires_at.replace(tzinfo=expires_at.tzinfo or UTC) <= _now():
        return False
    return True


def _client_ip(request: Request | None) -> str | None:
    # The first X-Forwarded-For entry is the client's to write, which made the
    # per-address PIN lockout the attacker's to reset. request_context reads
    # the last entry — the one Caddy appended.
    from app.request_context import client_ip

    return client_ip(request)


def _user_agent(request: Request | None) -> str | None:
    if request is None:
        return None
    value = request.headers.get("user-agent")
    return value[:500] if value else None


async def _log(
    db: AsyncSession,
    bucket_id: UUID,
    action: str,
    *,
    request: Request | None = None,
    user: User | None = None,
    actor_user_id: UUID | None = None,
    actor_name: str | None = None,
    actor_email: str | None = None,
    actor_role: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    detail: str | None = None,
) -> None:
    if user is not None:
        actor_user_id = user.id
        actor_name = actor_name if actor_name is not None else user.name
        actor_email = actor_email if actor_email is not None else user.email
        actor_role = actor_role if actor_role is not None else user.role
    db.add(
        BucketActivityLog(
            id=uuid4(),
            bucket_id=bucket_id,
            actor_user_id=actor_user_id,
            actor_name=actor_name,
            actor_email=actor_email,
            actor_role=actor_role,
            action=action,
            target_type=target_type,
            target_id=target_id,
            detail=detail,
            ip_address=_client_ip(request),
            user_agent=_user_agent(request),
            created_at=_now(),
        )
    )


async def _load_bucket_or_404(
    db: AsyncSession,
    bucket_id: UUID,
    *,
    include_archived: bool = False,
) -> Bucket:
    filters = [Bucket.id == bucket_id]
    if not include_archived:
        filters.append(Bucket.archived_at.is_(None))
    bucket = (
        await db.execute(
            select(Bucket)
            .where(*filters)
            .options(
                selectinload(Bucket.requested_documents),
                selectinload(Bucket.files),
                selectinload(Bucket.upload_links),
                selectinload(Bucket.shares).selectinload(BucketShare.files),
                selectinload(Bucket.vendor_access).selectinload(BucketVendorAccess.vendor),
                selectinload(Bucket.vendor_access).selectinload(BucketVendorAccess.files),
                selectinload(Bucket.public_shares).selectinload(BucketPublicShare.files),
                selectinload(Bucket.notes),
                with_loader_criteria(BucketFile, BucketFile.deleted_at.is_(None), include_aliases=True),
            )
        )
    ).scalar_one_or_none()
    if bucket is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Bucket not found")
    return bucket


async def _load_bucket_detail_or_404(
    db: AsyncSession,
    bucket_id: UUID,
    *,
    include_archived: bool = False,
) -> Bucket:
    bucket = await _load_bucket_or_404(
        db,
        bucket_id,
        include_archived=include_archived,
    )
    activity = (
        await db.execute(
            select(BucketActivityLog)
            .where(BucketActivityLog.bucket_id == bucket_id)
            .order_by(BucketActivityLog.created_at.desc())
            .limit(12)
        )
    ).scalars().all()
    set_committed_value(bucket, "activity", activity)
    return bucket


async def _load_upload_link_or_404(db: AsyncSession, token: str) -> BucketUploadLink:
    link = (
        await db.execute(
            select(BucketUploadLink)
            .where(BucketUploadLink.token == token)
            .options(
                selectinload(BucketUploadLink.bucket).selectinload(Bucket.requested_documents),
                selectinload(BucketUploadLink.bucket).selectinload(Bucket.files),
                with_loader_criteria(BucketFile, BucketFile.deleted_at.is_(None), include_aliases=True),
            )
        )
    ).scalar_one_or_none()
    if (
        link is None
        or link.bucket.archived_at is not None
        or not _is_active(link.status, link.expires_at)
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Upload link not found or inactive")
    if link.completed_at and not link.allow_multiple_sessions:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This upload link has already been completed")
    if (getattr(link.bucket, "ai_context", None) or {}).get("experience_mode") == "blueprint":
        from app.services.blueprint_verification import require_sms

        intake = (await db.execute(select(PublicUnderwritingIntake).where(
            PublicUnderwritingIntake.bucket_upload_link_id == link.id,
            PublicUnderwritingIntake.archived_at.is_(None),
        ).limit(1))).scalar_one_or_none()
        require_sms(intake)
    return link


async def _load_share_or_404(db: AsyncSession, token: str) -> BucketShare:
    share = (
        await db.execute(
            select(BucketShare)
            .where(BucketShare.token == token)
            .options(
                selectinload(
                    BucketShare.files.and_(_selected_access_file_clause())
                ),
                selectinload(BucketShare.bucket).selectinload(Bucket.notes),
            )
        )
    ).scalar_one_or_none()
    bucket = getattr(share, "bucket", None) if share is not None else None
    if (
        share is None
        or (bucket is not None and bucket.archived_at is not None)
        or not _is_active(share.status, share.expires_at)
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Share link not found or inactive")
    if _file_delivery_only(share):
        from app.services.coverage_plan_packages import delivery_share_available

        if not await delivery_share_available(db, share):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Share link not found or inactive")
    return share


async def _load_vendor_access_or_404(db: AsyncSession, bucket_id: UUID, user: User) -> BucketVendorAccess:
    access = (
        await db.execute(
            select(BucketVendorAccess)
            .where(
                BucketVendorAccess.bucket_id == bucket_id,
                BucketVendorAccess.vendor_user_id == user.id,
            )
            .options(
                selectinload(BucketVendorAccess.vendor),
                selectinload(
                    BucketVendorAccess.files.and_(_selected_access_file_clause())
                ),
                selectinload(BucketVendorAccess.bucket).selectinload(Bucket.notes),
                selectinload(BucketVendorAccess.bucket).selectinload(
                    Bucket.files.and_(_active_access_file_clause())
                ),
                selectinload(BucketVendorAccess.bucket).selectinload(Bucket.requested_documents),
            )
        )
    ).scalar_one_or_none()
    if access is None or access.bucket.archived_at is not None or not _is_active(access.status, access.expires_at):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Vendor bucket access not found or inactive")
    return access


async def _load_public_share_or_404(db: AsyncSession, token: str) -> BucketPublicShare:
    share = (
        await db.execute(
            select(BucketPublicShare)
            .where(BucketPublicShare.token == token)
            .options(
                selectinload(
                    BucketPublicShare.files.and_(_selected_access_file_clause())
                ),
                selectinload(BucketPublicShare.bucket),
            )
        )
    ).scalar_one_or_none()
    bucket = getattr(share, "bucket", None) if share is not None else None
    if (
        share is None
        or (bucket is not None and bucket.archived_at is not None)
        or not _is_active(share.status, share.expires_at)
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Share link not found or inactive")
    return share


async def _verify_files_before_restore(files: list[BucketFile]) -> None:
    """Map storage-integrity failures to stable, actionable API responses."""

    try:
        await bucket_storage_integrity.verify_bucket_file_objects(files)
    except bucket_storage_integrity.RetainedObjectMissingError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "retained_file_missing",
                "message": (
                    "Restore is blocked because retained file bytes are missing. "
                    "Keep this record archived and contact support or upload a replacement."
                ),
                "files": [
                    {"id": str(ref.file_id), "name": ref.file_name}
                    for ref in exc.objects
                ],
            },
        ) from exc
    except bucket_storage_integrity.RetainedObjectVerificationError as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": "retained_file_storage_unavailable",
                "message": (
                    "Restore is paused because retained file storage could not be "
                    "verified. No archive state changed; try again shortly."
                ),
            },
        ) from exc


# Content types the browser may safely render inline. Anything else (notably
# text/html, image/svg+xml, xml, javascript) can execute script in the S3
# origin when previewed inline, so it is neutralized to a download.
_INLINE_SAFE_CONTENT_TYPES = frozenset(
    {
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/gif",
        "image/webp",
        "text/plain",
        "text/csv",
    }
)


def _sanitize_upload_content_type(content_type: str | None) -> str:
    """Coerce an attacker-controlled upload content-type to a safe stored type.
    Executable/markup types (html, svg, xml, js) become application/octet-stream
    so the object can never be served as active content — the root fix for
    stored-XSS via uploaded files."""
    ct = (content_type or "").split(";")[0].strip().lower()
    if not ct:
        return "application/octet-stream"
    if any(token in ct for token in ("html", "svg", "xml", "javascript", "script", "xhtml")):
        return "application/octet-stream"
    return ct


def _upload_url(
    s3_key: str, content_type: str, *, size_bytes: int | None = None
) -> tuple[str, dict[str, str]]:
    bucket, _, kms_key_id = _bucket_storage_config()
    content_type = _sanitize_upload_content_type(content_type)
    headers = {
        "Content-Type": content_type,
        "x-amz-server-side-encryption": "aws:kms",
        "x-amz-server-side-encryption-aws-kms-key-id": kms_key_id,
    }
    params = {
        "Bucket": bucket,
        "Key": s3_key,
        "ContentType": content_type,
        "ServerSideEncryption": "aws:kms",
        "SSEKMSKeyId": kms_key_id,
    }
    if size_bytes is not None:
        # Browsers supply Content-Length automatically for the File body.
        params["ContentLength"] = size_bytes
    url = _s3_client().generate_presigned_url("put_object", Params=params, ExpiresIn=900)
    return url, headers


def _download_url(
    s3_key: str,
    *,
    file_name: str,
    disposition: str = "inline",
    ttl: int = 900,
    content_type: str | None = None,
    version_id: str | None = None,
    force_content_type: bool = False,
) -> str:
    bucket, _, _ = _bucket_storage_config()
    params: dict[str, str] = {"Bucket": bucket, "Key": s3_key}
    if version_id:
        params["VersionId"] = version_id
    # Defense-in-depth for historical objects: only let known-safe types render
    # inline; force anything else to download so it cannot execute in the browser.
    if disposition == "inline" and content_type is not None:
        safe_type = _sanitize_upload_content_type(content_type)
        if safe_type not in _INLINE_SAFE_CONTENT_TYPES:
            disposition = "attachment"
            params["ResponseContentType"] = "application/octet-stream"
        elif force_content_type:
            params["ResponseContentType"] = safe_type
            params["ResponseCacheControl"] = "private, no-store"
    # Storage keys contain UUIDs and sanitized names. Tell the browser to save
    # the client's original name instead, including spaces and Unicode. Strip
    # paths and header controls without rewriting ordinary filename characters.
    name = file_name.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in name if ord(char) >= 32 and not 127 <= ord(char) <= 159)
    name = name or "document"
    fallback = name.encode("ascii", "ignore").decode("ascii") or "document"
    fallback = fallback.replace("\\", "\\\\").replace('"', '\\"')
    params["ResponseContentDisposition"] = (
        f'{disposition}; filename="{fallback}"; filename*=UTF-8\'\'{quote(name, safe="")}'
    )
    return _s3_client().generate_presigned_url("get_object", Params=params, ExpiresIn=ttl)


def _delete_s3_object(s3_key: str) -> str:
    bucket, _, _ = _bucket_storage_config()
    try:
        _s3_client().delete_object(Bucket=bucket, Key=s3_key)
    except Exception:  # noqa: BLE001
        logger.exception("bucket file S3 delete failed key=%s", s3_key)
        return "delete_failed"
    return "deleted"


async def _recalculate_requested_document_status(db: AsyncSession, requested_document_id: UUID | None) -> None:
    if requested_document_id is None:
        return
    req = await db.get(BucketRequestedDocument, requested_document_id)
    if req is None:
        return
    active_uploaded = (
        await db.execute(
            select(func.count())
            .select_from(BucketFile)
            .where(
                BucketFile.requested_document_id == requested_document_id,
                BucketFile.status == "uploaded",
                BucketFile.deleted_at.is_(None),
            )
        )
    ).scalar_one()
    req.status = "uploaded" if active_uploaded else "requested"


async def _file_annotations(db: AsyncSession, bucket_id: UUID, file_id: UUID) -> list[BucketFileAnnotation]:
    return (
        await db.execute(
            select(BucketFileAnnotation)
            .where(BucketFileAnnotation.bucket_id == bucket_id, BucketFileAnnotation.file_id == file_id)
            .order_by(BucketFileAnnotation.created_at.asc())
        )
    ).scalars().all()


def _active_access_file(file: BucketFile) -> bool:
    return file.status == "uploaded" and file.deleted_at is None


def _active_access_file_clause():
    return and_(BucketFile.status == "uploaded", BucketFile.deleted_at.is_(None))


def _selected_access_file_clause():
    return or_(
        _active_access_file_clause(),
        and_(
            BucketFile.source_kind == "generated",
            BucketFile.source_detail.startswith(
                provenance.PACKAGE_READINESS_SOURCE_PREFIX,
                autoescape=True,
            ),
            BucketFile.status == "superseded",
            BucketFile.deleted_at.is_not(None),
            BucketFile.delete_storage_status == "retained_superseded",
        ),
    )


def _selected_access_file(file: BucketFile) -> bool:
    """Keep an explicitly shared package snapshot usable after supersession.

    Package regeneration hides the former BucketFile row while intentionally
    retaining the immutable artifact bytes. An explicit share/vendor file
    selection is a delivery snapshot, so that one retained row remains visible
    to its recipient. A manual deletion uses ``retained_package_artifact`` and
    must stay hidden. ``all_active`` vendor access never calls this helper for
    superseded rows.
    """

    return _active_access_file(file) or (
        provenance.is_internal_package_output(file)
        and file.status == "superseded"
        and file.deleted_at is not None
        and file.delete_storage_status == "retained_superseded"
    )


def _file_belongs_to_share(share: BucketShare, file_id: UUID) -> BucketFile | None:
    for file in share.files:
        if file.id == file_id and _selected_access_file(file):
            return file
    return None


def _file_belongs_to_public_share(share: BucketPublicShare, file_id: UUID) -> BucketFile | None:
    for file in share.files:
        if file.id == file_id and _selected_access_file(file):
            return file
    return None


def _vendor_access_files(access: BucketVendorAccess) -> list[BucketFile]:
    if access.file_scope == "all_active":
        return [file for file in access.bucket.files if _active_access_file(file)]
    return [file for file in access.files if _selected_access_file(file)]


def _file_belongs_to_vendor_access(access: BucketVendorAccess, file_id: UUID) -> BucketFile | None:
    for file in _vendor_access_files(access):
        if file.id == file_id:
            return file
    return None


def _review_response(file: BucketFile, annotations: list[BucketFileAnnotation], *, preview: bool = True) -> BucketFileReviewRead:
    return BucketFileReviewRead(
        file=BucketFileRead.model_validate(file),
        preview_url=_download_url(
            file.s3_key,
            file_name=file.file_name,
            disposition="inline",
            content_type=file.content_type,
            version_id=getattr(file, "s3_version_id", None),
        ) if preview else None,
        annotations=[BucketFileAnnotationRead.model_validate(annotation) for annotation in annotations],
    )


# Spreadsheets larger than this are not parsed for preview; the file stays
# downloadable and the AI path has its own bound.
MAX_SHEET_PREVIEW_BYTES = 10 * 1024 * 1024


def _sheet_preview_payload(file: BucketFile) -> dict | None:
    """Rows of a spreadsheet for the review screen, or None for other files.

    Synchronous on purpose (boto3 + openpyxl/xlrd); callers run it in a
    thread. Reads the stored object, never the browser-declared type: .xlsx
    is often stored as application/octet-stream.
    """

    if not spreadsheets.is_spreadsheet_name(file.file_name, file.content_type):
        return None
    if file.size_bytes and file.size_bytes > MAX_SHEET_PREVIEW_BYTES:
        return {
            "error_code": "too_large",
            "error_message": "This spreadsheet is too large to preview here. Download it to open it.",
        }
    bucket, _, _ = _bucket_storage_config()
    params: dict[str, str] = {"Bucket": bucket, "Key": file.s3_key}
    version_id = getattr(file, "s3_version_id", None)
    if version_id:
        params["VersionId"] = version_id
    try:
        raw = _s3_client().get_object(**params)["Body"].read(MAX_SHEET_PREVIEW_BYTES + 1)
    except Exception as exc:  # noqa: BLE001 - storage trouble is reported, not raised
        logger.warning("sheet preview: could not read file=%s: %s", file.id, exc)
        return {"error_code": "unavailable", "error_message": "The file could not be read from storage right now."}
    if len(raw) > MAX_SHEET_PREVIEW_BYTES:
        return {
            "error_code": "too_large",
            "error_message": "This spreadsheet is too large to preview here. Download it to open it.",
        }
    try:
        workbook = spreadsheets.read_workbook(
            raw,
            limits=spreadsheets.PREVIEW_LIMITS,
            declared_content_type=file.content_type or "",
            file_name=file.file_name,
        )
    except spreadsheets.SpreadsheetError as exc:
        return {"error_code": exc.code, "error_message": exc.message}
    except Exception as exc:  # noqa: BLE001
        logger.warning("sheet preview: parse failed file=%s: %s", file.id, exc)
        return {"error_code": "parse_failed", "error_message": "The spreadsheet could not be parsed."}
    return spreadsheets.preview_payload(workbook)


async def _review_with_sheets(
    file: BucketFile, annotations: list[BucketFileAnnotation], *, preview: bool = True
) -> BucketFileReviewRead:
    """The review response, plus parsed sheets when the file is a spreadsheet."""

    response = _review_response(file, annotations, preview=preview)
    if preview:
        payload = await run_in_threadpool(_sheet_preview_payload, file)
        if payload is not None:
            response.sheets = BucketFileSheetsRead.model_validate(payload)
    return response


def _share_read(share: BucketShare, *, passcode: str | None = None) -> BucketShareRead:
    data = BucketShareRead.model_validate(share)
    data.files = [file for file in data.files if file.status == "uploaded" and file.deleted_at is None]
    data.share_url = _public_url(f"/buckets/share/{share.token}")
    data.passcode = passcode
    return data


def _file_delivery_only(share) -> bool:
    return getattr(share, "file_delivery_only", False) is True


def _share_bucket_read(share) -> BucketRead:
    if not _file_delivery_only(share):
        return BucketRead.model_validate(share.bucket)
    # A PDF delivery grants no access to the surrounding room's description,
    # client identity, lifecycle/retention flags or document catalog.
    bucket = share.bucket
    return BucketRead(id=bucket.id, name="Coverage Plan package", bucket_type=None,
        client_name=None, purpose="Saved Coverage Plan illustration", description=None,
        status="shared", created_by_id=None, created_at=bucket.created_at,
        updated_at=bucket.updated_at, archived_at=None)


def _share_delivery_read(share) -> BucketShareRead:
    data = _share_read(share)
    if _file_delivery_only(share):
        data.files = []  # the separate delivery file list excludes storage keys
        for field in ("can_add_notes", "can_upload", "can_see_internal_notes", "can_use_ai_chat",
                      "can_view_ai_summary", "can_view_ai_tasks", "can_propose_tasks"):
            setattr(data, field, False)
    return data


def _delivery_file_read(file) -> BucketShareFileRead:
    # Explicit projection: future room/evidence metadata is not client delivery
    # metadata. The empty key also keeps the legacy review DTO safe.
    return BucketShareFileRead(id=file.id, bucket_id=file.bucket_id,
        requested_document_id=None, file_name=file.file_name, s3_key="",
        content_type=file.content_type, size_bytes=file.size_bytes,
        uploaded_by_name=None, uploaded_by_email=None, status="uploaded",
        created_at=file.created_at, updated_at=file.created_at)


def _public_share_read(share: BucketPublicShare) -> BucketPublicShareRead:
    data = BucketPublicShareRead.model_validate(share)
    data.files = [file for file in data.files if file.status == "uploaded" and file.deleted_at is None]
    data.share_url = _public_url(f"/buckets/public-share/{share.token}")
    return data


async def _load_share_for_admin_read(db: AsyncSession, share_id: UUID) -> BucketShare:
    share = (
        await db.execute(
            select(BucketShare)
            .where(BucketShare.id == share_id)
            .options(selectinload(BucketShare.files))
        )
    ).scalar_one()
    return share


async def _load_public_share_for_admin_read(db: AsyncSession, share_id: UUID) -> BucketPublicShare:
    share = (
        await db.execute(
            select(BucketPublicShare)
            .where(BucketPublicShare.id == share_id)
            .options(selectinload(BucketPublicShare.files))
        )
    ).scalar_one()
    return share


def _upload_link_read(link: BucketUploadLink, *, passcode: str | None = None) -> BucketUploadLinkRead:
    data = BucketUploadLinkRead.model_validate(link)
    data.upload_url = _public_url(f"/buckets/request/{link.token}")
    # A freshly minted code is passed in. Otherwise read the stored one back
    # when it is recoverable: without this the panel told staff to regenerate —
    # which changes the client's PIN — when all they wanted was to copy an
    # invite they had already sent. Links minted before the recoverable copy
    # existed still read as secured, which is honest, because for those the
    # code really is gone.
    #
    # Safe to expose here: `upload_links` appears only on BucketDetail, which
    # is produced only by _bucket_detail_read on /admin routes gated by
    # require_role(SUPER_ADMIN) — the same audience already shown this PIN on
    # the AI-intake screen and the file room.
    data.passcode = passcode or client_room.read_passcode(link)
    return data


def _vendor_access_read(access: BucketVendorAccess) -> BucketVendorAccessRead:
    data = BucketVendorAccessRead.model_validate(access)
    data.vendor_name = access.vendor.name if access.vendor else None
    data.vendor_email = access.vendor.email if access.vendor else None
    data.files = [BucketFileRead.model_validate(file) for file in _vendor_access_files(access)]
    return data


def _newest_unique_active_files(files: list[BucketFile]) -> list[BucketFile]:
    newest_active = sorted(
        (file for file in files if file.deleted_at is None),
        key=lambda file: (file.created_at, str(file.id)),
        reverse=True,
    )
    seen_hashes: set[str] = set()
    deduplicated: list[BucketFile] = []
    for file in newest_active:
        content_hash = (file.content_hash or "").strip().casefold()
        if content_hash and content_hash in seen_hashes:
            continue
        if content_hash:
            seen_hashes.add(content_hash)
        deduplicated.append(file)
    return deduplicated


def _bucket_detail_read(bucket: Bucket) -> BucketDetail:
    data = BucketDetail.model_validate(bucket)
    deduplicated = _newest_unique_active_files(bucket.files)
    data.files = [BucketFileRead.model_validate(file) for file in deduplicated]
    data.upload_links = [
        _upload_link_read(link)
        for link in bucket.upload_links
        if link.status == "active" and (link.expires_at is None or link.expires_at > _now())
    ]
    data.shares = [_share_read(share) for share in bucket.shares]
    data.vendor_access = [_vendor_access_read(access) for access in bucket.vendor_access]
    data.public_shares = [_public_share_read(share) for share in bucket.public_shares]
    return data


async def _attach_bucket_file_links(db: AsyncSession, buckets: list[Bucket]) -> bool:
    """Project every business-file identity linked to these storage buckets."""
    bucket_ids = [bucket.id for bucket in buckets]
    if not bucket_ids:
        return False
    links: dict[UUID, list[BucketLinkedFileRead]] = {bucket_id: [] for bucket_id in bucket_ids}
    seen: dict[UUID, set[tuple[str, UUID]]] = {bucket_id: set() for bucket_id in bucket_ids}
    linked_names: dict[UUID, list[tuple[int, datetime, str]]] = {
        bucket_id: [] for bucket_id in bucket_ids
    }

    def add(bucket_id: UUID, item: BucketLinkedFileRead) -> None:
        key = (item.surface, item.id)
        if bucket_id not in links or key in seen[bucket_id]:
            return
        seen[bucket_id].add(key)
        links[bucket_id].append(item)

    def suggest_name(
        bucket_id: UUID,
        value: str | None,
        *,
        priority: int,
        updated_at: datetime,
    ) -> None:
        label = (value or "").strip()[:180]
        if label and bucket_id in linked_names:
            linked_names[bucket_id].append((priority, updated_at, label))

    dealers = (
        (
            await db.execute(
                select(DealerBusiness)
                .where(DealerBusiness.bucket_id.in_(bucket_ids))
                .order_by(DealerBusiness.updated_at.desc())
            )
        )
        .scalars()
        .all()
    )
    for dealer in dealers:
        if dealer.bucket_id is None:
            continue
        suggest_name(
            dealer.bucket_id,
            dealer.name or dealer.legal_name,
            priority=10,
            updated_at=dealer.updated_at,
        )
        add(
            dealer.bucket_id,
            BucketLinkedFileRead(
                id=dealer.id,
                kind="Field Desk file",
                label=dealer.name or dealer.legal_name or "Application",
                reference=dealer.case_ref,
                email=dealer.email,
                phone=dealer.phone,
                route=f"/applications/{dealer.id}",
                surface="field_desk",
            ),
        )

    profiles = (
        (
            await db.execute(
                select(ApplicationProfile).where(
                    ApplicationProfile.primary_bucket_id.in_(bucket_ids)
                )
            )
        )
        .scalars()
        .all()
    )
    loan_ids = {profile.loan_id for profile in profiles if profile.loan_id}
    loans = (
        {
            row.id: row
            for row in (await db.execute(select(Loan).where(Loan.id.in_(loan_ids)))).scalars().all()
        }
        if loan_ids
        else {}
    )
    client_ids = {profile.client_id for profile in profiles if profile.client_id}
    client_ids.update(loan.client_id for loan in loans.values() if loan.client_id)
    clients = (
        {
            row.id: row
            for row in (await db.execute(select(Client).where(Client.id.in_(client_ids))))
            .scalars()
            .all()
        }
        if client_ids
        else {}
    )
    for profile in profiles:
        bucket_id = profile.primary_bucket_id
        if bucket_id is None or profile.dealer_id is not None:
            continue
        loan = loans.get(profile.loan_id) if profile.loan_id else None
        client_id = profile.client_id or (loan.client_id if loan else None)
        client = clients.get(client_id) if client_id else None
        suggest_name(
            bucket_id,
            client.name if client else None,
            priority=20,
            updated_at=profile.updated_at,
        )
        if profile.loan_id is not None:
            add(
                bucket_id,
                BucketLinkedFileRead(
                    id=profile.loan_id,
                    kind="Funding loan",
                    label=(client.name if client else None)
                    or (loan.address if loan else None)
                    or "Funding loan",
                    reference=loan.deal_id if loan else None,
                    email=client.email if client else None,
                    phone=client.phone if client else None,
                    route=f"/loans/{profile.loan_id}",
                    surface="funding",
                ),
            )
        elif profile.deal_id is not None:
            add(
                bucket_id,
                BucketLinkedFileRead(
                    id=profile.deal_id,
                    kind="Funding deal",
                    label=client.name if client else "Funding deal",
                    reference=str(profile.deal_id)[:8],
                    email=client.email if client else None,
                    phone=client.phone if client else None,
                    route=f"/deals/{profile.deal_id}",
                    surface="funding",
                ),
            )

    intakes = (
        (
            await db.execute(
                select(PublicUnderwritingIntake)
                .where(PublicUnderwritingIntake.bucket_id.in_(bucket_ids))
                .order_by(PublicUnderwritingIntake.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    for intake in intakes:
        suggest_name(
            intake.bucket_id,
            intake.business_name or intake.full_name,
            priority=30,
            updated_at=intake.updated_at,
        )
        add(
            intake.bucket_id,
            BucketLinkedFileRead(
                id=intake.id,
                kind="File",
                label=intake.business_name or intake.full_name,
                reference=str(intake.id)[:8],
                email=intake.email,
                phone=intake.phone,
                route=f"/admin/ai-underwriter-leads?lead={intake.id}",
                surface="funding",
            ),
        )

    changed_buckets: list[Bucket] = []
    for bucket in buckets:
        candidates = linked_names.get(bucket.id, [])
        expected = max(candidates, default=None, key=lambda row: (row[0], row[1]))
        linked_name = expected[2] if expected else None
        bucket.linked_name = linked_name
        if (
            bucket.name_sync_mode == "linked"
            and linked_name
            and (bucket.name != linked_name or bucket.client_name != linked_name)
        ):
            bucket.name = linked_name
            bucket.client_name = linked_name
            changed_buckets.append(bucket)
        bucket.linked_files = links[bucket.id]
    if changed_buckets:
        await db.flush()
        # TimestampMixin uses a database-side ON UPDATE expression. SQLAlchemy
        # expires that column after the flush, so load it while async IO is
        # still legal instead of letting response validation trigger a lazy
        # read outside greenlet_spawn.
        for bucket in changed_buckets:
            await db.refresh(bucket, attribute_names=["updated_at"])
    return bool(changed_buckets)


async def _uploaded_bucket_files(db: AsyncSession, bucket_id: UUID, file_ids: list[UUID]) -> list[BucketFile]:
    unique_ids = list(dict.fromkeys(file_ids))
    if not unique_ids:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "At least one uploaded file must be selected")
    files = (
        await db.execute(
            select(BucketFile).where(
                BucketFile.bucket_id == bucket_id,
                BucketFile.id.in_(unique_ids),
                BucketFile.status == "uploaded",
                BucketFile.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    if len(files) != len(unique_ids):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Selected files must be uploaded files in this bucket")
    return files


async def _vendor_user_from_payload(
    db: AsyncSession,
    *,
    vendor_user_id: UUID | None,
    vendor_name: str | None,
    vendor_email: str | None,
    send_invite: bool = True,
) -> User:
    if vendor_user_id is not None:
        user = await db.get(User, vendor_user_id)
        if user is None or user.deleted_at is not None or user.role != Role.VENDOR:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Selected user must be an active vendor")
        if send_invite:
            await clerk_service.invite_user(
                email=user.email,
                name=user.name,
                role=Role.VENDOR,
                redirect_url=_public_url("/vendor/buckets"),
            )
        return user
    if not vendor_email or not vendor_name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Vendor name and email are required")
    normalized = vendor_email.lower().strip()
    user = (await db.execute(select(User).where(User.email == normalized))).scalar_one_or_none()
    if user is not None and user.deleted_at is None and user.role != Role.VENDOR:
        raise HTTPException(status.HTTP_409_CONFLICT, "That email belongs to a non-vendor user")
    created_or_reactivated = False
    if user is None:
        user = User(email=normalized, name=vendor_name.strip(), role=Role.VENDOR, clerk_id=None)
        db.add(user)
        created_or_reactivated = True
    else:
        user.name = vendor_name.strip() or user.name
        user.role = Role.VENDOR
        if user.deleted_at is not None:
            user.deleted_at = None
            user.clerk_id = None
            created_or_reactivated = True
    await db.flush()
    if send_invite:
        await clerk_service.invite_user(
            email=normalized,
            name=user.name,
            role=Role.VENDOR,
            redirect_url=_public_url("/vendor/buckets"),
        )
    elif created_or_reactivated:
        await db.flush()
    return user


def _vendor_file_ids(access: BucketVendorAccess) -> list[UUID]:
    return [file.id for file in _vendor_access_files(access)]


async def _apply_vendor_access_file_scope(
    db: AsyncSession,
    access: BucketVendorAccess,
    bucket_id: UUID,
    *,
    file_scope: str,
    file_ids: list[UUID] | None,
) -> None:
    if file_scope not in {"all_active", "selected"}:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Vendor file scope must be all_active or selected")
    access.file_scope = file_scope
    if file_scope == "all_active":
        access.files = []
        return
    files = await _uploaded_bucket_files(db, bucket_id, file_ids or [])
    access.files = files


@router.get("/templates", response_model=list[BucketTemplateRead])
async def list_templates(
    _: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[BucketDocumentTemplate]:
    return (
        await db.execute(
            select(BucketDocumentTemplate)
            .where(BucketDocumentTemplate.is_active.is_(True))
            .order_by(BucketDocumentTemplate.category, BucketDocumentTemplate.name)
        )
    ).scalars().all()


@router.get("", response_model=list[BucketRead])
async def list_buckets(
    q: str | None = Query(default=None, max_length=200),
    archived_filter: Literal["active", "archived", "all"] = "active",
    _: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[Bucket]:
    stmt = select(Bucket).options(
        selectinload(Bucket.files),
        with_loader_criteria(
            BucketFile,
            BucketFile.deleted_at.is_(None),
            include_aliases=True,
        )
    )
    if archived_filter == "active":
        stmt = stmt.where(Bucket.archived_at.is_(None))
    elif archived_filter == "archived":
        stmt = stmt.where(Bucket.archived_at.is_not(None))
    buckets = (
        await db.execute(stmt.order_by(Bucket.updated_at.desc()))
    ).scalars().all()
    # One grouped query for every listed bucket's checklist state, so the
    # table can show "6 open" without a per-row round trip.
    request_counts: dict[tuple[UUID, str], int] = {}
    if buckets:
        request_counts = {
            (bucket_id, doc_status): int(count)
            for bucket_id, doc_status, count in (
                await db.execute(
                    select(
                        BucketRequestedDocument.bucket_id,
                        BucketRequestedDocument.status,
                        func.count(BucketRequestedDocument.id),
                    )
                    .where(BucketRequestedDocument.bucket_id.in_([bucket.id for bucket in buckets]))
                    .group_by(BucketRequestedDocument.bucket_id, BucketRequestedDocument.status)
                )
            ).all()
        }
    for bucket in buckets:
        bucket.file_count = len(bucket.files)
        bucket.uploaded_file_count = len([file for file in bucket.files if file.status == "uploaded"])
        bucket.open_request_count = request_counts.get((bucket.id, "requested"), 0)
        bucket.closed_request_count = request_counts.get((bucket.id, "closed"), 0)
        bucket.file_names = [
            file.file_name
            for file in bucket.files
            if file.status == "uploaded" and file.deleted_at is None
        ]
    if await _attach_bucket_file_links(db, buckets):
        await db.commit()
    query = (q or "").strip().casefold()
    if query:
        buckets = [
            bucket
            for bucket in buckets
            if query in " ".join(
                str(value)
                for value in (
                    bucket.id,
                    bucket.name,
                    bucket.client_name,
                    bucket.purpose,
                    bucket.bucket_type,
                    bucket.status,
                    *(file.file_name for file in bucket.files),
                    *(
                        value
                        for linked in bucket.linked_files
                        for value in (
                            linked.id,
                            linked.label,
                            linked.reference,
                            linked.email,
                            linked.phone,
                            linked.kind,
                        )
                    ),
                )
                if value
            ).casefold()
        ]
    return buckets


@router.post("", response_model=BucketRead)
async def create_bucket(
    payload: BucketCreate,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> Bucket:
    bucket = Bucket(**payload.model_dump(), created_by_id=user.id)
    db.add(bucket)
    await db.flush()
    await _log(db, bucket.id, "bucket_created", request=request, user=user, detail=bucket.name)
    await db.commit()
    await db.refresh(bucket)
    return bucket


@router.get("/admin/vendors", response_model=list[BucketVendorRead])
async def list_bucket_vendors(
    q: str | None = None,
    _: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[User]:
    filters = [User.role == Role.VENDOR, User.deleted_at.is_(None)]
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        filters.append(or_(User.name.ilike(pattern), User.email.ilike(pattern)))
    return (
        await db.execute(
            select(User)
            .where(*filters)
            .order_by(User.name.asc(), User.email.asc())
            .limit(100)
        )
    ).scalars().all()


@router.post("/admin/vendors", response_model=BucketVendorRead, status_code=status.HTTP_201_CREATED)
async def invite_bucket_vendor(
    payload: BucketVendorAccessCreate,
    _: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> User:
    vendor = await _vendor_user_from_payload(
        db,
        vendor_user_id=payload.vendor_user_id,
        vendor_name=payload.vendor_name,
        vendor_email=str(payload.vendor_email) if payload.vendor_email else None,
        send_invite=True,
    )
    await db.commit()
    await db.refresh(vendor)
    return vendor


@router.get("/admin/ai-action-items", response_model=list[BucketAIActionItemQueueRead])
async def list_ai_action_items_across_buckets(
    item_status: Literal["proposed", "approved", "rejected", "completed"] = Query(
        default="proposed", alias="status"
    ),
    limit: int = Query(default=200, ge=1, le=500),
    bucket_id: UUID | None = Query(default=None),
    _: User = Depends(require_role(Role.SUPER_ADMIN, Role.LOAN_EXEC)),
    db: AsyncSession = Depends(get_db),
) -> list[BucketAIActionItemQueueRead]:
    """Every AI suggestion across live buckets, oldest first: the desk's queue.

    A room is live while it is not archived and its file has not closed (lost,
    denied, withdrawn). The sweep closes what waits on a closed file within
    minutes (services/ai_suggestion_closure); filtering here as well takes it
    off the desk the moment the file closes.

    ``bucket_id`` narrows it to one room, which is how a file reads its own
    suggestions without the cross-room cap cutting them off.

    Registered ahead of the ``/admin/{bucket_id}`` routes on purpose; the UUID
    path parameter would otherwise claim this static path.
    """

    stmt = (
        select(BucketAIActionItem, Bucket.name, Bucket.client_name)
        .join(Bucket, Bucket.id == BucketAIActionItem.bucket_id)
        .where(BucketAIActionItem.status == item_status, ai_suggestion_closure.room_is_live())
        .order_by(BucketAIActionItem.created_at.asc())
        .limit(limit)
    )
    if bucket_id is not None:
        stmt = stmt.where(BucketAIActionItem.bucket_id == bucket_id)
    rows = (await db.execute(stmt)).all()
    bucket_ids = {item.bucket_id for item, _name, _client in rows}
    intake_by_bucket: dict[UUID, UUID] = {}
    if bucket_ids:
        intake_by_bucket = {
            bucket_id: intake_id
            for bucket_id, intake_id in (
                await db.execute(
                    select(PublicUnderwritingIntake.bucket_id, PublicUnderwritingIntake.id).where(
                        PublicUnderwritingIntake.bucket_id.in_(bucket_ids)
                    )
                )
            ).all()
        }
    out: list[BucketAIActionItemQueueRead] = []
    for item, bucket_name, client_name in rows:
        intake_id = intake_by_bucket.get(item.bucket_id)
        href = (
            f"/admin/ai-underwriter-leads?lead={intake_id}"
            if intake_id is not None
            else f"/admin/buckets?bucket={item.bucket_id}"
        )
        out.append(
            BucketAIActionItemQueueRead(
                **BucketAIActionItemRead.model_validate(item).model_dump(),
                bucket_name=bucket_name,
                client_name=client_name,
                intake_id=intake_id,
                href=href,
                approvable_here=item.route == "admin",
            )
        )
    return out


@router.get("/admin/{bucket_id}", response_model=BucketDetail)
async def get_bucket(
    bucket_id: UUID,
    _: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketDetail:
    bucket = await _load_bucket_detail_or_404(
        db,
        bucket_id,
        include_archived=True,
    )
    if await _attach_bucket_file_links(db, [bucket]):
        await db.commit()
    return _bucket_detail_read(bucket)


@router.patch("/admin/{bucket_id}", response_model=BucketDetail)
async def update_bucket(
    bucket_id: UUID,
    payload: BucketUpdate,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketDetail:
    bucket = await _load_bucket_or_404(db, bucket_id)
    changes = payload.model_dump(exclude_unset=True)
    if "name" in changes and "name_sync_mode" not in changes:
        changes["name_sync_mode"] = "custom"
    if changes.get("name_sync_mode") == "linked":
        changes.pop("name", None)
    if not changes:
        detail = await _load_bucket_detail_or_404(db, bucket_id)
        if await _attach_bucket_file_links(db, [detail]):
            await db.commit()
        return _bucket_detail_read(detail)

    changed_fields: list[str] = []
    for field, value in changes.items():
        next_value = value.strip() if isinstance(value, str) else value
        if getattr(bucket, field) != next_value:
            setattr(bucket, field, next_value)
            changed_fields.append(field)

    if changed_fields:
        await _log(
            db,
            bucket_id,
            "bucket_updated",
            request=request,
            user=user,
            target_type="bucket",
            target_id=str(bucket.id),
            detail=", ".join(changed_fields),
        )
        await db.commit()
    else:
        await db.rollback()

    detail = await _load_bucket_detail_or_404(db, bucket_id)
    if await _attach_bucket_file_links(db, [detail]):
        await db.commit()
    return _bucket_detail_read(detail)


@router.get("/admin/{bucket_id}/activity", response_model=BucketActivityPage)
async def list_bucket_activity(
    bucket_id: UUID,
    limit: int = Query(default=12, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    action: str | None = None,
    actor_role: str | None = None,
    target_type: str | None = None,
    q: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    _: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketActivityPage:
    await _load_bucket_or_404(db, bucket_id, include_archived=True)
    filters = [BucketActivityLog.bucket_id == bucket_id]
    if action:
        filters.append(BucketActivityLog.action == action)
    if actor_role:
        filters.append(BucketActivityLog.actor_role == actor_role)
    if target_type:
        filters.append(BucketActivityLog.target_type == target_type)
    if date_from:
        filters.append(BucketActivityLog.created_at >= date_from)
    if date_to:
        filters.append(BucketActivityLog.created_at <= date_to)
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        filters.append(
            or_(
                BucketActivityLog.action.ilike(pattern),
                BucketActivityLog.actor_name.ilike(pattern),
                BucketActivityLog.actor_email.ilike(pattern),
                BucketActivityLog.detail.ilike(pattern),
                BucketActivityLog.target_type.ilike(pattern),
            )
        )

    total = (await db.execute(select(func.count()).select_from(BucketActivityLog).where(*filters))).scalar_one()
    items = (
        await db.execute(
            select(BucketActivityLog)
            .where(*filters)
            .order_by(BucketActivityLog.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()
    return BucketActivityPage(
        items=[BucketActivityRead.model_validate(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/admin/{bucket_id}/ai-reviews", response_model=list[BucketAIReviewRead])
async def list_ai_reviews(
    bucket_id: UUID,
    _: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[BucketAIReview]:
    await _load_bucket_or_404(db, bucket_id)
    return (
        await db.execute(
            select(BucketAIReview)
            .where(BucketAIReview.bucket_id == bucket_id)
            .order_by(BucketAIReview.created_at.desc())
            .limit(20)
        )
    ).scalars().all()


@router.post("/admin/{bucket_id}/ai-reviews", response_model=BucketAIReviewRead)
async def queue_ai_review(
    bucket_id: UUID,
    payload: BucketAIReviewCreate,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketAIReview:
    bucket = await _load_bucket_or_404(db, bucket_id)
    from app.services import mca_refinance_policy
    await mca_refinance_policy.require_automatic(db, bucket)
    context_patch = payload.context.model_dump(exclude_none=True) if payload.context else {}
    if context_patch:
        bucket.ai_context = {**(bucket.ai_context or {}), **context_patch}
    await mca_refinance_policy.require_automatic(db, bucket)
    active_files = [
        file
        for file in bucket.files
        if file.status == "uploaded"
        and file.deleted_at is None
        and not provenance.is_internal_package_output(file)
    ]
    review = BucketAIReview(
        bucket_id=bucket_id,
        requested_by_user_id=user.id,
        status="queued",
        context_snapshot=bucket.ai_context or {},
        file_ids=[str(file.id) for file in active_files],
        provider="bedrock",
    )
    db.add(review)
    await db.flush()
    await _log(db, bucket_id, "ai_review_queued", request=request, user=user, target_type="ai_review", target_id=str(review.id), detail=f"{len(active_files)} files")
    await db.commit()
    await db.refresh(review)
    return review


@router.get("/admin/{bucket_id}/ai-reviews/{review_id}", response_model=BucketAIReviewRead)
async def get_ai_review(
    bucket_id: UUID,
    review_id: UUID,
    _: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketAIReview:
    review = await db.get(BucketAIReview, review_id)
    if review is None or review.bucket_id != bucket_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "AI review not found")
    return review


@router.get("/admin/{bucket_id}/ai-chat", response_model=list[BucketAIMessageRead])
async def list_admin_ai_chat(
    bucket_id: UUID,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[BucketAIMessage]:
    await _load_bucket_or_404(db, bucket_id)
    return (
        await db.execute(
            select(BucketAIMessage)
            .where(
                BucketAIMessage.bucket_id == bucket_id,
                BucketAIMessage.audience == "admin",
                # Internal threads are private per user; NULL-user rows are
                # system welcomes visible to every internal viewer.
                or_(BucketAIMessage.user_id == user.id, BucketAIMessage.user_id.is_(None)),
            )
            .order_by(BucketAIMessage.created_at.asc(), CHAT_TURN_ORDER.asc())
            .limit(100)
        )
    ).scalars().all()


@router.post("/admin/{bucket_id}/ai-chat", response_model=BucketAIChatResponse)
async def admin_ai_chat(
    bucket_id: UUID,
    payload: BucketAIChatMessageCreate,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketAIChatResponse:
    bucket = await _load_bucket_or_404(db, bucket_id)
    messages, proposals, _ = await create_chat_reply(
        db,
        bucket=bucket,
        audience="admin",
        message=payload.message,
        actor_name=user.name or user.email,
        user=user,
    )
    await db.commit()
    return BucketAIChatResponse(
        messages=[BucketAIMessageRead.model_validate(message) for message in messages],
        proposed_action_items=[BucketAIActionItemRead.model_validate(item) for item in proposals],
    )


@router.post("/admin/{bucket_id}/ai-context/apply", response_model=BucketDetail)
async def apply_ai_context(
    bucket_id: UUID,
    payload: BucketAIContextPatch,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketDetail:
    bucket = await _load_bucket_or_404(db, bucket_id)
    patch = payload.model_dump(exclude_none=True)
    bucket.ai_context = {**(bucket.ai_context or {}), **patch}
    await _log(db, bucket_id, "ai_context_updated", request=request, user=user, target_type="bucket", target_id=str(bucket_id), detail=", ".join(patch.keys()))
    await db.commit()
    await db.refresh(bucket)
    return _bucket_detail_read(bucket)


@router.get("/admin/{bucket_id}/ai-action-items", response_model=list[BucketAIActionItemRead])
async def list_ai_action_items(
    bucket_id: UUID,
    _: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[BucketAIActionItem]:
    await _load_bucket_or_404(db, bucket_id)
    return await visible_action_items(db, bucket_id)


@router.post("/admin/{bucket_id}/ai-action-items", response_model=BucketAIActionItemRead)
async def create_ai_action_item(
    bucket_id: UUID,
    payload: BucketAIActionItemCreate,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketAIActionItem:
    await _load_bucket_or_404(db, bucket_id)
    if payload.route == "share":
        if payload.share_id is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Select a share recipient for this task")
        share = await db.get(BucketShare, payload.share_id)
        if share is None or share.bucket_id != bucket_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Selected share does not belong to this bucket")
        payload.upload_link_id = None
        payload.vendor_access_id = None
    if payload.route == "vendor":
        if payload.vendor_access_id is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Select a vendor for this task")
        access = await db.get(BucketVendorAccess, payload.vendor_access_id)
        if access is None or access.bucket_id != bucket_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Selected vendor access does not belong to this bucket")
        payload.upload_link_id = None
        payload.share_id = None
    if payload.route == "uploader":
        if payload.upload_link_id is not None:
            link = await db.get(BucketUploadLink, payload.upload_link_id)
            if link is None or link.bucket_id != bucket_id:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Selected uploader does not belong to this bucket")
        payload.share_id = None
        payload.vendor_access_id = None
    if payload.route == "admin":
        payload.upload_link_id = None
        payload.share_id = None
        payload.vendor_access_id = None

    approved_at = _now() if payload.status in ("approved", "completed") else None
    item = BucketAIActionItem(
        bucket_id=bucket_id,
        status=payload.status,
        route=payload.route,
        upload_link_id=payload.upload_link_id,
        share_id=payload.share_id,
        vendor_access_id=payload.vendor_access_id,
        file_id=payload.file_id,
        requested_document_id=payload.requested_document_id,
        title=payload.title.strip(),
        instructions=payload.instructions.strip(),
        rationale=payload.rationale,
        created_by="admin",
        created_by_user_id=user.id,
        approved_by_user_id=user.id if approved_at else None,
        approved_at=approved_at,
        completed_at=_now() if payload.status == "completed" else None,
    )
    db.add(item)
    await _log(
        db,
        bucket_id,
        "ai_action_created",
        request=request,
        user=user,
        target_type="ai_action_item",
        target_id=str(item.id),
        detail=f"{item.route}: {item.title}",
    )
    await db.commit()
    await db.refresh(item)
    return item


@router.patch("/admin/{bucket_id}/ai-action-items/{item_id}", response_model=BucketAIActionItemRead)
async def patch_ai_action_item(
    bucket_id: UUID,
    item_id: UUID,
    payload: BucketAIActionItemPatch,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketAIActionItem:
    item = await db.get(BucketAIActionItem, item_id)
    if item is None or item.bucket_id != bucket_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "AI action item not found")
    changes: list[str] = []
    for field in payload.model_fields_set:
        value = getattr(payload, field)
        setattr(item, field, value)
        changes.append(field)
    if item.route == "share":
        if item.share_id is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Select a share recipient for this task")
        share = await db.get(BucketShare, item.share_id)
        if share is None or share.bucket_id != bucket_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Selected share does not belong to this bucket")
        item.upload_link_id = None
        item.vendor_access_id = None
    elif item.route == "vendor":
        if item.vendor_access_id is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Select a vendor for this task")
        access = await db.get(BucketVendorAccess, item.vendor_access_id)
        if access is None or access.bucket_id != bucket_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Selected vendor access does not belong to this bucket")
        item.upload_link_id = None
        item.share_id = None
    elif item.route == "uploader":
        if item.upload_link_id is not None:
            link = await db.get(BucketUploadLink, item.upload_link_id)
            if link is None or link.bucket_id != bucket_id:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Selected uploader does not belong to this bucket")
        item.share_id = None
        item.vendor_access_id = None
    else:
        item.upload_link_id = None
        item.share_id = None
        item.vendor_access_id = None
    if "status" in payload.model_fields_set:
        if item.status == "approved" and item.approved_at is None:
            item.approved_at = _now()
            item.approved_by_user_id = user.id
        if item.status == "completed" and item.completed_at is None:
            item.completed_at = _now()
        # A person's decision replaces a closure the system made when the file
        # closed, so the file coming back never reopens what someone answered.
        item.closed_at = None
        item.closed_reason = None
    await _log(db, bucket_id, f"ai_action_{item.status}", request=request, user=user, target_type="ai_action_item", target_id=str(item.id), detail=", ".join(changes) or item.title)
    await db.commit()
    await db.refresh(item)
    return item


@router.delete("/admin/{bucket_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_bucket(
    bucket_id: UUID,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> None:
    bucket = await _load_bucket_or_404(db, bucket_id)
    # Archiving the workspace is allowed even when it contains protected
    # payment evidence. It does not delete a BucketFile or its private object,
    # and retained artifacts remain available through the Payments,
    # Agreements, and archived-file views.
    archived_at = _now()
    # Archiving closes what the client was still being asked for. The reason
    # names the archive, so a restore reopens exactly this set and nothing else.
    requested_docs = (
        await db.execute(
            select(BucketRequestedDocument).where(BucketRequestedDocument.bucket_id == bucket.id)
        )
    ).scalars().all()
    closed_request_count = bucket_requests.close_open_requests(
        list(requested_docs), reason=bucket_requests.ARCHIVE_REASON, at=archived_at
    )
    context = dict(bucket.ai_context or {})
    context["_archive"] = {
        "prior_status": bucket.status,
        "archived_at": archived_at.isoformat(),
        "archived_by_user_id": str(user.id),
        "closed_request_count": closed_request_count,
    }
    bucket.ai_context = context
    bucket.archived_at = archived_at
    bucket.status = "archived"
    revoked_access_count = await bucket_archive.revoke_external_access(
        db,
        bucket.id,
    )
    await intake_retention.extend_bucket_retention(
        db,
        bucket,
        anchor=archived_at,
    )
    await _log(
        db,
        bucket_id,
        "bucket_archived",
        request=request,
        user=user,
        detail=f"{bucket.name} | external access revoked={revoked_access_count}",
    )
    await db.commit()


@router.post("/admin/{bucket_id}/restore", response_model=BucketRead)
async def restore_bucket(
    bucket_id: UUID,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> Bucket:
    """Restore a standalone Bucket without weakening its retention deadline."""

    bucket = await _load_bucket_or_404(db, bucket_id, include_archived=True)
    if bucket.archived_at is None:
        return bucket
    retained_files = list(
        (
            await db.execute(
                select(BucketFile).where(
                    BucketFile.bucket_id == bucket.id,
                    BucketFile.status == "uploaded",
                    BucketFile.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    # This must run before any ORM mutation: a missing version leaves the
    # Bucket archived and produces a recoverable, actionable conflict.
    await _verify_files_before_restore(retained_files)
    context = dict(bucket.ai_context or {})
    archive_meta = context.pop("_archive", {})
    prior_status = (
        archive_meta.get("prior_status") if isinstance(archive_meta, dict) else None
    )
    bucket.ai_context = context
    bucket.archived_at = None
    bucket.status = (
        prior_status
        if isinstance(prior_status, str)
        and prior_status
        and prior_status != "archived"
        else "collecting_documents"
    )
    # Only the asks the archive closed come back; anything closed for another
    # reason stays closed.
    requested_docs = (
        await db.execute(
            select(BucketRequestedDocument).where(BucketRequestedDocument.bucket_id == bucket.id)
        )
    ).scalars().all()
    bucket_requests.reopen_requests_closed_for(
        list(requested_docs), reason=bucket_requests.ARCHIVE_REASON
    )
    await _log(
        db,
        bucket.id,
        "bucket_restored",
        request=request,
        user=user,
        detail=bucket.name,
    )
    await db.commit()
    await db.refresh(bucket)
    return bucket


@router.post(
    "/admin/{bucket_id}/legal-hold",
    response_model=RetentionStatusRead,
)
async def apply_bucket_legal_hold(
    bucket_id: UUID,
    payload: LegalHoldChange,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> RetentionStatusRead:
    bucket = await _load_bucket_or_404(db, bucket_id, include_archived=True)
    already_held = bucket.legal_hold
    await retention_holds.set_legal_hold(db, bucket, Bucket, enabled=True)
    await _log(
        db,
        bucket.id,
        "retention_legal_hold_applied",
        request=request,
        user=user,
        target_type="bucket",
        target_id=str(bucket.id),
        detail=("Already held; " if already_held else "") + payload.reason.strip(),
    )
    await db.commit()
    await db.refresh(bucket)
    return RetentionStatusRead(
        **await retention_holds.effective_status_read(
            db,
            bucket,
            resource_type="bucket",
        )
    )


@router.get(
    "/admin/{bucket_id}/retention",
    response_model=RetentionStatusRead,
)
async def get_bucket_retention_status(
    bucket_id: UUID,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> RetentionStatusRead:
    """Reload the Bucket's effective, graph-wide retention status."""

    bucket = await _load_bucket_or_404(db, bucket_id, include_archived=True)
    return RetentionStatusRead(
        **await retention_holds.effective_status_read(
            db,
            bucket,
            resource_type="bucket",
        )
    )


@router.post(
    "/admin/{bucket_id}/legal-hold/release",
    response_model=RetentionStatusRead,
)
async def release_bucket_legal_hold(
    bucket_id: UUID,
    payload: LegalHoldChange,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> RetentionStatusRead:
    bucket = await _load_bucket_or_404(db, bucket_id, include_archived=True)
    was_held = bucket.legal_hold
    await retention_holds.set_legal_hold(db, bucket, Bucket, enabled=False)
    await _log(
        db,
        bucket.id,
        "retention_legal_hold_released",
        request=request,
        user=user,
        target_type="bucket",
        target_id=str(bucket.id),
        detail=("Was not held; " if not was_held else "") + payload.reason.strip(),
    )
    await db.commit()
    await db.refresh(bucket)
    return RetentionStatusRead(
        **await retention_holds.effective_status_read(
            db,
            bucket,
            resource_type="bucket",
        )
    )


@router.post("/admin/{bucket_id}/requested-documents", response_model=BucketRequestedDocumentRead)
async def add_requested_document(
    bucket_id: UUID,
    payload: BucketRequestedDocumentCreate,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketRequestedDocument:
    await _load_bucket_or_404(db, bucket_id)
    template_id = None
    if payload.save_to_library:
        existing = (
            await db.execute(select(BucketDocumentTemplate).where(BucketDocumentTemplate.name == payload.name))
        ).scalar_one_or_none()
        if existing is None:
            existing = BucketDocumentTemplate(
                name=payload.name,
                category=payload.category,
                description=payload.description,
                required=payload.required,
                allow_multiple_files=payload.allow_multiple_files,
            )
            db.add(existing)
            await db.flush()
        else:
            same_category = (existing.category or "") == (payload.category or "")
            if same_category:
                existing.description = payload.description if payload.description is not None else existing.description
                existing.required = payload.required
                existing.allow_multiple_files = payload.allow_multiple_files
        template_id = existing.id
    doc = BucketRequestedDocument(
        bucket_id=bucket_id,
        template_id=template_id,
        name=payload.name,
        category=payload.category,
        description=payload.description,
        required=payload.required,
        allow_multiple_files=payload.allow_multiple_files,
        is_custom=payload.is_custom,
        requires_signature=payload.requires_signature,
        signature_kind=payload.signature_kind,
        template_file_id=payload.template_file_id,
        signature_document_text=payload.signature_document_text,
    )
    db.add(doc)
    await db.flush()
    await _log(db, bucket_id, "requested_document_added", request=request, user=user, target_type="requested_document", target_id=str(doc.id), detail=doc.name)
    await db.commit()
    await db.refresh(doc)
    return doc


@router.post("/admin/{bucket_id}/upload-links", response_model=BucketUploadLinkRead)
async def create_upload_link(
    bucket_id: UUID,
    payload: BucketUploadLinkCreate,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketUploadLinkRead:
    await _load_bucket_or_404(db, bucket_id)
    passcode = payload.passcode or _generate_passcode()
    link = BucketUploadLink(
        bucket_id=bucket_id,
        token=secrets.token_urlsafe(32),
        recipient_name=payload.recipient_name,
        recipient_email=str(payload.recipient_email) if payload.recipient_email else None,
        expires_at=payload.expires_at,
        allow_notes=payload.allow_notes,
        allow_multiple_sessions=payload.allow_multiple_sessions,
        can_use_ai_chat=payload.can_use_ai_chat,
        can_view_ai_tasks=payload.can_view_ai_tasks,
    )
    client_room._store_passcode(link, passcode)
    db.add(link)
    await db.flush()
    await _log(db, bucket_id, "upload_link_created", request=request, user=user, target_type="upload_link", target_id=str(link.id), detail=link.recipient_name)
    await db.commit()
    await db.refresh(link)
    return _upload_link_read(link, passcode=passcode)


@router.get("/admin/{bucket_id}/vendor-access", response_model=list[BucketVendorAccessRead])
async def list_bucket_vendor_access(
    bucket_id: UUID,
    _: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[BucketVendorAccessRead]:
    await _load_bucket_or_404(db, bucket_id)
    rows = (
        await db.execute(
            select(BucketVendorAccess)
            .where(BucketVendorAccess.bucket_id == bucket_id)
            .options(
                selectinload(BucketVendorAccess.vendor),
                selectinload(BucketVendorAccess.files),
                selectinload(BucketVendorAccess.bucket).selectinload(Bucket.files),
                with_loader_criteria(BucketFile, BucketFile.deleted_at.is_(None), include_aliases=True),
            )
            .order_by(BucketVendorAccess.created_at.desc())
        )
    ).scalars().all()
    return [_vendor_access_read(access) for access in rows]


@router.post("/admin/{bucket_id}/vendor-access", response_model=BucketVendorAccessRead)
async def create_bucket_vendor_access(
    bucket_id: UUID,
    payload: BucketVendorAccessCreate,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketVendorAccessRead:
    await _load_bucket_or_404(db, bucket_id)
    vendor = await _vendor_user_from_payload(
        db,
        vendor_user_id=payload.vendor_user_id,
        vendor_name=payload.vendor_name,
        vendor_email=str(payload.vendor_email) if payload.vendor_email else None,
        send_invite=True,
    )
    access = (
        await db.execute(
            select(BucketVendorAccess)
            .where(BucketVendorAccess.bucket_id == bucket_id, BucketVendorAccess.vendor_user_id == vendor.id)
            .options(selectinload(BucketVendorAccess.files))
        )
    ).scalar_one_or_none()
    action = "vendor_access_created"
    if access is None:
        access = BucketVendorAccess(bucket_id=bucket_id, vendor_user_id=vendor.id)
        db.add(access)
    else:
        action = "vendor_access_reactivated" if access.status == "revoked" else "vendor_access_updated"
    access.status = "active"
    access.expires_at = payload.expires_at
    access.can_preview = payload.can_preview
    access.can_download = payload.can_download
    access.can_add_notes = payload.can_add_notes
    access.can_see_internal_notes = payload.can_see_internal_notes
    access.can_use_ai_chat = payload.can_use_ai_chat
    access.can_view_ai_summary = payload.can_view_ai_summary
    access.can_view_ai_tasks = payload.can_view_ai_tasks
    access.can_propose_tasks = payload.can_propose_tasks
    await _apply_vendor_access_file_scope(
        db,
        access,
        bucket_id,
        file_scope=payload.file_scope,
        file_ids=payload.file_ids,
    )
    await db.flush()
    await _log(
        db,
        bucket_id,
        action,
        request=request,
        user=user,
        target_type="vendor_access",
        target_id=str(access.id),
        detail=f"{vendor.name} | {access.file_scope}",
    )
    await db.commit()
    access = (
        await db.execute(
            select(BucketVendorAccess)
            .where(BucketVendorAccess.id == access.id)
            .options(
                selectinload(BucketVendorAccess.vendor),
                selectinload(BucketVendorAccess.files),
                selectinload(BucketVendorAccess.bucket).selectinload(Bucket.files),
                with_loader_criteria(BucketFile, BucketFile.deleted_at.is_(None), include_aliases=True),
            )
        )
    ).scalar_one()
    return _vendor_access_read(access)


@router.patch("/admin/{bucket_id}/vendor-access/{access_id}", response_model=BucketVendorAccessRead)
async def patch_bucket_vendor_access(
    bucket_id: UUID,
    access_id: UUID,
    payload: BucketVendorAccessPatch,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketVendorAccessRead:
    access = (
        await db.execute(
            select(BucketVendorAccess)
            .where(BucketVendorAccess.id == access_id)
            .options(
                selectinload(BucketVendorAccess.vendor),
                selectinload(BucketVendorAccess.files),
                selectinload(BucketVendorAccess.bucket).selectinload(Bucket.files),
                with_loader_criteria(BucketFile, BucketFile.deleted_at.is_(None), include_aliases=True),
            )
        )
    ).scalar_one_or_none()
    if access is None or access.bucket_id != bucket_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Vendor access not found")
    changes: list[str] = []
    if "status" in payload.model_fields_set and payload.status is not None:
        access.status = payload.status
        changes.append(f"status={payload.status}")
    for field in (
        "expires_at",
        "can_preview",
        "can_download",
        "can_add_notes",
        "can_see_internal_notes",
        "can_use_ai_chat",
        "can_view_ai_summary",
        "can_view_ai_tasks",
        "can_propose_tasks",
    ):
        if field in payload.model_fields_set:
            setattr(access, field, getattr(payload, field))
            changes.append(field)
    if "file_scope" in payload.model_fields_set or "file_ids" in payload.model_fields_set:
        await _apply_vendor_access_file_scope(
            db,
            access,
            bucket_id,
            file_scope=payload.file_scope or access.file_scope,
            file_ids=payload.file_ids if payload.file_ids is not None else _vendor_file_ids(access),
        )
        changes.append(f"files={len(_vendor_file_ids(access))}")
    action = "vendor_access_reactivated" if "status=active" in changes else "vendor_access_revoked" if "status=revoked" in changes else "vendor_access_updated"
    await _log(
        db,
        bucket_id,
        action,
        request=request,
        user=user,
        target_type="vendor_access",
        target_id=str(access.id),
        detail=", ".join(changes) or None,
    )
    await db.commit()
    access = (
        await db.execute(
            select(BucketVendorAccess)
            .where(BucketVendorAccess.id == access.id)
            .options(
                selectinload(BucketVendorAccess.vendor),
                selectinload(BucketVendorAccess.files),
                selectinload(BucketVendorAccess.bucket).selectinload(Bucket.files),
                with_loader_criteria(BucketFile, BucketFile.deleted_at.is_(None), include_aliases=True),
            )
        )
    ).scalar_one()
    return _vendor_access_read(access)


@router.delete("/admin/{bucket_id}/vendor-access/{access_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_bucket_vendor_access(
    bucket_id: UUID,
    access_id: UUID,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> None:
    access = await db.get(BucketVendorAccess, access_id)
    if access is None or access.bucket_id != bucket_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Vendor access not found")
    access.status = "revoked"
    await _log(
        db,
        bucket_id,
        "vendor_access_revoked",
        request=request,
        user=user,
        target_type="vendor_access",
        target_id=str(access.id),
    )
    await db.commit()


@router.post("/admin/{bucket_id}/shares", response_model=BucketShareRead)
async def create_share(
    bucket_id: UUID,
    payload: BucketShareCreate,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketShareRead:
    await _load_bucket_or_404(db, bucket_id)
    files = await _uploaded_bucket_files(db, bucket_id, payload.file_ids)
    passcode = payload.passcode or _generate_passcode()
    share = BucketShare(
        bucket_id=bucket_id,
        token=secrets.token_urlsafe(32),
        recipient_name=payload.recipient_name,
        recipient_email=str(payload.recipient_email) if payload.recipient_email else None,
        passcode_hash=_hash_passcode(passcode),
        can_preview=payload.can_preview,
        can_download=payload.can_download,
        can_add_notes=payload.can_add_notes,
        can_upload=payload.can_upload,
        can_see_internal_notes=payload.can_see_internal_notes,
        can_use_ai_chat=payload.can_use_ai_chat,
        can_view_ai_summary=payload.can_view_ai_summary,
        can_view_ai_tasks=payload.can_view_ai_tasks,
        can_propose_tasks=payload.can_propose_tasks,
        expires_at=payload.expires_at,
    )
    share.files = files
    db.add(share)
    await db.flush()
    await _log(db, bucket_id, "share_created", request=request, user=user, target_type="share", target_id=str(share.id), detail=share.recipient_name)
    await db.commit()
    share = await _load_share_for_admin_read(db, share.id)
    return _share_read(share, passcode=passcode)


@router.post("/admin/{bucket_id}/public-shares", response_model=BucketPublicShareRead)
async def create_public_share(
    bucket_id: UUID,
    payload: BucketPublicShareCreate,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketPublicShareRead:
    await _load_bucket_or_404(db, bucket_id)
    files = await _uploaded_bucket_files(db, bucket_id, payload.file_ids)
    share = BucketPublicShare(
        bucket_id=bucket_id,
        token=secrets.token_urlsafe(32),
        recipient_name=payload.recipient_name,
        can_preview=payload.can_preview,
        can_download=payload.can_download,
        expires_at=payload.expires_at,
    )
    share.files = files
    db.add(share)
    await db.flush()
    await _log(db, bucket_id, "public_share_created", request=request, user=user, target_type="public_share", target_id=str(share.id), detail=share.recipient_name)
    await db.commit()
    share = await _load_public_share_for_admin_read(db, share.id)
    return _public_share_read(share)


@router.post("/admin/{bucket_id}/shares/{share_id}/email", response_model=BucketShareEmailResponse)
async def email_share(
    bucket_id: UUID,
    share_id: UUID,
    payload: BucketShareEmailRequest,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketShareEmailResponse:
    """Email an existing share's access (link + code) to recipients FROM the acting
    admin's connected Gmail (firm SES fallback). The composer supplies the full
    subject/body — the body already contains the link + passcode the operator chose.
    CC is applied once. Logs a share.emailed activity (no passcode persisted)."""
    await _load_bucket_or_404(db, bucket_id)
    share = (
        await db.execute(
            select(BucketShare).where(BucketShare.id == share_id, BucketShare.bucket_id == bucket_id)
        )
    ).scalar_one_or_none()
    if share is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Share not found")
    # Don't re-advertise a revoked/expired share — the access layer would reject
    # the link+code anyway, confusing the recipient.
    if not _is_active(share.status, share.expires_at):
        raise HTTPException(status.HTTP_409_CONFLICT, "Cannot email a revoked or expired share")

    from app.services.email.user_mailer import send_as_user

    # De-dup case-insensitively; drop any CC already in To so no address gets the
    # passcode twice.
    to_emails = list(dict.fromkeys(str(e).lower().strip() for e in payload.to_emails if "@" in str(e)))
    to_set = set(to_emails)
    cc_emails = [c for c in dict.fromkeys(str(e).lower().strip() for e in payload.cc_emails if "@" in str(e)) if c not in to_set]
    subject = payload.subject.strip()
    body = payload.body  # composer body already carries link + passcode
    html_body = "<br>".join(html.escape(line) for line in body.splitlines())

    sent = 0
    last_detail = None
    cc_delivered = False  # attach CC to the first SUCCESSFUL send, not just idx 0
    for email in to_emails:
        result = await send_as_user(
            db,
            user.id,
            to_emails=[email],
            cc_emails=[] if cc_delivered else cc_emails,
            subject=subject,
            body_text=body,
            body_html=f"<p>{html_body}</p>",
        )
        last_detail = result.detail
        if result.ok:
            sent += 1
            if cc_emails and not cc_delivered:
                cc_delivered = True
    # Audit only — never store the passcode (the body carries it live to the
    # recipient; the log records recipients + outcome, not the code).
    await _log(
        db,
        bucket_id,
        "share_emailed",
        request=request,
        user=user,
        target_type="share",
        target_id=str(share.id),
        detail=f"Emailed share access to {len(to_emails)} recipient(s); {sent} sent.",
    )
    await db.commit()
    return BucketShareEmailResponse(ok=sent > 0, sent=sent, detail=last_detail)


@router.patch("/admin/{bucket_id}/shares/{share_id}", response_model=BucketShareRead)
async def patch_share(
    bucket_id: UUID,
    share_id: UUID,
    payload: BucketSharePatch,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketShareRead:
    share = (
        await db.execute(
            select(BucketShare)
            .where(BucketShare.id == share_id)
            .options(selectinload(BucketShare.files))
        )
    ).scalar_one_or_none()
    if share is None or share.bucket_id != bucket_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Share not found")
    if _file_delivery_only(share):
        room_permissions = ("can_add_notes", "can_upload", "can_see_internal_notes", "can_use_ai_chat",
                            "can_view_ai_summary", "can_view_ai_tasks", "can_propose_tasks")
        if any(getattr(payload, field, None) is True for field in room_permissions):
            raise HTTPException(status.HTTP_409_CONFLICT, "PDF delivery cannot grant room access")
        if "file_ids" in payload.model_fields_set and set(payload.file_ids or []) != {file.id for file in share.files}:
            raise HTTPException(status.HTTP_409_CONFLICT, "PDF delivery files cannot be changed")
    changes = []
    for field in payload.model_fields_set:
        value = getattr(payload, field)
        if field == "file_ids":
            files = await _uploaded_bucket_files(db, bucket_id, value or [])
            share.files = files
            changes.append(f"files={len(files)}")
            continue
        if field == "status" and value not in ("active", "revoked"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Share status must be active or revoked")
        changes.append(f"{field}={value}")
        setattr(share, field, value)
    action = "share_status_changed" if "status" in payload.model_fields_set else "share_updated"
    await _log(db, bucket_id, action, request=request, user=user, target_type="share", target_id=str(share.id), detail=", ".join(changes) or None)
    await db.commit()
    share = await _load_share_for_admin_read(db, share.id)
    return _share_read(share)


@router.post("/admin/{bucket_id}/shares/{share_id}/regenerate-passcode", response_model=BucketSharePasscodeResetRead)
async def regenerate_share_passcode(
    bucket_id: UUID,
    share_id: UUID,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketSharePasscodeResetRead:
    share = (
        await db.execute(
            select(BucketShare)
            .where(BucketShare.id == share_id)
            .options(selectinload(BucketShare.files))
        )
    ).scalar_one_or_none()
    if share is None or share.bucket_id != bucket_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Share not found")
    passcode = _generate_passcode()
    share.passcode_hash = _hash_passcode(passcode)
    await _log(db, bucket_id, "share_passcode_regenerated", request=request, user=user, target_type="share", target_id=str(share.id), detail=share.recipient_name)
    await db.commit()
    share = await _load_share_for_admin_read(db, share.id)
    return BucketSharePasscodeResetRead(share=_share_read(share, passcode=passcode), passcode=passcode)


@router.post("/admin/{bucket_id}/upload-links/{link_id}/regenerate-passcode", response_model=BucketUploadLinkPasscodeResetRead)
async def regenerate_upload_link_passcode(
    bucket_id: UUID,
    link_id: UUID,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketUploadLinkPasscodeResetRead:
    link = await db.get(BucketUploadLink, link_id)
    if link is None or link.bucket_id != bucket_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Upload link not found")
    passcode = _generate_passcode()
    client_room._store_passcode(link, passcode)
    await _log(
        db,
        bucket_id,
        "upload_link_passcode_regenerated",
        request=request,
        user=user,
        target_type="upload_link",
        target_id=str(link.id),
        detail=link.recipient_name,
    )
    await db.commit()
    await db.refresh(link)
    return BucketUploadLinkPasscodeResetRead(upload_link=_upload_link_read(link, passcode=passcode), passcode=passcode)


@router.post("/admin/{bucket_id}/notes", response_model=BucketNoteRead)
async def create_admin_note(
    bucket_id: UUID,
    payload: BucketNoteCreate,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketNote:
    await _load_bucket_or_404(db, bucket_id)
    note = BucketNote(
        bucket_id=bucket_id,
        author_name=user.name,
        author_role=user.role,
        visibility=payload.visibility if payload.visibility in ("admin", "shared") else "admin",
        content=payload.content,
    )
    db.add(note)
    await db.flush()
    await _log(db, bucket_id, "note_created", request=request, user=user, target_type="note", target_id=str(note.id), detail=note.visibility)
    await db.commit()
    await db.refresh(note)
    return note


@router.post("/admin/{bucket_id}/files/upload-init", response_model=BucketFileUploadInitResponse)
async def admin_upload_init(
    bucket_id: UUID,
    payload: BucketFileUploadInit,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketFileUploadInitResponse:
    await _load_bucket_or_404(db, bucket_id)
    from app.services.arf_channel import require_bucket_hosted_permission

    await require_bucket_hosted_permission(db, bucket_id, capability="document_sharing")
    req = None
    if payload.requested_document_id:
        req = await db.get(BucketRequestedDocument, payload.requested_document_id)
        if req is None or req.bucket_id != bucket_id or req.status == "not_applicable":
            await _log(db, bucket_id, "admin_file_upload_failed", request=request, user=user, target_type="requested_document", target_id=str(payload.requested_document_id), detail="requested document is no longer active")
            await db.commit()
            raise _stale_requested_document_error(
                "This document request is no longer active. Refresh the bucket and choose the current request."
            )
        try:
            await locked_file_requests.require_current_unlocked_copy_upload_target(
                db, req, for_update=True
            )
        except locked_file_requests.StaleUnlockedCopyRequest as exc:
            await _log(db, bucket_id, "admin_file_upload_failed", request=request, user=user, target_type="requested_document", target_id=str(req.id), detail="stale unlocked-copy request")
            await db.commit()
            raise _stale_requested_document_error(str(exc)) from exc
    _, prefix, _ = _bucket_storage_config()
    safe = _safe_filename(payload.file_name)
    requested_doc_condition = (
        BucketFile.requested_document_id == payload.requested_document_id
        if payload.requested_document_id
        else BucketFile.requested_document_id.is_(None)
    )
    existing_file = (
        await db.execute(
            select(BucketFile)
            .where(
                BucketFile.bucket_id == bucket_id,
                BucketFile.upload_link_id.is_(None),
                BucketFile.file_name == payload.file_name,
                BucketFile.size_bytes == payload.size_bytes,
                requested_doc_condition,
                BucketFile.status == "uploading",
                BucketFile.supersedes_file_id == payload.replaces_file_id if payload.replaces_file_id else BucketFile.supersedes_file_id.is_(None),
                BucketFile.upload_idempotency_key == payload.idempotency_key if payload.idempotency_key else BucketFile.upload_idempotency_key.is_(None),
                BucketFile.uploaded_by_user_id == user.id,
                BucketFile.deleted_at.is_(None),
            )
            .order_by(BucketFile.created_at.desc())
        )
    ).scalars().first()
    if existing_file:
        upload_url, headers = _upload_url(existing_file.s3_key, payload.content_type)
        return BucketFileUploadInitResponse(file_id=existing_file.id, upload_url=upload_url, s3_key=existing_file.s3_key, required_headers=headers)
    if req is not None and not req.allow_multiple_files and not payload.replaces_file_id:
        existing_for_doc = (
            await db.execute(
                select(BucketFile).where(
                    BucketFile.bucket_id == bucket_id,
                    BucketFile.requested_document_id == req.id,
                    BucketFile.status.in_(("uploading", "uploaded")),
                    BucketFile.deleted_at.is_(None),
                )
            )
        ).scalars().first()
        if existing_for_doc is not None:
            await _log(db, bucket_id, "admin_file_upload_failed", request=request, user=user, target_type="requested_document", target_id=str(req.id), detail="single file document already has a file")
            await db.commit()
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "This requested document only allows one file")
    file_id = uuid4()
    s3_key = f"{prefix}/admin-uploads/{bucket_id}/{file_id}-{safe}"
    file = BucketFile(
        id=file_id,
        bucket_id=bucket_id,
        requested_document_id=payload.requested_document_id,
        upload_link_id=None,
        file_name=payload.file_name,
        s3_key=s3_key,
        content_type=_sanitize_upload_content_type(payload.content_type),
        size_bytes=payload.size_bytes,
        uploaded_by_name=payload.uploader_name,
        uploaded_by_email=str(payload.uploader_email) if payload.uploader_email else None,
        uploaded_by_user_id=user.id,
        source_kind=provenance.document_source_for(user),
        source_detail="Admin bucket upload",
        status="uploading",
    )
    retried = await document_versions.prepare_upload(
        db, file, replaces_file_id=payload.replaces_file_id,
        expected_document_version=payload.expected_document_version, idempotency_key=payload.idempotency_key,
    )
    if retried is not None:
        if retried.status == "uploaded":
            return BucketFileUploadInitResponse(file_id=retried.id, upload_url="", s3_key=retried.s3_key, required_headers={}, already_uploaded=True)
        upload_url, headers = _upload_url(retried.s3_key, retried.content_type)
        return BucketFileUploadInitResponse(file_id=retried.id, upload_url=upload_url, s3_key=retried.s3_key, required_headers=headers)
    db.add(file)
    await _log(
        db,
        bucket_id,
        "admin_file_upload_started",
        request=request,
        user=user,
        target_type="file",
        target_id=str(file.id),
        detail=f"{payload.file_name} for {payload.uploader_name}",
    )
    await db.commit()
    upload_url, headers = _upload_url(s3_key, payload.content_type)
    return BucketFileUploadInitResponse(file_id=file.id, upload_url=upload_url, s3_key=s3_key, required_headers=headers)


async def _bucket_upload_notice_reached(db: AsyncSession, bucket: Bucket) -> set[UUID]:
    """The seats `notify_bucket_file_uploaded` reaches — the bucket's creator
    and every super admin — so the file timeline does not tell them twice."""
    from app.services.notifications import users_with_roles

    try:
        return {bucket.created_by_id, *(user.id for user in await users_with_roles(db, Role.SUPER_ADMIN))}
    except Exception:  # noqa: BLE001
        logger.exception("bucket upload notice recipients failed bucket=%s", bucket.id)
        return set()


async def _reconcile_completed_bucket_file(
    db: AsyncSession,
    file: BucketFile,
    request: Request | None,
    *,
    actor_name: str,
    actor_email: str,
) -> None:
    """Expand archives and queue every resulting file through one upload path."""
    if provenance.is_manual_partner_supplement(file):
        return
    from app.services.bucket_ai import enqueue_file_analysis
    from app.services.bucket_evidence import reconcile_uploaded_file

    targets = [file]
    content_type = (getattr(file, "content_type", None) or "").casefold()
    is_zip = (
        file.file_name.casefold().endswith(".zip")
        or "application/zip" in content_type
        or "application/x-zip-compressed" in content_type
    )
    if is_zip:
        # Imported lazily because dealer_ai_intake imports this router's shared
        # storage helpers at module load time.
        from app.routers.dealer_ai_intake import _extract_zip_bucket_files

        await _extract_zip_bucket_files(
            db, file, request, actor_name=actor_name, actor_email=actor_email
        )
        await db.flush()
        children = list(
            (
                await db.execute(
                    select(BucketFile).where(
                        BucketFile.parent_zip_file_id == file.id,
                        BucketFile.deleted_at.is_(None),
                        BucketFile.status == "uploaded",
                    )
                )
            )
            .scalars()
            .all()
        )
        targets.extend(children)

    for target in targets:
        await reconcile_uploaded_file(db, target)
        await enqueue_file_analysis(db, target)


def _password_protected_pdf_error() -> HTTPException:
    return HTTPException(
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail={
            "code": upload_validation.PASSWORD_PROTECTED_PDF_CODE,
            "message": upload_validation.PASSWORD_PROTECTED_PDF_MESSAGE,
        },
    )


def _upload_inspection_unavailable_error() -> HTTPException:
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": upload_validation.UPLOAD_INSPECTION_UNAVAILABLE_CODE,
            "message": upload_validation.UPLOAD_INSPECTION_UNAVAILABLE_MESSAGE,
        },
    )


def _upload_validation_error(exc: Exception) -> HTTPException:
    if isinstance(exc, upload_validation.PasswordProtectedPDF):
        code = upload_validation.PASSWORD_PROTECTED_PDF_CODE
        message = upload_validation.PASSWORD_PROTECTED_PDF_MESSAGE
        status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    elif isinstance(exc, upload_validation.UploadTooLarge):
        code = upload_validation.UPLOAD_TOO_LARGE_CODE
        message = upload_validation.UPLOAD_TOO_LARGE_MESSAGE
        status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    else:
        code = upload_validation.UPLOAD_SIZE_MISMATCH_CODE
        message = upload_validation.UPLOAD_SIZE_MISMATCH_MESSAGE
        status_code = status.HTTP_409_CONFLICT
    return HTTPException(status_code, detail={"code": code, "message": message})


async def _validate_completed_bucket_file(
    db: AsyncSession,
    file: BucketFile,
    request: Request | None,
    *,
    action: str,
    user: User | None = None,
    actor_name: str | None = None,
    actor_email: str | None = None,
    actor_role: str | None = None,
) -> None:
    """Reject a locked PDF before any upload-complete side effects run."""

    await document_versions.lock_family(db, file)

    if getattr(file, "status", None) == "rejected":
        prior_reason = getattr(file, "extraction_reason", None) or ""
        if upload_validation.PASSWORD_PROTECTED_PDF_CODE in prior_reason:
            raise _password_protected_pdf_error()
        if upload_validation.UPLOAD_TOO_LARGE_CODE in prior_reason:
            raise _upload_validation_error(
                upload_validation.UploadTooLarge(upload_validation.UPLOAD_TOO_LARGE_MESSAGE)
            )
        if upload_validation.UPLOAD_SIZE_MISMATCH_CODE in prior_reason:
            raise _upload_validation_error(
                upload_validation.UploadSizeMismatch(
                    upload_validation.UPLOAD_SIZE_MISMATCH_MESSAGE
                )
            )
    s3_key = getattr(file, "s3_key", None)
    if not s3_key:
        # BucketFile.s3_key is non-null in production. Keeping this a no-op also
        # preserves local development where a storage upload is unavailable.
        return
    immutable_key = None
    immutable_version_id = None
    try:
        if getattr(file, "document_family_id", None) is not None and file.status == "uploading":
            immutable_key, immutable_version_id = await upload_validation.seal_s3_upload(s3_key, file_id=file.id)
        validated_version_id = await upload_validation.validate_s3_pdf_upload(
            s3_key=immutable_key or s3_key,
            file_name=getattr(file, "file_name", None),
            content_type=getattr(file, "content_type", None),
            expected_size_bytes=getattr(file, "size_bytes", None),
        )
    except upload_validation.UploadInspectionUnavailable as exc:
        if immutable_key:
            await upload_validation.discard_s3_upload(immutable_key)
        raise _upload_inspection_unavailable_error() from exc
    except (
        upload_validation.PasswordProtectedPDF,
        upload_validation.UploadTooLarge,
        upload_validation.UploadSizeMismatch,
    ) as exc:
        if immutable_key:
            await upload_validation.discard_s3_upload(immutable_key)
        error = _upload_validation_error(exc)
        reason = error.detail["code"]
        file.status = "rejected"
        file.document_version_status = "rejected"
        file.is_current_document_version = False
        await document_versions.mark_received(db, file)
        file.extraction_status = "rejected"
        file.extraction_reason = json.dumps(
            [
                {
                    "entry": getattr(file, "file_name", "PDF"),
                    "reason": reason,
                }
            ]
        )
        file.delete_storage_status = (
            "deleted"
            if await upload_validation.discard_s3_upload(s3_key)
            else "delete_failed"
        )
        await _log(
            db,
            file.bucket_id,
            action,
            request=request,
            user=user,
            actor_name=actor_name,
            actor_email=actor_email,
            actor_role=actor_role,
            target_type="file",
            target_id=str(file.id),
            detail=f"Upload rejected before completion: {reason}.",
        )
        # Persist the rejection so a retry cannot accidentally complete the
        # same quarantined row. The requested-document remains outstanding.
        await db.commit()
        raise error from exc
    if immutable_key:
        file.s3_key = immutable_key
        file.s3_version_id = immutable_version_id or (validated_version_id if isinstance(validated_version_id, str) else None)
        file.document_version_status = "pending"
        file.is_current_document_version = False


@router.post("/admin/{bucket_id}/files/complete", response_model=BucketFileRead)
async def admin_upload_complete(
    bucket_id: UUID,
    payload: BucketUploadComplete,
    background: BackgroundTasks,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketFile:
    bucket = await _load_bucket_or_404(db, bucket_id)
    from app.services.arf_channel import require_bucket_hosted_permission

    await require_bucket_hosted_permission(db, bucket_id, capability="document_sharing")
    file = await db.get(BucketFile, payload.file_id)
    if (
        file is None or file.bucket_id != bucket_id or file.upload_link_id is not None
        or file.deleted_at is not None or provenance.is_manual_partner_supplement(file)
    ):
        await _log(db, bucket_id, "admin_file_upload_failed", request=request, user=user, target_type="file", target_id=str(payload.file_id), detail="complete failed: file not found")
        await db.commit()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    if file.status == "uploaded":
        try:
            await _reconcile_completed_bucket_file(
                db,
                file,
                request,
                actor_name=user.name or user.email or "Super Admin",
                actor_email=user.email or "",
            )
            await db.commit()
            await db.refresh(file)
        except Exception:  # noqa: BLE001
            logger.exception(
                "reconcile completed admin file failed bucket=%s file=%s",
                bucket_id,
                file.id,
            )
        background.add_task(auto_ingest_bucket_files_for_bucket, bucket_id)
        return file
    req = None
    if file.requested_document_id:
        req = await db.get(BucketRequestedDocument, file.requested_document_id)
        if req is None or req.bucket_id != bucket_id or req.status == "not_applicable":
            await _log(db, bucket_id, "admin_file_upload_failed", request=request, user=user, target_type="requested_document", target_id=str(file.requested_document_id), detail="complete failed: requested document is no longer active")
            await db.commit()
            raise _stale_requested_document_error(
                "This document request is no longer active. Refresh the bucket and choose the current request."
            )
        try:
            await locked_file_requests.require_current_unlocked_copy_upload_target(
                db, req, for_update=True
            )
        except locked_file_requests.StaleUnlockedCopyRequest as exc:
            await _log(db, bucket_id, "admin_file_upload_failed", request=request, user=user, target_type="requested_document", target_id=str(req.id), detail="complete failed: stale unlocked-copy request")
            await db.commit()
            raise _stale_requested_document_error(str(exc)) from exc
    await _validate_completed_bucket_file(
        db,
        file,
        request,
        action="admin_file_upload_rejected",
        user=user,
    )
    file.status = "uploaded"
    await document_versions.mark_received(db, file)
    # A requires_signature item is satisfied by SIGNING, which produces its
    # certificate through the sign flow — never by an arbitrary upload.
    # Without this check a client could attach any file and the desk would
    # see the signature request as fulfilled with no signature, no hashes
    # and no certificate on record.
    if req and not req.requires_signature:
        req.status = "uploaded"
    if payload.note:
        db.add(
            BucketNote(
                bucket_id=bucket_id,
                author_name=user.name or user.email or "Super Admin",
                author_role=user.role,
                visibility="admin",
                content=payload.note,
            )
        )
    await _log(
        db,
        bucket_id,
        "admin_file_uploaded",
        request=request,
        user=user,
        target_type="file",
        target_id=str(file.id),
        detail=f"{file.file_name} for {file.uploaded_by_name or 'client'}",
    )
    try:
        from app.services.notifications import notify_bucket_file_uploaded

        await notify_bucket_file_uploaded(db, bucket=bucket, file=file)
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).exception("bucket upload notification failed bucket=%s file=%s", bucket_id, file.id)
    # File timeline: a desk-side upload, at the team tier. The upload notice
    # above already reached the bucket's creator and every super admin.
    if not is_offer_document(file):
        await file_events.emit(
            db,
            bucket_id=bucket_id,
            kind="document.received",
            visibility=file_events.VISIBILITY_TEAM,
            title=f"{file.file_name} was received",
            actor=user,
            target_type="bucket_file",
            target_id=file.id,
            already_notified=await _bucket_upload_notice_reached(db, bucket),
        )
    try:
        await _reconcile_completed_bucket_file(
            db,
            file,
            request,
            actor_name=user.name or user.email or "Super Admin",
            actor_email=user.email or "",
        )
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).exception("enqueue file analysis failed bucket=%s file=%s", bucket_id, file.id)
    await db.commit()
    await db.refresh(file)
    background.add_task(auto_ingest_bucket_files_for_bucket, bucket_id)
    return file


async def _files_for_removal(db: AsyncSession, bucket_id: UUID, file_ids: list[UUID]) -> list[BucketFile]:
    """Load the room's rows for these ids with every share relation a removal clears."""

    if not file_ids:
        return []
    rows = await db.execute(
        select(BucketFile)
        .where(BucketFile.bucket_id == bucket_id, BucketFile.id.in_(file_ids))
        .options(
            selectinload(BucketFile.shares),
            selectinload(BucketFile.public_shares),
            selectinload(BucketFile.vendor_access),
        )
    )
    return list(rows.scalars().all())


async def _retained_financial_version_files(db: AsyncSession, file_ids: list[UUID]) -> set[UUID]:
    if not file_ids or not isinstance(getattr(db, "info", None), dict):
        return set()
    from app.models.financial_form_version import FinancialFormVersion

    rows = (await db.execute(select(FinancialFormVersion.source_file_id, FinancialFormVersion.pdf_file_id).where(
        (FinancialFormVersion.source_file_id.in_(file_ids)) | (FinancialFormVersion.pdf_file_id.in_(file_ids)),
    ))).all()
    return {file_id for row in rows for file_id in row if file_id in file_ids}


async def _soft_delete_file(
    db: AsyncSession,
    bucket_id: UUID,
    file: BucketFile,
    *,
    request: Request,
    user: User,
    at: datetime | None = None,
) -> list[ApplicationProfile]:
    """Move one file to Removed files and return the applications it touched.

    The caller checks retention first and runs the readiness recompute itself,
    so a multi-file removal recomputes each application once.
    """

    file.deleted_at = at or _now()
    file.deleted_by_user_id = user.id
    if provenance.is_internal_package_output(file):
        # Package BucketFiles and immutable underwriting artifacts intentionally
        # reference the same snapshot. Removing the bucket row must not destroy
        # the artifact's historical preview/download bytes.
        file.delete_storage_status = "retained_package_artifact"
    else:
        # Evidence removal is a recoverable trash operation. Keep the object in
        # storage until a separately governed retention purge exists; deleting
        # S3 here made the soft-deleted database row impossible to restore.
        file.delete_storage_status = "retained_soft_delete"
    file.shares.clear()
    # A restored file must not silently regain access through a no-login share
    # that existed before it was moved to Deleted files. Restoring returns the
    # evidence to the bucket only; sharing must always be granted explicitly.
    file.public_shares.clear()
    file.vendor_access.clear()
    await _recalculate_requested_document_status(db, file.requested_document_id)
    await _log(
        db,
        bucket_id,
        "file_deleted",
        request=request,
        user=user,
        target_type="file",
        target_id=str(file.id),
        detail=f"{file.file_name} | storage={file.delete_storage_status}",
    )
    await db.flush()
    return await profiles.affected_profiles_for_file(db, file)


@router.delete("/admin/{bucket_id}/files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin_file(
    bucket_id: UUID,
    file_id: UUID,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> None:
    await _load_bucket_or_404(db, bucket_id)
    rows = await _files_for_removal(db, bucket_id, [file_id])
    file = rows[0] if rows else None
    if file is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    if file.deleted_at is not None:
        return
    if file.id in await _retained_financial_version_files(db, [file.id]):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "Saved financial versions are kept in History. Correct the form and save a new version to update it.")
    if await retention_holds.is_effective_file_soft_deletion_prohibited(db, file):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This ACH or agreement artifact is protected by retention or legal hold",
        )
    affected_profiles = await _soft_delete_file(db, bucket_id, file, request=request, user=user)
    await capital_readiness.advisory_recompute_profiles(
        db,
        affected_profiles,
        event_key=f"file-deleted:{file.id}:{file.deleted_at.isoformat()}",
    )
    await db.commit()


@router.post("/admin/{bucket_id}/selected-files/remove", response_model=BucketFilesRemoveResult)
async def remove_admin_files(
    bucket_id: UUID,
    payload: BucketFileSelection,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketFilesRemoveResult:
    """Move the checked files to Removed files in one request.

    Files under retention or legal hold stay and are reported, as are ids that
    are no longer in the room; everything else moves together, so one refusal
    never leaves the operator guessing which half was applied.
    """

    await _load_bucket_or_404(db, bucket_id)
    wanted = list(dict.fromkeys(payload.file_ids))
    by_id = {row.id: row for row in await _files_for_removal(db, bucket_id, wanted)}
    retained_financial = await _retained_financial_version_files(db, wanted)
    now = _now()
    removed: list[UUID] = []
    blocked: list[BucketFileRemovalBlocked] = []
    missing: list[UUID] = []
    affected: dict[UUID, ApplicationProfile] = {}
    for file_id in wanted:
        file = by_id.get(file_id)
        if file is None or file.deleted_at is not None:
            missing.append(file_id)
            continue
        if file_id in retained_financial:
            blocked.append(BucketFileRemovalBlocked(file_id=file.id, file_name=file.file_name,
                                                   reason="Saved financial versions are kept in History; save a corrected version instead."))
            continue
        if await retention_holds.is_effective_file_soft_deletion_prohibited(db, file):
            blocked.append(
                BucketFileRemovalBlocked(
                    file_id=file.id,
                    file_name=file.file_name,
                    reason="Protected by retention or legal hold",
                )
            )
            continue
        touched = await _soft_delete_file(db, bucket_id, file, request=request, user=user, at=now)
        for profile in touched:
            affected[profile.id] = profile
        removed.append(file.id)
    if removed:
        await capital_readiness.advisory_recompute_profiles(
            db,
            list(affected.values()),
            event_key=f"files-removed:{bucket_id}:{now.isoformat()}",
        )
    await db.commit()
    return BucketFilesRemoveResult(removed=removed, blocked=blocked, missing=missing)


def _attachment_disposition(name: str) -> str:
    fallback = name.encode("ascii", "ignore").decode("ascii")
    fallback = fallback.replace("\\", "\\\\").replace('"', '\\"') or "download.zip"
    return f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{quote(name, safe="")}'


@router.post("/admin/{bucket_id}/selected-files/archive")
async def archive_admin_files(
    bucket_id: UUID,
    payload: BucketFileSelection,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Download the checked files as one zip. Archived rooms stay readable."""

    from app.services import ach_fee_workflow

    bucket = await _load_bucket_or_404(db, bucket_id, include_archived=True)
    wanted = list(dict.fromkeys(payload.file_ids))
    rows = await db.execute(
        select(BucketFile).where(BucketFile.bucket_id == bucket_id, BucketFile.id.in_(wanted))
    )
    by_id = {
        row.id: row
        for row in rows.scalars().all()
        if row.status == "uploaded" and row.deleted_at is None
    }
    gone = [file_id for file_id in wanted if file_id not in by_id]
    if gone:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"{len(gone)} of the selected files are no longer in this room. "
            "Refresh the room and check them again.",
        )
    files = [by_id[file_id] for file_id in wanted]
    protected_bytes: dict[UUID, bytes] = {}
    for file in files:
        if file.retention_class not in PROTECTED_RETENTION_CLASSES:
            continue
        verified = await ach_fee_workflow.verified_protected_bytes(file)
        if verified is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"{file.file_name} failed its integrity check and was not packaged.",
            )
        protected_bytes[file.id] = verified
    storage_bucket, _, _ = _bucket_storage_config()

    def read_bytes(file: BucketFile) -> bytes:
        if file.id in protected_bytes:
            return protected_bytes[file.id]
        params: dict[str, str] = {"Bucket": storage_bucket, "Key": file.s3_key}
        if file.s3_version_id:
            params["VersionId"] = file.s3_version_id
        return _s3_client().get_object(**params)["Body"].read()

    try:
        result = await run_in_threadpool(bucket_file_archive.build_archive, files, read_bytes)
    except bucket_file_archive.ArchiveTooLargeError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - storage trouble is reported, not raised
        logger.warning("files archive: bucket=%s could not be read: %s", bucket_id, exc)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "A selected file could not be read from storage right now. Try again in a moment.",
        ) from exc
    archive_name = bucket_file_archive.archive_file_name(bucket.name)
    for file in files:
        await _log(
            db,
            bucket_id,
            "file_archive_downloaded",
            request=request,
            user=user,
            target_type="file",
            target_id=str(file.id),
            detail=f"{file.file_name} | {archive_name}",
        )
    await db.commit()
    return Response(
        content=result.data,
        media_type="application/zip",
        headers={
            "Content-Disposition": _attachment_disposition(archive_name),
            "Cache-Control": "no-store",
            "X-Files-Packaged": str(result.files_packaged),
        },
    )


@router.get("/admin/{bucket_id}/deleted-files", response_model=list[BucketFileRead])
async def list_deleted_admin_files(
    bucket_id: UUID,
    _: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> list[BucketFile]:
    await _load_bucket_or_404(db, bucket_id, include_archived=True)
    return list(
        (
            await db.execute(
                select(BucketFile)
                .where(
                    BucketFile.bucket_id == bucket_id,
                    BucketFile.deleted_at.is_not(None),
                )
                .order_by(BucketFile.deleted_at.desc(), BucketFile.created_at.desc())
            )
        ).scalars().all()
    )


@router.post(
    "/admin/{bucket_id}/files/{file_id}/restore",
    response_model=BucketFileRead,
)
async def restore_admin_file(
    bucket_id: UUID,
    file_id: UUID,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketFile:
    await _load_bucket_or_404(db, bucket_id)
    file = await db.get(BucketFile, file_id)
    if file is None or file.bucket_id != bucket_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    if file.deleted_at is None:
        return file
    if file.delete_storage_status not in {
        "retained_soft_delete",
        "retained_package_artifact",
    }:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This historical file predates recovery retention and its stored bytes are unavailable",
        )

    # Do not claim recovery until the exact retained object/version is known to
    # exist.  This provider call is bounded and runs outside the event loop.
    await _verify_files_before_restore([file])

    prior_storage_status = file.delete_storage_status
    file.deleted_at = None
    file.deleted_by_user_id = None
    file.delete_storage_status = None
    await _recalculate_requested_document_status(db, file.requested_document_id)
    await _log(
        db,
        bucket_id,
        "file_restored",
        request=request,
        user=user,
        target_type="file",
        target_id=str(file.id),
        detail=f"{file.file_name} | storage={prior_storage_status}",
    )
    await db.flush()
    affected_profiles = await profiles.affected_profiles_for_file(db, file)
    # updated_at is server-generated (onupdate) and expired by the flush above;
    # reading it here would lazy-load outside the async context and 500 the
    # restore. Stamp the event from the clock instead.
    await capital_readiness.advisory_recompute_profiles(
        db,
        affected_profiles,
        event_key=f"file-restored:{file.id}:{_now().isoformat()}",
    )
    await db.commit()
    await db.refresh(file)
    return file


@router.get("/admin/{bucket_id}/files/{file_id}/url", response_model=BucketFileUrl)
async def admin_file_url(
    bucket_id: UUID,
    file_id: UUID,
    request: Request,
    download: bool = False,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketFileUrl:
    file = await db.get(BucketFile, file_id)
    if file is None or file.bucket_id != bucket_id or file.status != "uploaded" or file.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    disposition = "attachment" if download else "inline"
    await _log(db, bucket_id, "file_download_url_created" if download else "file_preview_url_created", request=request, user=user, target_type="file", target_id=str(file.id), detail=file.file_name)
    await db.commit()
    if file.retention_class in PROTECTED_RETENTION_CLASSES:
        from app.services import ach_fee_workflow

        url = await ach_fee_workflow.verified_protected_download_url(
            file,
            download_filename=file.file_name if download else None,
            ttl_seconds=900,
        )
    else:
        url = _download_url(
            file.s3_key,
            file_name=file.file_name,
            disposition=disposition,
            content_type=file.content_type,
            version_id=file.s3_version_id,
        )
    return BucketFileUrl(url=url, expires_in=900)


@router.get("/admin/{bucket_id}/files/{file_id}/versions", response_model=BucketDocumentHistoryRead)
async def admin_document_versions(
    bucket_id: UUID, file_id: UUID, user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketDocumentHistoryRead:
    await _load_bucket_or_404(db, bucket_id)
    return await document_versions.history(db, bucket_id, file_id, can_upload=True, can_preview=True)


@router.post("/request/{token}/files/{file_id}/versions", response_model=BucketDocumentHistoryRead)
async def request_document_versions(
    token: str, file_id: UUID, payload: BucketRequestAccessRequest,
    request: Request, db: AsyncSession = Depends(get_db),
) -> BucketDocumentHistoryRead:
    link = await _load_upload_link_or_404(db, token)
    _require_upload_passcode(link)
    if not _verify_passcode(payload.passcode or "", link.passcode_hash, attempt_scope=_client_ip(request) or "unknown"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid access code")
    return await document_versions.history(db, link.bucket_id, file_id, can_upload=True, can_preview=False)


@router.get("/admin/{bucket_id}/files/{file_id}/review", response_model=BucketFileReviewRead)
async def admin_file_review(
    bucket_id: UUID,
    file_id: UUID,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketFileReviewRead:
    await _load_bucket_or_404(db, bucket_id, include_archived=True)
    file = await db.get(BucketFile, file_id)
    if file is None or file.bucket_id != bucket_id or file.status != "uploaded" or file.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    annotations = await _file_annotations(db, bucket_id, file_id)
    await _log(db, bucket_id, "file_review_opened", request=request, user=user, target_type="file", target_id=str(file.id), detail=file.file_name)
    await db.commit()
    return await _review_with_sheets(file, annotations)


@router.post("/admin/{bucket_id}/files/{file_id}/annotations", response_model=BucketFileAnnotationRead)
async def create_admin_file_annotation(
    bucket_id: UUID,
    file_id: UUID,
    payload: BucketFileAnnotationCreate,
    request: Request,
    user: User = Depends(require_role(Role.SUPER_ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> BucketFileAnnotation:
    bucket = await _load_bucket_or_404(db, bucket_id, include_archived=True)
    if bucket.archived_at is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Archived Buckets are read-only. Restore the Bucket before adding annotations.",
        )
    file = await db.get(BucketFile, file_id)
    if file is None or file.bucket_id != bucket_id or file.status != "uploaded" or file.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    annotation = BucketFileAnnotation(
        bucket_id=bucket_id,
        file_id=file_id,
        page_number=payload.page_number,
        x=payload.x,
        y=payload.y,
        width=payload.width,
        height=payload.height,
        comment=payload.comment.strip(),
        author_name=user.name or user.email or "Super Admin",
        author_role=user.role,
    )
    db.add(annotation)
    await db.flush()
    await _log(db, bucket_id, "file_annotation_created", request=request, user=user, target_type="file", target_id=str(file.id), detail=file.file_name)
    await db.commit()
    await db.refresh(annotation)
    return annotation


@router.get("/vendor", response_model=list[BucketVendorBucketRead])
async def list_vendor_buckets(
    user: User = Depends(require_role(Role.VENDOR)),
    db: AsyncSession = Depends(get_db),
) -> list[BucketVendorBucketRead]:
    rows = (
        await db.execute(
            select(BucketVendorAccess)
            .where(BucketVendorAccess.vendor_user_id == user.id)
            .options(
                selectinload(BucketVendorAccess.vendor),
                selectinload(
                    BucketVendorAccess.files.and_(_selected_access_file_clause())
                ),
                selectinload(BucketVendorAccess.bucket).selectinload(
                    Bucket.files.and_(_active_access_file_clause())
                ),
            )
            .order_by(BucketVendorAccess.created_at.desc())
        )
    ).scalars().all()
    output: list[BucketVendorBucketRead] = []
    for access in rows:
        if access.bucket.archived_at is not None or not _is_active(access.status, access.expires_at):
            continue
        files = _vendor_access_files(access)
        bucket = BucketVendorBucketRead.model_validate(access.bucket)
        bucket.file_count = len(files)
        bucket.uploaded_file_count = len(files)
        bucket.vendor_access = _vendor_access_read(access)
        output.append(bucket)
    return output


@router.get("/vendor/{bucket_id}", response_model=BucketVendorAccessReadResponse)
async def get_vendor_bucket(
    bucket_id: UUID,
    request: Request,
    user: User = Depends(require_role(Role.VENDOR)),
    db: AsyncSession = Depends(get_db),
) -> BucketVendorAccessReadResponse:
    access = await _load_vendor_access_or_404(db, bucket_id, user)
    access.last_accessed_at = _now()
    access.view_count += 1
    files: list[BucketShareFileRead] = []
    for file in _vendor_access_files(access):
        item = BucketShareFileRead.model_validate(file)
        if access.can_preview:
            item.preview_url = _download_url(
                file.s3_key,
                file_name=file.file_name,
                disposition="inline",
                content_type=file.content_type,
                version_id=getattr(file, "s3_version_id", None),
            )
        if access.can_download:
            item.download_url = _download_url(
                file.s3_key,
                file_name=file.file_name,
                disposition="attachment",
                version_id=getattr(file, "s3_version_id", None),
            )
        files.append(item)
    notes = [
        note for note in access.bucket.notes
        if not internal_note_ai.private_channel(note)
        and (note.visibility == "shared" or note.vendor_access_id == access.id or access.can_see_internal_notes)
    ]
    review = await latest_review(db, access.bucket_id)
    tasks = await visible_action_items(db, access.bucket_id, route="vendor", vendor_access_id=access.id, approved_only=True) if access.can_view_ai_tasks else []
    await _log(
        db,
        access.bucket_id,
        "vendor_bucket_accessed",
        request=request,
        user=user,
        actor_role="vendor",
        target_type="vendor_access",
        target_id=str(access.id),
    )
    await db.commit()
    bucket = BucketRead.model_validate(access.bucket)
    bucket.file_count = len(files)
    bucket.uploaded_file_count = len(files)
    return BucketVendorAccessReadResponse(
        bucket=bucket,
        vendor_access=_vendor_access_read(access),
        files=files,
        notes=[BucketNoteRead.model_validate(note) for note in notes],
        ai_summary=vendor_visible_summary(review, access) if access.can_view_ai_summary else None,
        ai_tasks=[BucketAIActionItemRead.model_validate(item) for item in tasks],
    )


@router.get("/vendor/{bucket_id}/ai-summary", response_model=BucketAISummaryRead)
async def vendor_ai_summary(
    bucket_id: UUID,
    user: User = Depends(require_role(Role.VENDOR)),
    db: AsyncSession = Depends(get_db),
) -> BucketAISummaryRead:
    access = await _load_vendor_access_or_404(db, bucket_id, user)
    if not access.can_view_ai_summary:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "AI summary is disabled for this vendor access")
    return BucketAISummaryRead(summary=vendor_visible_summary(await latest_review(db, access.bucket_id), access))


@router.get("/vendor/{bucket_id}/ai-tasks", response_model=list[BucketAIActionItemRead])
async def vendor_ai_tasks(
    bucket_id: UUID,
    user: User = Depends(require_role(Role.VENDOR)),
    db: AsyncSession = Depends(get_db),
) -> list[BucketAIActionItem]:
    access = await _load_vendor_access_or_404(db, bucket_id, user)
    if not access.can_view_ai_tasks:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "AI tasks are disabled for this vendor access")
    return await visible_action_items(db, access.bucket_id, route="vendor", vendor_access_id=access.id, approved_only=True)


@router.post("/vendor/{bucket_id}/ai-chat", response_model=BucketAIChatResponse)
async def vendor_ai_chat(
    bucket_id: UUID,
    payload: BucketAIChatMessageCreate,
    request: Request,
    user: User = Depends(require_role(Role.VENDOR)),
    db: AsyncSession = Depends(get_db),
) -> BucketAIChatResponse:
    access = await _load_vendor_access_or_404(db, bucket_id, user)
    if not access.can_use_ai_chat:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "AI chat is disabled for this vendor access")
    messages, proposals, _ = await create_chat_reply(
        db,
        bucket=access.bucket,
        audience="vendor",
        message=payload.message,
        actor_name=user.name or user.email,
        user=user,
        vendor_access=access,
    )
    if not access.can_propose_tasks:
        for item in proposals:
            item.status = "discarded"
            item.completed_at = datetime.now(UTC)
        proposals = []
    await _log(
        db,
        access.bucket_id,
        "vendor_ai_chat",
        request=request,
        user=user,
        actor_role="vendor",
        target_type="vendor_access",
        target_id=str(access.id),
        detail=payload.message[:180],
    )
    if proposals:
        await _log(
            db,
            access.bucket_id,
            "vendor_task_proposed",
            request=request,
            user=user,
            actor_role="vendor",
            target_type="vendor_access",
            target_id=str(access.id),
            detail=f"{len(proposals)} proposed task{'s' if len(proposals) != 1 else ''}",
        )
    await db.commit()
    return BucketAIChatResponse(
        messages=[BucketAIMessageRead.model_validate(message) for message in messages],
        proposed_action_items=[BucketAIActionItemRead.model_validate(item) for item in proposals],
    )


@router.get("/vendor/{bucket_id}/files/{file_id}/review", response_model=BucketFileReviewRead)
async def vendor_file_review(
    bucket_id: UUID,
    file_id: UUID,
    request: Request,
    user: User = Depends(require_role(Role.VENDOR)),
    db: AsyncSession = Depends(get_db),
) -> BucketFileReviewRead:
    access = await _load_vendor_access_or_404(db, bucket_id, user)
    if not access.can_preview:
        await _log(db, bucket_id, "vendor_file_review_denied", request=request, user=user, actor_role="vendor", target_type="file", target_id=str(file_id), detail="preview disabled")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Preview is disabled for this vendor access")
    file = _file_belongs_to_vendor_access(access, file_id)
    if file is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    annotations = await _file_annotations(db, bucket_id, file_id)
    await _log(db, bucket_id, "vendor_file_previewed", request=request, user=user, actor_role="vendor", target_type="file", target_id=str(file.id), detail=file.file_name)
    await db.commit()
    return await _review_with_sheets(file, annotations, preview=True)


@router.post("/vendor/{bucket_id}/files/{file_id}/download", response_model=BucketFileUrl)
async def vendor_file_download(
    bucket_id: UUID,
    file_id: UUID,
    request: Request,
    user: User = Depends(require_role(Role.VENDOR)),
    db: AsyncSession = Depends(get_db),
) -> BucketFileUrl:
    access = await _load_vendor_access_or_404(db, bucket_id, user)
    file = _file_belongs_to_vendor_access(access, file_id)
    if file is None:
        await _log(db, bucket_id, "vendor_file_download_denied", request=request, user=user, actor_role="vendor", target_type="file", target_id=str(file_id), detail="file not assigned")
        await db.commit()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    if not access.can_download:
        await _log(db, bucket_id, "vendor_file_download_denied", request=request, user=user, actor_role="vendor", target_type="file", target_id=str(file.id), detail=file.file_name)
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Download is disabled for this vendor access")
    access.download_count += 1
    await _log(db, bucket_id, "vendor_file_download_requested", request=request, user=user, actor_role="vendor", target_type="file", target_id=str(file.id), detail=file.file_name)
    await db.commit()
    return BucketFileUrl(
        url=_download_url(
            file.s3_key,
            file_name=file.file_name,
            disposition="attachment",
            version_id=getattr(file, "s3_version_id", None),
        ),
        expires_in=900,
    )


@router.post("/vendor/{bucket_id}/files/{file_id}/annotations", response_model=BucketFileAnnotationRead)
async def create_vendor_file_annotation(
    bucket_id: UUID,
    file_id: UUID,
    payload: BucketFileAnnotationCreate,
    request: Request,
    user: User = Depends(require_role(Role.VENDOR)),
    db: AsyncSession = Depends(get_db),
) -> BucketFileAnnotation:
    access = await _load_vendor_access_or_404(db, bucket_id, user)
    if not access.can_preview or not access.can_add_notes:
        await _log(db, bucket_id, "vendor_file_annotation_denied", request=request, user=user, actor_role="vendor", target_type="file", target_id=str(file_id), detail="preview or notes disabled")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Annotations are disabled for this vendor access")
    file = _file_belongs_to_vendor_access(access, file_id)
    if file is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    annotation = BucketFileAnnotation(
        bucket_id=bucket_id,
        file_id=file_id,
        vendor_access_id=access.id,
        page_number=payload.page_number,
        x=payload.x,
        y=payload.y,
        width=payload.width,
        height=payload.height,
        comment=payload.comment.strip(),
        author_name=user.name or user.email,
        author_role="vendor",
    )
    db.add(annotation)
    await db.flush()
    await _log(db, bucket_id, "vendor_file_annotation_created", request=request, user=user, actor_role="vendor", target_type="file", target_id=str(file.id), detail=file.file_name)
    await db.commit()
    await db.refresh(annotation)
    return annotation


@router.post("/vendor/{bucket_id}/notes", response_model=BucketNoteRead)
async def create_vendor_note(
    bucket_id: UUID,
    payload: BucketNoteCreate,
    request: Request,
    user: User = Depends(require_role(Role.VENDOR)),
    db: AsyncSession = Depends(get_db),
) -> BucketNote:
    access = await _load_vendor_access_or_404(db, bucket_id, user)
    if not access.can_add_notes:
        await _log(db, bucket_id, "vendor_note_denied", request=request, user=user, actor_role="vendor", target_type="vendor_access", target_id=str(access.id), detail="notes disabled")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Notes are disabled for this vendor access")
    note = BucketNote(
        bucket_id=bucket_id,
        vendor_access_id=access.id,
        author_name=user.name or user.email,
        author_role="vendor",
        visibility="shared",
        content=payload.content,
    )
    db.add(note)
    await db.flush()
    await _log(db, bucket_id, "vendor_note_created", request=request, user=user, actor_role="vendor", target_type="note", target_id=str(note.id))
    await db.commit()
    await db.refresh(note)
    return note


@router.get("/request/{token}", response_model=BucketRequestInfoRead)
async def request_link_info(token: str, db: AsyncSession = Depends(get_db)) -> BucketRequestInfoRead:
    link = await _load_upload_link_or_404(db, token)
    # Only public display context crosses the PIN gate. Both IDs must bind the
    # intake to this exact room; a supporting link cannot inherit blueprint mode.
    context = (await db.execute(
        select(ApplicationProfile.communication_locale,
               PublicUnderwritingIntake.preferred_language,
               PublicUnderwritingIntake.intake_state["experience_mode"].astext)
        .select_from(PublicUnderwritingIntake)
        .outerjoin(ApplicationProfile, and_(
            ApplicationProfile.intake_id == PublicUnderwritingIntake.id,
            ApplicationProfile.primary_bucket_id == link.bucket_id))
        .where(PublicUnderwritingIntake.bucket_id == link.bucket_id,
               PublicUnderwritingIntake.bucket_upload_link_id == link.id,
               PublicUnderwritingIntake.archived_at.is_(None))
        .order_by(PublicUnderwritingIntake.created_at.desc()).limit(1)
    )).first()
    if context is not None:
        profile_locale, intake_locale, experience_mode = context
    else:
        profile_locale = (await db.execute(select(ApplicationProfile.communication_locale)
            .where(ApplicationProfile.primary_bucket_id == link.bucket_id)
            .order_by(ApplicationProfile.created_at.desc()).limit(1))).scalar_one_or_none()
        intake_locale, experience_mode = None, "application"
    locale = profile_locale if profile_locale in {"en", "es"} else intake_locale
    return BucketRequestInfoRead(
        locale=locale if locale in {"en", "es"} else "en",
        experience_mode="blueprint" if experience_mode == "blueprint" else "application",
        bucket=BucketRequestBucketRead(name=link.bucket.name, client_name=link.bucket.client_name, purpose=link.bucket.purpose),
        recipient_name=link.recipient_name,
        recipient_email=link.recipient_email,
        requires_passcode=bool(link.passcode_hash),
        status=link.status,
    )


async def _request_uploaded_file_reads(
    db: AsyncSession,
    bucket_id: UUID,
    files: list[BucketFile],
) -> list[BucketRequestUploadedFileRead]:
    protected, requests, analysis_states = await locked_file_requests.password_protection_for_files(
        db,
        bucket_id=bucket_id,
        files=files,
    )
    reads: list[BucketRequestUploadedFileRead] = []
    for file in files:
        request_state = requests.get(file.id)
        analysis_state = analysis_states[file.id]
        reads.append(
            BucketRequestUploadedFileRead.model_validate(file).model_copy(
                update={
                    "is_password_protected": file.id in protected,
                    "unlocked_copy_request": (
                        UnlockedCopyRequestStateRead(
                            requested_document_id=request_state.requested_document_id,
                            request_status=request_state.request_status,
                            delivery_id=request_state.delivery_id,
                            delivery_status=request_state.delivery_status,
                            requested_at=request_state.requested_at,
                            last_delivery_at=request_state.last_delivery_at,
                            replacement_review_state=request_state.replacement_review_state,
                        )
                        if request_state
                        else None
                    ),
                    "analysis_status": analysis_state.analysis_status,
                    "analysis_reason_code": analysis_state.analysis_reason_code,
                    "analysis_classification": analysis_state.analysis_classification,
                    "analysis_review_state": analysis_state.analysis_review_state,
                }
            )
        )
    return reads


def _public_requested_document_read(
    document: BucketRequestedDocument,
    uploaded_files: list[BucketRequestUploadedFileRead],
) -> BucketRequestedDocumentRead:
    from app.services import document_signature
    from app.services.public_identifiers import public_requirement_key

    metadata = locked_file_requests.public_request_metadata(document, uploaded_files)
    # The words the signature will certify, shown verbatim: a credit
    # authorization with no text of its own certifies the server's default,
    # so the page must show that one rather than a shorter copy of its own.
    certified = document.signature_document_text or (
        document_signature.credit_authorization_document_text()
        if document.requires_signature and document.signature_kind == "credit_authorization"
        else None
    )
    return BucketRequestedDocumentRead.model_validate(document).model_copy(
        update={
            # requirement_source may carry provenance and fingerprints intended
            # only for staff/audit consumers. The explicit fields below are
            # the complete public replacement-request contract.
            "requirement_source": None,
            "requirement_key": (
                None
                if metadata["request_kind"]
                else public_requirement_key(document.requirement_key)
            ),
            "signature_document_text": certified,
            "signature_document_sha256": (
                document_signature.document_hash(certified) if document.requires_signature and certified else None
            ),
            **metadata,
        }
    )


async def _require_request_access_passcode(
    db: AsyncSession,
    link: BucketUploadLink,
    payload: BucketRequestAccessRequest,
    request: Request,
) -> None:
    _require_upload_passcode(link)
    if _verify_passcode(
        payload.passcode,
        link.passcode_hash,
        attempt_scope=_client_ip(request) or "unknown",
    ):
        return
    # Failed attempts remain security-audited on both initial access and the
    # no-write polling endpoint. Only successful refreshes are silent.
    await _log(db, link.bucket_id, "upload_passcode_failed", request=request, actor_name=link.recipient_name, actor_role="uploader", target_type="upload_link", target_id=str(link.id))
    await db.commit()
    raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid access code")


async def _request_access_read(
    db: AsyncSession,
    link: BucketUploadLink,
) -> BucketRequestAccessRead:
    files = sorted(
        (
            file
            for file in link.bucket.files
            if file.status == "uploaded"
            and file.deleted_at is None
            and not is_offer_document(file)
            and not provenance.is_internal_package_output(file)
        ),
        key=lambda file: file.created_at,
        reverse=True,
    )
    review = await latest_review(db, link.bucket_id)
    profile = (
        (
            await db.execute(
                select(ApplicationProfile)
                .where(ApplicationProfile.primary_bucket_id == link.bucket_id)
                .order_by(ApplicationProfile.created_at.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    payment_documents_visible = False
    if profile is not None:
        # A bucket may have several upload invitations for accountants,
        # assistants, or other collaborators.  Those links can contribute
        # ordinary requested documents, but only the canonical client-owned
        # room may see payment agreements and retained ACH evidence.
        from app.services import payments as payment_service

        try:
            await payment_service.assert_payment_room_identity(
                db, link=link, profile=profile
            )
        except HTTPException:
            payment_documents_visible = False
        else:
            payment_documents_visible = True
    if not payment_documents_visible:
        files = [
            file
            for file in files
            if file.retention_class not in PROTECTED_RETENTION_CLASSES
            and file.source_detail != "payment_agreement"
        ]
    room_kind = await _request_room_kind(db, link.bucket_id, profile)
    evidence_banking_summary = (
        await profiles.client_evidence_banking_summary(db, profile)
        if profile is not None
        else None
    )
    requested_documents = list(
        (
            await db.execute(
                select(BucketRequestedDocument)
                .where(BucketRequestedDocument.bucket_id == link.bucket_id)
                .order_by(
                    BucketRequestedDocument.created_at.asc(),
                    BucketRequestedDocument.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    file_reads = await _request_uploaded_file_reads(db, link.bucket_id, files)
    current_requested_documents = await locked_file_requests.current_public_request_documents(
        db, requested_documents
    )
    capabilities = []
    if profile is not None and profile.funding_category == "merchant_cash_advance" and profile.intake_id:
        from app.models.public_underwriting_intake import PublicUnderwritingIntake

        canonical = (await db.execute(select(PublicUnderwritingIntake.id).where(
            PublicUnderwritingIntake.id == profile.intake_id,
            PublicUnderwritingIntake.bucket_id == link.bucket_id,
            PublicUnderwritingIntake.bucket_upload_link_id == link.id,
            PublicUnderwritingIntake.variant == "main_street_v1",
            PublicUnderwritingIntake.intake_state["funding_intent"].astext == "merchant_cash_advance",
        ))).scalar_one_or_none()
        if canonical is not None and link.can_use_ai_chat:
            capabilities = ["mca_ai_review"]
    elif profile is not None and profile.funding_category == "working_capital" and profile.intake_id:
        from app.models.public_underwriting_intake import PublicUnderwritingIntake

        canonical = (await db.execute(select(PublicUnderwritingIntake.id).where(
            PublicUnderwritingIntake.id == profile.intake_id,
            PublicUnderwritingIntake.bucket_id == link.bucket_id,
            PublicUnderwritingIntake.bucket_upload_link_id == link.id,
            PublicUnderwritingIntake.variant == "main_street_v1",
            PublicUnderwritingIntake.intake_state["funding_goal"].astext == "term_loan",
        ))).scalar_one_or_none()
        if canonical is not None and link.can_use_ai_chat:
            capabilities = ["business_ai_review"]
    blueprint_mode = False
    if profile is not None and profile.intake_id:
        from app.models.public_underwriting_intake import PublicUnderwritingIntake
        blueprint_intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
        blueprint_mode = bool(blueprint_intake and blueprint_intake.bucket_id == link.bucket_id
            and blueprint_intake.bucket_upload_link_id == link.id
            and (blueprint_intake.intake_state or {}).get("experience_mode") == "blueprint")
        if blueprint_mode:
            from app.services.blueprint_verification import require_sms

            require_sms(blueprint_intake)
            capabilities = ["blueprint", "documents", "business_banking"]
            payment_documents_visible = False
    if not blueprint_mode and payment_documents_visible and secure_ssns.configured():
        capabilities.append("secure_ssns")
    return BucketRequestAccessRead(
        locale=profile.communication_locale if profile is not None and profile.communication_locale in {"en", "es"} else "en",
        capabilities=capabilities,
        room_kind=room_kind,
        bucket=BucketRequestBucketRead(name=link.bucket.name, client_name=link.bucket.client_name, purpose=link.bucket.purpose),
        recipient_name=link.recipient_name,
        recipient_email=link.recipient_email,
        allow_notes=link.allow_notes,
        can_use_ai_chat=link.can_use_ai_chat,
        can_view_ai_tasks=link.can_view_ai_tasks,
        passcode_needs_setup=getattr(link, "passcode_set_by_client_at", None) is None,
        requested_documents=[
            _public_requested_document_read(d, file_reads)
            for d in current_requested_documents
            if (is_open_request(d) or d.status == "uploaded")
            and (not blueprint_mode or not d.signature_kind)
            and (
                payment_documents_visible
                or d.signature_kind != "success_fee_agreement"
            )
        ],
        files=file_reads,
        ai_summary=upload_link_visible_summary(review, link.bucket),
        evidence_banking_summary=evidence_banking_summary,
    )


async def _request_room_kind(
    db: AsyncSession,
    bucket_id: UUID,
    profile: ApplicationProfile | None,
) -> str:
    """Resolve the public room backend once, after the PIN has been verified.

    Application profiles are authoritative when present.  Older Dealer OS
    rooms can predate their unified profile, so they need the small legacy
    lookup before falling back to an upload-only room.
    """

    if profile is not None:
        return "dealer" if profile.dealer_id is not None else "application"
    dealer_id = (
        await db.execute(
            select(DealerBusiness.id)
            .where(DealerBusiness.bucket_id == bucket_id)
            .limit(1)
        )
    ).scalar_one_or_none()
    return "dealer" if dealer_id is not None else "basic"


@router.post("/request/{token}/access", response_model=BucketRequestAccessRead)
async def request_link_access(
    token: str,
    payload: BucketRequestAccessRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketRequestAccessRead:
    link = await _load_upload_link_or_404(db, token)
    await _require_request_access_passcode(db, link, payload, request)
    await _log(db, link.bucket_id, "upload_link_accessed", request=request, actor_name=link.recipient_name, actor_email=link.recipient_email, actor_role="uploader", target_type="upload_link", target_id=str(link.id))
    result = await _request_access_read(db, link)
    await db.commit()
    return result


@router.post("/request/{token}/status", response_model=BucketRequestAccessRead)
async def request_link_status(
    token: str,
    payload: BucketRequestAccessRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketRequestAccessRead:
    """Refresh a verified room without writing a successful-access audit row."""

    link = await _load_upload_link_or_404(db, token)
    await _require_request_access_passcode(db, link, payload, request)
    return await _request_access_read(db, link)


@router.post("/request/{token}/passcode", response_model=BucketRequestPasscodeChanged)
async def request_link_choose_passcode(
    token: str,
    payload: BucketRequestPasscodeChange,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketRequestPasscodeChanged:
    """The client replaces the generated room PIN with six digits of their own.

    The current PIN proves they are in the room. The new one is held to the
    rules a dealer room already applies (six digits, nothing trivial, not the
    one we sent) and stored the same way, so staff recovery keeps working.
    Until this is done the room keeps offering it: a PIN the client chose is
    one they can come back with.
    """
    link = await _load_upload_link_or_404(db, token)
    # Serialize the current credential proof with its replacement. A second
    # tab must not authenticate against the invitation that the first tab
    # already replaced with the client's own PIN.
    await db.refresh(link, with_for_update=True)
    client_room.require_room_access(link)
    if not client_room.passcode_needs_setup(link) and _verify_passcode(
        payload.new_passcode, link.passcode_hash, attempt_scope=_client_ip(request) or "unknown",
    ):
        await db.commit()
        return BucketRequestPasscodeChanged(ok=True, passcode_needs_setup=False)
    await _require_request_access_passcode(db, link, payload, request)
    problem = client_room.passcode_problem(payload.new_passcode, payload.passcode)
    if problem:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, problem)
    await client_room.set_passcode(db, link, payload.new_passcode)
    await _log(db, link.bucket_id, "room_passcode_chosen", request=request, actor_name=link.recipient_name, actor_email=link.recipient_email, actor_role="uploader", target_type="upload_link", target_id=str(link.id))
    await db.commit()
    return BucketRequestPasscodeChanged(ok=True, passcode_needs_setup=False)


@router.post("/request/{token}/upload-init", response_model=BucketFileUploadInitResponse)
async def request_upload_init(
    token: str,
    payload: BucketFileUploadInit,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketFileUploadInitResponse:
    link = await _load_upload_link_or_404(db, token)
    from app.services.arf_channel import require_bucket_hosted_permission

    await require_bucket_hosted_permission(db, link.bucket_id, capability="document_sharing")
    _require_upload_passcode(link)
    if not _verify_passcode(payload.passcode or "", link.passcode_hash, attempt_scope=_client_ip(request) or "unknown"):
        await _log(db, link.bucket_id, "upload_passcode_failed", request=request, actor_name=payload.uploader_name or link.recipient_name, actor_email=str(payload.uploader_email) if payload.uploader_email else link.recipient_email, actor_role="uploader", target_type="upload_link", target_id=str(link.id), detail=payload.file_name)
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid access code")
    client_room.require_passcode_setup(link)
    if payload.requested_document_id:
        req = await db.get(BucketRequestedDocument, payload.requested_document_id)
        if (
            req is None
            or req.bucket_id != link.bucket_id
            or req.status == "not_applicable"
        ):
            await _log(db, link.bucket_id, "file_upload_failed", request=request, actor_name=payload.uploader_name, actor_email=str(payload.uploader_email) if payload.uploader_email else None, actor_role="uploader", target_type="requested_document", target_id=str(payload.requested_document_id), detail="requested document is no longer active")
            await db.commit()
            raise _stale_requested_document_error(
                "This document request is no longer active. Refresh the application room and choose the current request."
            )
        try:
            await locked_file_requests.require_current_unlocked_copy_upload_target(
                db, req, for_update=True
            )
        except locked_file_requests.StaleUnlockedCopyRequest as exc:
            await _log(db, link.bucket_id, "file_upload_failed", request=request, actor_name=payload.uploader_name, actor_email=str(payload.uploader_email) if payload.uploader_email else None, actor_role="uploader", target_type="requested_document", target_id=str(req.id), detail="stale unlocked-copy request")
            await db.commit()
            raise _stale_requested_document_error(str(exc)) from exc
    else:
        req = None
    if (getattr(link.bucket, "ai_context", None) or {}).get("experience_mode") == "blueprint":
        from app.services.blueprint_verification import mobile as is_mobile_playbook

        intake = (await db.execute(select(PublicUnderwritingIntake).where(
            PublicUnderwritingIntake.bucket_upload_link_id == link.id,
            PublicUnderwritingIntake.archived_at.is_(None),
        ).limit(1))).scalar_one_or_none()
        if is_mobile_playbook(intake):
            raise HTTPException(422, "Use the tax-photo option in the private playbook.")
    _, prefix, _ = _bucket_storage_config()
    safe = _safe_filename(payload.file_name)
    existing_conditions = [
        BucketFile.bucket_id == link.bucket_id,
        BucketFile.upload_link_id == link.id,
        BucketFile.file_name == payload.file_name,
        BucketFile.size_bytes == payload.size_bytes,
        BucketFile.status == "uploading",
        BucketFile.supersedes_file_id == payload.replaces_file_id if payload.replaces_file_id else BucketFile.supersedes_file_id.is_(None),
        BucketFile.upload_idempotency_key == payload.idempotency_key if payload.idempotency_key else BucketFile.upload_idempotency_key.is_(None),
        BucketFile.deleted_at.is_(None),
    ]
    if payload.requested_document_id:
        existing_conditions.append(BucketFile.requested_document_id == payload.requested_document_id)
    else:
        existing_conditions.append(BucketFile.requested_document_id.is_(None))
    existing_file = (
        await db.execute(
            select(BucketFile)
            .where(*existing_conditions)
            .order_by(BucketFile.created_at.desc())
        )
    ).scalars().first()
    if existing_file:
        upload_url, headers = _upload_url(existing_file.s3_key, payload.content_type)
        return BucketFileUploadInitResponse(file_id=existing_file.id, upload_url=upload_url, s3_key=existing_file.s3_key, required_headers=headers)
    if req is not None and not req.allow_multiple_files and not payload.replaces_file_id:
        existing_for_doc = (
            await db.execute(
                select(BucketFile).where(
                    BucketFile.bucket_id == link.bucket_id,
                    BucketFile.requested_document_id == req.id,
                    BucketFile.status.in_(("uploading", "uploaded")),
                    BucketFile.deleted_at.is_(None),
                )
            )
        ).scalars().first()
        if existing_for_doc is not None:
            await _log(db, link.bucket_id, "file_upload_failed", request=request, actor_name=payload.uploader_name, actor_email=str(payload.uploader_email) if payload.uploader_email else None, actor_role="uploader", target_type="requested_document", target_id=str(req.id), detail="single file document already has a file")
            await db.commit()
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "This requested document only allows one file")
    file_id = uuid4()
    s3_key = f"{prefix}/uploads/{link.bucket_id}/{file_id}-{safe}"
    file = BucketFile(
        id=file_id,
        bucket_id=link.bucket_id,
        requested_document_id=payload.requested_document_id,
        upload_link_id=link.id,
        file_name=payload.file_name,
        s3_key=s3_key,
        content_type=_sanitize_upload_content_type(payload.content_type),
        size_bytes=payload.size_bytes,
        uploaded_by_name=payload.uploader_name,
        uploaded_by_email=str(payload.uploader_email) if payload.uploader_email else None,
        source_kind="client_room",
        source_detail="Secure bucket upload link",
        status="uploading",
    )
    retried = await document_versions.prepare_upload(
        db, file, replaces_file_id=payload.replaces_file_id,
        expected_document_version=payload.expected_document_version, idempotency_key=payload.idempotency_key,
    )
    if retried is not None:
        if retried.status == "uploaded":
            return BucketFileUploadInitResponse(file_id=retried.id, upload_url="", s3_key=retried.s3_key, required_headers={}, already_uploaded=True)
        upload_url, headers = _upload_url(retried.s3_key, retried.content_type)
        return BucketFileUploadInitResponse(file_id=retried.id, upload_url=upload_url, s3_key=retried.s3_key, required_headers=headers)
    db.add(file)
    await _log(db, link.bucket_id, "file_upload_started", request=request, actor_name=payload.uploader_name, actor_email=str(payload.uploader_email) if payload.uploader_email else None, actor_role="uploader", target_type="file", target_id=str(file.id), detail=payload.file_name)
    await db.commit()
    upload_url, headers = _upload_url(s3_key, payload.content_type)
    return BucketFileUploadInitResponse(file_id=file.id, upload_url=upload_url, s3_key=s3_key, required_headers=headers)


@router.post("/request/{token}/complete", response_model=BucketFileRead)
async def request_upload_complete(
    token: str,
    payload: BucketUploadComplete,
    background: BackgroundTasks,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketFile:
    link = await _load_upload_link_or_404(db, token)
    from app.services.arf_channel import require_bucket_hosted_permission

    await require_bucket_hosted_permission(db, link.bucket_id, capability="document_sharing")
    file = await db.get(BucketFile, payload.file_id)
    if (
        file is None or file.bucket_id != link.bucket_id or file.upload_link_id != link.id
        or file.deleted_at is not None or provenance.is_manual_partner_supplement(file)
    ):
        await _log(db, link.bucket_id, "file_upload_failed", request=request, actor_name=link.recipient_name, actor_email=link.recipient_email, actor_role="uploader", target_type="file", target_id=str(payload.file_id), detail="complete failed: file not found")
        await db.commit()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    if file.status == "uploaded":
        try:
            await _reconcile_completed_bucket_file(
                db,
                file,
                request,
                actor_name=file.uploaded_by_name or link.recipient_name,
                actor_email=file.uploaded_by_email or link.recipient_email or "",
            )
            await db.commit()
            await db.refresh(file)
        except Exception:  # noqa: BLE001
            logger.exception(
                "reconcile completed public file failed bucket=%s file=%s",
                link.bucket_id,
                file.id,
            )
        background.add_task(auto_ingest_bucket_files_for_bucket, link.bucket_id)
        return file
    req = None
    if file.requested_document_id:
        req = await db.get(BucketRequestedDocument, file.requested_document_id)
        if req is None or req.bucket_id != link.bucket_id or req.status == "not_applicable":
            await _log(db, link.bucket_id, "file_upload_failed", request=request, actor_name=file.uploaded_by_name or link.recipient_name, actor_email=file.uploaded_by_email or link.recipient_email, actor_role="uploader", target_type="requested_document", target_id=str(file.requested_document_id), detail="complete failed: requested document is no longer active")
            await db.commit()
            raise _stale_requested_document_error(
                "This document request is no longer active. Refresh the application room and choose the current request."
            )
        try:
            await locked_file_requests.require_current_unlocked_copy_upload_target(
                db, req, for_update=True
            )
        except locked_file_requests.StaleUnlockedCopyRequest as exc:
            await _log(db, link.bucket_id, "file_upload_failed", request=request, actor_name=file.uploaded_by_name or link.recipient_name, actor_email=file.uploaded_by_email or link.recipient_email, actor_role="uploader", target_type="requested_document", target_id=str(req.id), detail="complete failed: stale unlocked-copy request")
            await db.commit()
            raise _stale_requested_document_error(str(exc)) from exc
    await _validate_completed_bucket_file(
        db,
        file,
        request,
        action="file_upload_rejected",
        actor_name=file.uploaded_by_name or link.recipient_name,
        actor_email=file.uploaded_by_email or link.recipient_email,
        actor_role="uploader",
    )
    file.status = "uploaded"
    await document_versions.mark_received(db, file)
    link.completed_at = _now()
    if req:
        req.status = "uploaded"
    if payload.note and link.allow_notes:
        db.add(
            BucketNote(
                bucket_id=link.bucket_id,
                author_name=file.uploaded_by_name or link.recipient_name,
                author_role="uploader",
                visibility="shared",
                content=payload.note,
            )
        )
    await _log(db, link.bucket_id, "file_uploaded", request=request, actor_name=file.uploaded_by_name or link.recipient_name, actor_email=file.uploaded_by_email or link.recipient_email, actor_role="uploader", target_type="file", target_id=str(file.id), detail=file.file_name)
    try:
        from app.services.notifications import notify_bucket_file_uploaded

        await notify_bucket_file_uploaded(db, bucket=link.bucket, file=file)
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).exception("bucket upload notification failed bucket=%s file=%s", link.bucket_id, file.id)
    # File timeline: the client's upload from the PIN room. Nobody is signed
    # in, so the line carries the uploader's name and no actor. The upload
    # notice above already reached the bucket's creator and every super admin.
    if not is_offer_document(file):
        await file_events.emit(
            db,
            bucket_id=link.bucket_id,
            kind="document.received",
            visibility=file_events.VISIBILITY_CLIENT,
            title=f"{file.file_name} was received",
            actor=None,
            actor_label=file.uploaded_by_name or link.recipient_name,
            target_type="bucket_file",
            target_id=file.id,
            already_notified=await _bucket_upload_notice_reached(db, link.bucket),
        )
    try:
        await _reconcile_completed_bucket_file(
            db,
            file,
            request,
            actor_name=file.uploaded_by_name or link.recipient_name,
            actor_email=file.uploaded_by_email or link.recipient_email or "",
        )
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).exception(
            "enqueue public bucket file analysis failed bucket=%s file=%s",
            link.bucket_id,
            file.id,
        )
    await db.commit()
    await db.refresh(file)
    background.add_task(auto_ingest_bucket_files_for_bucket, link.bucket_id)
    return file


async def _request_ai_tasks(db: AsyncSession, *, token: str, passcode: str, request: Request) -> list[BucketAIActionItem]:
    link = await _load_upload_link_or_404(db, token)
    if not link.can_view_ai_tasks:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "AI tasks are disabled for this upload link")
    if not _verify_passcode(passcode, link.passcode_hash):
        await _log(db, link.bucket_id, "upload_passcode_failed", request=request, actor_name=link.recipient_name, actor_email=link.recipient_email, actor_role="uploader", target_type="upload_link", target_id=str(link.id), detail="ai tasks")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid access code")
    return await visible_action_items(db, link.bucket_id, route="uploader", upload_link_id=link.id, approved_only=True)


@router.post("/request/{token}/ai-tasks", response_model=list[BucketAIActionItemRead])
async def request_ai_tasks(
    token: str,
    payload: BucketRequestAccessRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> list[BucketAIActionItem]:
    """Passcode travels in the POST body — query strings leak into access logs,
    Referer headers, and browser history."""
    return await _request_ai_tasks(db, token=token, passcode=payload.passcode, request=request)


@router.get("/request/{token}/ai-tasks", response_model=list[BucketAIActionItemRead], deprecated=True)
async def request_ai_tasks_get(
    token: str,
    request: Request,
    passcode: str = Query(default=""),
    db: AsyncSession = Depends(get_db),
) -> list[BucketAIActionItem]:
    """Deprecated: passcode-in-query variant kept for older mobile clients.
    Web uses the POST route above; remove once mobile is updated."""
    return await _request_ai_tasks(db, token=token, passcode=passcode, request=request)


@router.post("/request/{token}/ai-chat", response_model=BucketAIChatResponse)
async def request_ai_chat(
    token: str,
    payload: BucketAIChatMessageCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketAIChatResponse:
    link = await _load_upload_link_or_404(db, token)
    if not link.can_use_ai_chat:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "AI chat is disabled for this upload link")
    if not _verify_passcode(payload.passcode or "", link.passcode_hash):
        await _log(db, link.bucket_id, "upload_passcode_failed", request=request, actor_name=link.recipient_name, actor_email=link.recipient_email, actor_role="uploader", target_type="upload_link", target_id=str(link.id), detail="ai chat")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid access code")
    bucket = await _load_bucket_or_404(db, link.bucket_id)
    from app.services.concierge.sources import portal_inbound

    if engagement.is_paused(link):
        # A person from the desk is answering in this thread; record the message
        # and leave the reply to them.
        row = await create_human_message(
            db,
            bucket=bucket,
            audience="uploader",
            message=payload.message,
            actor_name=link.recipient_name,
            upload_link=link,
            sender_kind="client",
        )
        await portal_inbound(db, row, link=link)
        await db.commit()
        return BucketAIChatResponse(
            messages=[BucketAIMessageRead.model_validate(row)],
            proposed_action_items=[],
        )
    messages, proposals, _ = await create_chat_reply(
        db,
        bucket=bucket,
        audience="uploader",
        message=payload.message,
        actor_name=link.recipient_name,
        upload_link=link,
        sender_kind="client",
    )
    if messages:
        await portal_inbound(db, messages[0], link=link)
    assistant = next((message for message in reversed(messages) if message.role == "assistant"), None)
    if assistant:
        await author_actions_for_message(db, message=assistant, upload_link=link)
    chat_actions = await actions_for_messages(db, messages)
    await db.commit()
    return BucketAIChatResponse(
        messages=[BucketAIMessageRead.model_validate(message) for message in messages],
        proposed_action_items=[BucketAIActionItemRead.model_validate(item) for item in proposals],
        chat_actions=chat_actions,
    )


@router.post(
    "/request/{token}/chat-actions",
    response_model=list[IntakeChatActionRead],
)
async def list_request_chat_actions(
    token: str,
    payload: BucketRequestAccessRequest,
    db: AsyncSession = Depends(get_db),
) -> list[IntakeChatActionRead]:
    link = await _load_upload_link_or_404(db, token)
    if not _verify_passcode(payload.passcode, link.passcode_hash):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid access code")
    messages = list(
        (
            await db.execute(
                select(BucketAIMessage).where(
                    BucketAIMessage.bucket_id == link.bucket_id,
                    BucketAIMessage.upload_link_id == link.id,
                    BucketAIMessage.audience == "uploader",
                )
            )
        ).scalars().all()
    )
    return await actions_for_messages(db, messages)


@router.post(
    "/request/{token}/chat-actions/{action_id}",
    response_model=IntakeChatActionResult,
)
async def execute_request_chat_action(
    token: str,
    action_id: UUID,
    payload: IntakeChatActionExecute,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> IntakeChatActionResult:
    link = await _load_upload_link_or_404(db, token)
    if not _verify_passcode(payload.passcode or "", link.passcode_hash):
        await _log(
            db,
            link.bucket_id,
            "upload_passcode_failed",
            request=request,
            actor_name=link.recipient_name,
            actor_email=link.recipient_email,
            actor_role="uploader",
            target_type="chat_action",
            target_id=str(action_id),
            detail="execute chat action",
        )
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid access code")
    action = await load_action_for_room(db, action_id=action_id, link=link)
    result = await execute_room_action(db, action=action, link=link)
    await _log(
        db,
        link.bucket_id,
        f"chat_action_{result.status}",
        request=request,
        actor_name=link.recipient_name,
        actor_email=link.recipient_email,
        actor_role="uploader",
        target_type="chat_action",
        target_id=str(action.id),
        detail=f"{action.action_type}: {result.detail}"[:500],
    )
    await db.commit()
    return result


@router.get("/request/{token}/chat-actions/{action_id}/template")
async def download_request_chat_template(
    token: str,
    action_id: UUID,
    request: Request,
    room_passcode: str = Header(default="", alias="X-Room-Passcode"),
    db: AsyncSession = Depends(get_db),
) -> Response:
    link = await _load_upload_link_or_404(db, token)
    if not _verify_passcode(room_passcode, link.passcode_hash):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid access code")
    action = await load_action_for_room(db, action_id=action_id, link=link)
    if action.action_type != "download_template":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Template not found")
    template = template_for_action(action)
    action.status = "executed"
    action.executed_at = action.executed_at or _now()
    action.result = action.result or {"detail": "Template downloaded"}
    await _log(
        db,
        link.bucket_id,
        "chat_template_downloaded",
        request=request,
        actor_name=link.recipient_name,
        actor_email=link.recipient_email,
        actor_role="uploader",
        target_type="chat_action",
        target_id=str(action.id),
        detail=template.filename,
    )
    await db.commit()
    return Response(
        content=template.content,
        media_type=template.content_type,
        headers={"Content-Disposition": f'attachment; filename="{template.filename}"'},
    )


@router.post("/share/{token}/access", response_model=BucketShareAccessRead)
async def share_access(
    token: str,
    payload: BucketShareAccessRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketShareAccessRead:
    share = await _load_share_or_404(db, token)
    if not _verify_passcode(payload.passcode, share.passcode_hash):
        await _log(db, share.bucket_id, "share_passcode_failed", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="share", target_id=str(share.id))
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid passcode")
    share.last_accessed_at = _now()
    share.view_count += 1
    files = []
    for file in share.files:
        if not _selected_access_file(file):
            continue
        item = _delivery_file_read(file) if _file_delivery_only(share) else BucketShareFileRead.model_validate(file)
        if share.can_preview:
            item.preview_url = _download_url(
                file.s3_key,
                file_name=file.file_name,
                disposition="inline",
                content_type=file.content_type,
                version_id=getattr(file, "s3_version_id", None),
            )
        if share.can_download:
            item.download_url = _download_url(
                file.s3_key,
                file_name=file.file_name,
                disposition="attachment",
                version_id=getattr(file, "s3_version_id", None),
            )
        files.append(item)
    # A "shared" note is visible to this recipient only if it was authored by
    # the operator (no share/vendor owner) or by this same share — not by other
    # share recipients or vendors on the bucket (which would leak their PII and
    # comments). Legacy visibility permission never opens the staff-only channel.
    notes = [] if _file_delivery_only(share) else [
        n for n in share.bucket.notes
        if not internal_note_ai.private_channel(n)
        and (share.can_see_internal_notes
             or (n.visibility == "shared" and n.vendor_access_id is None and n.share_id in (None, share.id)))
    ]
    review = await latest_review(db, share.bucket_id) if not _file_delivery_only(share) and share.can_view_ai_summary else None
    tasks = await visible_action_items(db, share.bucket_id, route="share", share_id=share.id, approved_only=True) if not _file_delivery_only(share) and share.can_view_ai_tasks else []
    await _log(db, share.bucket_id, "share_accessed", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="share", target_id=str(share.id))
    await db.commit()
    share_out = _share_delivery_read(share)
    return BucketShareAccessRead(
        bucket=_share_bucket_read(share),
        share=share_out,
        files=files,
        notes=[BucketNoteRead.model_validate(n) for n in notes],
        ai_summary=share_visible_summary(review, share) if not _file_delivery_only(share) and share.can_view_ai_summary else None,
        ai_tasks=[BucketAIActionItemRead.model_validate(item) for item in tasks],
    )


@router.get("/share/{token}", response_model=BucketShareInfoRead)
async def share_info(token: str, db: AsyncSession = Depends(get_db)) -> BucketShareInfoRead:
    share = await _load_share_or_404(db, token)
    return BucketShareInfoRead(
        bucket=_share_bucket_read(share),
        file_delivery_only=_file_delivery_only(share),
        recipient_name=share.recipient_name,
        recipient_email=share.recipient_email,
        can_download=share.can_download,
        can_add_notes=not _file_delivery_only(share) and share.can_add_notes,
        can_use_ai_chat=not _file_delivery_only(share) and share.can_use_ai_chat,
        can_view_ai_summary=not _file_delivery_only(share) and share.can_view_ai_summary,
        can_view_ai_tasks=not _file_delivery_only(share) and share.can_view_ai_tasks,
        can_propose_tasks=not _file_delivery_only(share) and share.can_propose_tasks,
    )


@router.get("/public-share/{token}", response_model=BucketPublicShareAccessRead)
async def public_share_access(token: str, request: Request, db: AsyncSession = Depends(get_db)) -> BucketPublicShareAccessRead:
    share = await _load_public_share_or_404(db, token)
    share.last_accessed_at = _now()
    share.view_count += 1
    files = []
    for file in share.files:
        if not _selected_access_file(file):
            continue
        item = BucketPublicShareFileRead.model_validate(file)
        if share.can_preview:
            item.preview_url = _download_url(
                file.s3_key,
                file_name=file.file_name,
                disposition="inline",
                content_type=file.content_type,
                version_id=getattr(file, "s3_version_id", None),
            )
        if share.can_download:
            item.download_url = _download_url(
                file.s3_key,
                file_name=file.file_name,
                disposition="attachment",
                version_id=getattr(file, "s3_version_id", None),
            )
        files.append(item)
    await _log(db, share.bucket_id, "public_share_accessed", request=request, actor_name=share.recipient_name, actor_role="public_share_recipient", target_type="public_share", target_id=str(share.id))
    await db.commit()
    return BucketPublicShareAccessRead(
        bucket=BucketRead.model_validate(share.bucket),
        share=_public_share_read(share),
        files=files,
    )


@router.post("/public-share/{token}/files/{file_id}/download", response_model=BucketFileUrl)
async def public_share_file_download(
    token: str,
    file_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketFileUrl:
    share = await _load_public_share_or_404(db, token)
    file = _file_belongs_to_public_share(share, file_id)
    if file is None:
        await _log(db, share.bucket_id, "public_share_download_denied", request=request, actor_name=share.recipient_name, actor_role="public_share_recipient", target_type="file", target_id=str(file_id), detail="file not shared")
        await db.commit()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    if not share.can_download:
        await _log(db, share.bucket_id, "public_share_download_denied", request=request, actor_name=share.recipient_name, actor_role="public_share_recipient", target_type="file", target_id=str(file.id), detail=file.file_name)
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Download is disabled for this share")
    share.download_count += 1
    await _log(db, share.bucket_id, "public_share_download_requested", request=request, actor_name=share.recipient_name, actor_role="public_share_recipient", target_type="file", target_id=str(file.id), detail=file.file_name)
    await db.commit()
    return BucketFileUrl(
        url=_download_url(
            file.s3_key,
            file_name=file.file_name,
            disposition="attachment",
            version_id=getattr(file, "s3_version_id", None),
        ),
        expires_in=900,
    )


@router.get("/share/{token}/ai-summary", response_model=BucketAISummaryRead)
async def share_ai_summary(
    token: str,
    request: Request,
    passcode: str = Query(default=""),
    db: AsyncSession = Depends(get_db),
) -> BucketAISummaryRead:
    share = await _load_share_or_404(db, token)
    if _file_delivery_only(share) or not share.can_view_ai_summary:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "AI summary is disabled for this share")
    if not _verify_passcode(passcode, share.passcode_hash):
        await _log(db, share.bucket_id, "share_passcode_failed", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="share", target_id=str(share.id), detail="ai summary")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid passcode")
    return BucketAISummaryRead(summary=share_visible_summary(await latest_review(db, share.bucket_id), share))


@router.get("/share/{token}/ai-tasks", response_model=list[BucketAIActionItemRead])
async def share_ai_tasks(
    token: str,
    request: Request,
    passcode: str = Query(default=""),
    db: AsyncSession = Depends(get_db),
) -> list[BucketAIActionItem]:
    share = await _load_share_or_404(db, token)
    if _file_delivery_only(share) or not share.can_view_ai_tasks:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "AI tasks are disabled for this share")
    if not _verify_passcode(passcode, share.passcode_hash):
        await _log(db, share.bucket_id, "share_passcode_failed", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="share", target_id=str(share.id), detail="ai tasks")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid passcode")
    return await visible_action_items(db, share.bucket_id, route="share", share_id=share.id, approved_only=True)


@router.post("/share/{token}/ai-chat", response_model=BucketAIChatResponse)
async def share_ai_chat(
    token: str,
    payload: BucketAIChatMessageCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketAIChatResponse:
    share = await _load_share_or_404(db, token)
    if _file_delivery_only(share) or not share.can_use_ai_chat:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "AI chat is disabled for this share")
    if not _verify_passcode(payload.passcode or "", share.passcode_hash):
        await _log(db, share.bucket_id, "share_passcode_failed", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="share", target_id=str(share.id), detail="ai chat")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid passcode")
    messages, proposals, _ = await create_chat_reply(
        db,
        bucket=share.bucket,
        audience="shared_user",
        message=payload.message,
        actor_name=share.recipient_name,
        share=share,
    )
    if not share.can_propose_tasks:
        for item in proposals:
            item.status = "discarded"
            item.completed_at = datetime.now(UTC)
        proposals = []
    await db.commit()
    return BucketAIChatResponse(
        messages=[BucketAIMessageRead.model_validate(message) for message in messages],
        proposed_action_items=[BucketAIActionItemRead.model_validate(item) for item in proposals],
    )


@router.post("/share/{token}/files/{file_id}/review", response_model=BucketFileReviewRead)
async def shared_file_review(
    token: str,
    file_id: UUID,
    payload: BucketShareAccessRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketFileReviewRead:
    share = await _load_share_or_404(db, token)
    if not share.can_preview:
        await _log(db, share.bucket_id, "shared_file_review_denied", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="file", target_id=str(file_id), detail="preview disabled")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Preview is disabled for this share")
    if not _verify_passcode(payload.passcode, share.passcode_hash):
        await _log(db, share.bucket_id, "share_passcode_failed", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="file", target_id=str(file_id), detail="file review")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid passcode")
    file = _file_belongs_to_share(share, file_id)
    if file is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    if _file_delivery_only(share):
        await _log(db, share.bucket_id, "shared_file_review_opened", request=request,
            actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user",
            target_type="file", target_id=str(file.id), detail=file.file_name)
        await db.commit()
        return BucketFileReviewRead(file=_delivery_file_read(file), annotations=[], sheets=None,
            preview_url=_download_url(file.s3_key, file_name=file.file_name, disposition="inline",
                content_type=file.content_type, version_id=getattr(file, "s3_version_id", None)))
    annotations = await _file_annotations(db, share.bucket_id, file_id)
    await _log(db, share.bucket_id, "shared_file_review_opened", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="file", target_id=str(file.id), detail=file.file_name)
    await db.commit()
    return await _review_with_sheets(file, annotations, preview=share.can_preview)


@router.post("/share/{token}/files/{file_id}/download", response_model=BucketFileUrl)
async def shared_file_download(
    token: str,
    file_id: UUID,
    payload: BucketSharedDownloadCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketFileUrl:
    share = await _load_share_or_404(db, token)
    if not _verify_passcode(payload.passcode, share.passcode_hash):
        await _log(db, share.bucket_id, "share_passcode_failed", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="file", target_id=str(file_id), detail="download")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid passcode")
    file = _file_belongs_to_share(share, file_id)
    if file is None:
        await _log(db, share.bucket_id, "shared_file_download_denied", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="file", target_id=str(file_id), detail="file not shared")
        await db.commit()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    if not share.can_download:
        await _log(db, share.bucket_id, "shared_file_download_denied", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="file", target_id=str(file.id), detail=file.file_name)
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Download is disabled for this share")
    share.download_count += 1
    await _log(db, share.bucket_id, "shared_file_download_requested", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="file", target_id=str(file.id), detail=file.file_name)
    await db.commit()
    return BucketFileUrl(
        url=_download_url(
            file.s3_key,
            file_name=file.file_name,
            disposition="attachment",
            version_id=getattr(file, "s3_version_id", None),
        ),
        expires_in=900,
    )


@router.post("/share/{token}/files/{file_id}/annotations", response_model=BucketFileAnnotationRead)
async def create_shared_file_annotation(
    token: str,
    file_id: UUID,
    payload: BucketFileAnnotationCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketFileAnnotation:
    share = await _load_share_or_404(db, token)
    if not share.can_preview:
        await _log(db, share.bucket_id, "shared_file_annotation_denied", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="file", target_id=str(file_id), detail="preview disabled")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Preview is disabled for this share")
    if _file_delivery_only(share) or not share.can_add_notes:
        await _log(db, share.bucket_id, "shared_file_annotation_denied", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="file", target_id=str(file_id), detail="notes disabled")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Notes are disabled for this share")
    if not _verify_passcode(payload.passcode or "", share.passcode_hash):
        await _log(db, share.bucket_id, "share_passcode_failed", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="file", target_id=str(file_id), detail="annotation")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid passcode")
    file = _file_belongs_to_share(share, file_id)
    if file is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    annotation = BucketFileAnnotation(
        bucket_id=share.bucket_id,
        file_id=file_id,
        share_id=share.id,
        page_number=payload.page_number,
        x=payload.x,
        y=payload.y,
        width=payload.width,
        height=payload.height,
        comment=payload.comment.strip(),
        author_name=share.recipient_name,
        author_role="shared_user",
    )
    db.add(annotation)
    await db.flush()
    await _log(db, share.bucket_id, "shared_file_annotation_created", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="file", target_id=str(file.id), detail=file.file_name)
    await db.commit()
    await db.refresh(annotation)
    return annotation


@router.post("/share/{token}/notes", response_model=BucketNoteRead)
async def create_shared_note(
    token: str,
    payload: BucketSharedNoteCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BucketNote:
    share = await _load_share_or_404(db, token)
    if _file_delivery_only(share) or not share.can_add_notes:
        await _log(db, share.bucket_id, "shared_note_denied", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="note", target_id=str(share.id), detail="notes disabled")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Notes are disabled for this share")
    if not _verify_passcode(payload.passcode, share.passcode_hash):
        await _log(db, share.bucket_id, "share_passcode_failed", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="note", target_id=str(share.id), detail="shared note")
        await db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid passcode")
    note = BucketNote(
        bucket_id=share.bucket_id,
        share_id=share.id,
        author_name=share.recipient_name,
        author_role="shared_user",
        visibility="shared",
        content=payload.content,
    )
    db.add(note)
    await db.flush()
    await _log(db, share.bucket_id, "shared_note_created", request=request, actor_name=share.recipient_name, actor_email=share.recipient_email, actor_role="shared_user", target_type="note", target_id=str(note.id))
    await db.commit()
    await db.refresh(note)
    return note
