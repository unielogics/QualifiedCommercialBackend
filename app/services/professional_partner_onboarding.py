"""Provision the exact firm and owner from an approved professional enrollment."""

from hashlib import sha256

from fastapi import HTTPException
from sqlalchemy import func, select

from app.enums import ContractSubjectType, ContractType, Role
from app.models.contract_agreement import ContractAgreement
from app.models.professional_partner_application import (
    ACCOUNTING_FIRM_TYPES,
    ProfessionalPartnerApplication,
)
from app.models.referral_partner_company import (
    KIND_REFERRAL_PARTNER,
    ReferralPartnerCompany,
)
from app.models.user import User

PROFESSIONAL_ROLES = {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER}


async def ownership_claimed(db, company_ids):
    approved = select(ProfessionalPartnerApplication.promoted_company_id).where(
        ProfessionalPartnerApplication.promoted_company_id.in_(company_ids),
        ProfessionalPartnerApplication.status == "approved",
    )
    administrators = select(User.referral_partner_company_id).where(
        User.referral_partner_company_id.in_(company_ids), User.referral_partner_company_admin.is_(True),
        User.deleted_at.is_(None), User.account_status == "active",
    )
    signed = select(ContractAgreement.subject_id).where(
        ContractAgreement.subject_id.in_(company_ids), ContractAgreement.subject_type == ContractSubjectType.COMPANY,
        ContractAgreement.contract_type == ContractType.REFERRAL_PROTECTION, ContractAgreement.signed_at.is_not(None),
    )
    return set((await db.scalars(approved.union(administrators, signed))).all())


async def promote(db, application, *, explicit_new_owner=False, existing_company_id=None, require_owner_agreement=False):
    # Member locks precede company locks in both owner sign-in and approval.
    member = (await db.execute(
        select(User).where(func.lower(User.email) == application.contact_email.lower()).with_for_update()
    )).scalar_one_or_none()
    if explicit_new_owner and member is not None:
        raise HTTPException(409, "That email already has an account. Review account access in Teams.")
    # Serialize creating case-insensitive legal names when there is no row to
    # lock. Existing company names are never treated as an owner invitation.
    if explicit_new_owner and db.get_bind().dialect.name == "postgresql":
        key = int.from_bytes(sha256(f"partner-company:{application.company_name.casefold()}".encode()).digest()[:8], "big", signed=True)
        await db.execute(select(func.pg_advisory_xact_lock(key)))
    company_query = select(ReferralPartnerCompany).where(
        func.lower(ReferralPartnerCompany.name) == application.company_name.lower(),
    )
    if existing_company_id is not None:
        company_query = company_query.where(ReferralPartnerCompany.id == existing_company_id)
    company = (await db.execute(company_query.with_for_update())).scalar_one_or_none()
    if explicit_new_owner:
        if existing_company_id is not None:
            if company is None or company.kind != KIND_REFERRAL_PARTNER:
                raise HTTPException(404, "The selected firm and legal name do not match")
            if await ownership_claimed(db, {company.id}):
                raise HTTPException(409, "This firm already has an owner, administrator, or signed agreement. Review its existing access.")
        elif company is not None:
            raise HTTPException(409, "That firm already exists. Select its exact profile in Teams.")
    if company is not None and getattr(company, "kind", KIND_REFERRAL_PARTNER) != KIND_REFERRAL_PARTNER:
        raise HTTPException(409, "A professional partner must belong to an external firm")
    if company is None:
        company = ReferralPartnerCompany(
            name=application.company_name,
            kind=KIND_REFERRAL_PARTNER,
            notice_email=application.contact_email,
            notice_attention=application.contact_name,
            phone=application.contact_phone,
        )
        db.add(company)
        await db.flush()
    if member is not None and member.referral_partner_company_id not in {None, company.id}:
        raise HTTPException(409, "This email is already linked to another organization")
    if member is not None and member.role not in PROFESSIONAL_ROLES:
        raise HTTPException(409, (
            "This email already has another account role. Use a separate firm work email or ask QC to "
            "review account access; existing client access will not be replaced."
        ))
    role = member.role if member is not None else (
        Role.DEALER_PARTNER if application.firm_type in ACCOUNTING_FIRM_TYPES else Role.PROFESSIONAL_REFERRAL_PARTNER
    )
    if member is None:
        member = User(
            email=application.contact_email,
            name=application.contact_name,
            phone=application.contact_phone,
            role=role,
            clerk_id=None,
            referral_partner_company_id=company.id,
            referral_partner_company_admin=True,
            account_access_types=[],
        )
        db.add(member)
    else:
        member.deleted_at = None
        member.referral_partner_company_id = company.id
        member.referral_partner_company_admin = True
    await db.flush()
    application.promoted_company_id = company.id
    application.promoted_user_id = member.id
    application.owner_agreement_required = require_owner_agreement or application.firm_type in ACCOUNTING_FIRM_TYPES
    return member
