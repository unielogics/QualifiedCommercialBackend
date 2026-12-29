"""Phonebook view over existing CRM records. A saved contact is not a consent grant."""

from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func, or_, select

from app.dealer_os.models import (
    DealerApplicationContact,
    DealerBusiness,
    DealerRepCompany,
    DealerRepContact,
)
from app.dealer_os.services import prospects
from app.models.dealer_prospect import DealerProspect
from app.schemas.phone import RequiredPhone
from app.services.person_names import is_person_name


class NewContact(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=2, max_length=160)
    company: str = Field(min_length=2, max_length=180)
    email: EmailStr | None = None
    phone: RequiredPhone
    city: str | None = Field(default=None, max_length=120)
    permission_to_record: Literal[True]


def summary(contact, city):
    return dict(
        id=contact.id,
        name=contact.full_name,
        company=contact.company,
        email=contact.email,
        phone=contact.phone_e164,
        city=city,
        created_at=contact.created_at,
    )


async def save(db, user, payload):
    prospects.require_prospect_actor(user)
    if not is_person_name(payload.name):
        raise HTTPException(422, "Enter a first and last name.")
    email = prospects.normalize_email(str(payload.email)) if payload.email else ""
    phone = prospects.normalize_phone(payload.phone)
    if not phone:
        raise HTTPException(422, "Enter a valid mobile number.")
    await prospects.acquire_identity_locks(db, email_normalized=email, phone_normalized=phone)
    matches = await prospects.find_contact_identity_matches(
        db, email_normalized=email, phone_normalized=phone, for_update=True
    )
    if matches:
        prior = matches[0]
        if (
            len(matches) == 1
            and prior.owner_user_id == user.id
            and not prior.archived_at
            and prior.phone_e164 == phone
            and (prior.email or "") == email
            and prior.full_name == payload.name
            and prior.company == payload.company
        ):
            company = await db.get(DealerRepCompany, prior.company_id) if prior.company_id else None
            return summary(prior, company.city if company else None)
        raise HTTPException(
            409, "Contact already recorded. Search Contacts or ask the desk for access."
        )
    company = DealerRepCompany(
        name=payload.company, city=payload.city or None, owner_user_id=user.id
    )
    db.add(company)
    await db.flush()
    contact = DealerRepContact(
        full_name=payload.name,
        email=email or None,
        phone_e164=phone,
        owner_user_id=user.id,
        company_id=company.id,
        company=company.name,
        source="field_contact",
    )
    db.add(contact)
    await db.flush()
    return summary(contact, company.city)


async def directory(db, user, *, q="", offset=0, contact_id: UUID | None = None):
    from app.dealer_os.crm_router import _contact_access_filter

    prospects.require_prospect_actor(user)
    c, b = DealerRepContact, DealerRepCompany
    stmt = (
        select(c, b.city)
        .outerjoin(b, c.company_id == b.id)
        .where(
            await _contact_access_filter(user),
            c.archived_at.is_(None),
            or_(
                c.dealer_id.is_(None),
                c.dealer_id.in_(
                    select(DealerBusiness.id).where(DealerBusiness.is_training.is_(False))
                ),
            ),
        )
    )
    for word in q.strip().split()[:8]:
        stmt = stmt.where(
            or_(
                *(
                    func.lower(column).contains(word.lower(), autoescape=True)
                    for column in (c.full_name, c.company, c.email, c.phone_e164, b.city)
                )
            )
        )
    if contact_id:
        stmt = stmt.where(c.id == contact_id)
    rows = (
        await db.execute(stmt.order_by(func.lower(c.full_name), c.id).offset(offset).limit(51))
    ).all()
    items = [summary(contact, city) for contact, city in rows[:50]]
    if not contact_id:
        return {"items": items, "more": len(rows) > 50}
    if not items:
        raise HTTPException(404, "Contact unavailable.")
    row = items[0]
    contact = rows[0][0]
    files = (
        select(DealerBusiness)
        .outerjoin(
            DealerApplicationContact, DealerApplicationContact.dealer_id == DealerBusiness.id
        )
        .where(
            or_(
                DealerApplicationContact.contact_id == contact_id,
                DealerBusiness.id == contact.dealer_id,
            ),
            DealerBusiness.archived_at.is_(None),
            DealerBusiness.is_training.is_(False),
        )
    )
    if user.role not in prospects.TEAM_ROLES:
        files = files.where(DealerBusiness.owner_user_id == user.id)
    row["files"] = [
        dict(id=f.id, name=f.name, status=f.status, updated_at=f.updated_at)
        for f in (await db.scalars(files.order_by(DealerBusiness.updated_at.desc()))).unique()
    ]
    p = DealerProspect
    row["prospects"] = [
        dict(id=prospect.id, name=company.name, converted=bool(prospect.converted_at))
        for prospect, company in await db.execute(
            select(p, b)
            .join(b, p.company_id == b.id)
            .where(
                p.primary_contact_id == contact_id,
                p.owner_user_id == user.id,
                p.archived_at.is_(None),
                p.lead_type == "main_street",
            )
            .order_by(p.created_at.desc())
        )
    ]
    row["can_start"] = contact.owner_user_id == user.id
    return row
