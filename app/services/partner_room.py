"""Explicit exact-file room recovery. Never reveal an existing PIN or send."""

import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select, update

from app.dealer_os.services import client_room
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketUploadLink
from app.models.dealer_intake_login import DealerIntakeLoginChallenge
from app.models.public_underwriting_intake import PublicUnderwritingIntake


def _usable(link):
    expires = getattr(link, "expires_at", None)
    now = datetime.now(UTC)
    if expires is not None and expires.tzinfo is None:
        now = now.replace(tzinfo=None)  # SQLite/legacy UTC storage, without mutating a read.
    return client_room.link_is_usable(link, now=now)


async def access(db, profile):
    from app.services.invitation_access import client_has_signed_in

    link = await client_room.active_link(db, profile.primary_bucket_id) if profile.primary_bucket_id else None
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    usable = bool(link and _usable(link))
    signed_in = await client_has_signed_in(db, profile, link) if link else False
    email = getattr(intake, "email", None) or getattr(link, "recipient_email", None)
    return {"profile_id": str(profile.id), "room_available": usable,
            "room_url": client_room.room_url(link.token) if usable else None,
            "recipient_email": email,
            "client_has_signed_in": signed_in, "can_resend": bool(email and usable and not signed_in),
            "can_reissue": bool(profile.primary_bucket_id and profile.intake_id),
            "expires_at": getattr(link, "expires_at", None),
            "unavailable_reason": None if usable else "No usable room link. Reissue explicitly to replace its credentials."}


async def reissue(db, profile, *, actor, idempotency_key, ttl_days=30):
    await db.execute(select(ApplicationProfile.id).where(ApplicationProfile.id == profile.id).with_for_update())
    if not profile.primary_bucket_id or not profile.intake_id:
        raise HTTPException(409, "Open this client's application file before reissuing its secure room")
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id, populate_existing=True)
    bucket = await db.get(Bucket, profile.primary_bucket_id)
    if intake is None or bucket is None or intake.bucket_id != bucket.id or bucket.archived_at is not None:
        raise HTTPException(409, "Restore the exact client file before reissuing its room")
    state = dict(intake.intake_state or {})
    receipts = [item for item in state.get("partner_room_reissues", []) if isinstance(item, dict)]
    key = str(idempotency_key)
    prior = next((item for item in receipts if item.get("key") == key), None)
    if prior:
        if prior.get("ttl_days") != ttl_days:
            raise HTTPException(409, "This recovery retry key was used with a different expiry")
        link = await db.get(BucketUploadLink, UUID(prior["link_id"]))
        if link is None or link.bucket_id != bucket.id or not _usable(link):
            raise HTTPException(409, "That recovery was replaced or expired. Start a new recovery request")
        return {"room_url": client_room.room_url(link.token), "room_code": None,
                "replayed": True, "overall_status": "created", "expires_at": link.expires_at,
                "message": "Room already reissued. The new PIN is shown only once; rotate it explicitly if it was not retained."}
    now = datetime.now(UTC)
    # Revoke all earlier entry credentials for this exact intake, including
    # legacy intake/session links which could otherwise hand out the new PIN.
    await db.execute(update(BucketUploadLink).where(BucketUploadLink.bucket_id == bucket.id,
        BucketUploadLink.status == "active").values(status="revoked"))
    await db.execute(update(DealerIntakeLoginChallenge).where(
        DealerIntakeLoginChallenge.intake_id == intake.id,
        DealerIntakeLoginChallenge.revoked_at.is_(None)).values(revoked_at=now))
    from app.routers.dealer_ai_intake import _hash_token

    intake.token_hash = _hash_token(secrets.token_urlsafe(40))
    code = client_room._generate_passcode()
    link = BucketUploadLink(id=uuid4(), bucket_id=bucket.id, token=secrets.token_urlsafe(40),
        recipient_name=intake.full_name[:180], recipient_email=intake.email,
        status="active", expires_at=now + timedelta(days=ttl_days), allow_multiple_sessions=True)
    client_room._store_passcode(link, code)
    db.add(link)
    await db.flush()
    intake.bucket_upload_link_id = link.id
    receipts.append({"key": key, "link_id": str(link.id), "ttl_days": ttl_days,
                     "actor_user_id": str(actor.id), "at": now.isoformat()})
    intake.intake_state = {**state, "partner_room_reissues": receipts[-100:]}
    await db.flush()
    return {"room_url": client_room.room_url(link.token), "room_code": code,
            "replayed": False, "overall_status": "created", "expires_at": link.expires_at,
            "message": "Room reissued without sending. Share the new PIN separately; previous room credentials are revoked."}
