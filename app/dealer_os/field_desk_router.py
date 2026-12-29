"""Field visits use the existing prospect pipeline and public application engines."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.dealer_os import field_contacts
from app.dealer_os.models import DealerRepCompany, DealerRepContact
from app.dealer_os.services import prospects
from app.deps import CurrentUser
from app.models.dealer_prospect import DealerProspect
from app.models.field_desk_handoff import FieldDeskHandoff
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.ultraflex_draft import UltraFlexDraft
from app.models.user import User
from app.program_display import ULTRAFLEX_PROGRAM_KEY
from app.schemas.phone import RequiredPhone
from app.services import field_links, field_updates
from app.services.person_names import is_person_name
from app.services.ultraflex_progress import PROGRESS_KEY

router = APIRouter(
    prefix="/dealer-os/field-desk",
    tags=["field-desk"],
    dependencies=[Depends(prospects.require_pipeline_enabled)],
)
Db = Annotated[AsyncSession, Depends(get_db)]
EZ_TERM = "small_business_ez_term"
Program = Literal["small_business_fast_working_capital", "small_business_ez_term"]


class StartVisit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID
    prospect_id: UUID | None = None
    contact_id: UUID | None = None
    city: str | None = Field(default=None, max_length=120)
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


@router.get("/contacts")
async def contacts(
    user: CurrentUser,
    db: Db,
    response: Response,
    q: str = Query("", max_length=160),
    offset: int = Query(0, ge=0),
):
    response.headers["Cache-Control"] = "private, no-store"
    return await field_contacts.directory(db, user, q=q, offset=offset)


@router.post("/contacts")
async def create_contact(
    payload: field_contacts.NewContact, user: CurrentUser, db: Db, response: Response
):
    response.headers["Cache-Control"] = "private, no-store"
    saved = await field_contacts.save(db, user, payload)
    await db.commit()
    return saved


@router.get("/contacts/{contact_id}")
async def contact(contact_id: UUID, user: CurrentUser, db: Db, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return await field_contacts.directory(db, user, contact_id=contact_id)


async def read_visit(db, row, prospect, *, prefetched=None):
    if prefetched:
        company, contact, intake, delivery = prefetched
    else:
        company = await db.get(DealerRepCompany, prospect.company_id)
        contact = await db.get(DealerRepContact, prospect.primary_contact_id)
        intake = await db.get(PublicUnderwritingIntake, row.intake_id) if row.intake_id else None
        delivery = (
            (await field_updates.deliveries(db, [intake.id])).get(intake.id) if intake else None
        )
    unavailable = intake and (intake.archived_at or intake.delete_requested_at)
    state = intake.intake_state or {} if intake and not unavailable else {}
    label, submitted = field_updates.milestone(intake, delivery)
    progress = state.get(PROGRESS_KEY) or {}
    # Project only saved milestones; no identity, banking data, documents or credentials.
    return {
        "id": str(row.id),
        "prospect_id": str(row.prospect_id),
        "contact_id": str(contact.id),
        "city": company.city,
        "milestone": label,
        "submitted_at": submitted,
        "room_text": (state.get("field_desk_handoff") or {}).get("room_text"),
        "business_name": company.name,
        "contact_name": contact.full_name,
        "program_key": row.program_key,
        "amount": float(row.amount),
        "goal": row.goal,
        "locale": row.locale,
        "created_at": row.created_at,
        "linked": bool(intake and not unavailable),
        "status": "archived" if unavailable else "linked" if intake else "awaiting_applicant",
        "progress": {
            key: progress[key] for key in ("stage", "saved_steps", "next_step") if key in progress
        },
        "application_url": field_links.application_url(row, get_settings().resource_marketing_url),
        "prospect_url": f"/marketing/prospects/{row.prospect_id}",
        "follow_up_at": prospect.next_follow_up_at,
    }


@router.post("/applications")
async def start_visit(payload: StartVisit, user: CurrentUser, db: Db, response: Response):
    prospects.require_prospect_actor(user)
    response.headers["Cache-Control"] = "private, no-store"
    if payload.program_key == ULTRAFLEX_PROGRAM_KEY and not get_settings().ultraflex_staged_enabled:
        raise HTTPException(
            503, "UltraFlex is temporarily unavailable. Retry when service returns."
        )
    if payload.program_key == ULTRAFLEX_PROGRAM_KEY and not 50000 <= payload.amount <= 250000:
        raise HTTPException(422, "UltraFlex requests are $50,000–$250,000.")
    # Serialize retries from the same actor before prospect creation. No external actions.
    await db.scalar(select(User.id).where(User.id == user.id).with_for_update())
    snapshot = payload.model_dump(mode="json", exclude={"request_id"}, exclude_unset=False)
    for optional in ("contact_id", "city"):
        if not snapshot.get(optional):
            snapshot.pop(optional, None)
    existing = await db.scalar(
        select(FieldDeskHandoff).where(
            FieldDeskHandoff.actor_id == user.id, FieldDeskHandoff.request_id == payload.request_id
        )
    )
    if existing:
        if existing.request_snapshot != snapshot:
            raise HTTPException(
                409, "This request was already saved with different details. Open the saved visit."
            )
        prospect = await prospects.load_visible_prospect(db, user, existing.prospect_id)
        response.headers["Cache-Control"] = "private, no-store"
        return await read_visit(db, existing, prospect)
    prospect = None
    if payload.contact_id:
        person = await prospects.load_visible_contact(db, user, payload.contact_id)
        if person.archived_at or person.owner_user_id != user.id:
            raise HTTPException(404, "Contact unavailable.")
        if person.full_name != payload.contact_name:
            raise HTTPException(409, "Contact changed. Reopen Contacts.")
        # The canonical prospect is unique per contact, business and vertical, even after conversion.
        if not payload.prospect_id:
            p = DealerProspect
            prospect = await db.scalar(
                select(p)
                .where(
                    p.primary_contact_id == payload.contact_id,
                    p.dealer_name_normalized
                    == prospects.normalize_dealer_name(payload.business_name),
                    p.lead_type == "main_street",
                )
                .with_for_update()
            )
    if payload.prospect_id:
        prospect = await prospects.load_visible_prospect(
            db, user, payload.prospect_id, for_update=True
        )
    if prospect:
        if (
            prospect.owner_user_id != user.id
            or (payload.contact_id and prospect.primary_contact_id != payload.contact_id)
            or prospect.lead_type != "main_street"
            or (prospect.converted_at and not payload.contact_id)
            or not await field_links.same_opportunity(db, prospect, user.id)
            or prospect.email_normalized != str(payload.email).casefold()
            or prospect.phone_normalized != prospects.normalize_phone(payload.phone)
        ):
            raise HTTPException(
                409, "Open the existing prospect and review its contact or application first."
            )
    else:
        prospect = await prospects.create_prospect(
            db,
            user,
            contact_name=payload.contact_name,
            dealer_name=payload.business_name,
            email=str(payload.email),
            phone=payload.phone,
            source="field_visit",
            owner_user_id=user.id,
            lead_type="main_street",
            funding_intent=payload.goal,
            contact_id=payload.contact_id,
        )
        if payload.city:
            company = await db.get(DealerRepCompany, prospect.company_id)
            if company.owner_user_id == user.id and not company.city:
                company.city = payload.city
    existing = await db.scalar(
        select(FieldDeskHandoff).where(
            FieldDeskHandoff.prospect_id == prospect.id,
            FieldDeskHandoff.program_key == payload.program_key,
            FieldDeskHandoff.intake_id.is_(None),
        )
    )
    if existing:
        return await read_visit(db, existing, prospect)
    row = FieldDeskHandoff(
        actor_id=user.id,
        request_id=payload.request_id,
        prospect_id=prospect.id,
        program_key=payload.program_key,
        amount=payload.amount,
        goal=payload.goal,
        locale=payload.locale,
        campaign=payload.campaign,
        referral=payload.referral,
        request_snapshot=snapshot,
    )
    db.add(row)
    await db.flush()
    await prospects.add_activity(
        db,
        prospect,
        user,
        "field_application_prepared",
        metadata={
            "handoff_id": str(row.id),
            "program_key": row.program_key,
            "permission_to_record": True,
            "outreach_consent": False,
        },
    )
    await db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return await read_visit(db, row, prospect)


@router.get("/applications")
async def list_visits(
    user: CurrentUser,
    db: Db,
    response: Response,
    contact_id: UUID | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    offset: int = Query(0, ge=0),
    q: str = Query("", max_length=160),
):
    prospects.require_prospect_actor(user)
    h, p, c, b, i = (
        FieldDeskHandoff,
        DealerProspect,
        DealerRepContact,
        DealerRepCompany,
        PublicUnderwritingIntake,
    )
    stmt = (
        select(h, p, b, c, i)
        .join(p, h.prospect_id == p.id)
        .join(c, p.primary_contact_id == c.id)
        .join(b, p.company_id == b.id)
        .outerjoin(i, h.intake_id == i.id)
        .where(
            prospects.prospect_access_filter(user), p.archived_at.is_(None), c.archived_at.is_(None)
        )
    )
    if contact_id:
        stmt = stmt.where(c.id == contact_id)
    if q.strip():
        stmt = stmt.where(or_(b.name.ilike(f"%{q.strip()}%"), c.full_name.ilike(f"%{q.strip()}%")))
    if start or end:
        if (
            not start
            or not end
            or not start.tzinfo
            or not end.tzinfo
            or not 0 < (end - start).total_seconds() <= 90000
        ):
            raise HTTPException(422, "Choose one calendar day with a time zone.")
        d = UltraFlexDraft
        stmt = stmt.outerjoin(d, d.intake_id == i.id).where(
            i.archived_at.is_(None),
            i.delete_requested_at.is_(None),
            h.actor_id == user.id,
            or_(
                and_(h.program_key == EZ_TERM, i.created_at >= start, i.created_at < end),
                and_(d.submitted_at >= start, d.submitted_at < end),
            ),
        )
    rows = (
        await db.execute(stmt.order_by(h.updated_at.desc(), h.id).offset(offset).limit(101))
    ).all()
    latest = await field_updates.deliveries(
        db, [row[0].intake_id for row in rows if row[0].intake_id]
    )
    response.headers["Cache-Control"] = "private, no-store"
    return {
        "items": [
            await read_visit(
                db,
                visit,
                prospect,
                prefetched=(company, person, intake, latest.get(visit.intake_id)),
            )
            for visit, prospect, company, person, intake in rows[:100]
        ],
        **({"more": True} if len(rows) > 100 else {}),
    }


@router.get("/applications/{handoff_id}")
async def get_visit(handoff_id: UUID, user: CurrentUser, db: Db, response: Response):
    prospects.require_prospect_actor(user)
    row = await db.get(FieldDeskHandoff, handoff_id)
    if row is None:
        raise HTTPException(404, "Visit not found")
    prospect = await prospects.load_visible_prospect(db, user, row.prospect_id)
    response.headers["Cache-Control"] = "private, no-store"
    return await read_visit(db, row, prospect)


@router.get("/applications/{handoff_id}/delivery")
async def delivery_options(handoff_id: UUID, user: CurrentUser, db: Db, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return await field_links.options(db, *await field_links.load(db, user, handoff_id))


@router.post("/applications/{handoff_id}/delivery")
async def deliver_link(
    handoff_id: UUID,
    payload: field_links.LinkRequest,
    user: CurrentUser,
    db: Db,
    response: Response,
):
    response.headers["Cache-Control"] = "private, no-store"
    return await field_links.deliver(
        db, user, handoff_id, payload, get_settings().resource_marketing_url
    )


@router.post("/applications/{handoff_id}/room-text")
async def room_text(handoff_id: UUID, user: CurrentUser, db: Db, response: Response):
    from app.services.field_room import send

    response.headers["Cache-Control"] = "private, no-store"
    return await send(db, user, handoff_id)


async def link_verified_visit(db, handoff_id, intake, *, email, phone, program_key):
    """Called only after applicant verification. The reference never grants access."""
    if not handoff_id:
        return False
    row = await db.scalar(
        select(FieldDeskHandoff).where(FieldDeskHandoff.id == handoff_id).with_for_update()
    )
    if not row or row.program_key != program_key or (row.intake_id and row.intake_id != intake.id):
        return False
    prospect = await db.scalar(
        select(DealerProspect).where(DealerProspect.id == row.prospect_id).with_for_update()
    )
    if (
        not prospect
        or prospect.archived_at
        or prospect.converted_application_id
        or not await field_links.same_opportunity(db, prospect, row.actor_id)
        or prospect.email_normalized != str(email).casefold()
        or prospect.phone_normalized != prospects.normalize_phone(phone)
    ):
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
        intake.intake_state = {
            **state,
            "field_desk_handoff": {
                "id": str(row.id),
                "prospect_id": str(prospect.id),
                "rep_user_id": str(row.actor_id),
                "rep_name": actor.name,
                "campaign": row.campaign,
                "referral": row.referral,
                "program_key": row.program_key,
            },
        }
        if not prospect.converted_intake_id:
            await prospects.complete_target_conversion(
                db,
                actor,
                prospect,
                target="dealer_ai_intake",
                destination_id=intake.id,
                event_kind="field_applicant_verified",
            )
        else:
            await prospects.add_activity(
                db, prospect, actor, "field_repeat_verified", metadata={"handoff_id": str(row.id)}
            )
    return True
