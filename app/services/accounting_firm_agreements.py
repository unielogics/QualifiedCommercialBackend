"""Resolve firm-owner enrollment and company agreement evidence."""

from uuid import UUID

from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.enums import ContractSubjectType, ContractType, Role
from app.models.contract_agreement import ContractAgreement
from app.models.professional_partner_application import (
    ACCOUNTING_FIRM_TYPES,
    BROKERAGE_FIRM_TYPES,
    ProfessionalPartnerApplication,
)
from app.models.user import User


def _latest_approved(statement, company_id, application):
    return (
        statement
        .where(
            application.promoted_company_id == company_id,
            application.status == "approved",
            or_(
                application.firm_type.in_(ACCOUNTING_FIRM_TYPES),
                and_(application.firm_type.in_(BROKERAGE_FIRM_TYPES), application.owner_agreement_required.is_(True)),
            ),
        )
        .order_by(func.coalesce(application.reviewed_at, application.created_at).desc(), application.id.desc())
        .limit(1)
    )


async def approved_firm_owner_application(
    db: AsyncSession, company_id: UUID,
) -> ProfessionalPartnerApplication | None:
    application = ProfessionalPartnerApplication
    return await db.scalar(
        _latest_approved(select(application), company_id, application)
        .execution_options(populate_existing=True)
    )


def is_approved_owner(user: User, application: ProfessionalPartnerApplication) -> bool:
    return (
        user.role in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER}
        and user.account_status == "active"
        and user.deleted_at is None
        and user.referral_partner_company_admin
        and user.referral_partner_company_id == application.promoted_company_id
        and user.id == application.promoted_user_id
        and user.email.strip().casefold() == application.contact_email.strip().casefold()
    )


async def signed_company_agreement(
    db: AsyncSession, company_id: UUID, application: ProfessionalPartnerApplication | None,
) -> ContractAgreement | None:
    agreement = ContractAgreement
    stmt = select(agreement).where(
        agreement.contract_type == ContractType.REFERRAL_PROTECTION,
        agreement.subject_type == ContractSubjectType.COMPANY,
        agreement.subject_id == company_id,
        agreement.signed_at.is_not(None),
    )
    if application is not None and application.owner_agreement_required:
        # A deleted or unlinked approved owner must not match an unsigned-actor legacy agreement.
        owner_id = application.promoted_user_id
        stmt = stmt.where(
            agreement.professional_partner_application_id == application.id,
            agreement.signed_by_user_id == owner_id if owner_id else false(),
        )
    return await db.scalar(
        stmt.order_by(agreement.signed_at.desc(), agreement.created_at.desc(), agreement.id.desc()).limit(1)
    )


def signed_company_scope():
    """Filter company agreement rows for batch eligibility checks."""
    agreement = ContractAgreement
    approval = aliased(ProfessionalPartnerApplication)
    latest_id = _latest_approved(
        select(approval.id), agreement.subject_id, approval,
    ).correlate(agreement).scalar_subquery()
    required = select(approval.id).where(
        approval.id == latest_id,
        approval.owner_agreement_required.is_(True),
    )
    owner_signed = required.where(
        approval.promoted_user_id == agreement.signed_by_user_id,
        approval.id == agreement.professional_partner_application_id,
    ).correlate(agreement)
    return and_(
        agreement.contract_type == ContractType.REFERRAL_PROTECTION,
        agreement.subject_type == ContractSubjectType.COMPANY,
        agreement.signed_at.is_not(None),
        or_(~required.exists(), owner_signed.exists()),
    )
