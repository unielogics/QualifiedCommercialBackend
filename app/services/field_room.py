"""Applicant-requested EZ Term room. One deliberate, consent-checked text per request."""

import secrets
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select

from app.dealer_os.models import DealerRepContact
from app.dealer_os.services import client_room, prospects
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketRequestedDocument, BucketUploadLink
from app.models.field_desk_handoff import FieldDeskHandoff
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.services.field_links import same_opportunity
from app.services.sms import send_sms_checked


async def prepare(db, intake, secret):
    problem = client_room.passcode_problem(secret)
    if problem:
        raise HTTPException(422, problem)
    if intake.bucket_upload_link_id or await client_room.active_link(db, intake.bucket_id):
        raise HTTPException(409, "This application already has a document room.")
    link = BucketUploadLink(
        bucket_id=intake.bucket_id,
        token=secrets.token_urlsafe(32),
        recipient_name=intake.full_name[:180],
        recipient_email=intake.email,
        expires_at=datetime.now(UTC) + timedelta(days=30),
    )
    db.add(link)
    await client_room.set_passcode(db, link, secret)
    intake.bucket_upload_link_id = link.id
    for key, title in (
        ("field_bank", "Bank statements"),
        ("field_identity", "Photo identification"),
    ):
        db.add(
            BucketRequestedDocument(
                bucket_id=intake.bucket_id,
                name=title,
                requirement_key=key,
                required=False,
                allow_multiple_files=True,
            )
        )
    update(intake, "requested", requested_at=datetime.now(UTC).isoformat(), room_id=str(link.id))


def update(intake, status, **details):
    state = intake.intake_state
    assist = state["field_desk_handoff"]
    intake.intake_state = {
        **state,
        "field_desk_handoff": {**assist, **details, "room_text": status},
    }


async def send(db, user, handoff_id):
    prospects.require_prospect_actor(user)
    h = FieldDeskHandoff
    row = await db.scalar(
        select(h)
        .where(h.id == handoff_id, h.actor_id == user.id, h.program_key == "small_business_ez_term")
        .with_for_update()
    )
    if not row or not row.intake_id:
        raise HTTPException(404, "File unavailable.")
    prospect = await prospects.load_visible_prospect(db, user, row.prospect_id, for_update=True)
    contact = await db.get(DealerRepContact, prospect.primary_contact_id, with_for_update=True)
    intake = await db.get(PublicUnderwritingIntake, row.intake_id, with_for_update=True)
    if (
        not intake
        or intake.archived_at
        or intake.delete_requested_at
        or prospect.archived_at
        or prospect.owner_user_id != user.id
        or not prospect.converted_intake_id
        or not await same_opportunity(db, prospect, row.actor_id)
        or not contact
        or contact.archived_at
    ):
        raise HTTPException(404, "File unavailable.")
    state = intake.intake_state or {}
    assist = state.get("field_desk_handoff") or {}
    if (
        not intake.bucket_upload_link_id
        or assist.get("id") != str(row.id)
        or assist.get("room_id") != str(intake.bucket_upload_link_id)
        or not assist.get("requested_at")
        or assist.get("room_text") != "requested"
    ):
        raise HTTPException(409, "No pending text request. Check the saved file.")
    if (
        prospect.do_not_contact
        or contact.sms_opted_out_at
        or intake.client_contact_suppressed
        or (state.get("legal_acceptance") or {}).get("sms") is not True
        or prospects.normalize_phone(intake.phone) != prospect.phone_normalized
        or prospects.normalize_phone(contact.phone_e164) != prospect.phone_normalized
    ):
        raise HTTPException(
            409, "Contact permission or mobile has changed. Ask the desk to review."
        )
    link = await db.get(BucketUploadLink, intake.bucket_upload_link_id)
    profile = await db.scalar(
        select(ApplicationProfile).where(ApplicationProfile.intake_id == intake.id)
    )
    if (
        not profile
        or profile.primary_bucket_id != intake.bucket_id
        or profile.dealer_id is not None
        or not link
        or link.bucket_id != intake.bucket_id
        or not link.passcode_hash
        or not link.passcode_set_by_client_at
        or not client_room.link_is_usable(link)
    ):
        raise HTTPException(409, "The secure room needs staff review.")
    url = client_room.room_url(link.token) + "?tab=documents"
    if not url.startswith("https://app.qualifiedcommercial.com/buckets/request/"):
        raise HTTPException(503, "Room delivery unavailable.")
    message = (
        "Suba documentos o conecte su banco en Banca. Use su PIN privado."
        if intake.preferred_language == "es"
        else "Upload documents or connect your bank under Banking. Use your private PIN."
    )
    # Commit a single claim before transport. Never repeat a delivery with an uncertain outcome.
    update(intake, "sending", claimed_at=datetime.now(UTC).isoformat())
    await db.commit()
    try:
        result = await send_sms_checked(
            db,
            to_phone=intake.phone,
            intake_id=intake.id,
            client_id=intake.client_id,
            profile_id=profile.id,
            context="field_ez_room",
            body=f"Qualified Commercial: {message} {url} STOP to opt out.",
            ledger_body="Qualified Commercial · Requested document room [link removed]",
        )
        status = "sent" if result.ok else "needs_review"
        await db.refresh(intake, with_for_update=True)
        update(intake, status)
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(
            503, "Delivery unconfirmed. Ask the desk to check the message log."
        ) from None
    return {"status": status}
