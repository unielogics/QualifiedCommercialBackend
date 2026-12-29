"""Auth — Clerk owns sessions; backend exposes /me."""

from __future__ import annotations

# FastAPI dependency declarations intentionally use Depends in defaults.
# ruff: noqa: B008
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.deps import CurrentUser
from app.enums import ProductAccountType, Role
from app.lead_types import FundingIntent, normalize_funding_intent
from app.schemas.common import ORMModel
from app.services import user_acknowledgment as ack
from app.services.user_access import account_types, console_keys, console_links, has_product_access
from app.services.user_phone import needs_phone

router = APIRouter(prefix="/auth", tags=["auth"])


class SignupAttribution(BaseModel):
    source: str = Field(default="public_site", max_length=64)
    page: str | None = Field(default=None, max_length=300)
    program: str | None = Field(default=None, max_length=120)
    vertical: str | None = Field(default=None, max_length=64)
    campaign: str | None = Field(default=None, max_length=120)
    cta: str | None = Field(default=None, max_length=120)
    funding_intent: FundingIntent | None = None
    purpose: str | None = Field(default=None, max_length=255)

    @field_validator("funding_intent", mode="before")
    @classmethod
    def normalize_signup_funding_intent(
        cls, value: object | None
    ) -> FundingIntent | None:
        return normalize_funding_intent(value)

    @field_validator("purpose", mode="before")
    @classmethod
    def blank_signup_purpose_to_none(cls, value: object | None) -> object | None:
        if isinstance(value, str):
            return value.strip() or None
        return value


def _persist_signup_attribution(
    client: object,
    body: SignupAttribution,
    request: Request,
) -> None:
    """Apply attribution to a client; the route owns the database flush."""

    source = (body.source.strip().lower() or "public_site")[:32]
    payload = body.model_dump(exclude_none=True)
    payload["source"] = source
    payload["captured_at"] = datetime.now(UTC).isoformat()
    payload["request_ip"] = (
        (request.headers.get("x-forwarded-for") or "").split(",", 1)[0].strip()
        or (request.client.host if request.client else None)
    )
    existing = dict(getattr(client, "lead_intake", None) or {})
    existing["signup_attribution"] = payload
    client.lead_intake = existing
    client.source_channel = "public_site"
    client.lead_source = source


class ConsoleLink(BaseModel):
    key: str
    label: str
    url: str


class MeResponse(ORMModel):
    id: str
    clerk_id: str | None
    email: str
    name: str
    role: Role
    ui_locale: Literal["en", "es"] = "en"
    # Only ever set for Role.DEALER_PARTNER. Whether this user (and their
    # company) have the required signed contracts is a separate query — see
    # GET /contracts/{contract_type}/status — not a field on this response,
    # since AppShell's gate needs BOTH the individual Platform Access
    # Agreement AND the company's Referral Protection Agreement status.
    referral_partner_company_id: UUID | None = None
    referral_partner_company_admin: bool = False
    partner_portal_type: Literal["accountant", "broker"] | None = None
    account_types: list[str]
    account_status: str
    # An operator's own contact details. The Production Package names the
    # relationship manager and their phone on both agreements.
    phone: str | None = None
    title: str | None = None
    # The one-time gate both apps show a rep, an underwriter or a super admin
    # with no mobile on file. Computed here so the two apps cannot disagree.
    needs_phone: bool = False
    # The platform-document acknowledgment every console shows a team login
    # once, and once more after a version bump. Computed here so the three
    # apps cannot disagree.
    needs_acknowledgment: bool = False
    can_access_funding: bool
    can_access_audit: bool
    can_access_loans: bool = False
    loan_portal_enabled: bool = False
    # Stored pilot assignment and effective access after the global master
    # switch, account state, role, and Field Desk eligibility are applied.
    dealer_prospect_pipeline_assigned: bool = False
    dealer_prospect_pipeline_enabled: bool = False
    # The consoles this login may sign in to — Funding, Field Desk, Audit —
    # with their URLs. The frontends render the switcher from it and show an
    # entry notice when their own key is absent. For operator roles it is
    # advisory (which sign-ins to offer); the server-enforced boundaries stay
    # the dealer-OS rep/team guards and the external product boundary.
    consoles: list[ConsoleLink] = Field(default_factory=list)


@router.get("/me", response_model=MeResponse)
async def me(user: CurrentUser, db: AsyncSession = Depends(get_db)) -> MeResponse:
    from app.dealer_os.services.prospects import pipeline_effective_enabled
    from app.services import partner_team

    products = account_types(user)
    effective_account_types = sorted(
        {*console_keys(user), *(product.value for product in products)}
    )
    latest = await ack.latest_acceptance(db, user.id)
    portal = None
    if user.role in {Role.DEALER_PARTNER, Role.PROFESSIONAL_REFERRAL_PARTNER}:
        firm_type = await partner_team.portal_type(db, user.referral_partner_company_id)
        if firm_type in partner_team.TEAM_PORTALS:
            portal = firm_type
    return MeResponse(
        id=str(user.id),
        clerk_id=user.clerk_id,
        email=user.email,
        name=user.name,
        role=user.role,
        ui_locale=getattr(user, "ui_locale", "en") or "en",
        referral_partner_company_id=user.referral_partner_company_id,
        referral_partner_company_admin=bool(getattr(user, "referral_partner_company_admin", False)),
        partner_portal_type=portal,
        account_types=effective_account_types,
        account_status=user.account_status,
        phone=user.phone,
        title=user.title,
        needs_phone=needs_phone(user),
        needs_acknowledgment=ack.needs_acknowledgment(user, latest),
        can_access_funding=has_product_access(user, ProductAccountType.FUNDING),
        can_access_audit=has_product_access(user, ProductAccountType.AUDIT),
        can_access_loans=get_settings().loan_portal_enabled and has_product_access(user, ProductAccountType.LOANS),
        loan_portal_enabled=get_settings().loan_portal_enabled,
        dealer_prospect_pipeline_assigned=bool(
            getattr(user, "dealer_prospect_pipeline_enabled", False)
        ),
        dealer_prospect_pipeline_enabled=pipeline_effective_enabled(user),
        consoles=[ConsoleLink(**c) for c in console_links(user)],
    )


@router.post("/signup-attribution")
async def record_signup_attribution(
    body: SignupAttribution,
    request: Request,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict[str, bool]:
    """Persist marketing provenance after Clerk creates the Funding login."""

    if user.client is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Funding client profile is not ready")
    _persist_signup_attribution(user.client, body, request)
    await db.flush()
    return {"recorded": True}
