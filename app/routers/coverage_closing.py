"""Staff closing controls, scoped to the same application access as underwriting."""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.routers.application_terms import _require_terms_actor
from app.services import application_profiles as profiles
from app.services import coverage_closing

router = APIRouter(prefix="/application-profiles", tags=["coverage-closing"])
Kind = Literal["application_term_sheet", "production_term_sheet"]
Db = Annotated[AsyncSession, Depends(get_db)]


class ClosingRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Kind
    term_sheet_id: UUID
    expected_revision: int = Field(ge=0)


class ScheduleClosing(ClosingRef):
    closing_date: date
    first_payment_date: date


class RecordClosing(ClosingRef):
    confirm_funding: Literal[True]
    reference: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)
    ]
    creditor_name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]
        | None
    ) = None


class ClosingRead(BaseModel):
    status: Literal[
        "awaiting_decision", "accepted", "declined", "scheduled", "closed", "superseded"
    ]
    kind: Kind
    profile_id: UUID
    term_sheet_id: UUID
    term_sheet_version: int
    revision: int
    loan_principal: str | None
    payoffs: list[dict]
    closing_date: date | None
    first_payment_date: date | None
    contracted_first_payment_date: date | None
    creditor_name: str | None
    closed_at: datetime | None
    servicing_loan_id: UUID | None
    debt_id: UUID | None = None
    blockers: list[str]
    funding_blockers: list[str]
    as_of: date
    accepted_on: date | None


@router.get("/{profile_id}/coverage-closing", response_model=ClosingRead)
async def read_closing(
    profile_id: UUID,
    kind: Kind,
    term_sheet_id: UUID,
    user: CurrentUser,
    db: Db,
):
    _require_terms_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    _, _, state = await coverage_closing.context(db, profile, kind, term_sheet_id)
    return state


@router.put("/{profile_id}/coverage-closing/schedule", response_model=ClosingRead)
async def schedule_closing(
    profile_id: UUID,
    payload: ScheduleClosing,
    user: CurrentUser,
    db: Db,
):
    _require_terms_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    result = ClosingRead.model_validate(await coverage_closing.schedule(db, profile, user, payload))
    await db.commit()
    return result


@router.post("/{profile_id}/coverage-closing/close", response_model=ClosingRead)
async def record_closing(profile_id: UUID, payload: RecordClosing, user: CurrentUser, db: Db):
    _require_terms_actor(user)
    profile = await profiles.load_profile(db, profile_id, user)
    result = ClosingRead.model_validate(await coverage_closing.close(db, profile, user, payload))
    await db.commit()
    return result
