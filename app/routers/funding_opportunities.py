"""Persisted advisory funding signals, restricted to the underwriting desk."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.enums import Role
from app.schemas.funding_opportunity import FundingOpportunityDetail, FundingOpportunityReview
from app.services import application_profiles, funding_opportunities

router = APIRouter(prefix="/operator-files/funding-opportunities", tags=["funding-opportunities"])
Db = Annotated[AsyncSession, Depends(get_db)]


async def _profile(db, profile_id, user):
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Underwriting role required")
    return await application_profiles.load_profile(db, profile_id, user)


@router.get("/{profile_id}", response_model=FundingOpportunityDetail)
async def detail(profile_id: UUID, user: CurrentUser, db: Db):
    profile = await _profile(db, profile_id, user)
    return await funding_opportunities.detail(db, profile.id)


@router.post("/{profile_id}/refresh", response_model=FundingOpportunityDetail, status_code=status.HTTP_202_ACCEPTED)
async def refresh(profile_id: UUID, user: CurrentUser, db: Db):
    profile = await _profile(db, profile_id, user)
    await funding_opportunities.mark_dirty(db, profile.id, reason="staff_refresh")
    return await funding_opportunities.detail(db, profile.id)


@router.post("/{profile_id}/review", response_model=FundingOpportunityDetail)
async def review(profile_id: UUID, payload: FundingOpportunityReview, user: CurrentUser, db: Db):
    profile = await _profile(db, profile_id, user)
    await funding_opportunities.review(db, profile.id, user.id, expected_revision=payload.expected_revision)
    return await funding_opportunities.detail(db, profile.id)
