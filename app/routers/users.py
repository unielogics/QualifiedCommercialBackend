"""Users router — operator-team listing + invite/edit/revoke."""

# ruff: noqa: B008

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field, StrictBool, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.deps import CurrentUser, require_role
from app.enums import ContractSubjectType, ContractType, Role
from app.models.contract_agreement import ContractAgreement
from app.models.referral_partner_company import (
    KIND_HOUSE,
    KIND_REFERRAL_PARTNER,
    ReferralPartnerCompany,
)
from app.models.user import User
from app.services import clerk as clerk_service
from app.services import partner_team, professional_partner_onboarding
from app.services import user_acknowledgment as ack
from app.services.accounting_firm_agreements import signed_company_scope

# OPERATOR_ROLES has one definition already; a second copy here is how
# permission sets drift apart.
from app.services.production_packages import OPERATOR_ROLES, house_company
from app.services.user_access import (
    CONSOLE_KEYS,
    allowed_console_keys,
    console_keys,
    console_state,
    inherited_console_keys,
    record_access_event,
    request_metadata,
)
from app.services.user_phone import store_phone

router = APIRouter(prefix="/users", tags=["users"])

# Every employee is linked to a business relationship profile. These are the
# roles that are the house's own people: with no company on the invite they
# are linked to the house row, and their link can be changed but never cleared.
HOUSE_ROLES: frozenset[Role] = frozenset(
    {Role.SUPER_ADMIN, Role.LOAN_EXEC, Role.REGIONAL_MANAGER, Role.FIELD_REP}
)
TEAM_INVITABLE_ROLES: frozenset[Role] = frozenset(
    {
        Role.SUPER_ADMIN,
        Role.LOAN_EXEC,
        Role.REGIONAL_MANAGER,
        Role.BROKER,
        Role.FIELD_REP,
        Role.DEALER_PARTNER,
        Role.PROFESSIONAL_REFERRAL_PARTNER,
        Role.CAPITAL_PARTNER,
    }
)


def _login_state(user: User) -> str:
    if getattr(user, "account_status", "active") == "suspended":
        return "suspended"
    clerk_id = getattr(user, "clerk_id", None)
    if clerk_id and not clerk_id.startswith("pending:"):
        return "active"
    if getattr(user, "last_invite_status", None) == "failed":
        return "invite_failed"
    if getattr(user, "last_invited_at", None) is not None:
        return "invited"
    return "not_invited"


def _account_types(user: User) -> list[str]:
    """The consoles this person may open. Kept under its old name — the
    rule itself lives in services/user_access.console_keys."""
    return console_keys(user)


def _check_console_grants(role: Role, requested: set[str]) -> None:
    """A stored grant list may hold what the role inherits (the Team table
    echoes those back) plus the standalone grants the role allows; nothing
    else, and nothing at all for roles that do not live in the consoles."""
    if not requested.issubset(CONSOLE_KEYS):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown account access type")
    if not requested.issubset(allowed_console_keys(role)):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Console access is not available for this role.",
        )


def _request_ip(request: Request | None) -> str | None:
    if request is None:
        return None
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",", 1)[0].strip()
    return forwarded or (request.client.host if request.client else None)


async def _tell_clerk_and_record(
    db: AsyncSession, *, user: User, actor: User, request: Request | None, action: str, before: dict | None,
) -> None:
    """PATCH /users changed a role but never told Clerk, so the edge claim
    QCDashboard's middleware reads kept the invite-time role. Best-effort
    sync (a no-op without a secret; skipped until the row is bound to a
    Clerk id — an invite carries the same metadata on the invitation) and
    one row in the access-event trail whenever the console state changed."""
    after = console_state(user)
    if before == after:
        return
    if user.clerk_id:
        await clerk_service.update_user_access_metadata(
            user.clerk_id, role=user.role, account_types=console_keys(user), account_status=after["account_status"],
        )
    record_access_event(
        db, user_id=user.id, actor_user_id=actor.id, action=action, reason=None,
        before_state=before, after_state=after,
        metadata=request_metadata(
            ip_address=_request_ip(request),
            user_agent=request.headers.get("user-agent") if request is not None else None,
        ),
    )


class UserRead(BaseModel):
    id: UUID
    email: EmailStr | str
    name: str
    role: Role
    referral_partner_company_id: UUID | None = None
    referral_partner_company_admin: bool = False
    referral_partner_company_name: str | None = None
    # "referral_partner" or "house"; None when there is no link.
    company_kind: str | None = None
    # Whether referral_partner_company_id's company has a signed Referral
    # Protection Agreement on file — the "does this broker's company always
    # have a contract in place" visibility the business owner asked for.
    # None when the user has no linked company; False for the house, which
    # never signs one.
    company_agreement_signed: bool | None = None
    partner_portal_type: Literal["accountant", "broker"] | None = None
    partner_seat: Literal["owner", "staff"] | None = None
    # The mobile on file. Collected at invite or at first login; printed as the
    # relationship manager's phone on production agreements.
    phone: str | None = None
    # The consoles this person may open, and the ones the role brings by
    # itself (those render as on and disabled in the Team table).
    account_types: list[str] = Field(default_factory=list)
    inherited_account_types: list[str] = Field(default_factory=list)
    # The person's own click-through acknowledgment of the platform documents
    # (current | out_of_date | missing | not_asked), never the company's
    # agreement; and, for a dealer partner, their own e-signed Platform Access
    # Agreement (the certificate is GET /contracts/platform_access/certificate
    # ?subject_id=). Populated by the list; the single-row reads after an
    # invite or a patch leave them at None and the page re-lists.
    acknowledgment_status: str | None = None
    acknowledged_at: datetime | None = None
    platform_access_signed_at: datetime | None = None
    platform_access_contract_number: str | None = None
    created_at: datetime | None = None
    account_status: Literal["active", "suspended"] = "active"
    login_state: Literal["active", "suspended", "invited", "invite_failed", "not_invited"] = "not_invited"
    last_seen_at: datetime | None = None
    last_invited_at: datetime | None = None
    last_invite_status: str | None = None
    last_invite_error: str | None = None
    dealer_prospect_pipeline_enabled: bool = False

    model_config = {"from_attributes": True}

    @field_validator("referral_partner_company_admin", mode="before")
    @classmethod
    def company_administrator(cls, value):
        return False if value is None else value


class PartnerOnboarding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    portal_type: Literal["accountant", "broker"]
    seat: Literal["owner", "staff"]
    firm_type: Literal[
        "cpa_firm", "tax_preparer", "enrolled_agent", "bookkeeping_accounting",
        "mortgage_brokerage", "real_estate_brokerage",
    ] | None = None
    approve_owner: StrictBool = False
    confirm_match: StrictBool = False
    expected_email: EmailStr | None = None


class UserInvite(BaseModel):
    email: EmailStr
    name: str
    role: Role
    # The business relationship profile. Required for role=DEALER_PARTNER —
    # their company must sign the Referral Protection Agreement before they
    # have standing (see app/routers/dealer_ai_intake.py's
    # _require_dealer_partner), but the link itself may precede the signature.
    # Find-or-create by name (case-insensitive) — the same company invited
    # more than once links to the same row rather than creating duplicates.
    # A house role with neither is linked to the house.
    company_name: str | None = None
    referral_partner_company_id: UUID | None = None
    account_types: list[str] | None = None
    # Their mobile, taken up front so the first-login gate has nothing to ask.
    phone: str | None = Field(default=None, max_length=40)
    partner_onboarding: PartnerOnboarding | None = None


class UserPatch(BaseModel):
    role: Role | None = None
    name: str | None = None
    # A super admin fixing a colleague's number from the Team table.
    phone: str | None = Field(default=None, max_length=40)
    # Required when setting role=DEALER_PARTNER on a user who has no
    # referral_partner_company_id yet (e.g. promoting an existing user via
    # the Team page's role dropdown, which -- unlike the invite flow --
    # previously had no way to collect a company at all, permanently
    # locking that user out of _require_dealer_partner's company-agreement
    # check). Find-or-create by name, same as invite_user.
    company_name: str | None = None
    referral_partner_company_id: UUID | None = None
    account_types: list[str] | None = None
    partner_onboarding: PartnerOnboarding | None = None


class SignedCompanyRead(BaseModel):
    id: UUID
    name: str


class ReferralCompanyRead(BaseModel):
    id: UUID
    name: str
    kind: str
    signed: bool
    portal_type: Literal["accountant", "broker", "partner"] | None = None
    can_enroll_owner: bool = False


async def _company_for_link(db: AsyncSession, company_id: UUID) -> ReferralPartnerCompany:
    """Linking may precede the signature. Standing (a partner's access) still
    means signed — that gate is _require_dealer_partner and is untouched."""
    company = await db.get(ReferralPartnerCompany, company_id)
    if company is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Company not found")
    return company


async def _company_by_name(db: AsyncSession, company_name: str) -> ReferralPartnerCompany:
    """Find-or-create by name, the way the docstrings always said it worked."""
    company = (
        await db.execute(select(ReferralPartnerCompany).where(func.lower(ReferralPartnerCompany.name) == company_name.lower()))
    ).scalar_one_or_none()
    if company is None:
        company = ReferralPartnerCompany(name=company_name, kind=KIND_REFERRAL_PARTNER)
        db.add(company)
        await db.flush()
    return company


async def _signed_company_ids(db: AsyncSession, company_ids: set[UUID]) -> set[UUID]:
    if not company_ids:
        return set()
    return set(
        (
            await db.execute(
                select(ContractAgreement.subject_id).where(
                    signed_company_scope(),
                    ContractAgreement.subject_id.in_(company_ids),
                )
            )
        ).scalars().all()
    )


async def _platform_access_by_user(db: AsyncSession, user_ids: set[UUID]) -> dict[UUID, ContractAgreement]:
    """The newest SIGNED Platform Access Agreement per person, one query.
    signed_at IS NOT NULL is what lifts the PlatformAccessGate (contracts.py
    contract_status), so this column can never say Signed for a partner the
    gate still blocks."""
    if not user_ids:
        return {}
    rows = (
        await db.execute(
            select(ContractAgreement)
            .distinct(ContractAgreement.subject_id)
            .where(
                ContractAgreement.contract_type == ContractType.PLATFORM_ACCESS,
                ContractAgreement.subject_type == ContractSubjectType.USER,
                ContractAgreement.subject_id.in_(user_ids),
                ContractAgreement.signed_at.is_not(None),
            )
            .order_by(ContractAgreement.subject_id, ContractAgreement.created_at.desc())
        )
    ).scalars().all()
    return {row.subject_id: row for row in rows}


async def _with_company(db: AsyncSession, user: User, result: UserRead) -> UserRead:
    """The linked profile on a user read: name, kind, and whether it really signed."""
    result.account_types = _account_types(user)
    result.inherited_account_types = sorted(inherited_console_keys(user.role))
    result.login_state = _login_state(user)  # type: ignore[assignment]
    if user.referral_partner_company_id is not None:
        company = await db.get(ReferralPartnerCompany, user.referral_partner_company_id)
        result.referral_partner_company_name = company.name if company else None
        result.company_kind = getattr(company, "kind", None) if company else None
        result.company_agreement_signed = user.referral_partner_company_id in await _signed_company_ids(db, {user.referral_partner_company_id})
        if user.role in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER, Role.BROKER}:
            company_type = await partner_team.portal_type(db, company.id) if company else None
            if company_type in partner_team.TEAM_PORTALS:
                owners = await partner_team.owner_users(db, {company.id})
                _set_partner_view(result, user, company_type, owners.get(company.id))
    return result


def _set_partner_view(result, user, company_type, owner_id):
    result.partner_portal_type = company_type
    company_admin = getattr(user, "referral_partner_company_admin", False)
    if company_admin and user.id == owner_id:
        result.partner_seat = "owner"
    elif not company_admin:
        result.partner_seat = "staff"


def _is_house(company: ReferralPartnerCompany | None) -> bool:
    return company is not None and getattr(company, "kind", None) == KIND_HOUSE


@router.get(
    "/referral-companies/signed",
    response_model=list[SignedCompanyRead],
    dependencies=[Depends(require_role(Role.SUPER_ADMIN))],
)
async def list_signed_referral_companies(
    db: AsyncSession = Depends(get_db),
) -> list[SignedCompanyRead]:
    rows = (
        await db.execute(
            select(ReferralPartnerCompany)
            .join(
                ContractAgreement,
                ContractAgreement.subject_id == ReferralPartnerCompany.id,
            )
            .where(signed_company_scope())
            .distinct()
            .order_by(ReferralPartnerCompany.name)
        )
    ).scalars().all()
    return [SignedCompanyRead(id=row.id, name=row.name) for row in rows]


@router.get(
    "/referral-companies",
    response_model=list[ReferralCompanyRead],
    dependencies=[Depends(require_role(Role.SUPER_ADMIN))],
)
async def list_referral_companies(db: AsyncSession = Depends(get_db)) -> list[ReferralCompanyRead]:
    """Every business relationship profile, the house first, each saying whether it signed."""
    rows = (await db.execute(select(ReferralPartnerCompany).order_by(ReferralPartnerCompany.name))).scalars().all()
    signed = await _signed_company_ids(db, {r.id for r in rows})
    external = {row.id for row in rows if row.kind == KIND_REFERRAL_PARTNER}
    claimed = await professional_partner_onboarding.ownership_claimed(db, external) if external else set()
    pending = await partner_team.pending_firm_names(db) if external else set()
    rows = sorted(rows, key=lambda r: (0 if _is_house(r) else 1, r.name.lower()))
    result = []
    for row in rows:
        company_type = await partner_team.portal_type(db, row.id) if row.id in external else None
        result.append(ReferralCompanyRead(
            id=row.id, name=row.name, kind=getattr(row, "kind", None) or KIND_REFERRAL_PARTNER,
            signed=row.id in signed, portal_type=company_type,
            can_enroll_owner=company_type == "partner" and row.id not in claimed and row.name.lower() not in pending,
        ))
    return result


class TeamMemberRead(BaseModel):
    """Just enough of a colleague to name them on a document.

    `GET /users` is super-admin only, and rightly so — it carries invite state,
    account status and referral-company wiring. But the Production Package's
    relationship-manager picker renders for every operator and used that route,
    swallowing the 403, so an underwriter or a rep silently got an empty list
    and `rm_user_id` was never set. This is the list they actually need.
    """

    id: UUID
    name: str
    email: str
    phone: str | None = None
    title: str | None = None
    role: str
    # The linked business relationship profile: the package's employer line
    # and the sponsor default follow it.
    company_id: UUID | None = None
    company_name: str | None = None
    company_kind: str | None = None
    company_signed: bool = False


@router.get("/team", response_model=list[TeamMemberRead])
async def list_team(user: CurrentUser, db: AsyncSession = Depends(get_db)) -> list[TeamMemberRead]:
    if user.role not in OPERATOR_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Team role required")
    rows = (
        await db.execute(
            select(User)
            .where(
                # Field reps are selectable as a relationship manager today;
                # this list must not quietly narrow that.
                User.role.in_([Role.SUPER_ADMIN, Role.LOAN_EXEC, Role.FIELD_REP]),
                User.deleted_at.is_(None),
                User.account_status == "active",
            )
            .order_by(User.name)
        )
    ).scalars().all()
    company_ids = {getattr(r, "referral_partner_company_id", None) for r in rows} - {None}
    companies: dict[UUID, ReferralPartnerCompany] = {}
    if company_ids:
        companies = {c.id: c for c in (await db.execute(select(ReferralPartnerCompany).where(ReferralPartnerCompany.id.in_(company_ids)))).scalars().all()}
    signed = await _signed_company_ids(db, company_ids)
    out: list[TeamMemberRead] = []
    for r in rows:
        company = companies.get(getattr(r, "referral_partner_company_id", None))
        out.append(TeamMemberRead(
            id=r.id, name=r.name, email=r.email, phone=r.phone, title=r.title, role=str(r.role),
            company_id=company.id if company else None, company_name=company.name if company else None,
            company_kind=(getattr(company, "kind", None) or KIND_REFERRAL_PARTNER) if company else None,
            company_signed=bool(company and company.id in signed),
        ))
    return out


@router.get(
    "",
    response_model=list[UserRead],
    dependencies=[Depends(require_role(Role.SUPER_ADMIN))],
)
async def list_users(db: AsyncSession = Depends(get_db)) -> list[UserRead]:
    """List every operator-team user. Super-admin only.

    External client logins appear only in the client access directory.
    """
    rows = (
        await db.execute(
            select(User)
            .where(User.role.in_(TEAM_INVITABLE_ROLES), User.deleted_at.is_(None))
            .order_by(User.name)
        )
    ).scalars().all()

    company_ids = {r.referral_partner_company_id for r in rows if r.referral_partner_company_id is not None}
    companies: dict[UUID, ReferralPartnerCompany] = {}
    signed_company_ids: set[UUID] = set()
    if company_ids:
        company_rows = (
            await db.execute(select(ReferralPartnerCompany).where(ReferralPartnerCompany.id.in_(company_ids)))
        ).scalars().all()
        companies = {c.id: c for c in company_rows}
        signed_company_ids = await _signed_company_ids(db, company_ids)

    acceptances = await ack.latest_acceptances(db, {r.id for r in rows})
    partner_company_types = {}
    partner_user_roles = {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER, Role.BROKER}
    for company_id in {r.referral_partner_company_id for r in rows if r.role in partner_user_roles} - {None}:
        company_type = await partner_team.portal_type(db, company_id)
        if company_type in partner_team.TEAM_PORTALS:
            partner_company_types[company_id] = company_type
    partner_owners = await partner_team.owner_users(db, partner_company_types) if partner_company_types else {}
    platform_access = await _platform_access_by_user(
        db,
        {
            r.id
            for r in rows
            if r.role in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER}
        },
    )

    results = []
    for r in rows:
        user_read = UserRead.model_validate(r)
        user_read.account_types = _account_types(r)
        user_read.inherited_account_types = sorted(inherited_console_keys(r.role))
        user_read.login_state = _login_state(r)  # type: ignore[assignment]
        if r.referral_partner_company_id is not None:
            company = companies.get(r.referral_partner_company_id)
            user_read.referral_partner_company_name = company.name if company else None
            user_read.company_kind = getattr(company, "kind", None) if company else None
            user_read.company_agreement_signed = r.referral_partner_company_id in signed_company_ids
            if r.role in partner_user_roles and r.referral_partner_company_id in partner_company_types:
                _set_partner_view(
                    user_read, r, partner_company_types[r.referral_partner_company_id],
                    partner_owners.get(r.referral_partner_company_id),
                )
        latest = acceptances.get(r.id)
        user_read.acknowledgment_status = ack.acknowledgment_status(r, latest)
        user_read.acknowledged_at = latest.created_at if latest is not None else None
        paa = platform_access.get(r.id)
        if paa is not None:
            user_read.platform_access_signed_at = paa.signed_at
            user_read.platform_access_contract_number = paa.contract_number
        results.append(user_read)
    return results


def _invite_landing(role: Role) -> str | None:
    """Which console the invite lands on. Roles absent here fall back to
    Clerk's default (the desktop sign-up page), which is correct for the
    operator-console roles. Hosts come from Settings, like the switcher's."""
    settings = get_settings()
    if role == Role.FIELD_REP:
        return f"{settings.rep_app_url.rstrip('/')}/sign-in"
    if role == Role.DEALER:
        return f"{settings.audit_app_url.rstrip('/')}/sign-in"
    if role == Role.CAPITAL_PARTNER:
        return f"{settings.capital_app_url.rstrip('/')}/sign-in"
    return None


async def _finish_team_invite(db, user, current, request, *, classified_partner=False):
    await db.refresh(user)
    redirect = clerk_service.partner_invite_landing() if classified_partner else _invite_landing(user.role)
    invitation = await clerk_service.invite_user(
        email=user.email, name=user.name, role=user.role, redirect_url=redirect,
        account_types=console_keys(user), account_status=getattr(user, "account_status", None) or "active",
    )
    user.last_invited_at = datetime.now(UTC)
    user.last_invite_status = "sent" if invitation is not None else "failed"
    user.last_invite_error = None if invitation is not None else "Clerk invitation was not accepted"
    await _tell_clerk_and_record(db, user=user, actor=current, request=request, action="team_access.invited", before=None)
    return await _with_company(db, user, UserRead.model_validate(user))


@router.post(
    "",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
)
async def invite_user(
    body: UserInvite,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current: User = Depends(require_role(Role.SUPER_ADMIN)),
) -> UserRead:
    """Invite a new operator-team member.

    Creates a local User row immediately so the team list updates, then sends
    a Clerk invitation email (best-effort — invite still completes if Clerk
    isn't configured locally). Blocks role=CLIENT — borrowers are created via
    /clients.
    """
    if body.partner_onboarding is not None:
        try:
            async with db.begin_nested():
                member = await partner_team.invite(db, body, current)
        except IntegrityError as exc:
            raise HTTPException(409, "A matching account or firm changed. Refresh Teams before retrying.") from exc
        return await _finish_team_invite(db, member, current, request, classified_partner=True)
    if body.role == Role.CLIENT:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "CLIENT role belongs to /clients — use that endpoint to create borrowers.",
        )
    if body.role == Role.VENDOR:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "VENDOR role belongs to bucket vendor access — use /buckets/admin/vendors.",
        )
    if body.role not in TEAM_INVITABLE_ROLES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "This role requires its dedicated onboarding workflow and cannot be invited from Team.",
        )
    company_name = (body.company_name or "").strip()
    requested_access = set(body.account_types or [])
    _check_console_grants(body.role, requested_access)
    if body.role in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER} and not company_name and body.referral_partner_company_id is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Company name is required for partner invites — their company must sign the "
            "Referral Protection Agreement before they can use the platform.",
        )

    referral_partner_company_id = body.referral_partner_company_id
    if referral_partner_company_id is not None:
        company = await _company_for_link(db, referral_partner_company_id)
        if body.role in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER} and _is_house(company):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "A partner belongs to their own company, not the house.")
    elif company_name:
        referral_partner_company_id = (await _company_by_name(db, company_name)).id
    elif body.role in HOUSE_ROLES:
        # Every employee is linked. Skip silently if the house row is absent
        # (a fresh database before 0198 ran) rather than fail the invite.
        house = await house_company(db)
        referral_partner_company_id = house.id if house else None

    await partner_team.reject_untyped_link(db, referral_partner_company_id, body.role)
    existing = (
        await db.execute(select(User).where(User.email == body.email.lower()))
    ).scalar_one_or_none()
    if existing is not None and existing.deleted_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "A user with that email already exists.")
    if existing is not None and existing.deleted_at is not None:
        # Resurrect a soft-deleted row instead of failing on the unique index.
        existing.deleted_at = None
        existing.name = body.name
        existing.role = body.role
        existing.clerk_id = None  # force re-bind on next sign-in
        existing.referral_partner_company_id = referral_partner_company_id
        existing.account_access_types = sorted(requested_access)
        existing.phone = store_phone(body.phone) or existing.phone
        existing.account_status = "active"
        existing.suspended_at = None
        existing.suspended_by_user_id = None
        user = existing
    else:
        user = User(
            email=body.email.lower(),
            name=body.name,
            role=body.role,
            clerk_id=None,  # bound on first sign-in via JIT provision
            referral_partner_company_id=referral_partner_company_id,
            account_access_types=sorted(requested_access),
            dealer_prospect_pipeline_enabled=False,
            phone=store_phone(body.phone),
            account_status="active",
        )
        db.add(user)

    await db.flush()
    return await _finish_team_invite(db, user, current, request)


class TeamAccessActionResult(BaseModel):
    user_id: UUID
    account_status: Literal["active", "suspended"]
    invitation_sent: bool = False
    sessions_revoked: bool = False
    reset_instructions_sent: bool = False
    message: str


class TeamAccountStatusPatch(BaseModel):
    account_status: Literal["active", "suspended"]
    reason: str = Field(min_length=8, max_length=500)


def _require_team_account(user: User) -> None:
    if user.role not in TEAM_INVITABLE_ROLES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This account is managed in its dedicated access area.")


async def _active_team_user(db: AsyncSession, user_id: UUID) -> User:
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None or user.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    _require_team_account(user)
    return user


@router.post("/{user_id}/resend-invite", response_model=TeamAccessActionResult)
async def resend_team_invite(
    user_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current: User = Depends(require_role(Role.SUPER_ADMIN)),
) -> TeamAccessActionResult:
    user = await _active_team_user(db, user_id)
    if user.clerk_id and not user.clerk_id.startswith("pending:"):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This login is already active. Send password-reset instructions or revoke its sessions instead.",
        )
    invitation = await clerk_service.invite_user(
        email=user.email,
        name=user.name,
        role=user.role,
        redirect_url=(
            clerk_service.partner_invite_landing()
            if user.role in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER}
            and await partner_team.portal_type(db, getattr(user, "referral_partner_company_id", None)) in partner_team.TEAM_PORTALS
            else _invite_landing(user.role)
        ),
        account_types=console_keys(user),
        account_status=user.account_status,
    )
    user.last_invited_at = datetime.now(UTC)
    user.last_invite_status = "sent" if invitation is not None else "failed"
    user.last_invite_error = None if invitation is not None else "Clerk invitation was not accepted"
    record_access_event(
        db,
        user_id=user.id,
        actor_user_id=current.id,
        action="team_access.invite_resent",
        reason=None,
        before_state=console_state(user),
        after_state=console_state(user),
        metadata=request_metadata(
            ip_address=_request_ip(request),
            user_agent=request.headers.get("user-agent"),
        ),
    )
    sent = invitation is not None
    return TeamAccessActionResult(
        user_id=user.id,
        account_status=user.account_status,
        invitation_sent=sent,
        message="Invitation sent." if sent else "Invitation could not be sent. Check the Clerk configuration and try again.",
    )


@router.post("/{user_id}/send-password-reset", response_model=TeamAccessActionResult)
async def send_team_password_reset(
    user_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current: User = Depends(require_role(Role.SUPER_ADMIN)),
) -> TeamAccessActionResult:
    """Email a safe self-service reset entry point; administrators never set passwords."""

    user = await _active_team_user(db, user_id)
    if not user.clerk_id or user.clerk_id.startswith("pending:"):
        raise HTTPException(status.HTTP_409_CONFLICT, "This account has not accepted its invitation yet. Resend the invitation instead.")
    from app.services.email.user_mailer import send_as_user

    reset_url = f"{get_settings().frontend_app_url.rstrip('/')}/forgot-password?email={quote(user.email)}"
    delivery = await send_as_user(
        db,
        current.id,
        to_emails=[user.email],
        subject="Reset your Qualified Commercial password",
        body_text=(
            f"Hello {user.name or 'there'},\n\n"
            "An administrator sent you the Qualified Commercial password-reset page. "
            "Open the link below and request your private six-digit reset code. "
            "Administrators cannot see or set your password.\n\n"
            f"{reset_url}\n"
        ),
    )
    record_access_event(
        db,
        user_id=user.id,
        actor_user_id=current.id,
        action="team_access.password_reset_sent" if delivery.ok else "team_access.password_reset_failed",
        reason=None,
        before_state=console_state(user),
        after_state=console_state(user),
        metadata={
            **request_metadata(ip_address=_request_ip(request), user_agent=request.headers.get("user-agent")),
            "delivery": delivery.detail,
        },
    )
    return TeamAccessActionResult(
        user_id=user.id,
        account_status=user.account_status,
        reset_instructions_sent=delivery.ok,
        message="Password-reset instructions sent." if delivery.ok else "Password-reset instructions could not be delivered.",
    )


@router.post("/{user_id}/revoke-sessions", response_model=TeamAccessActionResult)
async def revoke_team_sessions(
    user_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current: User = Depends(require_role(Role.SUPER_ADMIN)),
) -> TeamAccessActionResult:
    user = await _active_team_user(db, user_id)
    if current.id == user.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "You cannot revoke your own sessions from Team.")
    revoked = await clerk_service.revoke_user_sessions(user.clerk_id or "")
    record_access_event(
        db,
        user_id=user.id,
        actor_user_id=current.id,
        action="team_access.sessions_revoked",
        reason=None,
        before_state=console_state(user),
        after_state=console_state(user),
        metadata=request_metadata(ip_address=_request_ip(request), user_agent=request.headers.get("user-agent")),
    )
    return TeamAccessActionResult(
        user_id=user.id,
        account_status=user.account_status,
        sessions_revoked=revoked,
        message="Active sessions revoked." if revoked else "No active Clerk sessions were revoked.",
    )


@router.patch("/{user_id}/account-status", response_model=TeamAccessActionResult)
async def update_team_account_status(
    user_id: UUID,
    body: TeamAccountStatusPatch,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current: User = Depends(require_role(Role.SUPER_ADMIN)),
) -> TeamAccessActionResult:
    user = await _active_team_user(db, user_id)
    if current.id == user.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "You cannot suspend your own super-admin account.")
    before = console_state(user)
    suspended = body.account_status == "suspended"
    user.account_status = body.account_status
    user.suspended_at = datetime.now(UTC) if suspended else None
    user.suspended_by_user_id = current.id if suspended else None
    await db.flush()
    clerk_updated = await clerk_service.set_user_suspended(user.clerk_id or "", suspended)
    sessions_revoked = await clerk_service.revoke_user_sessions(user.clerk_id or "") if suspended else False
    if user.clerk_id:
        await clerk_service.update_user_access_metadata(
            user.clerk_id,
            role=user.role,
            account_types=console_keys(user),
            account_status=user.account_status,
        )
    record_access_event(
        db,
        user_id=user.id,
        actor_user_id=current.id,
        action="team_access.suspended" if suspended else "team_access.activated",
        reason=body.reason.strip(),
        before_state=before,
        after_state=console_state(user),
        metadata={
            **request_metadata(ip_address=_request_ip(request), user_agent=request.headers.get("user-agent")),
            "clerk_updated": clerk_updated,
        },
    )
    return TeamAccessActionResult(
        user_id=user.id,
        account_status=user.account_status,
        sessions_revoked=sessions_revoked,
        message="Login suspended and access blocked." if suspended else "Login reactivated.",
    )


@router.patch(
    "/{user_id}",
    response_model=UserRead,
)
async def update_user(
    user_id: UUID,
    body: UserPatch,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current: User = Depends(require_role(Role.SUPER_ADMIN)),
) -> UserRead:
    user = (
        await db.execute(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if user is None or user.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    _require_team_account(user)
    if body.role is not None and body.role not in TEAM_INVITABLE_ROLES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose a team role. Manage clients through client rights.")
    prior_company = user.referral_partner_company_id
    prior_role = user.role
    if body.partner_onboarding is not None:
        await partner_team.attach_staff(db, user, body)
        if user.referral_partner_company_id != prior_company:
            record_access_event(
                db, user_id=user.id, actor_user_id=current.id, action="team_access.partner_firm_attached",
                reason=None, before_state={"company_id": str(prior_company) if prior_company else None},
                after_state={"company_id": str(user.referral_partner_company_id), "role": str(user.role)},
                metadata=request_metadata(
                    ip_address=_request_ip(request), user_agent=request.headers.get("user-agent"),
                ),
            )
        await db.flush()
        return await _with_company(db, user, UserRead.model_validate(user))
    before = console_state(user)
    if body.role is not None:
        # DEALER_PARTNER is hard-blocked by _require_dealer_partner
        # (dealer_ai_intake.py) until a linked ReferralPartnerCompany has a
        # signed Referral Protection Agreement -- a user with no company
        # link at all can never pass that check. Require one here, same as
        # invite_user, rather than silently leaving the role unusable. A
        # house-linked staffer counts as having no partner company: promoting
        # them without one would lock them out for good.
        linked = await db.get(ReferralPartnerCompany, user.referral_partner_company_id) if user.referral_partner_company_id else None
        if body.role in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER} and (linked is None or _is_house(linked)):
            if body.referral_partner_company_id is not None:
                company = await _company_for_link(db, body.referral_partner_company_id)
                if _is_house(company):
                    raise HTTPException(status.HTTP_400_BAD_REQUEST, "A dealer partner belongs to their own company, not the house.")
                user.referral_partner_company_id = company.id
            else:
                company_name = (body.company_name or "").strip()
                if not company_name:
                    raise HTTPException(
                        status.HTTP_400_BAD_REQUEST,
                        "Company name is required to set a partner role — their company must sign the "
                        "Referral Protection Agreement before they can use the platform.",
                    )
                user.referral_partner_company_id = (await _company_by_name(db, company_name)).id
        elif body.role in HOUSE_ROLES and user.role in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER} and "referral_partner_company_id" not in body.model_fields_set:
            # Coming in from a partner company with no new link named: the
            # house, or their old company would keep defaulting the sponsor.
            house = await house_company(db)
            if house is not None:
                user.referral_partner_company_id = house.id
        user.role = body.role
    if body.name is not None:
        user.name = body.name
    if "phone" in body.model_fields_set:
        user.phone = store_phone(body.phone)
    if "referral_partner_company_id" in body.model_fields_set:
        role_after = body.role or user.role
        if body.referral_partner_company_id is None and role_after in HOUSE_ROLES | {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER}:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Every operator is linked to a business relationship profile — pick the house or a partner company.",
            )
        if body.referral_partner_company_id is not None:
            company = await _company_for_link(db, body.referral_partner_company_id)
            if role_after in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER} and _is_house(company):
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "A partner belongs to their own company, not the house.")
        user.referral_partner_company_id = body.referral_partner_company_id
    if user.referral_partner_company_id != prior_company or user.role != prior_role:
        if prior_company is not None and prior_role in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER, Role.BROKER}:
            prior_type = await partner_team.portal_type(db, prior_company)
            if prior_type in partner_team.TEAM_PORTALS or getattr(user, "referral_partner_company_admin", False):
                raise HTTPException(409, "Review the current firm membership before changing this person's firm or role")
        await partner_team.reject_untyped_link(db, user.referral_partner_company_id, user.role)
    if body.account_types is not None:
        requested_access = set(body.account_types)
        _check_console_grants(body.role or user.role, requested_access)
        user.account_access_types = sorted(requested_access)
    await db.flush()
    await db.refresh(user)
    await _tell_clerk_and_record(db, user=user, actor=current, request=request, action="team_access.updated", before=before)
    return await _with_company(db, user, UserRead.model_validate(user))


@router.delete(
    "/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_user(
    user_id: UUID,
    db: AsyncSession = Depends(get_db),
    current: User = Depends(require_role(Role.SUPER_ADMIN)),
) -> None:
    """Soft-delete a team member. Self-delete is blocked."""
    if current.id == user_id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "You can't remove your own super-admin account."
        )
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None or user.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    _require_team_account(user)
    user.deleted_at = datetime.now(UTC)
    await db.flush()
    # Best-effort revoke in Clerk so the invited user can't sign in afterward.
    if user.clerk_id:
        await clerk_service.revoke_user(user.clerk_id)
