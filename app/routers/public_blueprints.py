"""Saved educational blueprints backed by ordinary Screening files."""
# ruff: noqa: B008
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.schemas.phone import RequiredPhone
from app.services import blueprint_sessions as service
from app.services import blueprint_verification as verification
from app.services.resource_assessments import validate_json_object


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


router = APIRouter(prefix="/public/resources/blueprint", tags=["blueprints"], dependencies=[Depends(no_store)])
staff_router = APIRouter(prefix="/operator-files", tags=["operator-files"])


class Contact(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=2, max_length=160)
    email: EmailStr
    phone: RequiredPhone
    business_name: str | None = Field(default=None, max_length=180)

    @field_validator("email", mode="after")
    @classmethod
    def fold_email(cls, value):
        return str(value).casefold()


class ContactPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str | None = Field(default=None, min_length=2, max_length=160)
    email: EmailStr | None = None
    phone: RequiredPhone | None = None
    business_name: str | None = Field(default=None, max_length=180)


class Start(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: UUID
    contact: Contact
    locale: Literal["en", "es"] = "en"
    privacy_acknowledged: Literal[True]
    terms_accepted: Literal[True]
    email_delivery_requested: bool = Field(default=True, strict=True)
    email_marketing_consent: bool = Field(default=False, strict=True)
    lending_updates_consent: bool = Field(default=False, strict=True)
    sms_transactional_consent: bool = Field(default=False, strict=True)
    sms_marketing_consent: bool = Field(default=False, strict=True)
    attribution: dict[str, Any] = Field(default_factory=dict)
    answers: dict[str, Any] = Field(default_factory=dict)
    website: str = Field(default="", max_length=0)

    @field_validator("answers", "attribution")
    @classmethod
    def bounded(cls, value, info):
        if info.field_name == "answers":
            for key in ("has_term_loans", "more_than_two_mcas"):
                if key in value and value[key] is not None and not isinstance(value[key], bool):
                    raise ValueError(f"{key} must be yes, no, or unknown.")
            if value.get("public_flow_version") in (2, 3):
                from app.services.blueprint_evidence import STATEMENT_ANSWER_KEYS

                if any(value.get(key) is not None for key in STATEMENT_ANSWER_KEYS):
                    raise ValueError("Connect a business account or upload bank statement PDFs to supply bank figures.")
        return validate_json_object(value)


class Access(BaseModel):
    model_config = ConfigDict(extra="forbid")
    blueprint_token: str = Field(min_length=64, max_length=180, repr=False)


class Save(Access):
    expected_revision: int = Field(ge=1)
    answers: dict[str, Any] = Field(default_factory=dict)
    current_step: int | None = Field(default=None, ge=1, le=5)
    contact: ContactPatch | None = None

    @field_validator("answers")
    @classmethod
    def bounded(cls, value):
        return validate_json_object(value)


class Resume(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr
    locale: Literal["en", "es"] = "en"


class PlaidGrant(Access):
    authorized: Literal[True]
    disclosure_version: str = Field(min_length=1, max_length=96)
    disclosure_hash: str = Field(min_length=1, max_length=96)


class PlaidExchange(Access):
    public_token: str = Field(min_length=1, max_length=300, repr=False)
    institution_name: str | None = Field(default=None, max_length=160)
    is_primary_operating: Literal[True] = True


class CodeRequest(Access):
    channel: Literal["sms", "email"]
    requested: Literal[True]


class CodeVerify(Access):
    channel: Literal["sms", "email"]
    code: str = Field(pattern=r"^[0-9]{6}$", repr=False)


class Recover(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recovery_id: str = Field(min_length=24, max_length=64, repr=False)
    code: str = Field(pattern=r"^[0-9]{6}$", repr=False)


class Room(Access):
    secure_room_pin: str | None = Field(default=None, pattern=r"^[0-9]{6}$", repr=False)


class ChangeType(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_type: Literal["main_street", "dealer", "real_estate", "mca_refinance", "foreclosure_rescue"]
    funding_intent: str | None = Field(default=None, max_length=64)
    expected_revision: int = Field(ge=1)
    reason: str = Field(min_length=3, max_length=2000)

    @field_validator("funding_intent")
    @classmethod
    def normalized_intent(cls, value):
        from app.lead_types import normalize_funding_intent
        return normalize_funding_intent(value) if value else None


@router.get("/mobile-config")
async def mobile_config():
    return verification.configuration()


async def _mobile_bank(db, payload, *, lock=False):
    from app.services import plaid_policy

    intake, profile, link = await service.authorize(db, payload.blueprint_token, lock=lock)
    if not verification.mobile(intake):
        raise HTTPException(409, "Open banking in your private playbook room.")
    if "assets" not in plaid_policy.deployment_products():
        raise HTTPException(503, "A bank connection is temporarily unavailable.")
    return intake, profile, link


@router.post("/plaid/disclosure")
async def plaid_disclosure(payload: Access, db: AsyncSession = Depends(get_db)):
    from app.dealer_os.services import bank_consent

    await _mobile_bank(db, payload)
    return bank_consent.disclosure(["assets"])


@router.post("/plaid/link-token")
async def plaid_link(payload: PlaidGrant, request: Request, db: AsyncSession = Depends(get_db)):
    from app import request_context
    from app.config import get_settings
    from app.dealer_os.services import bank_consent, plaid_client
    from app.models.application_profile import ApplicationBankConsent

    intake, profile, _ = await _mobile_bank(db, payload, lock=True)
    disclosure = bank_consent.disclosure(["assets"])
    if payload.disclosure_version != disclosure["version"] or payload.disclosure_hash != disclosure["hash"]:
        raise HTTPException(409, "Review the current banking disclosure and try again.")
    profile.plaid_assets_enabled = True
    profile.plaid_statements_enabled = False
    db.add(ApplicationBankConsent(profile_id=profile.id, granted=True, method="secure_room",
          disclosure_version=disclosure["version"], disclosure_hash=disclosure["hash"],
          disclosure_text=disclosure["text"], product_scope=["assets"], consenter_name=intake.full_name,
          ip_address=request_context.client_ip(request), user_agent=(request.headers.get("user-agent") or "")[:400] or None))
    try:
        token = await plaid_client.create_link_token(dealer_id=str(profile.id),
                    dealer_name=intake.business_name or intake.full_name, requested_products=["assets"],
                    redirect_override=get_settings().blueprint_plaid_redirect_uri)
    except plaid_client.PlaidUnavailable as exc:
        raise HTTPException(503, "A bank connection is temporarily unavailable.") from exc
    await db.commit()
    return {"link_token": token}


@router.post("/plaid/exchange")
async def plaid_exchange(payload: PlaidExchange, background: BackgroundTasks,
                         db: AsyncSession = Depends(get_db)):
    from app.routers import application_profiles
    from app.services.plaid_policy import PlaidProductPolicy

    _, profile, link = await _mobile_bank(db, payload, lock=True)
    if not await application_profiles._application_consent_granted(db, profile.id, ["assets"]):
        raise HTTPException(403, "Authorize the banking connection before continuing.")
    row = await application_profiles._exchange_application_room_plaid(
        db, profile, link, PlaidProductPolicy(True, False), payload, background)
    return {"status": row.status}


@router.post("/verification/send")
async def send_code(payload: CodeRequest, request: Request, db: AsyncSession = Depends(get_db)):
    verification.require_waf_origin(request)
    intake, profile, _ = await service.authorize(db, payload.blueprint_token, lock=True)
    if not verification.mobile(intake):
        raise HTTPException(409, "This playbook uses its existing secure-room access.")
    if not verification.confirmed(intake, payload.channel):
        await verification.issue(db, intake, profile, payload.channel)
    return verification.public_state(intake)


@router.post("/verification/confirm")
async def confirm_code(payload: CodeVerify, request: Request, db: AsyncSession = Depends(get_db)):
    verification.require_waf_origin(request)
    intake, profile, link = await service.authorize(db, payload.blueprint_token, lock=True)
    if not verification.mobile(intake):
        raise HTTPException(409, "This playbook uses its existing secure-room access.")
    if payload.channel == "email":
        verification.require_sms(intake)
    await verification.verify(db, intake, payload.channel, payload.code)
    if payload.channel == "email":
        choices = dict((intake.intake_state or {}).get("legal_acceptance") or {})
        choices["blueprint_delivery_requested"] = True
        intake.intake_state = {**intake.intake_state, "legal_acceptance": choices}
        if choices.get("email_marketing_consent") is True:
            from app.services import email_marketing

            await email_marketing.enroll(db, email=intake.email, consent=True, source="capital_blueprint",
                                         program="term_loan", outcome="resource_requested", client_id=intake.client_id,
                                         intake_id=intake.id, locale=intake.preferred_language)
    await db.commit()
    return service.state_for(intake, profile, link)


@router.post("/resume/confirm")
async def confirm_recovery(payload: Recover, request: Request, db: AsyncSession = Depends(get_db)):
    verification.require_waf_origin(request)
    return await service.recover(db, payload.recovery_id, payload.code)


@router.post("/start", status_code=201)
async def start(payload: Start, request: Request, background: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    return await service.start(db, payload, request, background=background)


@router.post("/save")
async def save(payload: Save, request: Request, db: AsyncSession = Depends(get_db)):
    return await service.save(db, payload, request)


@router.post("/state")
async def state(payload: Access, db: AsyncSession = Depends(get_db)):
    intake, profile, link = await service.authorize(db, payload.blueprint_token)
    return service.state_for(intake, profile, link)


@router.post("/resume")
async def resume(payload: Resume, request: Request, db: AsyncSession = Depends(get_db)):
    return await service.resume(db, str(payload.email), request)


@router.post("/room")
async def room(payload: Room, request: Request, db: AsyncSession = Depends(get_db)):
    return await service.room(db, payload, request)


@staff_router.post("/intake/{intake_id}/change-type")
async def change_type(intake_id: UUID, payload: ChangeType, request: Request,
                      user: CurrentUser, db: AsyncSession = Depends(get_db)):
    return await service.change_type(db, intake_id, payload, request, user)
