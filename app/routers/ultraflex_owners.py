"""Owner-only identity authorization for a staged UltraFlex case."""

# ruff: noqa: B008

import re
from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import Field, SecretStr, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.routers.ultraflex_sessions import PrivateDraftRoute
from app.schemas.quidity_submission import Address, Owner, StrictModel
from app.services import ultraflex_owner_authorizations as authorizations
from app.services import ultraflex_sessions as sessions

router = APIRouter(prefix="/draft", tags=["ultraflex-owner"], route_class=PrivateDraftRoute)


class Invitation(StrictModel):
    token: SecretStr = Field(min_length=43, max_length=43)

    @field_validator("token")
    @classmethod
    def opaque(cls, value):
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", value.get_secret_value()):
            raise ValueError("That invitation is unavailable.")
        return value


class Authorization(Invitation):
    date_of_birth: date
    ssn: SecretStr = Field(min_length=9, max_length=11)
    home_address: Address
    consent: Literal[True]

    @field_validator("date_of_birth")
    @classmethod
    def adult(cls, value):
        return Owner.adult(value)

    @field_validator("ssn")
    @classmethod
    def ssn_digits(cls, value):
        return Owner.ssn_digits(value)


@router.post("/owners/{owner_id}/invite")
async def invite(owner_id: UUID, request: Request, db: AsyncSession = Depends(get_db)):
    draft = await sessions.authorize(db, request, lock=True)
    return {"status": await authorizations.invite(db, request, draft, owner_id)}


@router.get("/owners/authorizations")
async def statuses(request: Request, db: AsyncSession = Depends(get_db)):
    draft = await sessions.authorize(db, request)
    sessions.require_banking_access(draft)
    return {"owners": await authorizations.statuses(db, draft)}


@router.post("/owner/invitation")
async def open_invitation(payload: Invitation, db: AsyncSession = Depends(get_db)):
    return await authorizations.invitation(db, payload.token.get_secret_value())


@router.post("/owner/authorization")
async def authorize_owner(payload: Authorization, db: AsyncSession = Depends(get_db)):
    await authorizations.authorize_identity(db, payload)
    return {"authorized": True}
