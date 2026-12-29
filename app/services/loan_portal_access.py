"""Customer servicing authorization: rollout, identity, capability and exact facility."""

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.dealer_os.models import DealerBusiness
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.client import Client
from app.models.coverage_closing import CoverageClosing
from app.models.loan import Loan
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.models.user_access import UserLoanAccess, UserProductAccess


def profile_ownership(
    *, user_id: UUID | None = None, client_id: UUID | None = None, intake_id: UUID | None = None
):
    """Use persisted lineage only. A conflicting explicit login fails closed."""
    clients = (
        select(Client.id).where(Client.user_id == user_id)
        if user_id
        else select(Client.id).where(Client.id == client_id)
    )
    if client_id:
        clients = select(Client.id).where(Client.id == client_id)
    source_intakes = select(PublicUnderwritingIntake.id).where(
        PublicUnderwritingIntake.client_id.in_(clients)
    )
    source_loans = select(Loan.id).where(Loan.client_id.in_(clients))
    fallback = [
        ApplicationProfile.intake_id.in_(source_intakes),
        ApplicationProfile.loan_id.in_(source_loans),
    ]
    if intake_id:
        fallback.append(ApplicationProfile.intake_id == intake_id)
    ownership = [
        ApplicationProfile.client_id.in_(clients),
        and_(ApplicationProfile.client_id.is_(None), or_(*fallback)),
    ]
    if user_id:
        # File-client bookkeeping can create an unclaimed Client for a dealer
        # business. The existing explicit dealer login remains authoritative;
        # a Client claimed by another login is a conflict and fails closed.
        unclaimed_clients = select(Client.id).where(Client.user_id.is_(None))
        ownership.append(
            and_(
                ApplicationProfile.dealer_id.in_(
                    select(DealerBusiness.id).where(
                        DealerBusiness.dealer_user_id == user_id,
                        DealerBusiness.archived_at.is_(None),
                        DealerBusiness.is_training.is_(False),
                    )
                ),
                or_(
                    ApplicationProfile.client_id.is_(None),
                    ApplicationProfile.client_id.in_(unclaimed_clients),
                ),
            )
        )
    return or_(*ownership)


def _accessible_query(user: User):
    return (
        select(CoverageClosing)
        .join(ApplicationProfile, ApplicationProfile.id == CoverageClosing.profile_id)
        .join(UserLoanAccess, UserLoanAccess.facility_id == CoverageClosing.id)
        .join(User, User.id == UserLoanAccess.user_id)
        .join(UserProductAccess, UserProductAccess.user_id == User.id)
        .where(
            User.id == user.id,
            User.deleted_at.is_(None),
            User.account_status == "active",
            User.role.in_((Role.CLIENT, Role.DEALER)),
            UserLoanAccess.enabled.is_(True),
            UserProductAccess.product == "loans",
            UserProductAccess.enabled.is_(True),
            CoverageClosing.status == "closed",
            profile_ownership(user_id=user.id),
        )
        .order_by(CoverageClosing.closed_at.desc(), CoverageClosing.id)
    )


async def require_portal_access(db: AsyncSession, user: User) -> None:
    if not get_settings().loan_portal_enabled:
        raise HTTPException(404, "Loan portal is unavailable")
    grant = await db.scalar(
        select(UserProductAccess.id)
        .join(User, User.id == UserProductAccess.user_id)
        .where(
            User.id == user.id,
            User.deleted_at.is_(None),
            User.account_status == "active",
            User.role.in_((Role.CLIENT, Role.DEALER)),
            UserProductAccess.product == "loans",
            UserProductAccess.enabled.is_(True),
        )
    )
    if grant is None:
        raise HTTPException(403, "Loans access is not enabled")


async def accessible_loans(db: AsyncSession, user: User) -> list[CoverageClosing]:
    await require_portal_access(db, user)
    return list((await db.scalars(_accessible_query(user))).all())


async def require_loan_access(db: AsyncSession, user: User, facility_id: UUID) -> CoverageClosing:
    await require_portal_access(db, user)
    facility = await db.scalar(_accessible_query(user).where(CoverageClosing.id == facility_id))
    if facility is None:
        raise HTTPException(404, "Loan not found")
    return facility
