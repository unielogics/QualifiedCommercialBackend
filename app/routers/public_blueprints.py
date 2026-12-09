"""Saved educational blueprints backed by ordinary Screening files."""
# ruff: noqa: B008
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.schemas.phone import RequiredPhone
from app.services import blueprint_sessions as service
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
            if value.get("public_flow_version") == 2:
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


@router.post("/start", status_code=201)
async def start(payload: Start, request: Request, db: AsyncSession = Depends(get_db)):
    return await service.start(db, payload, request)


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
