"""Read-only bank connection monitor restricted to active Super Admins."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.dealer_os.services.plaid_client import PlaidUnavailable
from app.deps import CurrentUser
from app.enums import Role
from app.services.connection_activity import Activity, InvalidCursor, read_activity

router = APIRouter(prefix="/admin/connection-activity", tags=["connection-activity"])


@router.get("")
async def connection_activity(
    response: Response, user: CurrentUser, db: Annotated[AsyncSession, Depends(get_db)],
    before: UUID | None = None, item_id: UUID | None = None,
) -> Activity:
    if user.role != Role.SUPER_ADMIN or user.account_status != "active" or user.deleted_at is not None:
        raise HTTPException(403, "Super Admin access required")
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await read_activity(db, before=before, item_id=item_id)
    except InvalidCursor as exc:
        raise HTTPException(400, "Refresh connection history and try again.") from exc
    except PlaidUnavailable as exc:
        raise HTTPException(503, "Bank monitoring is unavailable.") from exc
