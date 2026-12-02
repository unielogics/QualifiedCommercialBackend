"""Resolve the existing file recipient and keep loan SMS reads bound to that file."""

from __future__ import annotations

from sqlalchemy import and_, or_, select

from app.dealer_os.services.consent_delivery import normalize_phone
from app.models.sms_message import SmsMessage
from app.services import file_contacts


async def resolve_collection_recipient(db, profile) -> dict:
    sources = await file_contacts.load_sources(db, profile)
    recipient = await file_contacts.client_recipient(db, profile, sources)
    owner = (
        await file_contacts._primary_owner(db, sources.dealer)
        if sources.dealer is not None
        else None
    )
    phone = next((normalized for candidate in (
        sources.intake.phone if sources.intake is not None else None,
        sources.client.phone if sources.client is not None else None,
        owner.phone if owner is not None else None,
        sources.dealer.phone if sources.dealer is not None else None,
    ) if (normalized := normalize_phone(candidate))), None)
    return {
        "name": recipient.name,
        "email": recipient.email,
        "phone": phone,
        "client_id": sources.client.id if sources.client is not None else None,
    }


def file_sms_clause(profile, client_id):
    """A shared client or phone never authorizes another file's correspondence."""
    intake_id = profile.intake_id
    bound = SmsMessage.profile_id == profile.id
    if intake_id is not None:
        bound = or_(
            bound,
            and_(SmsMessage.profile_id.is_(None), SmsMessage.intake_id == intake_id),
        )
    intake_ok = (
        or_(SmsMessage.intake_id.is_(None), SmsMessage.intake_id == intake_id)
        if intake_id is not None
        else SmsMessage.intake_id.is_(None)
    )
    client_ok = (
        or_(SmsMessage.client_id.is_(None), SmsMessage.client_id == client_id)
        if client_id is not None
        else SmsMessage.client_id.is_(None)
    )
    return and_(bound, intake_ok, client_ok)


async def file_sms_rows(db, profile, client_id, *, limit=200):
    rows = list(
        (
            await db.execute(
                select(SmsMessage)
                .where(file_sms_clause(profile, client_id))
                .order_by(SmsMessage.created_at.desc(), SmsMessage.id.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return list(reversed(rows))
