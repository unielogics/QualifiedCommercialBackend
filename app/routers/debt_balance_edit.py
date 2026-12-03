"""Narrow, versioned balance saves for the Coverage Plan debt table."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.enums import Role
from app.schemas.debt_balance_edit import DebtBalanceRead, DebtBalanceSaved, DebtBalanceWrite
from app.services import application_profiles, debt_balance_edit

router = APIRouter(prefix="/application-profiles/{profile_id}/debt-schedule/rows/{row_id}/balance", tags=["debt-schedule"])
Db = Annotated[AsyncSession, Depends(get_db)]


async def _profile(db, profile_id, actor):
    if actor.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(403, "Underwriting role required")
    return await application_profiles.load_profile(db, profile_id, actor)


@router.get("", response_model=DebtBalanceRead)
async def read(profile_id: UUID, row_id: UUID, user: CurrentUser, db: Db):
    return await debt_balance_edit.read(db, await _profile(db, profile_id, user), row_id)


@router.patch("", response_model=DebtBalanceSaved)
async def save(profile_id: UUID, row_id: UUID, payload: DebtBalanceWrite, user: CurrentUser, db: Db):
    return await debt_balance_edit.save(db, await _profile(db, profile_id, user), row_id, payload, user)
