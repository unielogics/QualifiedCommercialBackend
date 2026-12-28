"""Authorized per-client staging, review and atomic real application submission."""
import asyncio
import hashlib
import mimetypes
import re
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select

from app.config import get_settings
from app.db import SessionLocal
from app.enums import Role
from app.models.tax_partner_application import (
    TaxPartnerApplicationDraft as Draft,
)
from app.models.tax_partner_application import (
    TaxPartnerApplicationEvent as Event,
)
from app.models.tax_partner_application import (
    TaxPartnerConsent as Consent,
)
from app.models.tax_partner_application import (
    TaxPartnerStagedFile as File,
)
from app.schemas.tax_partner_application import CONSENT_TEXT, CONSENT_VERSION, ApplicationFields
from app.services import middesk_prefill, middesk_prefill_cache, partner_cockpit
from app.services import partner_workspace as partners
from app.services import tax_application_storage as storage
from app.services.tax_application_prefill import document_category

DESK = {Role.SUPER_ADMIN, Role.LOAN_EXEC}


def now():
    return datetime.now(UTC)


def utc(value):
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


def digest(value):
    return partners.fingerprint(value)


def identity(client):
    return digest({key: str(client.get(key) or "").strip().casefold() for key in ("full_name", "email", "phone")})


async def profile_identity(db, profile):
    from app.models.public_underwriting_intake import PublicUnderwritingIntake
    from app.services.partner_client_authority import identity_digest
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id, populate_existing=True) if profile.intake_id else None
    return digest({"canonical": await identity_digest(db, profile), "phone": getattr(intake, "phone", None)})


def event(db, draft, actor, action, **details):
    db.add(Event(draft_id=draft.id, actor_user_id=getattr(actor, "id", None), action=action, details=details, created_at=now()))


def scope(user, *, cockpit_company_id=None, include_handed_off=False):
    if cockpit_company_id is not None:
        return and_(
            user.role == Role.SUPER_ADMIN,
            Draft.staff_cockpit.is_(True),
            Draft.company_id == cockpit_company_id,
            Draft.created_by_user_id == user.id,
            True if include_handed_off else Draft.handed_off_to_firm_at.is_(None),
        )
    visible = or_(Draft.staff_cockpit.is_(False), Draft.handed_off_to_firm_at.is_not(None))
    if user.role in DESK:
        return Draft.staff_cockpit.is_(False)
    return and_(visible, Draft.company_id == user.referral_partner_company_id,
        True if user.referral_partner_company_admin else Draft.created_by_user_id == user.id)


async def load(db, user, draft_id, *, lock=False, active=False, cockpit_company_id=None, cockpit_cleanup=False):
    if cockpit_company_id is None:
        await partners.require_workspace(db, user)
    else:
        await partner_cockpit.require_company(db, user, cockpit_company_id, ready=not cockpit_cleanup)
    stmt = select(Draft).where(Draft.id == draft_id, scope(
        user, cockpit_company_id=cockpit_company_id, include_handed_off=cockpit_cleanup,
    )).execution_options(populate_existing=True)
    row = await db.scalar(stmt.with_for_update() if lock else stmt)
    if row is None:
        raise HTTPException(404, "Application draft not found")
    if active and (row.status != "draft" or utc(row.expires_at) <= now()):
        raise HTTPException(409, "This application draft is no longer active")
    if cockpit_company_id is not None and not cockpit_cleanup:
        await consent(db, row)
    return row


async def files(db, row):
    return list((await db.scalars(select(File).where(File.draft_id == row.id).order_by(File.created_at, File.id)
        .execution_options(populate_existing=True))).all())


async def consent(db, row, *, required=True):
    record = await db.scalar(select(Consent).where(Consent.draft_id == row.id).order_by(Consent.version.desc())
        .execution_options(populate_existing=True))
    if required and (record is None or record.revoked_at or record.identity_digest != identity(row.client)
            or not valid_snapshot(record.snapshot)):
        raise HTTPException(403, "Current specific client authorization is required before document transfer or processing")
    return record


def valid_snapshot(body):
    try:
        obtained = datetime.fromisoformat(body["consent_obtained_at"])
        expiry = datetime.fromisoformat(body["expires_at"]) if body.get("expires_at") else None
        return bool(body.get("consent_version") == CONSENT_VERSION and body.get("attested") is True
            and body.get("use_authorized") is True and body.get("disclosure_authorized") is True
            and body.get("source_reference") and body.get("purpose") and body.get("recipient") and body.get("data_categories")
            and obtained.tzinfo is not None and obtained <= now() and (expiry is None or expiry.tzinfo is not None and expiry > now())
            and (not body.get("tax_information_included") or body.get("tax_consent_reference")))
    except (KeyError, ValueError, TypeError):
        return False


def touch(row):
    row.updated_at, row.expires_at = now(), now() + timedelta(days=7)
    row.revision += 1


def check_revision(row, expected):
    if row.revision != expected:
        raise HTTPException(409, "The application draft changed. Reload before saving")


def public_consent(record):
    return {"id": record.id, "version": record.version, "source": record.source,
        "snapshot": {key: value for key, value in record.snapshot.items() if not key.startswith("_")},
        "client_acknowledged": False, "recorded_by_user_id": record.recorded_by_user_id,
        "created_at": record.created_at, "revoked_at": record.revoked_at, "disclosure": CONSENT_TEXT} if record else None


async def read(db, user, draft_id, *, cockpit_company_id=None):
    row = await load(db, user, draft_id, cockpit_company_id=cockpit_company_id)
    redacted = False
    if row.submission and user.role not in DESK:
        from app.services import application_profiles
        try:
            await application_profiles.load_profile(db, UUID(row.submission["profile_id"]), user)
        except HTTPException:
            redacted = True
    return await read_row(db, row, redacted=redacted)


async def read_row(db, row, *, redacted=False):
    expired = row.status == "draft" and utc(row.expires_at) <= now()
    sources = await files(db, row)
    authority = await consent(db, row, required=False)
    redacted = redacted or not authority or bool(authority.revoked_at) or not valid_snapshot(authority.snapshot)
    fields = row.fields if row.status == "draft" and not expired else {
        key: value for key, value in row.fields.items() if key != "business_ein"
    }
    preview_scope = f"?company_id={row.company_id}" if row.staff_cockpit and row.handed_off_to_firm_at is None else ""
    return {"id": row.id, "company_id": row.company_id, "created_by_user_id": row.created_by_user_id,
        "revision": row.revision, "source_revision": row.source_revision, "status": "expired" if expired else row.status,
        "client": row.client, "fields": {} if redacted else fields, "field_sources": {} if redacted else row.field_sources,
        "prefill": {"status": row.prefill_status, "suggestions": {} if redacted else row.suggestions, "warnings": [] if redacted else row.warnings,
            "mixed_entities": any(item.get("code") == "mixed_entities" for item in row.warnings)},
        "files": [{"id": file.id, "file_name": file.file_name, "content_type": file.content_type,
            "size_bytes": file.size_bytes, "content_hash": file.content_hash, "upload_status": file.upload_status,
            "analysis_status": file.analysis_status, "parent_file_id": file.parent_file_id, "entry_path": file.entry_path,
            "document_category": document_category(file.analysis) if (
                file.upload_status == "received" and file.analysis_status == "completed"
                and not file.excluded_at and not file.purged_at
            ) else None,
            "extraction": file.analysis if file.analysis_status == "archive" else None,
            "received_at": file.received_at, "excluded": bool(file.excluded_at),
            "upload_idempotency_key": file.idempotency_key,
            "preview_path": f"/partner-workspace/application-drafts/{row.id}/files/{file.id}/preview{preview_scope}" if file.upload_status == "received" and not file.purged_at else None}
            for file in sources if not redacted], "authority": public_consent(authority), "review": None if redacted else row.review,
        "expires_at": utc(row.expires_at), "created_at": utc(row.created_at), "updated_at": utc(row.updated_at),
        "submission": row.submission, "handed_off_to_firm_at": utc(row.handed_off_to_firm_at) if row.handed_off_to_firm_at else None}


async def list_drafts(db, user, *, offset=0, limit=50, cockpit_company_id=None):
    if cockpit_company_id is None:
        await partners.require_workspace(db, user)
    else:
        await partner_cockpit.require_company(db, user, cockpit_company_id, ready=True)
    stmt = select(Draft).where(scope(user, cockpit_company_id=cockpit_company_id)).order_by(Draft.updated_at.desc(), Draft.id)
    total = await db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    rows = (await db.scalars(stmt.offset(offset).limit(limit))).all()
    return {"items": [{"id": row.id, "client": row.client, "status": "expired" if row.status == "draft" and utc(row.expires_at) <= now() else row.status,
        "revision": row.revision, "updated_at": row.updated_at, "expires_at": row.expires_at, "submission": row.submission} for row in rows],
        "total": total, "offset": offset, "limit": limit}


async def create(db, user, payload, *, cockpit_company_id=None):
    if cockpit_company_id is None:
        company_id = await partners.firm_id(db, user, payload.company_id)
    else:
        company = await partner_cockpit.require_company(db, user, cockpit_company_id, ready=True)
        if payload.company_id not in {None, company.id} or payload.prospect_id is not None:
            raise HTTPException(422, "Choose the same referral firm to prepare this draft")
        company_id = company.id
    if payload.fields.business_ein:
        raise HTTPException(422, "Record the independently sourced business EIN after creating the authorized draft")
    from app.models.referral_partner_company import ReferralPartnerCompany
    await db.get(ReferralPartnerCompany, company_id, with_for_update=True)
    fingerprint = digest(payload.model_dump(mode="json"))
    prior = await db.scalar(select(Draft).where(Draft.company_id == company_id, Draft.idempotency_key == payload.idempotency_key))
    if prior:
        cockpit = cockpit_company_id is not None
        authorized_retry = prior.created_by_user_id == user.id or (
            not cockpit and (user.role in DESK or user.referral_partner_company_admin)
        )
        if prior.staff_cockpit != cockpit or prior.request_fingerprint != fingerprint or not authorized_retry:
            raise HTTPException(409, "Application retry belongs to another request")
        return await read_row(db, prior)
    client = payload.client.model_dump(mode="json")
    client["email"] = client["email"].casefold()
    body = {**payload.fields.model_dump(mode="json", exclude_none=True), **{key: value for key, value in client.items() if value is not None}}
    row = Draft(company_id=company_id, created_by_user_id=user.id, client=client, fields=body, field_sources={},
        staff_cockpit=cockpit_company_id is not None,
        revision=1, source_revision=0, status="draft", prefill_status="idle", suggestions={}, warnings=[],
        idempotency_key=payload.idempotency_key, request_fingerprint=fingerprint, created_at=now(), updated_at=now(), expires_at=now() + timedelta(days=7))
    if payload.prospect_id:
        prospect = await db.scalar(select(partners.PartnerProspect).where(partners.PartnerProspect.id == payload.prospect_id, partners.prospect_scope(user)))
        if not prospect or prospect.converted_intake_id or prospect.archived_at:
            raise HTTPException(404, "Active prospect not found")
        body["_prospect_id"] = str(prospect.id)
    db.add(row)
    await db.flush()
    authority_source = "qc_staff_recorded" if cockpit_company_id is not None else "partner_recorded"
    db.add(Consent(draft_id=row.id, company_id=company_id, version=1, source=authority_source, snapshot=payload.authority.model_dump(mode="json"),
        identity_digest=identity(client), recorded_by_user_id=user.id, recorded_by_role=str(user.role), created_at=now()))
    event(db, row, user, "draft.created", authorization_source=authority_source, consent_version=CONSENT_VERSION)
    await db.flush()
    return await read_row(db, row)


async def patch(db, user, draft_id, payload, *, cockpit_company_id=None):
    row = await load(db, user, draft_id, lock=True, active=True, cockpit_company_id=cockpit_company_id)
    await consent(db, row)
    check_revision(row, payload.expected_revision)
    changes = dict(payload.fields)
    provenance = dict(row.field_sources)
    for key in payload.accepted_suggestions:
        if key == "business_ein":
            raise HTTPException(422, "Enter and confirm the business EIN from an independent source")
        suggestion = (row.suggestions or {}).get(key)
        if not suggestion or suggestion.get("conflict"):
            raise HTTPException(409, "The suggestion is missing or conflicts; choose the value explicitly")
        changes.setdefault(key, suggestion["value"])
        provenance[key] = {**suggestion, "status": "partner_reviewed", "reviewed_by_user_id": str(user.id)}
    for key in changes:
        if key not in payload.accepted_suggestions:
            provenance[key] = {"status": "partner_entered", "prepared_by_user_id": str(user.id)}
    unknown = set(changes) - set(ApplicationFields.model_fields)
    if unknown:
        raise HTTPException(422, "Unsupported application fields: " + ", ".join(sorted(unknown)))
    for key in ("full_name", "email", "phone"):
        if key in changes and str(changes[key] or "").strip().casefold() != str(row.client[key]).strip().casefold():
            raise HTTPException(409, "Authorization belongs to the intended client. Start a new draft to change identity")
    proposed = {key: value for key, value in row.fields.items() if not key.startswith("_")}
    try:
        checked = ApplicationFields.model_validate({**proposed, **changes})
    except ValidationError as error:
        raise HTTPException(422, error.errors(include_context=False, include_input=False)) from error
    if "business_ein" in changes and checked.business_ein and payload.business_ein_confirmed is not True:
        raise HTTPException(422, "Confirm the business EIN came from an independent business source")
    row.fields = {**checked.model_dump(mode="json"), **{key: value for key, value in row.fields.items() if key.startswith("_")}}
    row.field_sources = provenance
    if "business_name" in changes:
        row.review = None
    touch(row)
    event(db, row, user, "draft.fields_saved", fields=sorted(changes), revision=row.revision)
    await db.flush()
    return await read_row(db, row)


async def _authorized_partner_draft(db, user, draft_id, *, cockpit_company_id=None):
    if user.role in DESK and cockpit_company_id is None:
        raise HTTPException(403, "An authorized firm member is required")
    row = await load(db, user, draft_id, active=True, cockpit_company_id=cockpit_company_id)
    return row, await consent(db, row)


async def read_business_ein(db, user, draft_id, *, cockpit_company_id=None):
    row, _ = await _authorized_partner_draft(db, user, draft_id, cockpit_company_id=cockpit_company_id)
    return {"ein": row.fields.get("business_ein")}


async def business_prefill_availability(db, user, draft_id, *, cockpit_company_id=None):
    await _authorized_partner_draft(db, user, draft_id, cockpit_company_id=cockpit_company_id)
    return middesk_prefill.PrefillAvailability(
        enabled=middesk_prefill.partner_configured_key(get_settings()) is not None
    )


async def business_prefill(db, user, draft_id, payload, *, cockpit_company_id=None):
    row, authority = await _authorized_partner_draft(db, user, draft_id, cockpit_company_id=cockpit_company_id)
    check_revision(row, payload.expected_revision)
    settings = get_settings()
    key = middesk_prefill.partner_configured_key(settings)
    user_id = user.id
    if key is None or not middesk_prefill.allow_partner_lookup(user_id, settings.middesk_prefill_daily_limit):
        return middesk_prefill.PrefillResult(status="unavailable")

    authority_id = authority.id
    result = await middesk_prefill_cache.lookup_cached(db, payload.ein.replace("-", ""), key, firm_id=row.company_id)

    # Recheck access and revision after either a cache hit or a provider lookup.
    from app.models.user import User

    actor = await db.get(User, user_id, populate_existing=True)
    if actor is None:
        raise HTTPException(403, "Active firm membership is required")
    row, authority = await _authorized_partner_draft(db, actor, draft_id, cockpit_company_id=cockpit_company_id)
    check_revision(row, payload.expected_revision)
    if authority.id != authority_id:
        raise HTTPException(409, "Client authorization changed. Review the draft before searching again")

    industry = result.suggestions.industry if result.suggestions else None
    if industry and industry.naics:
        from app.routers.quidity_reviews import naics_codes

        if industry.naics not in naics_codes():
            industry.naics = None
    return result


async def upload_init(db, user, draft_id, payload, *, cockpit_company_id=None):
    row = await load(db, user, draft_id, lock=True, active=True, cockpit_company_id=cockpit_company_id)
    await consent(db, row)
    from app.routers.buckets import _sanitize_upload_content_type
    normalized_type = _sanitize_upload_content_type(payload.content_type)
    if PurePosixPath(payload.file_name.lower()).suffix not in storage.EXTENSIONS:
        raise HTTPException(422, "Choose PDF, images, spreadsheets, text, Word or ZIP files")
    prior = await db.scalar(select(File).where(File.draft_id == row.id, File.idempotency_key == payload.idempotency_key))
    if prior:
        if (prior.file_name, prior.content_type, prior.size_bytes, prior.uploaded_by_user_id) != (payload.file_name, normalized_type, payload.size_bytes, user.id):
            raise HTTPException(409, "Upload retry belongs to another source")
        if prior.upload_status != "uploading":
            return {"file_id": prior.id, "upload_url": None, "required_headers": {}, "already_received": True}
        file = prior
    else:
        if len(await files(db, row)) >= storage.MAX_FILES:
            raise HTTPException(422, "This draft has reached its 120-file limit")
        file = File(draft_id=row.id, file_name=payload.file_name, content_type=normalized_type, size_bytes=payload.size_bytes,
            s3_key=f"partner-staging/{row.company_id}/{row.id}/uploads/{uuid4().hex}", uploaded_by_user_id=user.id,
            idempotency_key=payload.idempotency_key, upload_status="uploading", analysis_status="pending", created_at=now())
        db.add(file)
        file.original_upload_key = file.s3_key
        touch(row)
        await db.flush()
    url, headers = storage.upload_url(file.s3_key, file.content_type)
    return {"file_id": file.id, "upload_url": url, "required_headers": headers, "already_received": False}


async def complete(db, user, draft_id, file_id, *, cockpit_company_id=None):
    row = await load(db, user, draft_id, lock=True, active=True, cockpit_company_id=cockpit_company_id)
    await consent(db, row)
    file = await db.get(File, file_id, populate_existing=True)
    if not file or file.draft_id != row.id or file.purged_at:
        raise HTTPException(404, "Staged upload not found")
    if file.upload_status == "received":
        return await read_row(db, row)
    if file.upload_status != "uploading":
        raise HTTPException(409, "This upload was abandoned. Select the source again")
    key, version, content_hash, raw = await storage.seal(file)
    archive = storage.transport_archive(raw, file.file_name, file.content_type)
    created_keys = [key]
    try:
        if archive:
            entries, skipped = storage.archive_entries(raw)
            if len(entries) + len(await files(db, row)) > storage.MAX_FILES:
                raise HTTPException(422, "ZIP expansion exceeds the 120-file draft limit")
            hashes = {item.content_hash for item in await files(db, row) if item.content_hash}
            for name, body in entries:
                hashed = hashlib.sha256(body).hexdigest()
                if hashed in hashes:
                    continue
                content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
                child_key, child_version = await storage.put_child(row, name, body, content_type)
                created_keys.append(child_key)
                db.add(File(draft_id=row.id, file_name=name[-255:], content_type=content_type, size_bytes=len(body),
                    s3_key=child_key, s3_version_id=child_version, content_hash=hashed, parent_file_id=file.id, entry_path=name,
                    uploaded_by_user_id=user.id, upload_status="received", analysis_status="pending", created_at=now(), received_at=now()))
                hashes.add(hashed)
            file.analysis_status = "archive"
            file.analysis = {"skipped": skipped}
        file.s3_key, file.s3_version_id, file.content_hash = key, version, content_hash
        file.upload_status, file.received_at = "received", now()
        row.source_revision += 1
        row.review = None
        row.prefill_status, row.job_attempts = "queued", 0
        row.job_token, row.job_expires_at = None, None
        touch(row)
        event(db, row, user, "upload.received", file_id=str(file.id), content_hash=content_hash, source_revision=row.source_revision)
        await db.flush()
    except Exception:
        for created in created_keys:
            await storage.discard(created)
        raise
    return await read_row(db, row)


async def abandon_upload(db, user, draft_id, file_id, *, cockpit_company_id=None):
    row = await load(db, user, draft_id, lock=True, active=True, cockpit_company_id=cockpit_company_id, cockpit_cleanup=True)
    if cockpit_company_id is not None and row.handed_off_to_firm_at is not None:
        raise HTTPException(409, "The firm is now responsible for this application")
    file = await db.get(File, file_id, populate_existing=True)
    if not file or file.draft_id != row.id:
        raise HTTPException(404, "Staged upload not found")
    if file.upload_status == "received":
        raise HTTPException(409, "Review or exclude received sources instead of abandoning them")
    file.upload_status = "abandoned"
    touch(row)
    event(db, row, user, "upload.abandoned", file_id=str(file.id))
    await db.flush()
    return await read_row(db, row)


async def preview_file(db, user, draft_id, file_id, *, cockpit_company_id=None):
    row = await load(db, user, draft_id, cockpit_company_id=cockpit_company_id)
    if row.status in {"cancelled", "expired"} or row.status == "draft" and utc(row.expires_at) <= now():
        raise HTTPException(404, "Staged source unavailable")
    await consent(db, row)
    if row.submission:
        from app.services import application_profiles
        await application_profiles.load_profile(db, UUID(row.submission["profile_id"]), user)
    file = await db.get(File, file_id, populate_existing=True)
    if not file or file.draft_id != row.id or file.upload_status != "received" or file.purged_at:
        raise HTTPException(404, "Staged source unavailable")
    return {"url": storage.preview_url(file), "expires_in": 60, "file": {"id": file.id, "file_name": file.file_name,
        "content_type": file.content_type, "created_at": file.received_at, "content_hash": file.content_hash}}


async def queue_prefill(db, user, draft_id, *, cockpit_company_id=None):
    row = await load(db, user, draft_id, lock=True, active=True, cockpit_company_id=cockpit_company_id)
    await consent(db, row)
    if row.prefill_status != "running" or not row.job_expires_at or utc(row.job_expires_at) <= now():
        row.prefill_status, row.job_attempts = "queued", 0
    touch(row)
    await db.flush()
    return await read_row(db, row)


async def review_sources(db, user, draft_id, payload, *, cockpit_company_id=None):
    row = await load(db, user, draft_id, lock=True, active=True, cockpit_company_id=cockpit_company_id)
    authority = await consent(db, row)
    check_revision(row, payload.expected_revision)
    sources = await files(db, row)
    received = {file.id for file in sources if file.upload_status == "received" and file.analysis_status != "archive"}
    selected, excluded = set(payload.reviewed_file_ids), set(payload.excluded_file_ids)
    if selected & excluded or selected | excluded != received:
        raise HTTPException(409, "Review or exclude every received document on this exact draft")
    if any((file.analysis or {}).get("authority_blocked") for file in sources if file.id in selected):
        raise HTTPException(403, "Specific tax-information authority is missing; exclude the source or record current evidence in a new draft")
    if selected and not authority.snapshot["tax_information_included"] and not payload.non_tax_confirmed:
        raise HTTPException(422, "Explicitly confirm that the reviewed sources contain no tax information requiring separate consent")
    if not authority.snapshot["tax_information_included"] and any((file.analysis or {}).get("tax_document") is True for file in sources if file.id in selected):
        raise HTTPException(403, "Detected tax information requires specific current consent; a non-tax confirmation cannot override it")
    for file in sources:
        if file.id in received:
            file.excluded_at = now() if file.id in excluded else None
    row.review = {"source_revision": row.source_revision, "business_name": row.fields.get("business_name"),
        "reviewed_file_ids": sorted(str(value) for value in selected), "excluded_file_ids": sorted(str(value) for value in excluded),
        "same_client_confirmed": True, "non_tax_confirmed": payload.non_tax_confirmed,
        "reason": payload.reason, "reviewed_by_user_id": str(user.id), "reviewed_at": now().isoformat()}
    touch(row)
    event(db, row, user, "sources.reviewed", **row.review)
    await db.flush()
    return await read_row(db, row)


async def submit(db, user, draft_id, payload, request):
    row = await load(db, user, draft_id, lock=True)
    fingerprint = digest(payload.model_dump(mode="json", exclude={"expected_revision"}))
    if row.submission:
        if row.submit_key != payload.idempotency_key or row.submit_fingerprint != fingerprint:
            raise HTTPException(409, "This draft was already submitted")
        return {**await read_row(db, row), "deduplicated": True}
    if row.status != "draft" or utc(row.expires_at) <= now():
        raise HTTPException(409, "Application draft is no longer active")
    authority = await consent(db, row)
    check_revision(row, payload.expected_revision)
    values = dict(row.fields)
    prospect_id = values.pop("_prospect_id", None)
    declared_ein = values.pop("business_ein", None)
    from app.schemas.client_application import ClientApplicationFields
    from app.services.client_application import validate_submission
    vertical = {"mca_refinance": "mca", "real_estate": "real_estate", "dealer": "dealer", "main_street": "main_street"}[values["variant"]]
    try:
        canonical = ClientApplicationFields.model_validate({**values, "requested_loan_amount": values.get("requested_amount"), "funding_need": values.get("intent")})
    except ValidationError as error:
        raise HTTPException(422, error.errors(include_context=False, include_input=False)) from error
    validate_submission(canonical, vertical)
    sources = await files(db, row)
    if any(file.upload_status == "uploading" for file in sources):
        raise HTTPException(409, "Wait for uploads to be received before submitting; analysis can finish separately")
    # A transport ZIP may contain excluded clients/unsupported entries. Never
    # promote it wholesale: only explicitly reviewed individual sources cross
    # into the canonical client room.
    material = [file for file in sources if file.upload_status == "received" and not file.excluded_at and file.analysis_status != "archive"]
    included = material
    if material and (not row.review or row.review["source_revision"] != row.source_revision or row.review.get("business_name") != values.get("business_name")
            or set(row.review["reviewed_file_ids"]) != {str(file.id) for file in material}):
        raise HTTPException(409, "Review the received sources and confirm they belong to this client before submitting")
    if any((file.analysis or {}).get("authority_blocked") for file in material):
        raise HTTPException(403, "Specific authority is required for the selected tax source")
    if material and not authority.snapshot["tax_information_included"] and (not row.review.get("non_tax_confirmed")
            or any((file.analysis or {}).get("tax_document") is True for file in material)):
        raise HTTPException(403, "Specific tax consent or a current explicit non-tax source review is required")
    # Re-read sealed bytes before linking. Mutable browser staging URLs can
    # never replace a document after this reviewed submission.
    for file in included:
        await storage.read(file)
    from app.routers import dealer_ai_intake as core
    shared = core.BrokerLeadCreate.model_validate({**values, "secure_room_pin": payload.secure_room_pin,
        "application_completion": "operator", "invitation_channels": [], "notify_client": False})
    if user.role in DESK:
        raise HTTPException(403, "The authorized partner must submit their prepared application")
    # Existing source/ownership and duplicate controls remain authoritative.
    created = await core._create_admin_ai_lead_core(shared, request, user, db, commit=False,
        partner_prospect_id=UUID(prospect_id) if prospect_id else None)
    intake = await db.get(core.PublicUnderwritingIntake, created.intake.id)
    from app.services import application_profiles as profiles
    profile = await profiles.find_profile(db, intake_id=intake.id)
    if declared_ein:
        from app.services.business_ein import record_application

        await record_application(db, profile, declared_ein)
        row.fields = {key: value for key, value in row.fields.items() if key != "business_ein"}
    from app.models.bucket import BucketFile
    from app.models.user import User
    from app.services.bucket_ai import enqueue_file_analysis
    from app.services.document_versions import mark_received
    promoted = {}
    uploaders = {actor.id: actor for actor in (await db.scalars(select(User).where(User.id.in_({file.uploaded_by_user_id for file in included})))).all()}
    for file in included:
        target = BucketFile(id=uuid4(), bucket_id=intake.bucket_id, upload_link_id=intake.bucket_upload_link_id,
            file_name=file.file_name, content_type=file.content_type, size_bytes=file.size_bytes, s3_key=file.s3_key,
            s3_version_id=file.s3_version_id, content_hash=file.content_hash, status="uploaded", source_kind="dealer_partner",
            source_detail=f"tax_application:{row.id}", uploaded_by_user_id=file.uploaded_by_user_id,
            uploaded_by_name=uploaders[file.uploaded_by_user_id].name, uploaded_by_email=uploaders[file.uploaded_by_user_id].email, created_at=file.received_at)
        if file.parent_file_id and file.parent_file_id in promoted:
            target.parent_zip_file_id, target.zip_entry_path = promoted[file.parent_file_id].id, file.entry_path
        elif file.parent_file_id:
            target.zip_entry_path = file.entry_path
            target.source_detail = f"tax_application:{row.id};archive:{file.parent_file_id}"
        if file.analysis_status == "archive":
            target.extraction_status = "extracted"
        db.add(target)
        await db.flush()
        await mark_received(db, target)
        await enqueue_file_analysis(db, target)
        file.promoted_file_id = target.id
        promoted[file.id] = target
    from app.schemas.partner_client_authority import AuthorityEvidenceWrite
    from app.services import partner_client_authority as ordinary_authority
    await ordinary_authority.record_evidence(db, profile, AuthorityEvidenceWrite(idempotency_key=uuid4(),
        scopes=authority.snapshot["scopes"], purpose=authority.snapshot["purpose"], recipient=authority.snapshot["recipient"],
        source_reference=authority.snapshot["source_reference"], expires_at=authority.snapshot.get("expires_at"), authority_attested=True), user, request)
    submitted_at = now()
    from app.services.partner_submitted_files import submission_snapshot

    preparer = {
        "prepared_by_user_id": str(row.created_by_user_id if row.staff_cockpit else user.id),
        "prepared_by_role": str(authority.recorded_by_role if row.staff_cockpit else user.role),
    }
    if row.staff_cockpit:
        preparer.update(submitted_by_user_id=str(user.id), submitted_by_role=str(user.role))
    intake.intake_state = {**(intake.intake_state or {}), "partner_application_submission": {
        "draft_id": str(row.id), **preparer,
        "submitted_at": submitted_at.isoformat(), "client_signed": False, "consent_id": str(authority.id),
        "consent_version": authority.version, "source_revision": row.source_revision,
        "submitted_business_name": intake.business_name,
        "submitted_copy": submission_snapshot(intake, values).model_dump(mode="json")}}
    authority.intake_id, authority.profile_id = intake.id, profile.id
    authority.profile_identity_digest = await profile_identity(db, profile)
    row.status, row.submit_key, row.submit_fingerprint = "submitted", payload.idempotency_key, fingerprint
    row.submission = {"intake_id": str(intake.id), "profile_id": str(profile.id), "submitted_at": submitted_at.isoformat(),
        **preparer, "client_signed": False,
        "document_count": len(material), "analysis_pending": any(file.analysis_status != "completed" for file in material)}
    row.job_token = None
    touch(row)
    event(db, row, user, "application.submitted", **row.submission)
    await db.flush()
    from app.services.concierge.response import ingest

    await ingest(db, intake, kind="submission", now=submitted_at)
    return {**await read_row(db, row), "deduplicated": False}


async def cancel(db, user, draft_id, reason="Cancelled by preparer", *, cockpit_company_id=None):
    row = await load(db, user, draft_id, lock=True, cockpit_company_id=cockpit_company_id, cockpit_cleanup=True)
    if cockpit_company_id is not None and row.handed_off_to_firm_at is not None:
        raise HTTPException(409, "The firm is now responsible for this application")
    if row.submission:
        raise HTTPException(409, "A submitted application must be managed in its actual file")
    row.status, row.job_token = "cancelled", None
    authority = await consent(db, row, required=False)
    if authority and not authority.revoked_at:
        authority.revoked_at, authority.revocation_reason = now(), reason
    touch(row)
    event(db, row, user, "draft.cancelled", reason=reason)
    await db.flush()
    return await read_row(db, row)


async def handoff(db, user, draft_id, payload, *, cockpit_company_id):
    await partner_cockpit.require_company(db, user, cockpit_company_id, ready=True)
    row = await load(db, user, draft_id, lock=True, active=True, cockpit_company_id=cockpit_company_id, cockpit_cleanup=True)
    authority = await consent(db, row)
    if row.handed_off_to_firm_at is not None:
        return await read_row(db, row)
    check_revision(row, payload.expected_revision)
    if any(file.upload_status == "uploading" for file in await files(db, row)):
        raise HTTPException(409, "Wait for uploads to finish before handing off this draft")
    row.handed_off_to_firm_at = now()
    touch(row)
    event(
        db, row, user, "draft.handed_off", company_id=str(row.company_id), consent_id=str(authority.id),
        consent_version=authority.version, firm_handoff_authorized=payload.firm_handoff_authorized,
    )
    await db.flush()
    return await read_row(db, row)


def entity_key(value):
    return re.sub(r"\b(llc|inc|corp|corporation|llp|ltd)\b", "", re.sub(r"[^a-z0-9 ]", " ", value.casefold())).strip()


def aggregate(row, sources):
    suggestions, names, warnings = {}, set(), []
    for file in sources:
        if file.analysis_status == "archive" and (file.analysis or {}).get("skipped"):
            warnings.append({"code": "zip_partial", "file_id": str(file.id), "message": "Some archive entries were skipped. Only reviewed individual documents will be attached."})
        if file.excluded_at or file.analysis_status != "completed":
            continue
        analysis = file.analysis or {}
        names.update(entity_key(value) for value in analysis.get("legal_entity_names", []) if isinstance(value, str) and value.strip())
        for warning in analysis.get("warnings", [])[:10]:
            if isinstance(warning, str):
                warnings.append({"code": "source_warning", "file_id": str(file.id), "message": warning[:500]})
        for field, candidate in (analysis.get("fields") or {}).items():
            if field not in ApplicationFields.model_fields or not isinstance(candidate, dict) or candidate.get("value") in (None, ""):
                continue
            if field in {"variant", "program_key", "requested_amount", "loan_purpose", "intent", "business_ein"}:
                continue
            try:
                value = getattr(ApplicationFields.model_validate({field: candidate["value"]}), field)
            except ValidationError:
                continue
            entry = {"value": value, "file_id": str(file.id), "content_hash": file.content_hash,
                "page": candidate.get("page") if type(candidate.get("page")) is int and candidate["page"] > 0 else None,
                "quote": str(candidate.get("quote") or "")[:500], "status": "suggested", "conflict": False}
            if field in suggestions and suggestions[field]["value"] != entry["value"]:
                suggestions[field]["conflict"] = True
            else:
                suggestions[field] = entry
    declared = row.fields.get("business_name") or row.client.get("business_name")
    if declared:
        names.add(entity_key(declared))
    names.discard("")
    if len(names) > 1:
        warnings.append({"code": "mixed_entities", "message": "Different business identities appear in this packet. Review every source; exclude other clients' documents."})
    row.suggestions, row.warnings = suggestions, warnings


async def process_one(draft_id):
    from app.services.tax_application_prefill import extract
    async with SessionLocal() as db:
        row = await db.scalar(select(Draft).where(Draft.id == draft_id).with_for_update().execution_options(populate_existing=True))
        if not row or row.status != "draft" or utc(row.expires_at) <= now() or row.job_attempts >= 4:
            return False
        if row.prefill_status == "running" and row.job_expires_at and utc(row.job_expires_at) > now():
            return False
        try:
            authority = await consent(db, row)
            from app.models.user import User
            actor = await db.get(User, row.created_by_user_id, populate_existing=True)
            await _require_worker_preparer(db, row, actor)
        except HTTPException:
            row.prefill_status = "needs_review"
            await db.commit()
            return False
        sources = await files(db, row)
        candidates = [file for file in sources if file.upload_status == "received" and not file.excluded_at and file.analysis_status in {"pending", "error"}]
        selected = next((file for file in candidates if file.analysis_status == "pending"), candidates[0] if candidates else None)
        if selected is None:
            aggregate(row, sources)
            row.prefill_status = "needs_review" if row.warnings else "completed"
            await db.commit()
            return False
        token, generation, consent_id = uuid4(), row.source_revision, authority.id
        row.job_token, row.job_expires_at, row.prefill_status = token, now() + timedelta(minutes=2), "running"
        row.job_attempts += 1
        file_id = selected.id
        await db.commit()
        # Recheck the current immutable consent immediately before external AI.
        row = await db.get(Draft, draft_id, populate_existing=True)
        authority = await consent(db, row)
        if row.status != "draft" or authority.id != consent_id:
            return False
        selected = await db.get(File, file_id, populate_existing=True)
        async def authorize_external():
            fresh = await db.get(Draft, draft_id, populate_existing=True)
            current_authority = await consent(db, fresh)
            current_actor = await db.get(User, fresh.created_by_user_id, populate_existing=True)
            if fresh.status != "draft" or utc(fresh.expires_at) <= now() or fresh.job_token != token or fresh.source_revision != generation or current_authority.id != consent_id:
                raise HTTPException(403, "The draft authorization or sources changed before AI processing")
            await _require_worker_preparer(db, fresh, current_actor)
        try:
            result = await extract(db, selected, tax_authorized=authority.snapshot["tax_information_included"], authorize_external=authorize_external)
            failure = False
        except Exception:
            result, failure = {"fields": {}, "warnings": ["Automatic reading failed; retry or complete the application manually"]}, True
        row = await db.scalar(select(Draft).where(Draft.id == draft_id).with_for_update().execution_options(populate_existing=True))
        authority = await consent(db, row, required=False)
        if row.status != "draft" or row.job_token != token or row.source_revision != generation or not authority or authority.id != consent_id or authority.revoked_at or not valid_snapshot(authority.snapshot):
            await db.rollback()
            return False
        if row.staff_cockpit:
            try:
                await _require_worker_preparer(db, row, await db.get(User, row.created_by_user_id, populate_existing=True))
            except HTTPException:
                await db.rollback()
                return False
        selected.analysis, selected.analysis_status = result, "error" if failure else "completed"
        await db.flush()
        sources = await files(db, row)
        aggregate(row, sources)
        if any(item.get("code") == "mixed_entities" for item in row.warnings) or result.get("authority_blocked"):
            row.review = None
        pending = any(file.analysis_status == "pending" and not file.excluded_at for file in sources)
        row.prefill_status = "queued" if pending else "error" if failure else "needs_review" if row.warnings else "completed"
        row.job_token, row.job_expires_at = None, None
        if not failure:
            row.job_attempts = 0
        event(db, row, None, "prefill.finished", file_id=str(file_id), status=selected.analysis_status, source_revision=generation)
        await db.commit()
        return True


async def _require_worker_preparer(db, draft, actor):
    if draft.staff_cockpit and draft.handed_off_to_firm_at is not None:
        portal_type = await partners.portal_type(db, draft.company_id)
        if not await partner_cockpit.firm_ready(db, draft.company_id, portal_type):
            raise HTTPException(403, "The receiving firm is no longer in good standing")
        return
    if actor is None or actor.role not in DESK and actor.referral_partner_company_id != draft.company_id:
        raise HTTPException(403, "The preparer's firm membership changed")
    if draft.staff_cockpit:
        await partner_cockpit.require_company(db, actor, draft.company_id, ready=True)
    else:
        await partners.require_workspace(db, actor)


async def drain_pending(*, limit=3):
    async with SessionLocal() as db:
        ids = list((await db.scalars(select(Draft.id).where(Draft.status == "draft", Draft.expires_at > now(),
            Draft.prefill_status.in_({"queued", "running", "error"}), Draft.job_attempts < 4,
            or_(Draft.job_expires_at.is_(None), Draft.job_expires_at <= now())).order_by(Draft.updated_at).limit(limit))).all())
    return sum(await asyncio.gather(*(process_one(value) for value in ids)))


async def purge_inactive(*, limit=20):
    count = 0
    async with SessionLocal() as db:
        rows = (await db.scalars(select(Draft).where(Draft.purged_at.is_(None), or_(and_(Draft.status.in_({"draft", "submitted"}), Draft.expires_at <= now()),
            Draft.status.in_({"cancelled", "expired"}))).order_by(Draft.expires_at).limit(limit).with_for_update(skip_locked=True))).all()
        for row in rows:
            complete_purge = True
            for file in await files(db, row):
                if file.purged_at:
                    continue
                # A cancelled browser PUT URL can remain usable for 15 minutes.
                # Retain cleanup work until it can no longer recreate the key.
                if utc(file.created_at) + timedelta(minutes=16) > now():
                    complete_purge = False
                    continue
                clean = True if file.promoted_file_id else await storage.discard(file.s3_key)
                if file.original_upload_key and file.original_upload_key != file.s3_key:
                    clean = await storage.discard(file.original_upload_key) and clean
                clean = await storage.discard_sealed_attempts(row, file) and clean
                if clean:
                    file.purged_at, file.analysis = now(), None
                else:
                    complete_purge = False
            row.status, row.job_token = ("submitted" if row.submission else "expired"), None
            row.fields, row.suggestions, row.field_sources, row.warnings = {}, {}, {}, []
            if complete_purge:
                row.purged_at = now()
            event(db, row, None, "draft.expired")
            count += 1
        await db.commit()
    return count


async def _consent_profile(db, user, profile_id, *, lock=False):
    from app.services import application_profiles
    from app.services.financial_workspace import lock_financial_profile
    await partners.require_workspace(db, user)
    profile = await application_profiles.load_profile(db, profile_id, user, partner_scope=None)
    if lock:
        await lock_financial_profile(db, profile)
        await db.refresh(profile)
    return profile


async def source_firm(db, intake):
    link = await db.get(partners.PartnerFileLink, intake.id, populate_existing=True)
    company = link.company_id if link else intake.referral_partner_company_id
    if company is None and intake.broker_id:
        from app.models.user import User
        owner = await db.get(User, intake.broker_id, populate_existing=True)
        company = getattr(owner, "referral_partner_company_id", None)
    return company


async def record_profile_consent(db, user, payload):
    profile = await _consent_profile(db, user, payload.profile_id, lock=True)
    from app.models.public_underwriting_intake import PublicUnderwritingIntake
    from app.services.file_economics_projection import intake_owners
    if not profile.intake_id:
        raise HTTPException(409, "Client-specific referral evidence requires an exact client intake")
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id, populate_existing=True)
    owner = (await intake_owners(db, [intake])).get(intake.id) if intake else None
    if not intake or owner is None or owner.id != profile.id:
        raise HTTPException(409, "The canonical client file changed")
    company = await source_firm(db, intake)
    qc_origin = False
    if payload.recipient_company_id is not None:
        body = payload.authority
        if user.role not in DESK or company is not None or body.scopes or body.commission_authorized or not body.referral_authorized or payload.recipient_company_id not in body.referral_recipient_company_ids:
            raise HTTPException(403, "A named recipient override is only for staff-recorded referral-only permission on a QC-origin file")
        from app.models.referral_partner_company import (
            KIND_REFERRAL_PARTNER,
            ReferralPartnerCompany,
        )
        recipient = await db.get(ReferralPartnerCompany, payload.recipient_company_id)
        if recipient is None or recipient.kind != KIND_REFERRAL_PARTNER:
            raise HTTPException(404, "Named referral firm not found")
        company, qc_origin = recipient.id, True
    if not company:
        raise HTTPException(409, "Assign the client file to its actual referral firm first")
    records = list((await db.scalars(select(Consent).where(Consent.profile_id == profile.id)
        .order_by(Consent.version.desc()).execution_options(populate_existing=True))).all())
    fingerprint = digest(payload.model_dump(mode="json"))
    prior = next((item for item in records if item.snapshot.get("_record_key") == str(payload.idempotency_key)), None)
    if prior:
        if prior.snapshot.get("_request_fingerprint") != fingerprint:
            raise HTTPException(409, "Consent retry belongs to different evidence")
        return public_consent(prior)
    snapshot = {**payload.authority.model_dump(mode="json"), "_record_key": str(payload.idempotency_key),
        "_request_fingerprint": fingerprint, "_qc_origin_referral": qc_origin}
    for previous in records:
        if previous.company_id == company and not previous.revoked_at and set(previous.snapshot.get("scopes", [])) == set(payload.authority.scopes):
            previous.revoked_at, previous.revocation_reason = now(), "Superseded by newly recorded client evidence"
    from app.services.partner_client_authority import identity_digest
    record = Consent(company_id=company, profile_id=profile.id, intake_id=intake.id,
        version=max((item.version for item in records), default=0) + 1, source="partner_recorded", snapshot=snapshot,
        identity_digest=await identity_digest(db, profile), profile_identity_digest=await profile_identity(db, profile),
        recorded_by_user_id=user.id, recorded_by_role=str(user.role), created_at=now())
    db.add(record)
    await db.flush()
    db.add(Event(actor_user_id=user.id, action="consent.recorded", details={"consent_id": str(record.id),
        "version": record.version, "profile_id": str(profile.id), "source": "partner_recorded"}, created_at=now()))
    return public_consent(record)


async def profile_consents(db, user, profile_id):
    profile = await _consent_profile(db, user, profile_id)
    records = list((await db.scalars(select(Consent).where(Consent.profile_id == profile.id)
        .order_by(Consent.version.desc()).execution_options(populate_existing=True))).all())
    if user.role not in DESK:
        records = [record for record in records if record.company_id == user.referral_partner_company_id]
    result = []
    for record in records:
        reviews = await _reviews(db, record)
        reviewed = reviews[-1].details if reviews else None
        if reviewed and user.role not in DESK:
            reviewed = {key: reviewed[key] for key in ("decision", "review_revision", "approved_purposes", "jurisdictions", "reviewed_at")}
        result.append({**public_consent(record), "profile_id": record.profile_id, "intake_id": record.intake_id,
            "review": reviewed})
    from app.models.public_underwriting_intake import PublicUnderwritingIntake
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    qc_origin = bool(intake is not None and await source_firm(db, intake) is None)
    return {"items": result, "profile_id": profile.id, "qc_origin_referral": qc_origin}


async def _load_consent(db, user, consent_id, *, lock=False, cockpit_company_id=None):
    record = await db.get(Consent, consent_id, populate_existing=True)
    if not record:
        raise HTTPException(404, "Client consent evidence not found")
    if record.profile_id:
        if cockpit_company_id is not None:
            raise HTTPException(404, "Client consent evidence not found")
        await _consent_profile(db, user, record.profile_id, lock=lock)
    elif record.draft_id:
        await load(db, user, record.draft_id, lock=lock, cockpit_company_id=cockpit_company_id, cockpit_cleanup=True)
    else:
        raise HTTPException(404, "Client consent evidence not found")
    return await db.get(Consent, consent_id, with_for_update=lock, populate_existing=True)


async def revoke_consent(db, user, consent_id, reason, *, cockpit_company_id=None):
    record = await _load_consent(db, user, consent_id, lock=True, cockpit_company_id=cockpit_company_id)
    if record.revoked_at is None:
        record.revoked_at, record.revocation_reason = now(), reason
        db.add(Event(draft_id=record.draft_id, actor_user_id=user.id, action="consent.revoked",
            details={"consent_id": str(record.id), "version": record.version, "reason": reason}, created_at=now()))
        if record.draft_id:
            row = await db.get(Draft, record.draft_id)
            row.job_token = None
        if record.profile_id:
            from app.services import partner_client_authority
            profile = await _consent_profile(db, user, record.profile_id)
            await partner_client_authority.invalidate_for_contact_change(db, profile, actor=user)
    await db.flush()
    return public_consent(record)


async def _reviews(db, record):
    rows = list((await db.scalars(select(Event).where(Event.action == "consent.eligibility_reviewed",
        Event.details["consent_id"].as_string() == str(record.id)))).all())
    return sorted(rows, key=lambda item: int(item.details["review_revision"]))


async def review_consent(db, user, consent_id, payload):
    partners.require_desk(user)
    record = await _load_consent(db, user, consent_id, lock=True)
    if record.version != payload.expected_version or record.revoked_at or not valid_snapshot(record.snapshot):
        raise HTTPException(409, "Client consent evidence is no longer current")
    prior = await _reviews(db, record)
    fingerprint = digest(payload.model_dump(mode="json"))
    retry = next((item for item in prior if item.details["idempotency_key"] == str(payload.idempotency_key)), None)
    if retry:
        if retry.details["request_fingerprint"] != fingerprint:
            raise HTTPException(409, "Review retry belongs to another decision")
        return retry.details
    revision = prior[-1].details["review_revision"] if prior else 0
    if payload.expected_review_revision != revision:
        raise HTTPException(409, "Client eligibility review changed; reload before reviewing")
    if payload.decision == "approved":
        for purpose in payload.approved_purposes:
            if not record.snapshot.get(purpose + "_authorized"):
                raise HTTPException(422, "The client evidence does not authorize this purpose")
        if record.snapshot["jurisdiction"] not in payload.jurisdictions:
            raise HTTPException(422, "Review the recorded client's actual jurisdiction")
    details = {"consent_id": str(record.id), "consent_version": record.version, "review_revision": revision + 1,
        "idempotency_key": str(payload.idempotency_key), "request_fingerprint": fingerprint, "decision": payload.decision,
        "approved_purposes": payload.approved_purposes, "jurisdictions": payload.jurisdictions,
        "evidence_refs": payload.evidence_refs, "reason": payload.reason, "reviewed_at": now().isoformat(),
        "reviewed_by_user_id": str(user.id)}
    db.add(Event(draft_id=record.draft_id, actor_user_id=user.id, action="consent.eligibility_reviewed", details=details, created_at=now()))
    await db.flush()
    return details


async def consent_eligibility(db, *, intake_id=None, profile_id=None, company_id, purpose="commission", recipient_company_id=None, lock=False):
    """Specific client evidence only; never a substitute for firm eligibility."""
    if purpose not in {"commission", "referral"}:
        raise ValueError("Unsupported client consent purpose")
    stmt = select(Consent).where(Consent.company_id == company_id)
    if profile_id is not None:
        stmt = stmt.where(Consent.profile_id == profile_id)
    if intake_id is not None:
        stmt = stmt.where(Consent.intake_id == intake_id)
    if profile_id is None and intake_id is None:
        raise ValueError("An exact client intake or profile is required")
    stmt = stmt.order_by(Consent.version.desc()).limit(1).execution_options(populate_existing=True)
    record = await db.scalar(stmt.with_for_update() if lock else stmt)
    result = {"eligible": False, "status": "missing_client_consent", "source_id": str(record.id) if record else None,
        "version": record.version if record else None, "company_id": str(company_id), "intake_id": str(intake_id) if intake_id else None,
        "profile_id": str(profile_id) if profile_id else None, "jurisdictions": [], "expires_at": None,
        "reviewed_at": None, "review_revision": 0, "evidence_refs": []}
    if record is None:
        return result
    result.update(intake_id=str(record.intake_id) if record.intake_id else None,
        profile_id=str(record.profile_id) if record.profile_id else None, expires_at=record.snapshot.get("expires_at"))
    from app.models.application_profile import ApplicationProfile
    profile = await db.get(ApplicationProfile, record.profile_id, populate_existing=True) if record.profile_id else None
    if record.intake_id:
        from app.models.public_underwriting_intake import PublicUnderwritingIntake
        intake = await db.get(PublicUnderwritingIntake, record.intake_id, populate_existing=True)
        link = await db.get(partners.PartnerFileLink, record.intake_id, populate_existing=True)
        current_company = link.company_id if link else getattr(intake, "referral_partner_company_id", None)
        if current_company is None and intake and intake.broker_id:
            from app.models.user import User
            owner = await db.get(User, intake.broker_id, populate_existing=True)
            current_company = getattr(owner, "referral_partner_company_id", None)
        qc_referral = bool(intake and current_company is None and record.snapshot.get("_qc_origin_referral") is True
            and purpose == "referral" and recipient_company_id == company_id and not record.snapshot.get("commission_authorized")
            and not record.snapshot.get("scopes") and str(company_id) in record.snapshot.get("referral_recipient_company_ids", []))
        if not intake or current_company != company_id and not qc_referral:
            result["status"] = "client_firm_changed"
            return result
    # Staged identity is intentionally re-bound only by the reviewed atomic submit.
    expected_identity = await profile_identity(db, profile) if profile else None
    if record.revoked_at or not valid_snapshot(record.snapshot) or not record.profile_identity_digest or record.profile_identity_digest != expected_identity:
        result["status"] = "inactive_client_consent"
        return result
    if not record.snapshot.get(purpose + "_authorized"):
        result["status"] = "purpose_not_authorized"
        return result
    if purpose == "referral" and (recipient_company_id is None or str(recipient_company_id) not in record.snapshot.get("referral_recipient_company_ids", [])):
        result["status"] = "recipient_not_authorized"
        return result
    reviews = await _reviews(db, record)
    review = reviews[-1].details if reviews else None
    if not review:
        result["status"] = "requires_staff_review"
        return result
    result.update(jurisdictions=review["jurisdictions"], reviewed_at=review["reviewed_at"],
        review_revision=review["review_revision"], evidence_refs=review["evidence_refs"])
    result["eligible"] = review["decision"] == "approved" and purpose in review["approved_purposes"]
    result["status"] = "approved" if result["eligible"] else "not_approved"
    return result


async def require_supplement_tax_consent(db, intake, profile, company_id):
    """Use current consent bound to this firm, client identity and exact submitted file."""
    records = await db.scalars(select(Consent).where(
        Consent.intake_id == intake.id, Consent.profile_id == profile.id, Consent.company_id == company_id,
    ).order_by(Consent.version.desc()).execution_options(populate_existing=True))
    required = {"upload_financial_documents", "submit_to_qc"}
    record = next((item for item in records if required.issubset(item.snapshot.get("scopes", []))), None)
    if (
        record is None or record.revoked_at or not valid_snapshot(record.snapshot)
        or record.snapshot.get("tax_information_included") is not True
        or record.profile_identity_digest != await profile_identity(db, profile)
    ):
        raise HTTPException(403, {
            "code": "tax_information_consent_required",
            "message": "Record current tax-information consent for this client file before adding tax documents.",
        })


async def staged_promoted_source_authorized(db, file, *, raw=None, analysis=None):
    """Narrow processing guard only for sources promoted by this feature."""
    if not (getattr(file, "source_detail", None) or "").startswith("tax_application:"):
        return True
    from app.models.bucket import BucketFile
    file = await db.get(BucketFile, file.id, populate_existing=True)
    if file is None or file.deleted_at is not None or file.status != "uploaded":
        return False
    staged = await db.scalar(select(File).where(File.promoted_file_id == file.id).execution_options(populate_existing=True))
    if staged is None or staged.excluded_at or staged.content_hash != file.content_hash or staged.s3_key != file.s3_key or staged.s3_version_id != file.s3_version_id:
        return False
    if raw is not None and hashlib.sha256(raw).hexdigest() != staged.content_hash:
        return False
    draft = await db.get(Draft, staged.draft_id, populate_existing=True)
    if not draft or not draft.submission:
        return False
    from app.models.application_profile import ApplicationProfile
    profile = await db.get(ApplicationProfile, UUID(draft.submission["profile_id"]), populate_existing=True)
    if not profile or profile.primary_bucket_id != file.bucket_id or str(profile.intake_id) != draft.submission["intake_id"]:
        return False
    from app.models.public_underwriting_intake import PublicUnderwritingIntake
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id, populate_existing=True)
    if intake is None or await source_firm(db, intake) != draft.company_id:
        return False
    expected = await profile_identity(db, profile)
    records = list((await db.scalars(select(Consent).where(Consent.profile_id == profile.id, Consent.company_id == draft.company_id)
        .order_by(Consent.version.desc()).execution_options(populate_existing=True))).all())
    required = {"view_financial_documents", "upload_financial_documents", "prepare_financial_forms", "submit_to_qc"}
    processing = next((record for record in records if required.issubset(record.snapshot.get("scopes", []))), None)
    if not processing or processing.revoked_at or not valid_snapshot(processing.snapshot) or processing.profile_identity_digest != expected:
        return False
    facts = analysis.get("profile_facts") if isinstance(analysis, dict) else None
    tax_form = facts.get("tax_form") if isinstance(facts, dict) else None
    tax_form = tax_form.get("value") if isinstance(tax_form, dict) else tax_form
    detected_tax = bool(isinstance(analysis, dict) and (analysis.get("classification") == "tax_return"
        or analysis.get("tax_document") is True or tax_form))
    if detected_tax:
        staged.analysis = {**(staged.analysis or {}), "tax_document": True}
        await db.flush()
    if not processing.snapshot["tax_information_included"]:
        review = draft.review or {}
        if not review.get("non_tax_confirmed") or str(staged.id) not in review.get("reviewed_file_ids", []) or (staged.analysis or {}).get("tax_document"):
            return False
    return True


async def promoted_source_bytes(db, file):
    if not await staged_promoted_source_authorized(db, file):
        return None
    staged = await db.scalar(select(File).where(File.promoted_file_id == file.id))
    try:
        raw = await storage.read(staged)
    except Exception:
        return None
    if not await staged_promoted_source_authorized(db, file, raw=raw):
        return None
    return raw, file.content_type


async def require_promoted_sources(db, sources):
    for file in sources:
        if not await staged_promoted_source_authorized(db, file):
            raise HTTPException(403, "A promoted source no longer has current client processing authorization")


async def require_promoted_chat_sources(db, bucket, context=None):
    """Guard only current marked primary/explicitly linked chat evidence."""
    sources = list(getattr(bucket, "files", []))
    if context:
        ids = set()
        for key in ("files", "linked_evidence_files", "uploaded_files", "visible_files"):
            for item in context.get(key, []) or []:
                try:
                    ids.add(UUID(str(item["id"])))
                except (ValueError, KeyError, TypeError):
                    continue
        missing = ids - {file.id for file in sources}
        if missing:
            from app.models.bucket import BucketFile
            sources.extend((await db.scalars(select(BucketFile).where(BucketFile.id.in_(missing)))).all())
    marked = [file for file in sources if (getattr(file, "source_detail", None) or "").startswith("tax_application:")
        and getattr(file, "status", None) == "uploaded" and getattr(file, "deleted_at", None) is None]
    if marked:
        from app.services.financial_workspace import filter_current_files
        await require_promoted_sources(db, await filter_current_files(db, marked))
