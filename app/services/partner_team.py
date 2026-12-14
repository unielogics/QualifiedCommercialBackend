"""Explicit Teams enrollment for classified partner firms."""

from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import func, or_, select

from app.enums import Role
from app.models.professional_partner_application import (
    ACCOUNTING_FIRM_TYPES,
    BROKERAGE_FIRM_TYPES,
    ProfessionalPartnerApplication,
)
from app.models.referral_partner_company import KIND_REFERRAL_PARTNER, ReferralPartnerCompany
from app.models.user import User
from app.services import partner_workspace, professional_partner_onboarding
from app.services.clerk import verified_primary_email
from app.services.user_phone import normalize_phone, store_phone

TEAM_PORTALS = {"accountant", "broker"}


async def portal_type(db, company_id):
    if company_id is None:
        return None
    company = await db.get(ReferralPartnerCompany, company_id)
    if company is None or company.kind != KIND_REFERRAL_PARTNER:
        return None
    return await partner_workspace.portal_type(db, company.id)


async def classified_company(db, company_id, expected_type):
    if company_id is None or await portal_type(db, company_id) != expected_type:
        raise HTTPException(422, "Select an existing firm with the matching partner account type")
    return company_id


async def owner_users(db, company_ids):
    application = ProfessionalPartnerApplication
    rows = await db.execute(
        select(application.promoted_company_id, application.promoted_user_id)
        .where(application.status == "approved", application.promoted_company_id.in_(company_ids))
        .order_by(
            application.promoted_company_id,
            func.coalesce(application.reviewed_at, application.created_at).desc(),
            application.id.desc(),
        )
    )
    result = {}
    for company_id, user_id in rows:
        result.setdefault(company_id, user_id)
    return result


async def pending_firm_names(db):
    application = ProfessionalPartnerApplication
    return set((await db.scalars(select(func.lower(application.company_name)).where(
        application.status == "pending",
    ))).all())


async def invite(db, body, actor):
    enrollment = body.partner_onboarding
    email = str(body.email).strip().casefold()
    name = body.name.strip()
    if not 2 <= len(name) <= 180:
        raise HTTPException(422, "Enter the invited person's full name")
    expected_role = (
        Role.DEALER_PARTNER if enrollment.seat == "owner" and enrollment.portal_type == "accountant"
        else Role.PROFESSIONAL_REFERRAL_PARTNER
    )
    if body.role != expected_role or body.account_types or enrollment.expected_email or enrollment.confirm_match:
        raise HTTPException(422, "Use the partner role and options for the selected firm seat")
    if enrollment.seat == "owner":
        allowed = ACCOUNTING_FIRM_TYPES if enrollment.portal_type == "accountant" else BROKERAGE_FIRM_TYPES
        company_name = (body.company_name or "").strip()
        phone = normalize_phone(body.phone or "")
        if (
            enrollment.approve_owner is not True or enrollment.firm_type not in allowed
            or not 2 <= len(company_name) <= 255 or not phone
        ):
            raise HTTPException(422, "Confirm the new firm's legal name, firm type, owner, and valid phone number")
        application = ProfessionalPartnerApplication
        if await db.scalar(select(application.id).where(
            application.status == "pending",
            or_(func.lower(application.company_name) == company_name.lower(),
                func.lower(application.contact_email) == email),
        ).limit(1)):
            raise HTTPException(409, "Review the existing professional application before inviting the firm owner")
        enrollment_record = ProfessionalPartnerApplication(
            company_name=company_name, firm_type=enrollment.firm_type, contact_name=name,
            contact_email=email, contact_phone=phone, consent=False, status="approved",
            reviewed_at=datetime.now(UTC), reviewed_by_id=actor.id,
            review_notes="Designated firm owner approved through Teams.",
        )
        db.add(enrollment_record)
        return await professional_partner_onboarding.promote(
            db, enrollment_record, explicit_new_owner=True, existing_company_id=body.referral_partner_company_id,
            require_owner_agreement=True,
        )
    if body.company_name or enrollment.approve_owner or enrollment.firm_type is not None:
        raise HTTPException(422, "Select an existing firm for a staff invitation")
    company_id = await classified_company(db, body.referral_partner_company_id, enrollment.portal_type)
    if await db.scalar(select(User.id).where(func.lower(User.email) == email)):
        raise HTTPException(409, "That email already has an account. Use the explicit staff attachment in Teams.")
    member = User(
        email=email, name=name, role=expected_role, phone=store_phone(body.phone),
        referral_partner_company_id=company_id, referral_partner_company_admin=False,
        account_access_types=[], account_status="active",
    )
    db.add(member)
    await db.flush()
    return member


async def attach_staff(db, member, body):
    enrollment = body.partner_onboarding
    allowed_fields = {"partner_onboarding", "referral_partner_company_id", "role"}
    if (
        enrollment.seat != "staff" or enrollment.confirm_match is not True or not enrollment.expected_email
        or enrollment.approve_owner or enrollment.firm_type is not None
        or body.model_fields_set - allowed_fields or body.role not in {None, member.role}
    ):
        raise HTTPException(422, "Confirm the exact staff account and firm")
    if (
        member.role not in professional_partner_onboarding.PROFESSIONAL_ROLES
        or member.referral_partner_company_admin or not partner_workspace.live(member)
        or member.referral_partner_company_id not in {None, body.referral_partner_company_id}
        or not member.clerk_id or member.clerk_id.startswith("pending:")
        or str(enrollment.expected_email).casefold() != member.email.casefold()
    ):
        raise HTTPException(409, "The account is not an eligible verified staff login for this firm")
    company_id = await classified_company(db, body.referral_partner_company_id, enrollment.portal_type)
    from app.deps import _fetch_clerk_user

    if verified_primary_email(await _fetch_clerk_user(member.clerk_id)) != member.email.casefold():
        raise HTTPException(409, "Verify this staff account's exact primary email before linking it")
    member.referral_partner_company_id = company_id


async def reject_untyped_link(db, company_id, role):
    if role in professional_partner_onboarding.PROFESSIONAL_ROLES | {Role.BROKER} and await portal_type(db, company_id) in TEAM_PORTALS:
        raise HTTPException(422, "Use the classified firm onboarding in Teams for this company")
