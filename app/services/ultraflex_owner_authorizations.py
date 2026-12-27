"""Expiring consent links and encrypted owner-supplied identities, scoped to one owner."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import undefer

from app.config import get_settings
from app.models.bucket import BucketFile, BucketRequestedDocument
from app.models.ultraflex_draft import UltraFlexDraft
from app.models.ultraflex_owner_authorization import UltraFlexOwnerAuthorization
from app.services import secure_ssns, ultraflex_sessions, ultraflex_verification
from app.services.messaging import outbox
from app.services.person_names import is_person_name_pair

CONSENT_VERSION = "ultraflex-owner-consent-v1"
OWNER_LICENSE = "ultraflex_staged_license:"
_CONSENT = {
    "en": ("I confirm that I am the business owner named above. I authorize Qualified Commercial to use this identity "
           "information for this UltraFlex application and share it with Quidity Direct for its loan review."),
    "es": ("Confirmo que soy la persona propietaria del negocio indicada arriba. Autorizo a Qualified Commercial a usar "
           "estos datos de identidad para esta solicitud de UltraFlex y compartirlos con Quidity Direct para su revisión."),
}
_INVITE_TTL = timedelta(hours=24)


def _owner(draft, owner_id):
    return next((row for row in draft.owners if row["id"] == str(owner_id)), None)


def _fingerprint(draft, row):
    share = Decimal(str(row.get("ownership_percentage") or "0"))
    return ultraflex_verification.digest("owner-roster", draft.id, row["id"],
        str(draft.business.get("legal_name") or "").strip().casefold(), str(draft.business.get("entity_type") or ""),
        str(row.get("first_name") or "").strip().casefold(), str(row.get("last_name") or "").strip().casefold(),
        str(row.get("email") or "").strip().casefold(), str(row.get("phone") or ""), str(share.normalize()))


def _active(draft, row, authorization):
    return (row is not None and authorization is not None and authorization.consent_version == CONSENT_VERSION
            and is_person_name_pair(row.get("first_name"), row.get("last_name"))
            and hmac.compare_digest(authorization.owner_fingerprint, _fingerprint(draft, row)))


def _missing():
    return HTTPException(404, "This owner link expired, was used, or is unavailable. Ask for a new invitation.")


async def invite(db, request, draft, owner_id):
    ultraflex_sessions.require_banking_access(draft)
    ultraflex_sessions.require_applicant_confirmation(draft)
    owner = _owner(draft, owner_id)
    if owner is None:
        raise _missing()
    email = str(owner.get("email") or "").casefold()
    if (not email or email == draft.email or not is_person_name_pair(owner.get("first_name"), owner.get("last_name")) or not owner.get("phone")
            or not owner.get("ownership_percentage") or sum(str(row.get("email") or "").casefold() == email for row in draft.owners) != 1):
        raise HTTPException(422, "Save this owner's name, ownership share, phone and unique direct email before inviting them.")

    authorization = await db.get(UltraFlexOwnerAuthorization, (draft.id, owner_id), with_for_update=True)
    if _active(draft, owner, authorization):
        if authorization.consented_at:
            return "authorized"
        if authorization.token_hash and not ultraflex_sessions._expired(
            authorization.expires_at - _INVITE_TTL + timedelta(minutes=1), datetime.now(UTC)
        ):
            return "invited"
    await ultraflex_verification.reserve_rate(db, request, "owner_invite_requested", destination_value=email)
    if authorization is None:
        authorization = UltraFlexOwnerAuthorization(draft_id=draft.id, owner_id=owner_id)
        db.add(authorization)
    token = secrets.token_urlsafe(32)
    authorization.token_hash = ultraflex_verification.digest("owner-invite", token)
    authorization.owner_fingerprint = _fingerprint(draft, owner)
    authorization.consent_version = CONSENT_VERSION
    authorization.expires_at = datetime.now(UTC) + _INVITE_TTL
    authorization.consented_at = None
    authorization.encrypted_identity = None
    locale, profile_id, intake_id = draft.locale, draft.profile_id, draft.intake_id
    await db.commit()

    origin = get_settings().resource_marketing_url.rstrip("/")
    spanish = locale == "es"
    link = f"{origin}{'/es' if spanish else ''}/ultraflex#owner={token}"
    body = ("Complete la autorización de propietario de UltraFlex. Este enlace vence en 24 horas."
            if spanish else "Complete your UltraFlex owner authorization. This link expires in 24 hours.")
    result = await outbox.deliver_email(db, outbox.Draft(
        to=email, subject="Su autorización de UltraFlex" if spanish else "Your UltraFlex owner authorization",
        body_text=f"{body}\n\n{link}", artifact_locale=locale, secrets=(token,),
    ), context="ultraflex_owner_invite", template_key="ultraflex_owner_invite",
        subject=outbox.Subject(profile_id=profile_id, intake_id=intake_id), durable_handoff=True)
    await db.commit()
    if not result.ok:
        failed = await db.scalar(select(UltraFlexOwnerAuthorization).where(
            UltraFlexOwnerAuthorization.token_hash == ultraflex_verification.digest("owner-invite", token)
        ).with_for_update())
        if failed is not None:
            failed.token_hash = None
            await db.commit()
        raise HTTPException(503, "The owner's invitation could not be sent. Check their email and try again.")
    return "invited"


async def statuses(db, draft):
    rows = {str(row.owner_id): row for row in (await db.scalars(select(UltraFlexOwnerAuthorization).where(
        UltraFlexOwnerAuthorization.draft_id == draft.id))).all()}
    now = datetime.now(UTC)
    results = []
    for owner in draft.owners:
        row = rows.get(owner["id"])
        status = "not_invited"
        if _active(draft, owner, row):
            if row.consented_at:
                status = "authorized"
            elif row.token_hash and not ultraflex_sessions._expired(row.expires_at, now):
                status = "invited"
        results.append({"id": owner["id"], "status": status})
    return results


async def _owner_scope(db, token, *, lock=False):
    token_hash = ultraflex_verification.digest("owner-invite", token)
    draft_id = await db.scalar(select(UltraFlexOwnerAuthorization.draft_id).where(
        UltraFlexOwnerAuthorization.token_hash == token_hash))
    if draft_id is None:
        raise _missing()
    draft = await db.get(UltraFlexDraft, draft_id, with_for_update=lock)
    if draft is None:
        raise _missing()
    try:
        ultraflex_sessions.require_banking_access(draft)
        ultraflex_sessions.require_applicant_confirmation(draft)
        await ultraflex_sessions.application_room(db, draft)
    except HTTPException:
        raise _missing() from None
    query = select(UltraFlexOwnerAuthorization).where(UltraFlexOwnerAuthorization.token_hash == token_hash)
    authorization = await db.scalar(query.with_for_update() if lock else query)
    owner = _owner(draft, authorization.owner_id) if authorization is not None else None
    if (not _active(draft, owner, authorization) or authorization.consented_at
            or ultraflex_sessions._expired(authorization.expires_at, datetime.now(UTC))):
        raise _missing()
    return draft, owner, authorization


async def invitation(db, token):
    draft, owner, authorization = await _owner_scope(db, token)
    return {"first_name": owner["first_name"], "last_name": owner["last_name"],
            "business_name": draft.business.get("legal_name"), "locale": draft.locale,
            "license_uploaded": await _license_uploaded(db, draft, authorization.owner_id),
            "consent_text": _CONSENT.get(draft.locale, _CONSENT["en"])}


async def _license_uploaded(db, draft, owner_id) -> bool:
    return bool(await db.scalar(select(BucketFile.id).join(
        BucketRequestedDocument, BucketRequestedDocument.id == BucketFile.requested_document_id,
    ).where(
        BucketFile.bucket_id == draft.bucket_id, BucketFile.upload_link_id == draft.room_link_id,
        BucketFile.status == "uploaded", BucketFile.deleted_at.is_(None),
        BucketRequestedDocument.bucket_id == draft.bucket_id,
        BucketRequestedDocument.requirement_key == OWNER_LICENSE + str(owner_id),
    ).limit(1)))


def _context(draft, authorization):
    return b"qc:ultraflex:owner:v1:" + draft.profile_id.bytes + draft.id.bytes + authorization.owner_id.bytes


async def authorize_identity(db, payload):
    draft, _, authorization = await _owner_scope(db, payload.token.get_secret_value(), lock=True)
    if not await _license_uploaded(db, draft, authorization.owner_id):
        raise HTTPException(422, "Upload the front of your driver's license before confirming.")
    cipher = await asyncio.to_thread(secure_ssns._file_cipher, draft.profile_id, create=True)
    nonce = os.urandom(12)
    identity = {
        "date_of_birth": payload.date_of_birth.isoformat(), "ssn": payload.ssn.get_secret_value(),
        "home_address": payload.home_address.model_dump(mode="json", exclude_none=True),
    }
    authorization.encrypted_identity = nonce + cipher.encrypt(nonce, json.dumps(identity).encode(), _context(draft, authorization))
    authorization.consented_at = datetime.now(UTC)
    authorization.token_hash = None
    await db.commit()


async def identity_for(db, draft, owner_id, *, expected_owner=None):
    query = select(UltraFlexOwnerAuthorization).where(UltraFlexOwnerAuthorization.draft_id == draft.id,
        UltraFlexOwnerAuthorization.owner_id == owner_id).options(undefer(UltraFlexOwnerAuthorization.encrypted_identity))
    authorization = await db.scalar(query)
    owner = _owner(draft, owner_id)
    if not _active(draft, owner, authorization) or not authorization.consented_at or not authorization.encrypted_identity:
        return None
    if expected_owner is not None:
        posted = {**expected_owner.model_dump(), "id": str(owner_id)}
        if not hmac.compare_digest(authorization.owner_fingerprint, _fingerprint(draft, posted)):
            return None
    cipher = await asyncio.to_thread(secure_ssns._file_cipher, draft.profile_id, create=False)
    encrypted = authorization.encrypted_identity
    try:
        return json.loads(cipher.decrypt(encrypted[:12], encrypted[12:], _context(draft, authorization)))
    except (InvalidTag, ValueError):
        raise HTTPException(503, "The owner's saved authorization cannot be read right now.") from None
