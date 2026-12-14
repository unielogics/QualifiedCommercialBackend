"""Staff-only financing planning. Actual delivery and funding stay on their existing routes."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.routers.application_terms import _require_terms_actor
from app.schemas.financing_plan import (
    FinancingDecisionsWrite,
    FinancingLoanHistory,
    FinancingPlanWrite,
    FinancingRecord,
)
from app.services import application_profiles, financing_plan

router = APIRouter(
    prefix="/application-profiles/{profile_id}/financing-plan", tags=["financing-plan"]
)
Db = Annotated[AsyncSession, Depends(get_db)]


async def _profile(profile_id: UUID, user: CurrentUser, db: Db):
    _require_terms_actor(user)
    return await application_profiles.load_profile(db, profile_id, user)


@router.get("", response_model=FinancingRecord)
async def read_plan(profile_id: UUID, user: CurrentUser, db: Db):
    return await financing_plan.read(db, await _profile(profile_id, user, db), user)


@router.get("/loans/{loan_id}/history", response_model=FinancingLoanHistory)
async def loan_history(profile_id: UUID, loan_id: UUID, user: CurrentUser, db: Db):
    profile = await _profile(profile_id, user, db)
    return await financing_plan.history(db, profile.id, loan_id)


@router.put("", response_model=FinancingRecord)
async def save_plan(profile_id: UUID, payload: FinancingPlanWrite, user: CurrentUser, db: Db):
    result = await financing_plan.save(db, await _profile(profile_id, user, db), user, payload)
    await db.commit()
    return result


@router.post("/decisions", response_model=FinancingRecord)
async def track_decisions(
    profile_id: UUID, payload: FinancingDecisionsWrite, user: CurrentUser, db: Db
):
    result = await financing_plan.track(db, await _profile(profile_id, user, db), user, payload)
    await db.commit()
    return result
