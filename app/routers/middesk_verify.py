"""Staff-only production Verify for a configured set of application profiles."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.enums import Role
from app.schemas.middesk_ucc_tracking import UccTrackingRead, UccTrackingWrite
from app.schemas.middesk_verify import VerifyAccessRequest, VerifyRead, VerifyRequest, VerifyRunRead
from app.schemas.middesk_verify_research import VerifyOrdersRequest, VerifyUccRequest
from app.services import application_profiles as profiles
from app.services import middesk_ucc_tracking
from app.services import middesk_verify as service

router = APIRouter(prefix="/application-profiles", tags=["middesk-verify"])
Db = Annotated[AsyncSession, Depends(get_db)]


def _staff(user) -> None:
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(403, "Underwriting role required.")


async def _scoped(db: AsyncSession, profile_id: UUID, user):
    _staff(user)
    profile = await profiles.load_profile(db, profile_id, user)
    if block := await service.access_block(db, profile, admin=user.role == Role.SUPER_ADMIN, lock=True):
        if block.block_reason == "pilot_file_required":
            raise HTTPException(404, "Live Middesk verification is unavailable for this file.")
        raise HTTPException(503, "Live Middesk verification is unavailable.")
    return profile


@router.get("/{profile_id}/middesk/production", response_model=VerifyRead)
async def read_verify(profile_id: UUID, user: CurrentUser, db: Db, response: Response):
    _staff(user)
    response.headers["Cache-Control"] = "private, no-store"
    profile = await profiles.load_profile(db, profile_id, user)
    admin = user.role == Role.SUPER_ADMIN
    if block := await service.access_block(db, profile, admin=admin):
        return block
    return await service.read(db, profile, can_save_name=admin)


@router.post("/{profile_id}/middesk/production/access", response_model=VerifyRead)
async def enable_verify(
    profile_id: UUID, payload: VerifyAccessRequest, user: CurrentUser, db: Db, response: Response,
):
    response.headers["Cache-Control"] = "private, no-store"
    if user.role != Role.SUPER_ADMIN:
        raise HTTPException(403, "Only a Super Admin can enable live verification.")
    if not payload.confirmed:
        raise HTTPException(422, "Confirm enabling live verification on this file.")
    profile = await profiles.load_profile(db, profile_id, user)
    return await service.enable_access(db, profile, user.id, payload.intake_id)


@router.post("/{profile_id}/middesk/production/runs", response_model=VerifyRunRead)
async def start_verify(profile_id: UUID, payload: VerifyRequest, user: CurrentUser, db: Db):
    profile = await _scoped(db, profile_id, user)
    return await service.start(db, profile, user.id, payload, can_save_name=user.role == Role.SUPER_ADMIN)


@router.post("/{profile_id}/middesk/production/runs/{run_id}/refresh", response_model=VerifyRunRead)
async def refresh_verify(profile_id: UUID, run_id: UUID, user: CurrentUser, db: Db, response: Response):
    await _scoped(db, profile_id, user)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.refresh(db, profile_id, run_id)


@router.post("/{profile_id}/middesk/production/runs/{run_id}/orders", response_model=VerifyRunRead)
async def start_orders(
    profile_id: UUID, run_id: UUID, payload: VerifyOrdersRequest, user: CurrentUser, db: Db, response: Response,
):
    await _scoped(db, profile_id, user)
    response.headers["Cache-Control"] = "private, no-store"
    return await service.start_orders(db, profile_id, run_id, user.id, payload)


@router.post("/{profile_id}/middesk/production/runs/{run_id}/ucc", response_model=VerifyRunRead)
async def start_ucc(
    profile_id: UUID, run_id: UUID, payload: VerifyUccRequest, user: CurrentUser, db: Db, response: Response,
):
    await _scoped(db, profile_id, user)
    response.headers["Cache-Control"] = "private, no-store"
    # Keep older dashboards on exactly the same billing guard.
    selection = VerifyOrdersRequest(products=["ucc_liens"], confirmed=payload.confirmed)
    return await service.start_orders(db, profile_id, run_id, user.id, selection)


@router.get(
    "/{profile_id}/middesk/production/runs/{run_id}/report.pdf",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}},
)
async def download_verify_report(profile_id: UUID, run_id: UUID, user: CurrentUser, db: Db):
    await _scoped(db, profile_id, user)
    pdf = await service.report(db, profile_id, run_id)
    return Response(
        pdf,
        media_type="application/pdf",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": 'attachment; filename="middesk-verification.pdf"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/{profile_id}/middesk/production/ucc-tracking", response_model=UccTrackingRead)
async def read_ucc_tracking(profile_id: UUID, user: CurrentUser, db: Db, response: Response):
    _staff(user)
    response.headers["Cache-Control"] = "private, no-store"
    return await middesk_ucc_tracking.read(db, profile_id, user)


@router.put("/{profile_id}/middesk/production/ucc-tracking/{filing_key}", response_model=UccTrackingRead)
async def save_ucc_tracking(
    profile_id: UUID, filing_key: str, payload: UccTrackingWrite, user: CurrentUser, db: Db, response: Response,
):
    _staff(user)
    response.headers["Cache-Control"] = "private, no-store"
    result = await middesk_ucc_tracking.save(db, profile_id, user, filing_key, payload)
    await db.commit()
    return result
