from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.routers.debt_balance_edit import _profile
from app.schemas.debt_payoff_edit import DebtPayoffRead, DebtPayoffSaved, DebtPayoffWrite
from app.services import debt_payoff_edit

router = APIRouter(prefix="/application-profiles/{profile_id}/debt-schedule/rows/{row_id}/payoff", tags=["debt-schedule"])
Db = Annotated[AsyncSession, Depends(get_db)]


@router.get("", response_model=DebtPayoffRead)
async def read(profile_id: UUID, row_id: UUID, user: CurrentUser, db: Db):
    return await debt_payoff_edit.read(db, await _profile(db, profile_id, user), row_id)


@router.patch("", response_model=DebtPayoffSaved)
async def save(profile_id: UUID, row_id: UUID, payload: DebtPayoffWrite, user: CurrentUser, db: Db):
    return await debt_payoff_edit.save(db, await _profile(db, profile_id, user), row_id, payload, user)
