"""Field visits use the existing prospect pipeline and public application engines."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.dealer_os.models import DealerRepCompany, DealerRepContact
from app.dealer_os.services import prospects
from app.deps import CurrentUser
from app.models.dealer_prospect import DealerProspect
from app.models.field_desk_handoff import FieldDeskHandoff
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.program_display import ULTRAFLEX_PROGRAM_KEY
from app.schemas.phone import RequiredPhone
from app.services.person_names import is_person_name
from app.services.ultraflex_progress import PROGRESS_KEY

router = APIRouter(prefix="/dealer-os/field-desk", tags=["field-desk"],
                   dependencies=[Depends(prospects.require_pipeline_enabled)])
Db = Annotated[AsyncSession, Depends(get_db)]
EZ_TERM = "small_business_ez_term"
Program = Literal["small_business_fast_working_capital", "small_business_ez_term"]


class StartVisit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID
    prospect_id: UUID | None = None
    program_key: Program = ULTRAFLEX_PROGRAM_KEY
    business_name: str = Field(min_length=2, max_length=180)
    contact_name: str = Field(min_length=2, max_length=160)
    email: EmailStr
    phone: RequiredPhone
    amount: Decimal = Field(gt=0, le=500000, decimal_places=2)
    goal: Literal["working_capital", "equipment", "debt_refinance", "other"] = "working_capital"
    locale: Literal["en", "es"] = "en"
    campaign: str | None = Field(default=None, max_length=120)
    referral: str | None = Field(default=None, max_length=120)
    permission_to_record: Literal[True]

    @field_validator("contact_name")
    @classmethod
    def personal_name(cls, value):
        if not is_person_name(value):
            raise ValueError("Enter the person's real name.")
        return value


async def read_visit(db, row, prospect):
    company = await db.get(DealerRepCompany, prospect.company_id)
    contact = await db.get(DealerRepContact, prospect.primary_contact_id)
    intake = await db.get(PublicUnderwritingIntake, row.intake_id) if row.intake_id else None
    state = intake.intake_state or {} if intake and not intake.archived_at else {}
    progress = state.get(PROGRESS_KEY) or {}
    # Project only saved milestones; no identity, banking data, documents or credentials.
    path = "/ultraflex" if row.program_key == ULTRAFLEX_PROGRAM_KEY else "/small-business-loans/ez-term-loan"
    prefix = "/es" if row.locale == "es" else ""
    return {
        "id": str(row.id), "prospect_id": str(row.prospect_id),
        "business_name": company.name, "contact_name": contact.full_name,
        "program_key": row.program_key, "amount": float(row.amount), "goal": row.goal,
        "locale": row.locale, "created_at": row.created_at,
        "linked": bool(intake and not intake.archived_at),
        "status": "archived" if intake and intake.archived_at else "linked" if intake else "awaiting_applicant",
        "progress": {key: progress[key] for key in ("stage", "saved_steps", "next_step") if key in progress},
        "application_url": f"{get_settings().resource_marketing_url.rstrip('/')}{prefix}{path}?field={row.id}#apply",
        "prospect_url": f"/marketing/prospects/{row.prospect_id}",
        "follow_up_at": prospect.next_follow_up_at,
    }


@router.post("/applications")
async def start_visit(payload: StartVisit, user: CurrentUser, db: Db, response: Response):
    prospects.require_prospect_actor(user)
    response.headers["Cache-Control"] = "private, no-store"
    if payload.program_key == ULTRAFLEX_PROGRAM_KEY and not get_settings().ultraflex_staged_enabled:
        raise HTTPException(503, "UltraFlex is temporarily unavailable. Retry when service returns.")
    if payload.program_key == ULTRAFLEX_PROGRAM_KEY and not 50000 <= payload.amount <= 250000:
        raise HTTPException(422, "UltraFlex requests are $50,000–$250,000.")
    # Serialize retries from the same actor before prospect creation. No external actions.
    await db.scalar(select(User.id).where(User.id == user.id).with_for_update())
    snapshot = payload.model_dump(mode="json", exclude={"request_id"})
    existing = await db.scalar(select(FieldDeskHandoff).where(
        FieldDeskHandoff.actor_id == user.id, FieldDeskHandoff.request_id == payload.request_id))
    if existing:
        if existing.request_snapshot != snapshot:
            raise HTTPException(409, "This request was already saved with different details. Open the saved visit.")
        prospect = await prospects.load_visible_prospect(db, user, existing.prospect_id)
        response.headers["Cache-Control"] = "private, no-store"
        return await read_visit(db, existing, prospect)
    if payload.prospect_id:
        prospect = await prospects.load_visible_prospect(db, user, payload.prospect_id, for_update=True)
        if (prospect.lead_type != "main_street" or prospect.converted_at
                or prospect.email_normalized != str(payload.email).casefold()
                or prospect.phone_normalized != prospects.normalize_phone(payload.phone)):
            raise HTTPException(409, "Open the existing prospect and review its contact or application first.")
    else:
        prospect = await prospects.create_prospect(
            db, user, contact_name=payload.contact_name, dealer_name=payload.business_name,
            email=str(payload.email), phone=payload.phone, source="field_visit", owner_user_id=user.id,
            lead_type="main_street", funding_intent=payload.goal,
        )
    existing = await db.scalar(select(FieldDeskHandoff).where(
        FieldDeskHandoff.prospect_id == prospect.id, FieldDeskHandoff.program_key == payload.program_key))
    if existing:
        return await read_visit(db, existing, prospect)
    row = FieldDeskHandoff(actor_id=user.id, request_id=payload.request_id, prospect_id=prospect.id,
                          program_key=payload.program_key, amount=payload.amount, goal=payload.goal,
                          locale=payload.locale, campaign=payload.campaign, referral=payload.referral,
                          request_snapshot=snapshot)
    db.add(row)
    await db.flush()
    await prospects.add_activity(db, prospect, user, "field_application_prepared", metadata={
        "handoff_id": str(row.id), "program_key": row.program_key,
        "permission_to_record": True, "outreach_consent": False,
    })
    await db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return await read_visit(db, row, prospect)


@router.get("/applications")
async def list_visits(user: CurrentUser, db: Db, response: Response):
    prospects.require_prospect_actor(user)
    rows = (await db.execute(select(FieldDeskHandoff, DealerProspect).join(
        DealerProspect, DealerProspect.id == FieldDeskHandoff.prospect_id).where(
            prospects.prospect_access_filter(user), DealerProspect.archived_at.is_(None),
        ).order_by(FieldDeskHandoff.updated_at.desc()).limit(100))).all()
    response.headers["Cache-Control"] = "private, no-store"
    return {"items": [await read_visit(db, row, prospect) for row, prospect in rows]}


@router.get("/applications/{handoff_id}")
async def get_visit(handoff_id: UUID, user: CurrentUser, db: Db, response: Response):
    prospects.require_prospect_actor(user)
    row = await db.get(FieldDeskHandoff, handoff_id)
    if row is None:
        raise HTTPException(404, "Visit not found")
    prospect = await prospects.load_visible_prospect(db, user, row.prospect_id)
    response.headers["Cache-Control"] = "private, no-store"
    return await read_visit(db, row, prospect)


async def link_verified_visit(db, handoff_id, intake, *, email, phone, program_key):
    """Called only after applicant verification. The reference never grants access."""
    if not handoff_id:
        return False
    row = await db.scalar(select(FieldDeskHandoff).where(FieldDeskHandoff.id == handoff_id).with_for_update())
    if not row or row.program_key != program_key or (row.intake_id and row.intake_id != intake.id):
        return False
    prospect = await db.scalar(select(DealerProspect).where(DealerProspect.id == row.prospect_id).with_for_update())
    if (not prospect or prospect.archived_at or prospect.converted_application_id
            or (prospect.converted_intake_id and prospect.converted_intake_id != intake.id)
            or prospect.email_normalized != str(email).casefold()
            or prospect.phone_normalized != prospects.normalize_phone(phone)):
        return False
    # Never replace original source/ad attribution or take an existing representative's file.
    state = intake.intake_state or {}
    if state.get("field_desk_handoff") and state["field_desk_handoff"].get("id") != str(row.id):
        return False
    actor = await db.get(User, row.actor_id)
    if not prospects.pipeline_effective_enabled(actor) or prospect.owner_user_id != row.actor_id:
        return False
    if not row.intake_id:
        row.intake_id, row.linked_at = intake.id, datetime.now(UTC)
        intake.intake_state = {**state, "field_desk_handoff": {
            "id": str(row.id), "prospect_id": str(prospect.id), "rep_user_id": str(row.actor_id),
            "campaign": row.campaign, "referral": row.referral, "program_key": row.program_key,
        }}
        if not prospect.converted_intake_id:
            await prospects.complete_target_conversion(db, actor, prospect, target="dealer_ai_intake",
                destination_id=intake.id, event_kind="field_applicant_verified")
    return True
