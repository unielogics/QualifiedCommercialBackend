"""Private dual-verification exception for an explicitly enrolled draft request.

This never establishes a communications identity. Only an opaque commitment
leaves this module. No CRM data is assigned to the draft or copied to a lead.
"""

import re
from datetime import UTC

from sqlalchemy import func, or_, select

from app.dealer_os.models import (
    DealerApplicationContact,
    DealerBusiness,
    DealerOwner,
    DealerRepCompany,
    DealerRepContact,
)
from app.models.application_profile import ApplicationOwner
from app.models.client import Client
from app.models.concierge import Conversation
from app.models.dealer_prospect import DealerProspect
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.ultraflex_draft import UltraFlexDraft as Draft
from app.services.communication_scope import canonical_phone, phone_identity_sql
from app.services.concierge import state
from app.services.ultraflex_verification import digest


def _stamp(value):
    return state.utc(value).astimezone(UTC).isoformat()


def _email(column):
    return func.lower(func.trim(column))


async def _files_clear(db, phone, email, draft, intake):
    """An exact phone match is required first. Email can only veto a match.

    Before the email challenge succeeds the prompt must be independent of
    the applicant's address, including whether it matches any existing file.
    """
    for model, expected in (
        (Client, intake.client_id if intake else None),
        (Intake, intake.id if intake else None),
        (Draft, draft.id if draft else None),
        (DealerBusiness, None),
        (DealerOwner, None),
        (ApplicationOwner, None),
    ):
        by_phone = phone_identity_sql(model.phone) == phone
        match = by_phone
        if email:
            match = or_(by_phone, _email(model.email) == email)
        query = select(model.id).where(match)
        if model is ApplicationOwner and draft:
            query = query.where(model.profile_id != draft.profile_id)
        if (await db.scalars(query.limit(2))).all() != ([expected] if expected else []):
            return False
        if expected and email and not await db.scalar(
            select(model.id).where(model.id == expected, by_phone, _email(model.email) == email)
        ):
            return False
    return not await db.scalar(
        select(Conversation.intake_id).where(Conversation.recipient_key == state.key(phone)).limit(1)
    )


async def binding(db, phone, occurred, event_key, *, draft=None, intake=None, lock=False):
    """Verify one unchanged pre-existing Field Desk contact without granting access."""
    rep = DealerRepContact
    query = (
        select(
            rep.id, rep.company_id, rep.owner_user_id, rep.email, rep.created_at,
            rep.updated_at, rep.archived_at, rep.dealer_id, rep.sms_opted_out_at,
        )
        .where(phone_identity_sql(rep.phone_e164) == phone)
        .limit(2)
    )
    matches = (await db.execute(query.with_for_update() if lock else query)).all()
    if len(matches) != 1:
        return None
    person = matches[0]
    email = (person.email or "").strip().lower()
    if (
        person.archived_at or person.dealer_id or person.sms_opted_out_at
        or not email.isascii() or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
        or len(email) > 254 or state.utc(person.created_at) >= occurred
        or state.utc(person.updated_at) > occurred
        or await db.scalar(
            select(rep.id).where(rep.id != person.id, _email(rep.email) == email).limit(1)
        )
        or await db.scalar(
            select(DealerApplicationContact.id)
            .where(DealerApplicationContact.contact_id == person.id).limit(1)
        )
    ):
        return None
    company_stamp = None
    if person.company_id:
        company = DealerRepCompany
        query = select(company.owner_user_id, company.updated_at).where(
            company.id == person.company_id, company.status == "active"
        )
        linked = (await db.execute(query.with_for_update() if lock else query)).one_or_none()
        if (
            not linked or not linked.owner_user_id or linked.owner_user_id != person.owner_user_id
            or state.utc(linked.updated_at) > occurred
        ):
            return None
        company_stamp = digest(linked.owner_user_id, _stamp(linked.updated_at))
    prospect = DealerProspect
    query = select(
        prospect.id, prospect.primary_contact_id, prospect.company_id, prospect.owner_user_id,
        prospect.phone_normalized, prospect.email_normalized, prospect.do_not_contact,
        prospect.archived_at, prospect.converted_at, prospect.conversion_target,
        prospect.converted_intake_id, prospect.converted_application_id, prospect.updated_at,
    ).where(or_(
        prospect.primary_contact_id == person.id,
        phone_identity_sql(prospect.phone_normalized) == phone,
        _email(prospect.email_normalized) == email,
    )).limit(2)
    prospects = (await db.execute(query.with_for_update() if lock else query)).all()
    if len(prospects) > 1:
        return None
    prospect_stamp = None
    if prospects:
        lead = prospects[0]
        if (
            lead.primary_contact_id != person.id or not lead.company_id
            or lead.company_id != person.company_id or lead.owner_user_id != person.owner_user_id
            or canonical_phone(lead.phone_normalized) != phone
            or (lead.email_normalized or "").strip().lower() != email
            or lead.do_not_contact or lead.archived_at or lead.converted_at
            or lead.conversion_target or lead.converted_intake_id or lead.converted_application_id
            or state.utc(lead.updated_at) > occurred
        ):
            return None
        prospect_stamp = digest(lead.id, _stamp(lead.updated_at))
    verified = draft is None or draft.email_verified_at is not None
    if not await _files_clear(db, phone, email if verified else None, draft, intake):
        return None
    return digest(
        "owner-draft-contact-v1", person.id, email, person.owner_user_id, person.company_id,
        company_stamp, prospect_stamp, phone, _stamp(person.created_at), _stamp(person.updated_at),
        event_key, _stamp(occurred),
    )
