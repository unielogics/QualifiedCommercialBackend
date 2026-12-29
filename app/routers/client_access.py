"""Super-admin directory for client identities and product access.

The directory projects existing Client and public-intake records. It never
merges records by a fuzzy identity match; creating/linking a login is an
explicit, audited administrator action.
"""

from __future__ import annotations

# FastAPI dependency declarations intentionally use Depends in defaults.
# ruff: noqa: B008
from collections import defaultdict
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload

from app.config import get_settings
from app.db import get_db
from app.dealer_os.models import DealerBusiness, DealerSourceConnection
from app.dealer_os.services import buckets_link, handoff
from app.dealer_os.services.targets import propose_targets
from app.deps import CurrentUser
from app.enums import ProductAccountType, Role
from app.lead_types import (
    legacy_funding_purpose,
    normalize_funding_intent,
    normalize_lead_type,
)
from app.models.application_profile import ApplicationProfile
from app.models.client import Client
from app.models.coverage_closing import CoverageClosing
from app.models.loan import Loan
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.models.user_access import UserAccessEvent, UserLoanAccess, UserProductAccess
from app.services import clerk as clerk_service
from app.services import client_signins
from app.services.application_profiles import resolve_profile
from app.services.loan_portal_access import profile_ownership
from app.services.user_access import (
    access_state,
    assigned_product_values,
    record_access_event,
    request_metadata,
    set_product_access,
    synchronize_external_compatibility_role,
)

router = APIRouter(prefix="/admin/client-access", tags=["client-access"])
_EXTERNAL_ROLES = {Role.CLIENT, Role.DEALER}


class ProductEntitlement(BaseModel):
    product: ProductAccountType
    enabled: bool
    granted_at: datetime | None = None
    revoked_at: datetime | None = None
    reason: str | None = None


class AuditBusinessScope(BaseModel):
    # Some Audit clients predate ApplicationProfile. Their explicit
    # dealer_user_id association remains independently selectable.
    profile_id: UUID | None
    dealer_id: UUID | None = None
    business_name: str
    vertical: str
    source_kind: str
    source_id: UUID | None = None
    bucket_id: UUID | None = None
    enabled_for_user: bool = False


class ClientAccessDirectoryRow(BaseModel):
    subject_kind: Literal["client", "intake", "user"]
    subject_id: UUID
    client_id: UUID | None = None
    user_id: UUID | None = None
    client_name: str
    businesses: list[str] = Field(default_factory=list)
    email: str | None = None
    phone: str | None = None
    origin: str
    login_state: Literal[
        "no_login", "invited", "active", "suspended", "invite_failed", "passcode"
    ]
    account_types: list[ProductAccountType] = Field(default_factory=list)
    account_status: str | None = None
    file_count: int = 0
    last_active_at: datetime | None = None
    # Sign-ins that never involved a login account: this person's own room-PIN
    # entries plus emailed one-time codes. Clerk sessions are not recorded
    # here; last_active_at carries that presence heartbeat.
    passcode_signin_count: int = 0
    room_pin_signin_count: int = 0
    email_code_signin_count: int = 0
    last_passcode_signin_at: datetime | None = None
    status: str


class ClientAccessDirectoryResponse(BaseModel):
    items: list[ClientAccessDirectoryRow]
    total: int
    page: int
    page_size: int
    sources: list[str] = Field(default_factory=list)


class ClientRights(BaseModel):
    client_id: UUID
    phone: str | None
    account_types: list[ProductAccountType]
    login_state: str


class AccessHistoryItem(BaseModel):
    id: UUID
    action: str
    reason: str | None = None
    actor_user_id: UUID | None = None
    before_state: dict | None = None
    after_state: dict | None = None
    request_metadata: dict | None = None
    created_at: datetime


class LoanFacilityScope(BaseModel):
    id: UUID
    label: str
    profile_id: UUID
    status: str


class ClientAccessDetail(BaseModel):
    subject: ClientAccessDirectoryRow
    entitlements: list[ProductEntitlement]
    audit_scopes: list[AuditBusinessScope]
    invitation_status: str | None = None
    invitation_error: str | None = None
    access_history: list[AccessHistoryItem]
    loan_facility_ids: list[UUID] = Field(default_factory=list)
    available_loan_facilities: list[LoanFacilityScope] = Field(default_factory=list)
    loan_portal_enabled: bool = False


class LoanCustomerAccess(BaseModel):
    subject: ClientAccessDirectoryRow
    product_enabled: bool
    facility_enabled: bool
    can_open_loan: bool


class LoanCustomerAccessResponse(BaseModel):
    facility_id: UUID
    loan_status: str
    loan_portal_enabled: bool
    customers: list[LoanCustomerAccess] = Field(default_factory=list)
    guidance: str | None = None


class ClientAccessInviteRequest(BaseModel):
    subject_kind: Literal["client", "intake"]
    subject_id: UUID
    email: str = Field(max_length=320)
    name: str | None = None
    account_types: list[ProductAccountType]
    audit_profile_ids: list[UUID] = Field(default_factory=list)
    loan_facility_ids: list[UUID] = Field(default_factory=list)
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        normalized = value.strip().lower()
        if "@" not in normalized:
            raise ValueError("A valid email is required")
        return normalized

    @field_validator("account_types")
    @classmethod
    def require_product(cls, value: list[ProductAccountType]) -> list[ProductAccountType]:
        unique = list(dict.fromkeys(value))
        if not unique:
            raise ValueError("Select at least one of Funding, Audit, or Loans")
        return unique


class ClientAccessUpdateRequest(BaseModel):
    account_types: list[ProductAccountType]
    account_status: Literal["active", "suspended"] = "active"
    audit_profile_ids: list[UUID] = Field(default_factory=list)
    audit_dealer_ids: list[UUID] = Field(default_factory=list)
    loan_facility_ids: list[UUID] = Field(default_factory=list)
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("account_types")
    @classmethod
    def normalize_products(cls, value: list[ProductAccountType]) -> list[ProductAccountType]:
        return list(dict.fromkeys(value))


class AccessMutationResult(BaseModel):
    user_id: UUID
    account_types: list[ProductAccountType]
    account_status: str
    login_state: str
    invitation_sent: bool = False
    clerk_synced: bool = False
    sessions_revoked: bool = False
    audit_scope_ids: list[UUID] = Field(default_factory=list)
    loan_facility_ids: list[UUID] = Field(default_factory=list)
    audit_dealer_ids: list[UUID] = Field(default_factory=list)


class AccessReasonRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


def _client_invite_url(products: Collection[str]) -> str:
    settings = get_settings()
    origin = settings.audit_app_url if "audit" in products else settings.frontend_app_url
    return f"{origin.rstrip('/')}/sign-in"


def _require_super_admin(user: User) -> None:
    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Super-admin role required")


def _login_state(
    user: User | None, signins: client_signins.SigninSummary = client_signins.EMPTY
) -> str:
    if user is None:
        # No account, but the person has been getting in with the room PIN or
        # an emailed code. "No login" was hiding exactly these people.
        return "passcode" if signins.count else "no_login"
    if user.account_status == "suspended":
        return "suspended"
    if user.clerk_id and not user.clerk_id.startswith("pending:"):
        return "active"
    if user.last_invite_status == "failed":
        return "invite_failed"
    return "invited"


def _source_kind(profile: ApplicationProfile) -> tuple[str, UUID | None]:
    for kind in ("intake", "loan", "deal", "dealer"):
        source_id = getattr(profile, f"{kind}_id")
        if source_id is not None:
            return kind, source_id
    return "profile", profile.id


async def _profiles_for_subjects(
    db: AsyncSession, client_ids: set[UUID], intake_ids: set[UUID]
) -> list[ApplicationProfile]:
    conditions = []
    if client_ids:
        conditions.append(ApplicationProfile.client_id.in_(client_ids))
    if intake_ids:
        conditions.append(ApplicationProfile.intake_id.in_(intake_ids))
    if not conditions:
        return []
    return (await db.execute(select(ApplicationProfile).where(or_(*conditions)))).scalars().all()


async def _subject_rows(db: AsyncSession, q: str | None) -> list[ClientAccessDirectoryRow]:
    normalized = (q or "").strip().lower()
    clients = (await db.execute(select(Client).order_by(Client.updated_at.desc()))).scalars().all()
    all_intakes = (
        await db.execute(
            select(PublicUnderwritingIntake).order_by(
                PublicUnderwritingIntake.updated_at.desc()
            )
        )
    ).scalars().all()
    orphan_intakes = [row for row in all_intakes if row.client_id is None]
    intakes_by_client: dict[UUID, list[PublicUnderwritingIntake]] = defaultdict(list)
    for intake in all_intakes:
        if intake.client_id:
            intakes_by_client[intake.client_id].append(intake)
    external_users = (
        await db.execute(
            select(User)
            .options(selectinload(User.product_accesses))
            .where(User.role.in_(tuple(_EXTERNAL_ROLES)), User.deleted_at.is_(None))
        )
    ).scalars().all()
    users = {row.id: row for row in external_users}
    represented_user_ids = {row.user_id for row in clients if row.user_id}
    standalone_users = [row for row in external_users if row.id not in represented_user_ids]
    standalone_user_ids = {row.id for row in standalone_users}
    # Every dealer room an external login owns, whether or not a Client row
    # represents that login: its sign-ins belong to whichever row shows the person.
    external_dealers = (
        (
            await db.execute(
                select(DealerBusiness).where(DealerBusiness.dealer_user_id.in_(set(users)))
            )
        ).scalars().all()
        if users
        else []
    )
    dealers_by_user: dict[UUID, list[DealerBusiness]] = defaultdict(list)
    for dealer in external_dealers:
        if dealer.dealer_user_id:
            dealers_by_user[dealer.dealer_user_id].append(dealer)
    standalone_dealers = [
        dealer for dealer in external_dealers if dealer.dealer_user_id in standalone_user_ids
    ]
    profiles = await _profiles_for_subjects(
        db, {row.id for row in clients}, {row.id for row in all_intakes}
    )
    external_dealer_ids = {row.id for row in external_dealers}
    if external_dealer_ids:
        dealer_profiles = (
            await db.execute(
                select(ApplicationProfile).where(
                    ApplicationProfile.dealer_id.in_(external_dealer_ids)
                )
            )
        ).scalars().all()
        profiles = list({profile.id: profile for profile in [*profiles, *dealer_profiles]}.values())
    standalone_dealer_ids = {row.id for row in standalone_dealers}
    profiles_by_client: dict[UUID, list[ApplicationProfile]] = defaultdict(list)
    profiles_by_intake: dict[UUID, list[ApplicationProfile]] = defaultdict(list)
    profiles_by_dealer: dict[UUID, list[ApplicationProfile]] = defaultdict(list)
    for profile in profiles:
        if profile.client_id:
            profiles_by_client[profile.client_id].append(profile)
        if profile.intake_id:
            profiles_by_intake[profile.intake_id].append(profile)
        if profile.dealer_id:
            profiles_by_dealer[profile.dealer_id].append(profile)

    dealer_ids = {
        *{profile.dealer_id for profile in profiles if profile.dealer_id},
        *standalone_dealer_ids,
    }
    dealers = {
        row.id: row
        for row in (
            await db.execute(select(DealerBusiness).where(DealerBusiness.id.in_(dealer_ids)))
            if dealer_ids
            else []
        ).scalars().all()
    } if dealer_ids else {}
    linked_intakes = {row.id: row for row in all_intakes}
    room_signins = await client_signins.room_signins_by_bucket(
        db,
        [
            *(profile.primary_bucket_id for profile in profiles),
            *(intake.bucket_id for intake in all_intakes),
            *(dealer.bucket_id for dealer in external_dealers),
        ],
    )
    code_signins = await client_signins.code_signins_by_intake(
        db, [intake.id for intake in all_intakes]
    )

    def attribution_source(value: object) -> str | None:
        if not isinstance(value, dict):
            return None
        attribution = value.get("signup_attribution")
        if not isinstance(attribution, dict):
            return None
        source = attribution.get("source")
        return str(source).strip() if source else None

    def profile_businesses(rows: list[ApplicationProfile]) -> list[str]:
        values: list[str] = []
        for profile in rows:
            dealer = dealers.get(profile.dealer_id) if profile.dealer_id else None
            intake = linked_intakes.get(profile.intake_id) if profile.intake_id else None
            label = (
                (dealer.legal_name or dealer.name if dealer else None)
                or (intake.business_name if intake else None)
            )
            if label and label not in values:
                values.append(label)
        return values

    result: list[ClientAccessDirectoryRow] = []
    for client in clients:
        user = users.get(client.user_id) if client.user_id else None
        user_dealers = dealers_by_user.get(user.id, []) if user else []
        subject_intakes = intakes_by_client.get(client.id, [])
        # Granting Funding promotes an Audit-only login to a Client row.
        # Continue to show its explicitly linked businesses, without moving
        # their application profiles or adopting records by email.
        subject_profiles = list({p.id: p for p in [
            *profiles_by_client.get(client.id, []),
            *(p for d in user_dealers for p in profiles_by_dealer.get(d.id, [])),
            *(p for i in subject_intakes for p in profiles_by_intake.get(i.id, []) if not p.client_id),
        ]}.values())
        # An independent Audit room created for an existing Funding file is
        # one business in this directory, even after its Audit profile opens.
        linked_rooms = {handoff.audit_business_id(p.id) for p in subject_profiles if not p.dealer_id}
        subject_profiles = [p for p in subject_profiles if p.dealer_id not in linked_rooms]
        businesses = profile_businesses(subject_profiles)
        for dealer in user_dealers:
            name = dealer.legal_name or dealer.name
            if name and name not in businesses:
                businesses.append(name)
        for intake in subject_intakes:
            if intake.business_name and intake.business_name not in businesses:
                businesses.append(intake.business_name)
        profiled_intake_ids = {
            profile.intake_id for profile in subject_profiles if profile.intake_id
        }
        unprofiled_intakes = [
            intake for intake in subject_intakes if intake.id not in profiled_intake_ids
        ]
        searchable = " ".join(
            [
                str(client.id), client.name or "", client.email or "", client.phone or "",
                client.source_channel or "", *(businesses or []),
                str(user.id) if user else "", user.email if user else "", user.name if user else "",
                *(d.case_ref or "" for d in user_dealers),
                *(str(p.id) for p in subject_profiles),
                *(str(p.intake_id or "") for p in subject_profiles),
                *(str(p.primary_bucket_id or "") for p in subject_profiles),
                *(
                    " ".join(
                        [
                            str(intake.id),
                            str(intake.bucket_id),
                            intake.full_name or "",
                            intake.business_name or "",
                            intake.email or "",
                            intake.phone or "",
                            intake.variant or "",
                            intake.referral_source or "",
                        ]
                    )
                    for intake in subject_intakes
                ),
            ]
        ).lower()
        if normalized and normalized not in searchable:
            continue
        products = sorted(assigned_product_values(user)) if user else []
        signins = client_signins.summary_for(
            bucket_ids=[
                *(profile.primary_bucket_id for profile in subject_profiles),
                *(intake.bucket_id for intake in subject_intakes),
                *(dealer.bucket_id for dealer in user_dealers),
                *(
                    profile.primary_bucket_id
                    for dealer in user_dealers
                    for profile in profiles_by_dealer.get(dealer.id, [])
                ),
            ],
            intake_ids=[intake.id for intake in subject_intakes],
            emails=[
                client.email,
                user.email if user else None,
                *(intake.email for intake in subject_intakes),
                *(dealer.email for dealer in user_dealers),
            ],
            room=room_signins,
            code=code_signins,
        )
        activity_candidates = [client.updated_at]
        activity_candidates.extend(
            (intake.last_message_at or intake.updated_at) for intake in subject_intakes
        )
        if user and user.last_seen_at:
            activity_candidates.append(user.last_seen_at)
        if signins.last_at:
            activity_candidates.append(signins.last_at)
        latest_intake_source = next(
            (
                attribution_source(intake.intake_state)
                or intake.referral_source
                or intake.variant
                for intake in subject_intakes
                if attribution_source(intake.intake_state)
                or intake.referral_source
                or intake.variant
            ),
            None,
        )
        result.append(
            ClientAccessDirectoryRow(
                subject_kind="client",
                subject_id=client.id,
                client_id=client.id,
                user_id=user.id if user else None,
                client_name=client.name,
                businesses=businesses,
                email=user.email if user else client.email,
                phone=client.phone,
                origin=(
                    attribution_source(client.lead_intake)
                    or latest_intake_source
                    or client.source_channel
                    or client.lead_source
                    or "client_record"
                ),
                login_state=_login_state(user, signins),
                account_types=[ProductAccountType(value) for value in products],
                account_status=user.account_status if user else None,
                file_count=len(subject_profiles) + len(unprofiled_intakes)
                + sum(not profiles_by_dealer.get(d.id) and d.id not in linked_rooms for d in user_dealers),
                last_active_at=max(activity_candidates),
                passcode_signin_count=signins.count,
                room_pin_signin_count=signins.room_count,
                email_code_signin_count=signins.code_count,
                last_passcode_signin_at=signins.last_at,
                status=(
                    user.account_status
                    if user
                    else ("passcode_access" if signins.count else "no_login")
                ),
            )
        )
    for intake in orphan_intakes:
        subject_profiles = profiles_by_intake.get(intake.id, [])
        signins = client_signins.summary_for(
            bucket_ids=[intake.bucket_id, *(profile.primary_bucket_id for profile in subject_profiles)],
            intake_ids=[intake.id],
            emails=[intake.email],
            room=room_signins,
            code=code_signins,
        )
        businesses = profile_businesses(subject_profiles) or ([intake.business_name] if intake.business_name else [])
        searchable = " ".join(
            [
                str(intake.id), intake.full_name, intake.business_name or "", intake.email,
                intake.phone or "", intake.variant or "", intake.referral_source or "",
                *(str(p.id) for p in subject_profiles), str(intake.bucket_id),
            ]
        ).lower()
        if normalized and normalized not in searchable:
            continue
        result.append(
            ClientAccessDirectoryRow(
                subject_kind="intake",
                subject_id=intake.id,
                client_name=intake.full_name,
                businesses=businesses,
                email=intake.email,
                phone=intake.phone,
                origin=intake.referral_source or intake.variant or "public_intake",
                login_state=_login_state(None, signins),
                file_count=max(1, len(subject_profiles)),
                last_active_at=client_signins.latest(
                    intake.last_message_at or intake.updated_at, signins.last_at
                ),
                passcode_signin_count=signins.count,
                room_pin_signin_count=signins.room_count,
                email_code_signin_count=signins.code_count,
                last_passcode_signin_at=signins.last_at,
                status=intake.status,
            )
        )
    standalone_dealers_by_user: dict[UUID, list[DealerBusiness]] = defaultdict(list)
    for dealer in standalone_dealers:
        if dealer.dealer_user_id:
            standalone_dealers_by_user[dealer.dealer_user_id].append(dealer)
    for external_user in standalone_users:
        assigned_dealers = standalone_dealers_by_user.get(external_user.id, [])
        subject_profiles = [
            profile
            for dealer in assigned_dealers
            for profile in profiles_by_dealer.get(dealer.id, [])
        ]
        businesses = list(
            dict.fromkeys(
                (dealer.legal_name or dealer.name)
                for dealer in assigned_dealers
                if dealer.legal_name or dealer.name
            )
        )
        searchable = " ".join(
            [
                str(external_user.id),
                external_user.name or "",
                external_user.email or "",
                *(businesses or []),
                *(dealer.email or "" for dealer in assigned_dealers),
                *(dealer.phone or "" for dealer in assigned_dealers),
                *(dealer.case_ref or "" for dealer in assigned_dealers),
                *(str(profile.id) for profile in subject_profiles),
            ]
        ).lower()
        if normalized and normalized not in searchable:
            continue
        products = sorted(assigned_product_values(external_user))
        signins = client_signins.summary_for(
            bucket_ids=[
                *(dealer.bucket_id for dealer in assigned_dealers),
                *(profile.primary_bucket_id for profile in subject_profiles),
            ],
            intake_ids=[],
            emails=[external_user.email, *(dealer.email for dealer in assigned_dealers)],
            room=room_signins,
            code=code_signins,
        )
        result.append(
            ClientAccessDirectoryRow(
                subject_kind="user",
                subject_id=external_user.id,
                user_id=external_user.id,
                client_name=external_user.name or external_user.email,
                businesses=businesses,
                email=external_user.email,
                phone=next((dealer.phone for dealer in assigned_dealers if dealer.phone), None),
                origin="audit_client",
                login_state=_login_state(external_user, signins),
                account_types=[ProductAccountType(value) for value in products],
                account_status=external_user.account_status,
                file_count=len(assigned_dealers),
                last_active_at=client_signins.latest(
                    external_user.last_seen_at or external_user.updated_at, signins.last_at
                ),
                passcode_signin_count=signins.count,
                room_pin_signin_count=signins.room_count,
                email_code_signin_count=signins.code_count,
                last_passcode_signin_at=signins.last_at,
                status=external_user.account_status,
            )
        )
    result.sort(key=lambda row: row.last_active_at or datetime.min.replace(tzinfo=UTC), reverse=True)
    return result


def _matches_filters(
    row: ClientAccessDirectoryRow,
    *,
    source: str | None,
    login_state: str | None,
    account_type: str | None,
) -> bool:
    if source and source != "all" and row.origin != source:
        return False
    if login_state and login_state != "all" and row.login_state != login_state:
        return False
    values = {item.value for item in row.account_types}
    if account_type == "funding" and values != {"funding"}:
        return False
    if account_type == "audit" and values != {"audit"}:
        return False
    if account_type == "both" and values != {"funding", "audit"}:
        return False
    if account_type == "none" and values:
        return False
    if account_type == "loans" and "loans" not in values:
        return False
    return True


@router.get("/client-rights", response_model=list[ClientRights])
async def client_rights(
    user: CurrentUser, db: AsyncSession = Depends(get_db),
) -> list[ClientRights]:
    """The super-admin Clients table needs every login, but no files or history."""
    _require_super_admin(user)
    rows = await db.execute(
        select(Client.id, Client.phone, User)
        .outerjoin(User, and_(
            Client.user_id == User.id, User.deleted_at.is_(None), User.role.in_(tuple(_EXTERNAL_ROLES)),
        ))
        .options(
            load_only(User.role, User.deleted_at, User.clerk_id, User.account_status, User.last_invite_status),
            selectinload(User.product_accesses).load_only(UserProductAccess.product, UserProductAccess.enabled),
        )
        .order_by(Client.id)
    )
    return [
        ClientRights(
            client_id=client_id,
            phone=phone,
            account_types=sorted(assigned_product_values(login)) if login else [],
            login_state=_login_state(login),
        )
        for client_id, phone, login in rows
    ]


@router.get("", response_model=ClientAccessDirectoryResponse)
async def list_client_access(
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    q: str | None = Query(default=None, max_length=200),
    source: str | None = None,
    login_state: str | None = None,
    account_type: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=10, le=200),
) -> ClientAccessDirectoryResponse:
    _require_super_admin(user)
    all_rows = await _subject_rows(db, q)
    rows = [
        row
        for row in all_rows
        if _matches_filters(
            row, source=source, login_state=login_state, account_type=account_type
        )
    ]
    start = (page - 1) * page_size
    return ClientAccessDirectoryResponse(
        items=rows[start : start + page_size],
        total=len(rows),
        page=page,
        page_size=page_size,
        sources=sorted({row.origin for row in all_rows}),
    )


async def _resolve_subject(
    db: AsyncSession, subject_kind: str, subject_id: UUID, *, for_update: bool = False,
) -> tuple[Client | None, PublicUnderwritingIntake | None]:
    if subject_kind == "client":
        client = await db.get(Client, subject_id, with_for_update=for_update)
        if client is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Client access subject not found")
        return client, None
    if subject_kind == "intake":
        intake = await db.get(PublicUnderwritingIntake, subject_id, with_for_update=for_update)
        if intake is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Client access subject not found")
        client = await db.get(Client, intake.client_id, with_for_update=for_update) if intake.client_id else None
        return client, intake
    if subject_kind == "user":
        target = (
            await db.execute(
                select(User)
                .options(selectinload(User.client))
                .where(
                    User.id == subject_id,
                    User.role.in_(tuple(_EXTERNAL_ROLES)),
                    User.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if target is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Client access subject not found")
        return target.client, None
    raise HTTPException(status.HTTP_404_NOT_FOUND, "Client access subject not found")


async def _ensure_subject_client(
    db: AsyncSession,
    *,
    client: Client | None,
    intake: PublicUnderwritingIntake | None,
) -> Client:
    if client is not None:
        return client
    if intake is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "A Funding client record is required")
    client = Client(
        name=intake.full_name[:160],
        email=intake.email.strip().lower(),
        phone=intake.phone,
        source_channel="public_intake",
        referral_source=intake.referral_source,
        client_experience_mode="self_directed",
        client_experience_mode_reason="public_intake_access_enabled",
        client_experience_mode_locked_by="firm",
    )
    profile = (await db.execute(
        select(ApplicationProfile).where(ApplicationProfile.intake_id == intake.id).with_for_update()
    )).scalar_one_or_none()
    if profile is not None and profile.client_id is not None:
        raise HTTPException(409, "This file already has a Funding client. Review that client before inviting.")
    db.add(client)
    await db.flush()
    intake.client_id = client.id
    if profile is not None:
        profile.client_id = client.id
    await db.flush()
    return client


def _scope_conditions(
    client: Client | None, intake: PublicUnderwritingIntake | None, user_id: UUID | None,
) -> list:
    """Only an explicit client, intake or dealer link can authorize a scope."""
    conditions = []
    if client:
        conditions.append(ApplicationProfile.client_id == client.id)
        client_intakes = select(PublicUnderwritingIntake.id).where(PublicUnderwritingIntake.client_id == client.id)
        conditions.append(and_(
            ApplicationProfile.client_id.is_(None), ApplicationProfile.intake_id.in_(client_intakes),
        ))
    elif intake:
        conditions.append(and_(
            ApplicationProfile.client_id.is_(None), ApplicationProfile.intake_id == intake.id,
        ))
    if user_id:
        assigned_dealer_ids = select(DealerBusiness.id).where(DealerBusiness.dealer_user_id == user_id)
        conditions.append(ApplicationProfile.dealer_id.in_(assigned_dealer_ids))
    return conditions


def _active_audit_businesses(user_id: UUID):
    return select(DealerBusiness).where(
        DealerBusiness.dealer_user_id == user_id,
        DealerBusiness.archived_at.is_(None),
        DealerBusiness.is_training.is_(False),
    )


async def _profile_scope_options(
    db: AsyncSession,
    *,
    client: Client | None,
    intake: PublicUnderwritingIntake | None,
    user_id: UUID | None,
) -> list[AuditBusinessScope]:
    conditions = _scope_conditions(client, intake, user_id)
    profiles = (
        (await db.execute(select(ApplicationProfile).where(or_(*conditions)))).scalars().all()
        if conditions
        else []
    )
    linked_rooms = {handoff.audit_business_id(p.id) for p in profiles if not p.dealer_id}
    dealer_ids = {p.dealer_id for p in profiles if p.dealer_id} | linked_rooms
    dealers = {
        row.id: row
        for row in (
            await db.execute(select(DealerBusiness).where(DealerBusiness.id.in_(dealer_ids)))
        ).scalars().all()
    } if dealer_ids else {}
    intake_ids = {profile.intake_id for profile in profiles if profile.intake_id}
    intakes = {
        row.id: row
        for row in (
            await db.execute(
                select(PublicUnderwritingIntake).where(PublicUnderwritingIntake.id.in_(intake_ids))
            )
        ).scalars().all()
    } if intake_ids else {}
    result = []
    for profile in profiles:
        if profile.dealer_id in linked_rooms:
            continue
        dealer = dealers.get(profile.dealer_id or handoff.audit_business_id(profile.id))
        if profile.dealer_id and not dealer:
            continue
        if dealer and (
            (not profile.dealer_id and handoff.funding_profile_id(dealer) != profile.id)
            or dealer.archived_at or dealer.is_training
            or dealer.dealer_user_id not in (None, user_id)
        ):
            continue
        source_intake = intakes.get(profile.intake_id) if profile.intake_id else intake
        if source_intake and client and source_intake.client_id not in (None, client.id) and not (
            dealer and user_id and dealer.dealer_user_id == user_id
        ):
            continue
        label = (
            (dealer.legal_name or dealer.name if dealer else None)
            or (source_intake.business_name if source_intake else None)
            or (client.name if client else None)
            or "Application file"
        )
        source_kind, source_id = _source_kind(profile)
        result.append(
            AuditBusinessScope(
                profile_id=profile.id,
                dealer_id=dealer.id if dealer else None,
                business_name=label,
                vertical=profile.vertical,
                source_kind=source_kind,
                source_id=source_id,
                bucket_id=profile.primary_bucket_id,
                enabled_for_user=bool(dealer and user_id and dealer.dealer_user_id == user_id),
            )
        )
    if user_id:
        for dealer in (await db.scalars(_active_audit_businesses(user_id))).all():
            if dealer.id in dealer_ids:
                continue
            result.append(AuditBusinessScope(
                profile_id=None, dealer_id=dealer.id, business_name=dealer.legal_name or dealer.name,
                vertical=dealer.lead_type, source_kind="dealer", source_id=dealer.id,
                bucket_id=dealer.bucket_id, enabled_for_user=True,
            ))
    return sorted(result, key=lambda option: (option.business_name.casefold(), str(option.profile_id or option.dealer_id)))


async def _loan_scope_options(
    db: AsyncSession, *, client: Client | None, intake: PublicUnderwritingIntake | None,
    user_id: UUID | None,
) -> list[LoanFacilityScope]:
    if not (client or intake or user_id):
        return []
    facilities = (await db.scalars(select(CoverageClosing).join(
        ApplicationProfile, ApplicationProfile.id == CoverageClosing.profile_id,
    ).where(
        CoverageClosing.status == "closed",
        profile_ownership(user_id=user_id, client_id=client.id if client else None, intake_id=intake.id if intake else None),
    ).order_by(CoverageClosing.closed_at.desc(), CoverageClosing.id))).all()
    return [LoanFacilityScope(
        id=row.id, profile_id=row.profile_id, status=row.status,
        label=f"{row.creditor_name or 'Loan'} · {str(row.id)[:8]}" + (f" · closed {row.closing_date}" if row.closing_date else ""),
    ) for row in facilities]


async def _loan_scope_ids(db: AsyncSession, user_id: UUID) -> list[UUID]:
    return list((await db.scalars(select(UserLoanAccess.facility_id).where(
        UserLoanAccess.user_id == user_id, UserLoanAccess.enabled.is_(True),
    ).order_by(UserLoanAccess.facility_id))).all())


async def _assign_loan_scopes(
    db: AsyncSession, *, target: User, client: Client | None,
    intake: PublicUnderwritingIntake | None, facility_ids: list[UUID], actor: User, reason: str,
    allow_empty: bool = False,
) -> list[UUID]:
    selected = set(facility_ids)
    if not selected and not allow_empty:
        raise HTTPException(422, "Select at least one closed loan to enable Loans")
    available = {row.id for row in await _loan_scope_options(db, client=client, intake=intake, user_id=target.id)}
    if not selected <= available:
        raise HTTPException(404, "Loan access scope not found for this customer")
    rows = list((await db.scalars(select(UserLoanAccess).where(UserLoanAccess.user_id == target.id).with_for_update())).all())
    now = datetime.now(UTC)
    for row in rows:
        if row.enabled == (row.facility_id in selected):
            continue
        row.enabled = row.facility_id in selected
        row.reason = reason
        row.granted_by_user_id = actor.id if row.enabled else row.granted_by_user_id
        row.revoked_by_user_id = None if row.enabled else actor.id
        row.revoked_at = None if row.enabled else now
    existing = {row.facility_id for row in rows}
    for facility_id in selected - existing:
        db.add(UserLoanAccess(user_id=target.id, facility_id=facility_id, enabled=True, granted_by_user_id=actor.id, reason=reason))
    await db.flush()
    return sorted(selected, key=str)


@router.get("/loans/{facility_id}", response_model=LoanCustomerAccessResponse)
async def get_loan_customer_access(
    facility_id: UUID, user: CurrentUser, db: AsyncSession = Depends(get_db),
) -> LoanCustomerAccessResponse:
    """Resolve staff access controls using the same persisted lineage as the portal.

    No email/name lookup, automatic claim, or mutation is performed here. Source
    records identify candidates; the existing grant scope validates each one.
    """
    _require_super_admin(user)
    facility = await db.get(CoverageClosing, facility_id)
    if facility is None:
        raise HTTPException(404, "Loan not found")
    response = LoanCustomerAccessResponse(
        facility_id=facility.id, loan_status=facility.status,
        loan_portal_enabled=get_settings().loan_portal_enabled,
    )
    if facility.status != "closed":
        response.guidance = "Customer access is available after this loan is closed."
        return response
    profile = await db.get(ApplicationProfile, facility.profile_id)
    if profile is None:
        response.guidance = "Link this loan to its application file before managing customer access."
        return response
    client_ids: set[UUID] = set()
    orphan_intake_id: UUID | None = None
    if profile.client_id:
        client_ids.add(profile.client_id)
    else:
        if profile.intake_id:
            intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
            if intake:
                if intake.client_id:
                    client_ids.add(intake.client_id)
                else:
                    orphan_intake_id = intake.id
        if profile.loan_id:
            loan = await db.get(Loan, profile.loan_id)
            if loan and loan.client_id:
                client_ids.add(loan.client_id)
    clients = list((await db.scalars(select(Client).where(Client.id.in_(client_ids)))).all()) if client_ids else []
    targets: list[tuple[str, UUID]] = [("client", client.id) for client in clients]
    if orphan_intake_id:
        targets.append(("intake", orphan_intake_id))
    if profile.dealer_id:
        dealer = await db.get(DealerBusiness, profile.dealer_id)
        if dealer and dealer.dealer_user_id and dealer.archived_at is None and not dealer.is_training:
            targets.append(("user", dealer.dealer_user_id))
    seen: set[tuple[str, UUID]] = set()
    for kind, subject_id in targets:
        try:
            detail = await _detail(db, kind, subject_id)
        except HTTPException as exc:
            if exc.status_code == 404:
                continue
            raise
        subject = detail.subject
        # Deleted/staff accounts cannot be treated as unclaimed records and
        # offered a new invitation. Never substitute a same-email login.
        linked = next((client for client in clients if client.id == subject.client_id), None)
        if linked and linked.user_id and subject.user_id != linked.user_id:
            continue
        identity = ("user", subject.user_id) if subject.user_id else (subject.subject_kind, subject.subject_id)
        if identity in seen or facility.id not in {loan.id for loan in detail.available_loan_facilities}:
            continue
        seen.add(identity)
        product = ProductAccountType.LOANS in subject.account_types
        granted = facility.id in detail.loan_facility_ids
        response.customers.append(LoanCustomerAccess(
            subject=subject, product_enabled=product, facility_enabled=granted,
            can_open_loan=bool(response.loan_portal_enabled and product and granted
                               and subject.user_id and subject.account_status == "active"
                               and subject.login_state == "active"),
        ))
    # A dealer login already owning the file takes precedence over an
    # unclaimed bookkeeping Client. Inviting the latter would create a conflict.
    if any(item.subject.user_id for item in response.customers):
        response.customers = [item for item in response.customers if item.subject.user_id]
    if not response.customers:
        response.guidance = "No eligible customer account is explicitly linked. Review the file’s client or Capital OS business owner in account settings, then refresh. Matching email addresses do not grant access."
    return response


async def _detail(
    db: AsyncSession, subject_kind: str, subject_id: UUID
) -> ClientAccessDetail:
    rows = await _subject_rows(db, str(subject_id))
    subject = next(
        (row for row in rows if row.subject_kind == subject_kind and row.subject_id == subject_id),
        None,
    )
    if subject is None and subject_kind == "user":
        # A Funding grant may have just created the linked Client. Resolve
        # the original login URL by its immutable user id, never by email.
        subject = next((row for row in rows if row.user_id == subject_id), None)
        if subject:
            subject_kind, subject_id = subject.subject_kind, subject.subject_id
    if subject is None and subject_kind == "intake":
        # An invitation may have converted the orphan intake to a client row.
        linked_id = await db.scalar(select(PublicUnderwritingIntake.client_id).where(
            PublicUnderwritingIntake.id == subject_id,
        ))
        if linked_id:
            subject = next((row for row in rows if row.client_id == linked_id), None)
            if subject:
                subject_kind, subject_id = subject.subject_kind, subject.subject_id
    if subject is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Client access subject not found")
    client, intake = await _resolve_subject(db, subject_kind, subject_id)
    user = None
    if subject.user_id:
        user = (
            await db.execute(
                select(User)
                .options(selectinload(User.product_accesses))
                .where(User.id == subject.user_id)
            )
        ).scalar_one_or_none()
    entitlements = [
        ProductEntitlement(
            product=ProductAccountType(row.product),
            enabled=row.enabled,
            granted_at=row.granted_at,
            revoked_at=row.revoked_at,
            reason=row.reason,
        )
        for row in (user.product_accesses if user else [])
    ]
    events = (
        (
            await db.execute(
                select(UserAccessEvent)
                .where(UserAccessEvent.user_id == user.id)
                .order_by(UserAccessEvent.created_at.desc())
                .limit(100)
            )
        ).scalars().all()
        if user
        else []
    )
    audit_scopes = await _profile_scope_options(
        db, client=client, intake=intake, user_id=user.id if user else None
    )
    history = combined_history(
        [AccessHistoryItem.model_validate(row, from_attributes=True) for row in events],
        await _signin_history(db, client=client, intake=intake, user=user, scopes=audit_scopes),
    )
    return ClientAccessDetail(
        subject=subject,
        entitlements=entitlements,
        audit_scopes=audit_scopes,
        invitation_status=user.last_invite_status if user else None,
        invitation_error=user.last_invite_error if user else None,
        access_history=history,
        loan_facility_ids=await _loan_scope_ids(db, user.id) if user else [],
        available_loan_facilities=await _loan_scope_options(db, client=client, intake=intake, user_id=user.id if user else None),
        loan_portal_enabled=get_settings().loan_portal_enabled,
    )


def combined_history(
    account_events: list[AccessHistoryItem], signins: list[AccessHistoryItem]
) -> list[AccessHistoryItem]:
    """Newest first. Both inputs are already capped by their own queries; the
    merge is never truncated, so a busy room cannot push the account's
    invite/suspend/grant trail out of view."""

    return sorted([*account_events, *signins], key=lambda item: item.created_at, reverse=True)


async def _signin_history(
    db: AsyncSession,
    *,
    client: Client | None,
    intake: PublicUnderwritingIntake | None,
    user: User | None,
    scopes: list[AuditBusinessScope],
) -> list[AccessHistoryItem]:
    """Room-PIN and emailed-code sign-ins, shaped like the account access events."""

    subject_intakes: list[PublicUnderwritingIntake] = []
    if client is not None:
        subject_intakes = list(
            (
                await db.execute(
                    select(PublicUnderwritingIntake).where(
                        PublicUnderwritingIntake.client_id == client.id
                    )
                )
            ).scalars().all()
        )
    if intake is not None and all(row.id != intake.id for row in subject_intakes):
        subject_intakes.append(intake)
    dealers: list[DealerBusiness] = []
    if user is not None:
        dealers = list(
            (
                await db.execute(
                    select(DealerBusiness).where(DealerBusiness.dealer_user_id == user.id)
                )
            ).scalars().all()
        )
    events = await client_signins.signin_events(
        db,
        bucket_ids=[
            *(scope.bucket_id for scope in scopes),
            *(row.bucket_id for row in subject_intakes),
            *(dealer.bucket_id for dealer in dealers),
        ],
        intake_ids=[row.id for row in subject_intakes],
        emails=[
            client.email if client else None,
            user.email if user else None,
            *(row.email for row in subject_intakes),
            *(dealer.email for dealer in dealers),
        ],
    )
    return [
        AccessHistoryItem(
            id=event.id,
            action=event.action,
            reason=event.reason,
            request_metadata=event.request_metadata,
            created_at=event.created_at,
        )
        for event in events
    ]


@router.get(
    "/subjects/{subject_kind}/{subject_id}", response_model=ClientAccessDetail
)
async def get_client_access_detail(
    subject_kind: str,
    subject_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ClientAccessDetail:
    _require_super_admin(user)
    return await _detail(db, subject_kind, subject_id)


async def _create_external_user(
    db: AsyncSession,
    *,
    client: Client,
    email: str,
    name: str,
    products: set[str],
) -> User:
    if client.user_id:
        raise HTTPException(409, "This client already has a login. Edit its access instead.")
    if await db.scalar(select(User.id).where(func.lower(User.email) == email).limit(1)):
        raise HTTPException(
            409, "This email already belongs to a login. Review that login before granting access.",
        )
    target = User(
        email=email, name=name[:160], product_accesses=[],
        role=Role.DEALER if "audit" in products and "funding" not in products else Role.CLIENT,
        account_status="active",
    )
    db.add(target)
    await db.flush()
    client.user_id = target.id
    await db.flush()
    return target


async def _ensure_profiles_exist(
    db: AsyncSession,
    *,
    client: Client | None,
    intake: PublicUnderwritingIntake | None,
    actor: User,
) -> None:
    conditions = []
    if client:
        conditions.append(ApplicationProfile.client_id == client.id)
    if intake:
        conditions.append(ApplicationProfile.intake_id == intake.id)
    exists_row = (
        await db.execute(select(ApplicationProfile.id).where(or_(*conditions)).limit(1))
    ).scalar_one_or_none() if conditions else None
    if exists_row is None and intake is not None:
        await resolve_profile(db, "intake", intake.id, actor)


async def _assign_audit_scopes(
    db: AsyncSession,
    *,
    target: User,
    client: Client | None,
    intake: PublicUnderwritingIntake | None,
    profile_ids: list[UUID],
    actor: User,
    dealer_ids: Collection[UUID] = (),
) -> list[UUID]:
    if not profile_ids and not dealer_ids:
        raise HTTPException(
            422,
            "Select at least one business file when enabling Audit.",
        )
    await _ensure_profiles_exist(db, client=client, intake=intake, actor=actor)
    conditions = _scope_conditions(client, intake, target.id)
    profiles = (
        await db.execute(
            select(ApplicationProfile).where(
                ApplicationProfile.id.in_(profile_ids), or_(*conditions)
            ).order_by(ApplicationProfile.id).with_for_update()
        )
    ).scalars().all()
    if len({profile.id for profile in profiles}) != len(set(profile_ids)):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "One or more selected business files are not part of this client subject.",
        )
    intake_ids = {profile.intake_id for profile in profiles if profile.intake_id}
    intakes = {
        row.id: row
        for row in (
            await db.execute(
                select(PublicUnderwritingIntake).where(PublicUnderwritingIntake.id.in_(intake_ids))
            )
        ).scalars().all()
    } if intake_ids else {}
    previously_assigned = (
        await db.execute(
            _active_audit_businesses(target.id).order_by(DealerBusiness.id).with_for_update()
        )
    ).scalars().all()
    # A raw dealer ID can only retain an already assigned legacy business
    # without an application profile. It cannot claim a new file.
    selected_dealer_ids = set(dealer_ids)
    if selected_dealer_ids and (
        not selected_dealer_ids.issubset({dealer.id for dealer in previously_assigned})
        or await db.scalar(select(ApplicationProfile.id).where(
            ApplicationProfile.dealer_id.in_(selected_dealer_ids),
        ).limit(1))
    ):
        raise HTTPException(409, "Audit businesses changed. Reload this client and select the current files.")
    for profile in profiles:
        source_intake = intakes.get(profile.intake_id) if profile.intake_id else intake
        dealer_id = profile.dealer_id or handoff.audit_business_id(profile.id)
        dealer = await db.get(DealerBusiness, dealer_id, with_for_update=True, populate_existing=True)
        if (profile.dealer_id and not dealer) or (dealer and (
            dealer.archived_at or dealer.is_training
            or (not profile.dealer_id and handoff.funding_profile_id(dealer) != profile.id)
        )):
            raise HTTPException(409, "A selected Audit business is unavailable.")
        if source_intake and client and source_intake.client_id not in (None, client.id) and not (
            dealer and dealer.dealer_user_id == target.id
        ):
            raise HTTPException(409, "A selected file belongs to another Funding client.")
        if dealer is not None and dealer.dealer_user_id not in (None, target.id):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "A selected Audit business is already assigned to another login.",
            )
        if dealer is None:
            label = (
                (source_intake.business_name if source_intake else None)
                or (client.name if client else None)
                or target.name
            )
            intake_state = source_intake.intake_state if source_intake else {}
            try:
                lead_type = normalize_lead_type(
                    (intake_state or {}).get("lead_type")
                    or (source_intake.variant if source_intake else profile.vertical)
                )
            except ValueError:
                lead_type = "dealer"
            raw_funding_intent = (
                (intake_state or {}).get("funding_intent")
                or profile.funding_category
            )
            classification_source = str(
                (source_intake.variant if source_intake else None)
                or profile.vertical
                or ""
            ).casefold()
            is_legacy_mca = lead_type == "main_street" and "mca" in classification_source
            try:
                funding_intent = (
                    "mca_refinance"
                    if is_legacy_mca
                    else normalize_funding_intent(raw_funding_intent)
                )
            except ValueError:
                # Older profiles can contain catalog display values. They stay
                # in the legacy column rather than polluting the canonical enum.
                funding_intent = "mca_refinance" if is_legacy_mca else None
            dealer = DealerBusiness(
                id=dealer_id,
                name=label,
                lead_type=lead_type,
                funding_intent=funding_intent,
                legal_name=label,
                email=(source_intake.email if source_intake else client.email if client else target.email),
                phone=(source_intake.phone if source_intake else client.phone if client else None),
                # Neither profile.dealer_id nor handoff_intake_id can be
                # reused here. Both change the existing Funding file's
                # authoritative owner, bank consent and Plaid adapters.
                source_kind=handoff.FUNDING_PROFILE,
                source_detail=str(profile.id),
                source_user_id=actor.id,
                owner_user_id=actor.id,
                dealer_user_id=target.id,
                audit_client_since=datetime.now(UTC),
                funding_purpose=(
                    legacy_funding_purpose(funding_intent)
                    if funding_intent is not None
                    else (profile.funding_category or "")[:48] or None
                ),
                industry=(profile.industry or "other")[:48],
                entity_type=profile.entity_type,
                naics_code=profile.naics_code,
                naics_label=profile.naics_label,
            )
            db.add(dealer)
            await db.flush()
            await buckets_link.ensure_bucket(db, dealer, adopt_intake=False)
            db.add(DealerSourceConnection(dealer_id=dealer.id, kind="uploads", status="active"))
            await propose_targets(db, dealer)
        else:
            dealer.dealer_user_id = target.id
            dealer.audit_client_since = dealer.audit_client_since or datetime.now(UTC)
            if dealer.bucket_id is None:
                if profile.dealer_id:
                    dealer.bucket_id = profile.primary_bucket_id
                else:
                    await buckets_link.ensure_bucket(db, dealer, adopt_intake=False)
        if client and not profile.client_id and source_intake and source_intake.client_id == client.id:
            profile.client_id = client.id
        selected_dealer_ids.add(dealer.id)
    for dealer in previously_assigned:
        if dealer.id not in selected_dealer_ids:
            dealer.dealer_user_id = None
    await db.flush()
    return [profile.id for profile in profiles]


def _client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for")
    return forwarded.split(",", 1)[0].strip() if forwarded else request.client.host if request.client else None


async def _apply_access(
    db: AsyncSession,
    *,
    target: User,
    products: set[str],
    actor: User,
    reason: str,
) -> None:
    current = {row.product: row.enabled for row in target.product_accesses}
    for product in ProductAccountType:
        if current.get(product.value) == (product.value in products):
            continue
        await set_product_access(
            db,
            user=target,
            product=product,
            enabled=product.value in products,
            actor_user_id=actor.id,
            reason=reason,
        )
    synchronize_external_compatibility_role(target, products)


@router.post("/invite", response_model=AccessMutationResult, status_code=status.HTTP_201_CREATED)
async def invite_client_access(
    body: ClientAccessInviteRequest,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> AccessMutationResult:
    _require_super_admin(user)
    before = None
    client, intake = await _resolve_subject(db, body.subject_kind, body.subject_id, for_update=True)
    client = await _ensure_subject_client(db, client=client, intake=intake)
    products = {product.value for product in body.account_types}
    target = await _create_external_user(
        db,
        client=client,
        email=body.email,
        name=(body.name or client.name or body.email.split("@", 1)[0]).strip(),
        products=products,
    )
    before = access_state(target)
    audit_scope_ids: list[UUID] = []
    loan_facility_ids: list[UUID] = []
    if "loans" in products:
        loan_facility_ids = await _assign_loan_scopes(
            db, target=target, client=client, intake=intake, facility_ids=body.loan_facility_ids,
            actor=user, reason=body.reason,
        )
    if ProductAccountType.AUDIT.value in products:
        audit_scope_ids = await _assign_audit_scopes(
            db,
            target=target,
            client=client,
            intake=intake,
            profile_ids=body.audit_profile_ids,
            actor=user,
        )
    await _apply_access(db, target=target, products=products, actor=user, reason=body.reason)
    invitation_sent = False
    if target.clerk_id is None:
        invited = await clerk_service.invite_user(
            email=target.email,
            name=target.name,
            role=target.role,
            redirect_url=_client_invite_url(products),
            account_types=sorted(products),
            account_status=target.account_status,
        )
        invitation_sent = invited is not None
        target.last_invited_at = datetime.now(UTC)
        target.last_invite_status = "sent" if invitation_sent else "failed"
        target.last_invite_error = None if invitation_sent else "Clerk invitation was not accepted"
    else:
        target.last_invite_status = "active"
        target.last_invite_error = None
    clerk_synced = await clerk_service.update_user_access_metadata(
        target.clerk_id or "",
        role=target.role,
        account_types=sorted(products),
        account_status=target.account_status,
    )
    after = access_state(target)
    record_access_event(
        db,
        user_id=target.id,
        actor_user_id=user.id,
        action="client_access.invited" if target.clerk_id is None else "client_access.granted",
        reason=body.reason,
        before_state=before,
        after_state={**after, "audit_profile_ids": [str(value) for value in audit_scope_ids], "loan_facility_ids": [str(value) for value in loan_facility_ids]},
        metadata=request_metadata(
            ip_address=_client_ip(request), user_agent=request.headers.get("user-agent")
        ),
    )
    await db.commit()
    return AccessMutationResult(
        user_id=target.id,
        account_types=[ProductAccountType(value) for value in sorted(products)],
        account_status=target.account_status,
        login_state=_login_state(target),
        invitation_sent=invitation_sent,
        clerk_synced=clerk_synced,
        audit_scope_ids=audit_scope_ids,
        loan_facility_ids=loan_facility_ids,
    )


@router.patch("/users/{user_id}", response_model=AccessMutationResult)
async def update_client_access(
    user_id: UUID,
    body: ClientAccessUpdateRequest,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> AccessMutationResult:
    _require_super_admin(user)
    target = (
        await db.execute(
            select(User)
            .options(selectinload(User.product_accesses), selectinload(User.client))
            .where(User.id == user_id, User.deleted_at.is_(None))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if target is None or target.role not in _EXTERNAL_ROLES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Client login not found")
    products = {product.value for product in body.account_types}
    account_status = body.account_status if "account_status" in body.model_fields_set else target.account_status
    if account_status == "active" and not products:
        raise HTTPException(
            422,
            "An active client login must have Funding, Audit, or Loans.",
        )
    before = access_state(target)
    client = target.client
    scopes = await _profile_scope_options(db, client=client, intake=None, user_id=target.id)
    current_profiles = [s.profile_id for s in scopes if s.enabled_for_user and s.profile_id]
    current_dealers = [s.dealer_id for s in scopes if s.enabled_for_user and s.dealer_id and not s.profile_id]
    before["audit_profile_ids"] = [str(value) for value in current_profiles]
    before["audit_dealer_ids"] = [str(value) for value in current_dealers]
    loan_facility_ids = await _loan_scope_ids(db, target.id)
    before["loan_facility_ids"] = [str(value) for value in loan_facility_ids]
    if "funding" in products and client is None:
        client = Client(
            user_id=target.id,
            name=target.name or target.email.split("@", 1)[0][:160],
            email=target.email,
            phone=target.phone,
            source_channel="admin_access",
            client_experience_mode="self_directed",
        )
        db.add(client)
        await db.flush()
        target.client = client
    # The product is the access switch. Keep business associations through
    # suspension and removal so an administrator can restore the same scope.
    # Only an explicit selection replaces the corresponding set of links.
    audit_scope_ids = current_profiles
    audit_dealer_ids = current_dealers
    if "audit" in products and account_status == "active":
        selected_profiles = body.audit_profile_ids if "audit_profile_ids" in body.model_fields_set else current_profiles
        if "audit_dealer_ids" in body.model_fields_set:
            audit_dealer_ids = list(dict.fromkeys(body.audit_dealer_ids))
        audit_scope_ids = await _assign_audit_scopes(
            db,
            target=target,
            client=client,
            intake=None,
            profile_ids=selected_profiles,
            dealer_ids=audit_dealer_ids,
            actor=user,
        )
    if "loans" in products and account_status == "active":
        loan_facility_ids = await _assign_loan_scopes(
            db, target=target, client=client, intake=None, actor=user, reason=body.reason,
            facility_ids=body.loan_facility_ids if "loan_facility_ids" in body.model_fields_set else loan_facility_ids,
            # Removing the final facility must not suspend the login or remove
            # its other workspaces. New Loans grants still require a facility.
            allow_empty="loans" in assigned_product_values(target),
        )
    await _apply_access(db, target=target, products=products, actor=user, reason=body.reason)
    was_suspended = target.account_status == "suspended"
    target.account_status = account_status
    suspended = account_status == "suspended"
    sessions_revoked = False
    if was_suspended != suspended:
        target.suspended_at = datetime.now(UTC) if suspended else None
        target.suspended_by_user_id = user.id if suspended else None
        await clerk_service.set_user_suspended(target.clerk_id or "", suspended)
    if suspended:
        sessions_revoked = await clerk_service.revoke_user_sessions(target.clerk_id or "")
    clerk_synced = await clerk_service.update_user_access_metadata(
        target.clerk_id or "",
        role=target.role,
        account_types=sorted(products),
        account_status=target.account_status,
    )
    after = access_state(target)
    record_access_event(
        db,
        user_id=target.id,
        actor_user_id=user.id,
        action="client_access.suspended" if suspended else "client_access.updated",
        reason=body.reason,
        before_state=before,
        after_state={
            **after, "audit_profile_ids": [str(value) for value in audit_scope_ids],
            "audit_dealer_ids": [str(value) for value in audit_dealer_ids],
            "loan_facility_ids": [str(value) for value in loan_facility_ids],
        },
        metadata=request_metadata(
            ip_address=_client_ip(request), user_agent=request.headers.get("user-agent")
        ),
    )
    await db.commit()
    return AccessMutationResult(
        user_id=target.id,
        account_types=[ProductAccountType(value) for value in sorted(products)],
        account_status=target.account_status,
        login_state=_login_state(target),
        clerk_synced=clerk_synced,
        sessions_revoked=sessions_revoked,
        audit_scope_ids=audit_scope_ids,
        audit_dealer_ids=audit_dealer_ids,
        loan_facility_ids=loan_facility_ids,
    )


@router.post("/users/{user_id}/resend-invite", response_model=AccessMutationResult)
async def resend_client_invite(
    user_id: UUID,
    body: AccessReasonRequest,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> AccessMutationResult:
    _require_super_admin(user)
    target = (
        await db.execute(
            select(User)
            .options(selectinload(User.product_accesses))
            .where(User.id == user_id, User.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if target is None or target.role not in _EXTERNAL_ROLES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Client login not found")
    if target.clerk_id and not target.clerk_id.startswith("pending:"):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This login is already active; revoke sessions instead of resending an invitation.",
        )
    products = sorted(assigned_product_values(target))
    if target.account_status != "active" or not products:
        raise HTTPException(409, "Restore active product access before resending an invitation.")
    invited = await clerk_service.invite_user(
        email=target.email,
        name=target.name,
        role=target.role,
        redirect_url=_client_invite_url(products),
        account_types=products,
        account_status=target.account_status,
    )
    target.last_invited_at = datetime.now(UTC)
    target.last_invite_status = "sent" if invited else "failed"
    target.last_invite_error = None if invited else "Clerk invitation was not accepted"
    record_access_event(
        db,
        user_id=target.id,
        actor_user_id=user.id,
        action="client_access.invite_resent",
        reason=body.reason,
        before_state=access_state(target),
        after_state=access_state(target),
        metadata=request_metadata(
            ip_address=_client_ip(request), user_agent=request.headers.get("user-agent")
        ),
    )
    await db.commit()
    return AccessMutationResult(
        user_id=target.id,
        account_types=[ProductAccountType(value) for value in products],
        account_status=target.account_status,
        login_state=_login_state(target),
        invitation_sent=invited is not None,
    )


@router.post("/users/{user_id}/revoke-sessions", response_model=AccessMutationResult)
async def revoke_client_sessions(
    user_id: UUID,
    body: AccessReasonRequest,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> AccessMutationResult:
    _require_super_admin(user)
    target = (
        await db.execute(
            select(User)
            .options(selectinload(User.product_accesses))
            .where(User.id == user_id, User.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if target is None or target.role not in _EXTERNAL_ROLES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Client login not found")
    revoked = await clerk_service.revoke_user_sessions(target.clerk_id or "")
    record_access_event(
        db,
        user_id=target.id,
        actor_user_id=user.id,
        action="client_access.sessions_revoked",
        reason=body.reason,
        before_state=access_state(target),
        after_state=access_state(target),
        metadata=request_metadata(
            ip_address=_client_ip(request), user_agent=request.headers.get("user-agent")
        ),
    )
    await db.commit()
    products = sorted(assigned_product_values(target))
    return AccessMutationResult(
        user_id=target.id,
        account_types=[ProductAccountType(value) for value in products],
        account_status=target.account_status,
        login_state=_login_state(target),
        sessions_revoked=revoked,
    )
