"""Explicit, Super Admin preparation under the admin's own account."""

from fastapi import HTTPException
from sqlalchemy import select

from app.enums import ContractSubjectType, ContractType, Role
from app.models.contract_agreement import ContractAgreement
from app.models.referral_partner_company import KIND_REFERRAL_PARTNER, ReferralPartnerCompany
from app.models.user import User
from app.services import partner_workspace
from app.services.accounting_firm_agreements import (
    approved_accounting_application,
    signed_company_agreement,
)


def require_admin(user):
    if user.role != Role.SUPER_ADMIN or not partner_workspace.live(user):
        raise HTTPException(403, "Active Super Admin access is required")


async def require_company(db, user, company_id, *, ready=False):
    require_admin(user)
    company = await db.get(ReferralPartnerCompany, company_id, populate_existing=True)
    if company is None or company.kind != KIND_REFERRAL_PARTNER:
        raise HTTPException(404, "Referral firm not found")
    if ready:
        portal_type = await partner_workspace.portal_type(db, company.id)
        if not await firm_ready(db, company.id, portal_type):
            raise HTTPException(403, "The firm must be in good standing before staff can prepare applications")
    return company


async def firm_ready(db, company_id, portal_type):
    if portal_type not in {"accountant", "broker"}:
        return False
    application = await approved_accounting_application(db, company_id)
    if not await signed_company_agreement(db, company_id, application):
        return False
    return bool(await db.scalar(select(User.id).where(
        User.referral_partner_company_id == company_id,
        User.referral_partner_company_admin.is_(True),
        User.role.in_(partner_workspace.PARTNERS),
        User.account_status == "active",
        User.deleted_at.is_(None),
        select(ContractAgreement.id).where(
            ContractAgreement.contract_type == ContractType.PLATFORM_ACCESS,
            ContractAgreement.subject_type == ContractSubjectType.USER,
            ContractAgreement.subject_id == User.id,
            ContractAgreement.signed_at.is_not(None),
        ).exists(),
    ).limit(1)))


async def companies(db, user, portal_type):
    require_admin(user)
    companies = await db.scalars(select(ReferralPartnerCompany).where(
        ReferralPartnerCompany.kind == KIND_REFERRAL_PARTNER,
    ).order_by(ReferralPartnerCompany.name, ReferralPartnerCompany.id))
    items = []
    for company in companies:
        company_type = await partner_workspace.portal_type(db, company.id)
        if portal_type and company_type != portal_type:
            continue
        ready = await firm_ready(db, company.id, company_type)
        items.append({
            "id": company.id, "name": company.name, "portal_type": company_type, "verified": ready, "can_start": ready,
        })
    return {"items": items}
