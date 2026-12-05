"""Explicit authorization evidence; no invitation or delivery side effects."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.enums import Role
from app.schemas.partner_client_authority import (
    AuthorityClientAccess,
    AuthorityClientDecision,
    AuthorityEvidenceWrite,
    AuthorityRevoke,
)
from app.services import application_profiles as profiles
from app.services import partner_client_authority as authority
from app.services.dealer_partner_access import REFERRAL_INTAKE_ROLES

router = APIRouter(tags=["partner-client-authority"])
Db = Annotated[AsyncSession, Depends(get_db)]


class RoomReissue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: UUID
    ttl_days: int = Field(default=30, ge=1, le=365)


async def _profile(db, profile_id, actor):
    if actor.role not in REFERRAL_INTAKE_ROLES | {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(403, "Referral partner or underwriting role required")
    return await profiles.load_profile(db, profile_id, actor, partner_scope=None)


@router.get("/application-profiles/{profile_id}/partner-authority")
async def get_authority(profile_id: UUID, user: CurrentUser, db: Db):
    profile = await _profile(db, profile_id, user)
    return await authority.state(db, profile, user)


@router.post("/application-profiles/{profile_id}/partner-authority", status_code=201)
async def record_authority(profile_id: UUID, payload: AuthorityEvidenceWrite, request: Request, user: CurrentUser, db: Db):
    profile = await _profile(db, profile_id, user)
    result = await authority.record_evidence(db, profile, payload, user, request)
    await profiles.log_profile_action(db, profile, user, "partner.authority_recorded",
        "Recorded client authorization evidence; this is a partner declaration, not a client acknowledgement")
    await db.commit()
    return result


@router.post("/application-profiles/{profile_id}/partner-authority/{authority_id}/revoke")
async def revoke_authority(profile_id: UUID, authority_id: UUID, payload: AuthorityRevoke, user: CurrentUser, db: Db):
    profile = await _profile(db, profile_id, user)
    result = await authority.revoke(db, profile, authority_id, payload.reason, actor=user)
    await profiles.log_profile_action(db, profile, user, "partner.authority_revoked", "Revoked client authorization")
    await db.commit()
    return result


@router.get("/application-profiles/{profile_id}/room/access")
async def room_access(profile_id: UUID, user: CurrentUser, db: Db):
    from app.services import partner_room

    return await partner_room.access(db, await _profile(db, profile_id, user))


@router.post("/application-profiles/{profile_id}/room/reissue")
async def reissue_room(profile_id: UUID, payload: RoomReissue, user: CurrentUser, db: Db):
    from app.services import partner_room

    profile = await _profile(db, profile_id, user)
    result = await partner_room.reissue(db, profile, actor=user, **payload.model_dump())
    await profiles.log_profile_action(db, profile, user, "room.reissued", "Explicitly reissued the client room without sending; previous credentials revoked")
    await db.commit()
    return result


@router.post("/application-rooms/{token}/partner-authority/status")
async def client_authority_status(token: str, payload: AuthorityClientAccess, request: Request, db: Db):
    from app.routers.application_profiles import _public_application_room

    _, profile = await _public_application_room(db, token, payload.passcode, request, allow_dealer=True)
    return await authority.state(db, profile, public=True)


@router.post("/application-rooms/{token}/partner-authority")
async def client_authority_decision(token: str, payload: AuthorityClientDecision, request: Request, db: Db):
    from app.routers.application_profiles import _public_application_room

    _, profile = await _public_application_room(db, token, payload.passcode, request, allow_dealer=True)
    result = await authority.client_decision(db, profile, payload, request)
    await profiles.log_profile_action(db, profile, None, "partner.authority_client_decision",
        "Client room holder acknowledged or revoked the partner authorization request")
    await db.commit()
    return result
