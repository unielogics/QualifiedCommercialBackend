"""Bounded sealed bytes for private application staging, without client buckets."""
import asyncio
import hashlib
import mimetypes
import zipfile
from io import BytesIO
from pathlib import PurePosixPath
from uuid import uuid4

from fastapi import HTTPException

from app.config import get_settings
from app.services import upload_validation

MAX_BYTES = 100 * 1024 * 1024
MAX_FILES = 120
EXTENSIONS = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".webp", ".csv", ".tsv", ".xlsx", ".xls", ".txt", ".docx", ".zip"})


def upload_url(key, content_type):
    from app.routers.buckets import _upload_url
    return _upload_url(key, content_type)


def _read(key, version=None, *, max_bytes=MAX_BYTES):
    args = {"Bucket": get_settings().s3_bucket, "Key": key}
    if version:
        args["VersionId"] = version
    return upload_validation._read_body(upload_validation._s3_client().get_object(**args), max_bytes=max_bytes)


async def read(file):
    raw = await asyncio.to_thread(_read, file.s3_key, file.s3_version_id)
    if file.content_hash and hashlib.sha256(raw).hexdigest() != file.content_hash:
        raise HTTPException(409, "The staged source bytes changed. Upload a fresh source")
    return raw


async def seal(file):
    sealed = None
    try:
        sealed, version = await asyncio.to_thread(_seal_staging, file.s3_key, file.id)
        verified_version = await upload_validation.validate_s3_pdf_upload(s3_key=sealed, file_name=file.file_name,
            content_type=file.content_type, expected_size_bytes=file.size_bytes, max_bytes=MAX_BYTES)
        version = verified_version or version
        raw = await asyncio.to_thread(_read, sealed, version)
        if len(raw) != file.size_bytes:
            raise upload_validation.UploadSizeMismatch("Upload size changed")
        return sealed, version, hashlib.sha256(raw).hexdigest(), raw
    except Exception as error:
        if sealed:
            # Failure is not an erasure claim. The persisted upload ID also
            # deterministically identifies its sealed-attempt prefix so the
            # expiry worker can retry orphan cleanup even if storage is down.
            await discard(sealed)
        if isinstance(error, (upload_validation.PasswordProtectedPDF, upload_validation.UploadTooLarge, upload_validation.UploadSizeMismatch)):
            raise HTTPException(422, "Upload could not be accepted: " + type(error).__name__) from error
        raise HTTPException(503, "The staged upload could not be verified; retry completion") from error


def _seal_staging(key, file_id):
    # Keep lifecycle/version permissions limited to the private staging prefix.
    # This destination is never the target of a browser PUT URL.
    parts = PurePosixPath(key).parts
    if len(parts) != 5 or parts[0] != "partner-staging" or parts[3] != "uploads":
        raise ValueError("Not a private application staging upload")
    destination = "/".join(parts[:3]) + f"/sealed/{file_id}/{uuid4().hex}"
    settings = get_settings()
    params = {"Bucket": settings.s3_bucket, "Key": destination,
        "CopySource": {"Bucket": settings.s3_bucket, "Key": key}, "MetadataDirective": "COPY"}
    if settings.buckets_kms_key_id:
        params.update(ServerSideEncryption="aws:kms", SSEKMSKeyId=settings.buckets_kms_key_id)
    response = upload_validation._s3_client().copy_object(**params)
    version = response.get("VersionId")
    return destination, version if isinstance(version, str) and version != "null" else None


def archive_entries(raw):
    from app.routers.dealer_ai_intake import (
        ZIP_MAX_CENTRAL_DIRECTORY_BYTES,
        ZIP_MAX_ENTRIES,
        ZIP_MAX_ENTRY_BYTES,
        ZIP_MAX_TOTAL_BYTES,
        _zip_directory_metadata,
    )
    directory = _zip_directory_metadata(raw)
    if directory is None or directory[0] > ZIP_MAX_ENTRIES or directory[1] > ZIP_MAX_CENTRAL_DIRECTORY_BYTES:
        raise HTTPException(422, "This ZIP is invalid or exceeds the 60-entry limit")
    entries, skipped, total = [], [], 0
    try:
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            members = archive.infolist()
            if len(members) > ZIP_MAX_ENTRIES:
                raise HTTPException(422, "ZIP actual entry count exceeds the 60-entry limit")
            for item in members:
                if item.is_dir():
                    continue
                name = item.filename.replace("\\", "/")
                parts = name.split("/")
                extension = PurePosixPath(name).suffix.lower()
                if name.startswith("/") or any(part in {"", ".", ".."} for part in parts) or ":" in parts[0] or len(name) > 700:
                    skipped.append({"entry": name[:255], "reason": "unsafe_path"})
                    continue
                if extension not in EXTENSIONS - {".zip"} or item.flag_bits & 1:
                    skipped.append({"entry": name[:255], "reason": "unsupported_or_encrypted"})
                    continue
                if item.file_size > ZIP_MAX_ENTRY_BYTES or total + item.file_size > ZIP_MAX_TOTAL_BYTES:
                    skipped.append({"entry": name[:255], "reason": "size_limit"})
                    continue
                data = archive.read(item)
                total += len(data)
                if transport_archive(data, name, mimetypes.guess_type(name)[0] or "application/octet-stream"):
                    skipped.append({"entry": name[:255], "reason": "nested_archive"})
                    continue
                upload_validation.validate_upload_bytes(data, file_name=name)
                entries.append((name, data))
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(422, "ZIP could not be safely expanded; provide unlocked supported files") from error
    return entries, skipped


def transport_archive(raw, name, declared_type):
    """Actual ZIP bytes cannot evade child review through a renamed extension."""
    if raw.startswith(b"PK") or zipfile.is_zipfile(BytesIO(raw)) or PurePosixPath(name.lower()).suffix == ".zip":
        from app.routers.dealer_ai_intake import (
            ZIP_MAX_CENTRAL_DIRECTORY_BYTES,
            _zip_directory_metadata,
        )
        directory = _zip_directory_metadata(raw)
        if directory is None or directory[1] > ZIP_MAX_CENTRAL_DIRECTORY_BYTES:
            raise HTTPException(422, "Archive directory is invalid or too large")
        try:
            with zipfile.ZipFile(BytesIO(raw)) as archive:
                names = set(archive.namelist())
        except zipfile.BadZipFile as error:
            raise HTTPException(422, "Archive structure is invalid") from error
        office = raw.startswith(b"PK") and {"[Content_Types].xml", "_rels/.rels"}.issubset(names) and (
            "word/document.xml" in names or "xl/workbook.xml" in names)
        return not office or PurePosixPath(name.lower()).suffix == ".zip"
    return False


async def put_child(draft, name, raw, content_type):
    from app.routers.dealer_ai_intake import _put_bucket_object
    key = f"partner-staging/{draft.company_id}/{draft.id}/extracted/{uuid4().hex}"
    version = await asyncio.to_thread(_put_bucket_object, key, content_type, raw, prevent_overwrite=True)
    return key, version


def _discard_versions(key):
    """Delete only this server-generated staging key, including stored versions.

    A delete marker is not erasure. Keep cleanup retryable until an exact-key
    version inventory is empty. A hostile PUT replay can create many versions;
    each drain deletes at most 25 before retrying on a later bounded pass.
    """
    try:
        client, bucket = upload_validation._s3_client(), get_settings().s3_bucket
        response = client.list_object_versions(Bucket=bucket, Prefix=key, MaxKeys=25)
        versions = [item for collection in ("Versions", "DeleteMarkers") for item in response.get(collection, []) if item.get("Key") == key]
        if versions:
            result = client.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": key, "VersionId": item["VersionId"]} for item in versions], "Quiet": True})
            if result.get("Errors"):
                return False
            remaining = client.list_object_versions(Bucket=bucket, Prefix=key, MaxKeys=1)
            return not any(item.get("Key") == key for collection in ("Versions", "DeleteMarkers") for item in remaining.get(collection, []))
        # An unversioned bucket may not list a null version. Delete the actual
        # current object as well; no browser URL is still live during expiry.
        client.delete_object(Bucket=bucket, Key=key)
        return True
    except Exception:
        return False


async def discard(key):
    return await asyncio.to_thread(_discard_versions, key)


def _discard_sealed_attempts(prefix, retained_key=None):
    try:
        client, bucket = upload_validation._s3_client(), get_settings().s3_bucket
        response = client.list_object_versions(Bucket=bucket, Prefix=prefix, MaxKeys=25)
        items = [item for kind in ("Versions", "DeleteMarkers") for item in response.get(kind, [])
            if item.get("Key", "").startswith(prefix) and item["Key"] != retained_key]
        if items:
            result = client.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": item["Key"], "VersionId": item["VersionId"]} for item in items], "Quiet": True})
            if result.get("Errors"):
                return False
        remaining = client.list_object_versions(Bucket=bucket, Prefix=prefix, MaxKeys=25)
        return not remaining.get("IsTruncated") and not any(item.get("Key", "").startswith(prefix) and item["Key"] != retained_key
            for kind in ("Versions", "DeleteMarkers") for item in remaining.get(kind, []))
    except Exception:
        return False


async def discard_sealed_attempts(draft, file):
    prefix = f"partner-staging/{draft.company_id}/{draft.id}/sealed/{file.id}/"
    return await asyncio.to_thread(_discard_sealed_attempts, prefix, file.s3_key if file.promoted_file_id else None)


def preview_url(file):
    from app.routers.buckets import _download_url
    return _download_url(file.s3_key, file_name=file.file_name, content_type=file.content_type,
        version_id=file.s3_version_id, ttl=60)
