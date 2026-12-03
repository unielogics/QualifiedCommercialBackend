"""Staff-owned illustration versions; client delivery uses selected Bucket shares."""

from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.enums import Role
from app.schemas.coverage_plan_package import (
    CoveragePlanPackageDetail,
    CoveragePlanPackageGenerate,
    CoveragePlanPackageList,
    CoveragePlanPackageRead,
    CoveragePlanPackageShare,
    CoveragePlanPackageShareRead,
)
from app.services import application_profiles, coverage_plan_packages

router = APIRouter(prefix="/application-profiles/{profile_id}/coverage-plan/packages", tags=["coverage-plan-packages"])
Db = Annotated[AsyncSession, Depends(get_db)]


async def _profile(db, profile_id, user):
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(403, "Underwriting role required")
    return await application_profiles.load_profile(db, profile_id, user)


@router.get("", response_model=CoveragePlanPackageList)
async def list_packages(profile_id: UUID, user: CurrentUser, db: Db):
    return await coverage_plan_packages.list_packages(db, await _profile(db, profile_id, user))


@router.post("", response_model=CoveragePlanPackageRead, status_code=201)
async def generate(profile_id: UUID, payload: CoveragePlanPackageGenerate, user: CurrentUser, db: Db):
    return await coverage_plan_packages.generate(db, await _profile(db, profile_id, user), user, payload)


@router.get("/{package_id}", response_model=CoveragePlanPackageDetail)
async def detail(profile_id: UUID, package_id: UUID, user: CurrentUser, db: Db):
    return await coverage_plan_packages.detail(db, await _profile(db, profile_id, user), package_id)


@router.get("/{package_id}/pdf")
async def pdf(profile_id: UUID, package_id: UUID, user: CurrentUser, db: Db, download: bool = True):
    file_name, raw = await coverage_plan_packages.pdf(db, await _profile(db, profile_id, user), package_id)
    disposition = "attachment" if download else "inline"
    return Response(raw, media_type="application/pdf", headers={"Cache-Control": "no-store",
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(file_name, safe='')}"})


@router.post("/{package_id}/share", response_model=CoveragePlanPackageShareRead)
async def share(profile_id: UUID, package_id: UUID, payload: CoveragePlanPackageShare, user: CurrentUser, db: Db):
    return await coverage_plan_packages.share(db, await _profile(db, profile_id, user), user, package_id, payload)
