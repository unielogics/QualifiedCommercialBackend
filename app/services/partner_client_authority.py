"""Evidence of client authority is separate from access agreements and consent.

A partner can record an existing grant; that is never a client acknowledgement.
Only the existing token/PIN room may record a room-holder acknowledgement.
Neither record asserts compliance with a particular legal consent standard.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select

from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketFile
from app.models.partner_client_authority import PartnerClientAuthority
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.referral_partner_company import ReferralPartnerCompany
from app.models.user import User
from app.services.dealer_partner_access import REFERRAL_INTAKE_ROLES

PARTNER_TEXT = (
    "The partner records that an existing client authorization covers the listed work, "
    "purpose and recipient. This is partner-recorded evidence, not a client acknowledgement "
    "or confirmation that a specific legal consent requirement is satisfied."
)
CLIENT_TEXT = (
    "I authorize the named partner to perform the listed work for this file, for the "
    "stated purpose and recipient, until the stated expiry or my revocation. "
    "This records my acknowledgement through this secure room; it does not replace "
    "any separately required tax-information consent or credit/bank authorization."
)


def _utc(value):
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


async def _intake(db, profile):
    return await db.get(PublicUnderwritingIntake, profile.intake_id, populate_existing=True) if profile.intake_id else None


async def applies(db, profile, actor):
    if actor.role in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER}:
        return True
    if actor.role != Role.BROKER or not profile.intake_id:
        return False
    intake = await _intake(db, profile)
    if intake is not None and (intake.broker_id is not None or intake.referral_partner_company_id is not None):
        return True
    from app.models.partner_workspace import PartnerFileLink

    return await db.get(PartnerFileLink, profile.intake_id) is not None


async def identity_digest(db, profile) -> str:
    intake = await _intake(db, profile)
    data = [str(profile.id), str(profile.client_id or ""), str(profile.intake_id or ""),
            (getattr(intake, "email", None) or "").strip().casefold(),
            (getattr(intake, "full_name", None) or "").strip().casefold()]
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def status_of(row, *, digest, now=None):
    if row.revoked_at is not None:
        return "revoked"
    if row.identity_digest != digest:
        return "identity_changed"
    if row.expires_at is not None and _utc(row.expires_at) <= (now or datetime.now(UTC)):
        return "expired"
    return "active"


async def _rows(db, profile):
    return list((await db.execute(select(PartnerClientAuthority).where(
        PartnerClientAuthority.profile_id == profile.id,
    ).order_by(PartnerClientAuthority.created_at.desc(), PartnerClientAuthority.id.desc())
        .execution_options(populate_existing=True))).scalars().all())


def _applies(row, actor):
    company = getattr(actor, "referral_partner_company_id", None)
    if row.partner_company_id is not None:
        return company is not None and company == row.partner_company_id
    return row.partner_user_id == actor.id


def read_row(row, *, digest, public=False):
    result = {"id": str(row.id), "profile_id": str(row.profile_id), "source": row.source,
              "grantee": {"name": row.partner_name, "company_name": row.partner_company_name},
              "status": status_of(row, digest=digest), "scopes": list(row.scopes),
              "purpose": row.purpose, "recipient": row.recipient,
              "authorization_text": row.authorization_text,
              "created_at": row.created_at, "expires_at": row.expires_at,
              "acknowledged_at": row.acknowledged_at, "acknowledged_name": row.acknowledged_name,
              "revoked_at": row.revoked_at,
              "revocation_source": (row.revocation_evidence or {}).get("source")}
    if not public:
        result.update(source_reference=row.source_reference, evidence_file_id=row.evidence_file_id,
                      recorded_by_user_id=row.recorded_by_user_id, recorded_by_role=row.recorded_by_role,
                      partner_user_id=row.partner_user_id, partner_company_id=row.partner_company_id,
                      revocation_reason=row.revocation_reason)
    return result


async def state(db, profile, actor=None, *, public=False):
    digest = await identity_digest(db, profile)
    rows = await _rows(db, profile)
    if actor is not None and actor.role in REFERRAL_INTAKE_ROLES:
        rows = [row for row in rows if _applies(row, actor)]
    evidence = {row.id: await _evidence_current(db, profile, row) for row in rows}
    active = [row for row in rows if status_of(row, digest=digest) == "active" and evidence[row.id]]
    scopes = sorted({scope for row in active for scope in row.scopes})
    return {"profile_id": str(profile.id), "active_scopes": scopes,
            "requires_authority": bool(actor is not None and actor.role in REFERRAL_INTAKE_ROLES),
            "client_acknowledged": any(row.source == "client_room_acknowledged" for row in active),
            "disclosure": PARTNER_TEXT, "client_acknowledgement_text": CLIENT_TEXT,
            "current": read_row(active[0], digest=digest, public=public) if active else None,
            "history": [{**read_row(row, digest=digest, public=public),
                         **({"status": "evidence_unavailable"} if status_of(row, digest=digest) == "active" and not evidence[row.id] else {})}
                        for row in rows]}


async def _evidence_current(db, profile, row):
    if not row.evidence_file_id:
        return True
    file = await db.get(BucketFile, row.evidence_file_id, populate_existing=True)
    return bool(file is not None and file.bucket_id == profile.primary_bucket_id and file.deleted_at is None
                and file.status == "uploaded" and file.content_hash == row.evidence_content_hash)


async def active_company_scopes(db, profile, company_id):
    """Collect current grants for this exact firm without acting as a member."""
    digest = await identity_digest(db, profile)
    active = set()
    for row in await _rows(db, profile):
        if row.partner_company_id == company_id and status_of(row, digest=digest) == "active":
            if await _evidence_current(db, profile, row):
                active.update(row.scopes)
    return active


async def require_scope(db, profile, actor, scope):
    if not await applies(db, profile, actor):
        # Unbound legacy originators retain their assigned real-estate book.
        return
    if scope != "view_financial_documents":
        await _lock(db, profile)
    # Recheck the file ACL and standing even when an internal caller supplies
    # a profile already loaded by a different route.
    from app.services import application_profiles

    if not await application_profiles._profile_is_visible(db, profile, actor):
        raise HTTPException(404, "Application file not found")
    digest = await identity_digest(db, profile)
    for row in await _rows(db, profile):
        if _applies(row, actor) and status_of(row, digest=digest) == "active" and scope in row.scopes:
            if await _evidence_current(db, profile, row):
                return
    raise HTTPException(403, {"code": "partner_client_authority_required", "scope": scope,
                              "message": "Record current client authorization evidence for this work, or ask the client to confirm it in their secure room."})


async def _lock(db, profile):
    bucket_id = profile.primary_bucket_id
    if profile.primary_bucket_id is not None:
        await db.execute(select(Bucket.id).where(Bucket.id == profile.primary_bucket_id).with_for_update())
    await db.execute(select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update())
    await db.refresh(profile)
    if profile.primary_bucket_id != bucket_id:
        # Do not acquire a different bucket after taking the profile lock.
        raise HTTPException(409, {"code": "partner_file_source_changed", "message": "The file's document source changed. Reload before continuing."})


def _fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


async def _retry(db, profile, key, fingerprint):
    row = (await db.execute(select(PartnerClientAuthority).where(
        PartnerClientAuthority.profile_id == profile.id, PartnerClientAuthority.idempotency_key == key,
    ))).scalar_one_or_none()
    if row is not None and row.request_fingerprint != fingerprint:
        raise HTTPException(409, "This authorization retry key was used for different evidence")
    return row


async def record_evidence(db, profile, payload, actor, request=None):
    await _lock(db, profile)
    fingerprint = _fingerprint(payload.model_dump(mode="json"))
    retry = await _retry(db, profile, payload.idempotency_key, fingerprint)
    if retry is not None:
        return await state(db, profile, actor)
    intake = await _intake(db, profile)
    if intake is None or intake.broker_id is None:
        raise HTTPException(409, "Assign a referral partner to this client file first")
    partner = await db.get(User, intake.broker_id)
    if partner is None or partner.role not in REFERRAL_INTAKE_ROLES:
        raise HTTPException(409, "This file has no current referral partner")
    file = None
    if payload.evidence_file_id is not None:
        file = await db.get(BucketFile, payload.evidence_file_id, populate_existing=True)
        if (file is None or file.bucket_id != profile.primary_bucket_id or file.status != "uploaded"
                or file.deleted_at is not None):
            raise HTTPException(404, "Authorization evidence must be an uploaded document in this file")
        from app.services.provenance import is_internal_package_output

        if is_internal_package_output(file):
            raise HTTPException(422, "An internal generated package is not client authorization evidence")
    now = datetime.now(UTC)
    company = getattr(partner, "referral_partner_company_id", None)
    company_row = await db.get(ReferralPartnerCompany, company) if company else None
    # Supersede only this grantee's evidence; another preparer's grant is not
    # silently expanded or replaced by a new submission.
    for previous in await _rows(db, profile):
        if _applies(previous, partner) and previous.revoked_at is None:
            previous.revoked_at, previous.revoked_by_user_id = now, actor.id
            previous.revocation_reason = "Superseded by new authorization evidence"
            previous.revocation_evidence = {"source": "superseded_by_recorded_evidence", "actor_user_id": str(actor.id), "actor_role": str(actor.role)}
    row = PartnerClientAuthority(profile_id=profile.id, partner_user_id=partner.id,
        partner_company_id=company, partner_name=partner.name or "Referral partner",
        partner_company_name=company_row.name if company_row else None,
        source="partner_recorded", scopes=payload.scopes,
        purpose=payload.purpose.strip(), recipient=payload.recipient.strip(),
        source_reference=(payload.source_reference or "").strip() or None,
        evidence_file_id=file.id if file else None, evidence_content_hash=file.content_hash if file else None,
        identity_digest=await identity_digest(db, profile), authorization_text=PARTNER_TEXT,
        recorded_by_user_id=actor.id, recorded_by_role=str(actor.role), expires_at=payload.expires_at,
        idempotency_key=payload.idempotency_key, request_fingerprint=fingerprint,
        request_ip=request.client.host if request is not None and request.client else None,
        request_user_agent=(request.headers.get("user-agent", "")[:700] if request else None))
    db.add(row)
    await db.flush()
    return await state(db, profile, actor)


async def revoke(db, profile, authority_id, reason, *, actor=None, request=None, client_name=None):
    await _lock(db, profile)
    row = await db.get(PartnerClientAuthority, authority_id, populate_existing=True)
    if row is None or row.profile_id != profile.id or (actor is not None and actor.role in REFERRAL_INTAKE_ROLES and not _applies(row, actor)):
        raise HTTPException(404, "Client authorization not found")
    for grant in await _rows(db, profile):
        same_grantee = (grant.partner_company_id == row.partner_company_id if row.partner_company_id is not None
                        else grant.partner_company_id is None and grant.partner_user_id == row.partner_user_id)
        if same_grantee and grant.revoked_at is None:
            grant.revoked_at, grant.revoked_by_user_id = datetime.now(UTC), getattr(actor, "id", None)
            grant.revocation_reason = reason
            grant.revocation_evidence = {"source": "client_secure_room" if actor is None else "authenticated_user",
                "name": client_name if actor is None else getattr(actor, "name", None),
                "actor_role": str(actor.role) if actor is not None else None,
                "request_ip": request.client.host if request is not None and request.client else None,
                "request_user_agent": request.headers.get("user-agent", "")[:700] if request is not None else None}
    await db.flush()
    return await state(db, profile, actor, public=actor is None)


async def invalidate_for_contact_change(db, profile, *, actor=None):
    await _lock(db, profile)
    for row in await _rows(db, profile):
        if row.revoked_at is None:
            row.revoked_at, row.revoked_by_user_id = datetime.now(UTC), getattr(actor, "id", None)
            row.revocation_reason = "Client contact or identity changed; obtain current authorization"
            row.revocation_evidence = {"source": "client_identity_changed", "actor_user_id": str(actor.id) if actor else None}


async def client_decision(db, profile, payload, request):
    await _lock(db, profile)
    fingerprint = _fingerprint({"authority_id": str(payload.authority_id), "name": payload.name, "acknowledged": payload.acknowledged})
    retry = await _retry(db, profile, payload.idempotency_key, fingerprint)
    if retry is not None:
        return await state(db, profile, public=True)
    parent = await db.get(PartnerClientAuthority, payload.authority_id, populate_existing=True)
    digest = await identity_digest(db, profile)
    if parent is None or parent.profile_id != profile.id:
        raise HTTPException(409, "This authorization request is no longer current")
    if not payload.acknowledged:
        return await revoke(db, profile, parent.id, "Declined or revoked through the client secure room",
                            request=request, client_name=payload.name)
    if parent.source != "partner_recorded" or status_of(parent, digest=digest) != "active" or not await _evidence_current(db, profile, parent):
        raise HTTPException(409, "This authorization request is no longer current")
    now = datetime.now(UTC)
    row = PartnerClientAuthority(profile_id=profile.id, partner_user_id=parent.partner_user_id,
        partner_company_id=parent.partner_company_id, partner_name=parent.partner_name,
        partner_company_name=parent.partner_company_name,
        source="client_room_acknowledged", scopes=parent.scopes,
        purpose=parent.purpose, recipient=parent.recipient, source_reference=parent.source_reference,
        evidence_file_id=parent.evidence_file_id, evidence_content_hash=parent.evidence_content_hash,
        identity_digest=digest, authorization_text=CLIENT_TEXT,
        acknowledged_name=payload.name.strip(), acknowledged_at=now, parent_authority_id=parent.id,
        expires_at=parent.expires_at, idempotency_key=payload.idempotency_key, request_fingerprint=fingerprint,
        request_ip=request.client.host if request.client else None,
        request_user_agent=request.headers.get("user-agent", "")[:700])
    db.add(row)
    parent.revoked_at = now
    parent.revocation_reason = "Superseded by client secure-room acknowledgement"
    parent.revocation_evidence = {"source": "client_room_acknowledgement", "name": payload.name.strip(),
        "request_ip": request.client.host if request.client else None, "request_user_agent": request.headers.get("user-agent", "")[:700]}
    await db.flush()
    return await state(db, profile, public=True)
