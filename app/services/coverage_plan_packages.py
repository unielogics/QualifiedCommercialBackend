"""Versioned saved-plan illustrations and exact-file client delivery.

The package ledger retains immutable JSON and PDF bytes. Bucket files mirror
those bytes under unique non-overwritable keys; generating a later version
never removes an earlier file or changes an existing share selection.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select

from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketFile, BucketShare
from app.models.coverage_plan_package import CoveragePlanPackage

log = logging.getLogger(__name__)
SOURCE_TYPE = "coverage_plan_package"
SOURCE_PREFIX = "package_readiness:coverage_plan:"
MAX_PDF_BYTES = 25 * 1024 * 1024


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _request_fingerprint(payload):
    return _hash({"source": payload.expected_source_digest, "saved_at": payload.expected_saved_plan_updated_at})


def _error(code, message, status=409):
    return HTTPException(status, {"code": code, "message": message})


async def _lock_profile(db, profile_id):
    profile = (await db.execute(select(ApplicationProfile).where(ApplicationProfile.id == profile_id)
        .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if profile is None:
        raise HTTPException(404, "Application file not found")
    return profile


async def _build_current(db, profile):
    from app.services import file_contacts, financial_cockpit
    from app.services.coverage_plan_snapshot import build_snapshot

    profile_id, bucket_id = profile.id, profile.primary_bucket_id
    saved = await db.begin_nested()
    try:
        # Legacy read helpers must not seed a financial workflow as a side
        # effect of previewing or exporting an illustration.
        with db.no_autoflush:
            cockpit = await financial_cockpit.load_cockpit(db, profile)
            business_name = file_contacts.business_label(await file_contacts.load_sources(db, profile))
            snapshot = build_snapshot(cockpit, business_name=business_name, generated_at=datetime.now(UTC),
                profile_id=str(profile_id), title="Coverage Plan")
            snapshot = json.loads(json.dumps(snapshot, allow_nan=False))
    finally:
        await saved.rollback()
    digest = _hash({"bucket_id": str(bucket_id) if bucket_id else None,
                    "snapshot": {key: value for key, value in snapshot.items() if key != "generated_at"}})
    plan = snapshot.get("plan") or {}
    saved_at = str(plan.get("saved_at") or "") or None
    bucket = await db.get(Bucket, bucket_id) if bucket_id else None
    reason = None
    if bucket is None or bucket.archived_at is not None:
        reason = "Attach an active document room before generating a Coverage Plan package."
    elif not plan.get("saved") or not saved_at:
        reason = "Save the Coverage Plan before generating its PDF package."
    elif not plan.get("active"):
        reason = "Save an active Coverage Plan before generating its PDF package."
    return {"snapshot": snapshot, "digest": digest, "saved_at": saved_at, "bucket_id": bucket_id,
            "can_generate": reason is None, "unavailable_reason": reason}


async def _advisory_current(db, profile):
    profile_id, bucket_id = profile.id, profile.primary_bucket_id
    try:
        return await _build_current(db, profile)
    except Exception:  # noqa: BLE001 - retained history remains readable when a current source is unavailable
        log.exception("Coverage Plan current source unavailable profile=%s", profile_id)
        return {"snapshot": None, "digest": None, "saved_at": None, "bucket_id": bucket_id,
                "can_generate": False, "unavailable_reason": "Current financial evidence is unavailable. Refresh the file before generating a package."}


def _file_matches(package, file, *, current_bucket_id):
    return bool(file is not None and current_bucket_id == package.bucket_id == file.bucket_id
        and file.id == package.bucket_file_id and file.source_entity_type == SOURCE_TYPE
        and file.source_entity_id == package.id and file.source_immutable_ref == str(package.id)
        and file.s3_key == package.s3_key and file.s3_version_id == package.s3_version_id
        and file.content_hash == package.pdf_sha256)


async def _available(db, package, file, current_bucket_id):
    from app.routers.buckets import _selected_access_file

    if not _file_matches(package, file, current_bucket_id=current_bucket_id) or not _selected_access_file(file):
        return False
    bucket = await db.get(Bucket, package.bucket_id)
    return bucket is not None and bucket.archived_at is None


async def delivery_share_available(db, share):
    """Recheck the immutable one-PDF binding on every external request."""
    from app.routers.buckets import _selected_access_file

    if len(share.files) != 1:
        return False
    file = share.files[0]
    row = (await db.execute(select(CoveragePlanPackage, ApplicationProfile.primary_bucket_id)
        .join(ApplicationProfile, ApplicationProfile.id == CoveragePlanPackage.profile_id)
        .where(CoveragePlanPackage.bucket_file_id == file.id,
               CoveragePlanPackage.bucket_id == share.bucket_id))).one_or_none()
    return bool(row and _selected_access_file(file)
                and _file_matches(row[0], file, current_bucket_id=row[1]))


def _read(package, *, latest, current, available, replayed=False):
    return {"id": package.id, "profile_id": package.profile_id, "bucket_id": package.bucket_id,
        "bucket_file_id": package.bucket_file_id, "version": package.version, "title": package.title,
        "file_name": package.file_name, "created_at": package.created_at, "created_by_name": package.created_by_name,
        "pdf_sha256": package.pdf_sha256, "size_bytes": package.size_bytes, "source_digest": package.source_digest,
        "saved_plan_updated_at": package.saved_plan_updated_at, "is_latest": package.version == latest,
        "source_status": "unavailable" if current["digest"] is None else "current" if package.source_digest == current["digest"] else "stale",
        "download_available": available, "share_available": available, "replayed": replayed}


async def list_packages(db, profile):
    profile_id, bucket_id = profile.id, profile.primary_bucket_id
    current = await _advisory_current(db, profile)
    rows = (await db.execute(select(CoveragePlanPackage, BucketFile).outerjoin(BucketFile,
        BucketFile.id == CoveragePlanPackage.bucket_file_id).where(CoveragePlanPackage.profile_id == profile_id)
        .order_by(CoveragePlanPackage.version.desc()))).all()
    latest = rows[0][0].version if rows else 0
    items = []
    for package, file in rows:
        items.append(_read(package, latest=latest, current=current,
            available=await _available(db, package, file, bucket_id)))
    return {"profile_id": profile_id, "bucket_id": bucket_id, "current_source_digest": current["digest"],
        "saved_plan_updated_at": current["saved_at"], "can_generate": current["can_generate"],
        "unavailable_reason": current["unavailable_reason"], "items": items}


async def _load(db, profile, package_id, *, require_available=False):
    package = (await db.execute(select(CoveragePlanPackage).where(CoveragePlanPackage.id == package_id,
        CoveragePlanPackage.profile_id == profile.id))).scalar_one_or_none()
    if package is None:
        raise HTTPException(404, "Coverage Plan package not found")
    file = await db.get(BucketFile, package.bucket_file_id)
    if not _file_matches(package, file, current_bucket_id=profile.primary_bucket_id):
        raise HTTPException(404, "Coverage Plan package file not found")
    if require_available and not await _available(db, package, file, profile.primary_bucket_id):
        raise HTTPException(404, "Coverage Plan package file is unavailable")
    return package, file


async def detail(db, profile, package_id):
    bucket_id = profile.primary_bucket_id
    package, file = await _load(db, profile, package_id)
    current = await _advisory_current(db, profile)
    latest = (await db.execute(select(func.max(CoveragePlanPackage.version)).where(
        CoveragePlanPackage.profile_id == package.profile_id))).scalar_one()
    return {**_read(package, latest=latest, current=current,
        available=await _available(db, package, file, bucket_id)), "snapshot": package.snapshot}


def _store(key, pdf):
    from app.routers.dealer_ai_intake import _put_bucket_object

    return _put_bucket_object(key, "application/pdf", pdf, prevent_overwrite=True)


def _discard(key, version_id):
    from app.routers.buckets import _bucket_storage_config, _s3_client

    bucket, _, _ = _bucket_storage_config()
    params = {"Bucket": bucket, "Key": key}
    if version_id:
        params["VersionId"] = version_id
    _s3_client().delete_object(**params)


async def generate(db, profile, actor, payload):
    """Own the generation commit so failed persistence cannot return a package."""
    from app.routers.buckets import _bucket_storage_config, _log
    from app.services.coverage_plan_pdf import render_coverage_plan_pdf

    profile_id = profile.id
    actor = SimpleNamespace(id=actor.id, name=actor.name, email=actor.email, role=actor.role)
    profile = await _lock_profile(db, profile_id)
    request_fingerprint = _request_fingerprint(payload)
    prior = (await db.execute(select(CoveragePlanPackage).where(CoveragePlanPackage.profile_id == profile_id,
        CoveragePlanPackage.idempotency_key == payload.idempotency_key))).scalar_one_or_none()
    if prior is not None:
        if prior.request_fingerprint != request_fingerprint:
            raise _error("coverage_package_retry_conflict", "This retry key belongs to another generation request.")
        result = await detail(db, profile, prior.id)
        result.pop("snapshot")
        return {**result, "replayed": True}
    current = await _build_current(db, profile)
    if not current["can_generate"]:
        raise _error("coverage_plan_not_ready", current["unavailable_reason"])
    if payload.expected_source_digest != current["digest"] or payload.expected_saved_plan_updated_at != current["saved_at"]:
        raise _error("coverage_plan_source_changed", "The saved Coverage Plan or its financial evidence changed. Refresh before generating a package.")
    version = ((await db.execute(select(func.max(CoveragePlanPackage.version)).where(
        CoveragePlanPackage.profile_id == profile_id))).scalar_one() or 0) + 1
    package_id, file_id, stamp = uuid4(), uuid4(), datetime.now(UTC)
    snapshot = {**current["snapshot"], "package": {"id": str(package_id), "version": version, "created_at": stamp.isoformat()}}
    try:
        pdf = await asyncio.to_thread(render_coverage_plan_pdf, snapshot)
    except Exception as error:
        raise _error("coverage_package_pdf_failed", "The Coverage Plan PDF could not be prepared. Refresh and retry.", 502) from error
    if not isinstance(pdf, bytes) or not pdf.startswith(b"%PDF-") or not 5 < len(pdf) <= MAX_PDF_BYTES:
        raise _error("coverage_package_pdf_invalid", "The Coverage Plan PDF could not be generated. Retry after refreshing the plan.", 502)
    # Mutators outside the profile lock may finish document analysis while the
    # renderer runs. Check the current source again before uploading bytes.
    profile = await _lock_profile(db, profile_id)
    checked = await _build_current(db, profile)
    if checked["digest"] != current["digest"] or not checked["can_generate"]:
        raise _error("coverage_plan_source_changed", "Financial evidence changed while the package was being prepared. Refresh and retry.")
    digest = hashlib.sha256(pdf).hexdigest()
    _, prefix, _ = _bucket_storage_config()
    key = f"{prefix}/coverage-plan-packages/{profile_id}/{package_id}/v{version}-{digest}.pdf"
    stored, storage_version = False, None
    try:
        storage_version = await asyncio.to_thread(_store, key, pdf)
        stored = True
        profile = await _lock_profile(db, profile_id)
        checked = await _build_current(db, profile)
        if checked["digest"] != current["digest"] or not checked["can_generate"]:
            raise _error("coverage_plan_source_changed", "Financial evidence changed before the package could be saved. Refresh and retry.")
        file_name = f"Coverage Plan - v{version} - {stamp:%Y-%m-%d}.pdf"
        file = BucketFile(id=file_id, document_family_id=file_id, document_version_number=1,
            is_current_document_version=True, document_version_status="current", bucket_id=current["bucket_id"],
            file_name=file_name, s3_key=key, s3_version_id=storage_version, content_type="application/pdf", size_bytes=len(pdf),
            content_hash=digest, status="uploaded", source_kind="generated", source_detail=f"{SOURCE_PREFIX}v{version}",
            source_entity_type=SOURCE_TYPE, source_entity_id=package_id, source_immutable_ref=str(package_id),
            uploaded_by_user_id=actor.id, uploaded_by_name=actor.name, uploaded_by_email=actor.email)
        package = CoveragePlanPackage(id=package_id, profile_id=profile_id, bucket_id=current["bucket_id"], bucket_file_id=file_id,
            version=version, schema_version=snapshot.get("schema_version", 1), title="Coverage Plan", file_name=file_name,
            source_digest=current["digest"], saved_plan_updated_at=current["saved_at"], idempotency_key=payload.idempotency_key,
            request_fingerprint=request_fingerprint, snapshot=snapshot, pdf_bytes=pdf, pdf_sha256=digest, size_bytes=len(pdf),
            s3_key=key, s3_version_id=storage_version, created_at=stamp, created_by_user_id=actor.id, created_by_name=actor.name)
        db.add(file)
        await db.flush()
        db.add(package)
        await _log(db, current["bucket_id"], "coverage_plan_package_generated", user=actor,
            target_type=SOURCE_TYPE, target_id=str(package_id), detail=f"Coverage Plan v{version}")
        await db.commit()
    except Exception as error:
        await db.rollback()
        if stored:
            try:
                await asyncio.to_thread(_discard, key, storage_version)
            except Exception:  # noqa: BLE001 - only a unique uncommitted object is left for storage cleanup
                log.exception("Coverage Plan uncommitted object cleanup failed package=%s", package_id)
        if isinstance(error, HTTPException):
            raise
        raise _error("coverage_package_save_failed", "The package could not be saved. Refresh and retry; no new version was recorded.", 503) from error
    return _read(package, latest=version, current=current, available=True)


async def pdf(db, profile, package_id):
    package, _file = await _load(db, profile, package_id, require_available=True)
    raw = (await db.execute(select(CoveragePlanPackage.pdf_bytes).where(CoveragePlanPackage.id == package.id))).scalar_one()
    if len(raw) != package.size_bytes or hashlib.sha256(raw).hexdigest() != package.pdf_sha256 or not raw.startswith(b"%PDF-"):
        raise _error("coverage_package_pdf_integrity", "The retained Coverage Plan PDF requires review.")
    return package.file_name, raw


def _verify_storage(package):
    from app.routers.buckets import _bucket_storage_config, _s3_client

    bucket, _, _ = _bucket_storage_config()
    params = {"Bucket": bucket, "Key": package.s3_key}
    if package.s3_version_id:
        params["VersionId"] = package.s3_version_id
    client = _s3_client()
    head = client.head_object(**params)
    if int(head.get("ContentLength") or 0) != package.size_bytes:
        raise ValueError("Stored PDF size differs from retained bytes")
    response = client.get_object(**params)
    stream = response["Body"]
    try:
        raw = stream.read(MAX_PDF_BYTES + 1)
    finally:
        stream.close()
    if hashlib.sha256(raw).hexdigest() != package.pdf_sha256 or not raw.startswith(b"%PDF-"):
        raise ValueError("Stored PDF differs from retained bytes")


async def share(db, profile, actor, package_id, payload):
    from app.routers.buckets import _generate_passcode, _hash_passcode, _log, _public_url

    profile = await _lock_profile(db, profile.id)
    package, file = await _load(db, profile, package_id, require_available=True)
    try:
        await asyncio.to_thread(_verify_storage, package)
    except Exception as error:
        raise _error("coverage_package_storage_unavailable", "The exact saved PDF is unavailable for sharing. Try again after reviewing its bucket file.", 503) from error
    passcode = _generate_passcode()
    expires = datetime.now(UTC) + timedelta(days=payload.ttl_days)
    link = BucketShare(bucket_id=package.bucket_id, token=secrets.token_urlsafe(32), recipient_name=payload.recipient_name,
        recipient_email=str(payload.recipient_email) if payload.recipient_email else None, passcode_hash=_hash_passcode(passcode),
        file_delivery_only=True,
        can_preview=True, can_download=payload.can_download, can_add_notes=False, can_upload=False, can_see_internal_notes=False,
        can_use_ai_chat=False, can_view_ai_summary=False, can_view_ai_tasks=False, can_propose_tasks=False,
        status="active", expires_at=expires)
    link.files = [file]
    db.add(link)
    await db.flush()
    await _log(db, package.bucket_id, "coverage_plan_package_shared", user=actor,
        target_type="share", target_id=str(link.id), detail=f"Coverage Plan v{package.version}")
    await db.commit()
    return {"id": link.id, "url": _public_url(f"/buckets/share/{link.token}"), "passcode": passcode,
        "expires_at": expires, "package_id": package.id, "version": package.version,
        "bucket_file_id": file.id, "can_download": link.can_download}
