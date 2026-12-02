"""Staff controls and audit history for a single funded loan."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.schemas.loan_collection import (
    CollectionNotificationRetry,
    CollectionPolicyWrite,
    LateFeeWaiver,
)
from app.services import loan_collection

router = APIRouter(prefix="/servicing/loans", tags=["loan collections"])
Database = Annotated[AsyncSession, Depends(get_db)]


@router.get("/{loan_id}/collection-policy")
async def get_policy(loan_id: UUID, user: CurrentUser, db: Database):
    return await loan_collection.read_policy(db, loan_id, user)


@router.put("/{loan_id}/collection-policy")
async def put_policy(loan_id: UUID, payload: CollectionPolicyWrite, user: CurrentUser, db: Database):
    return await loan_collection.save_policy(db, loan_id, user, payload)


@router.get("/{loan_id}/collection-activity")
async def get_activity(loan_id: UUID, user: CurrentUser, db: Database,
                       limit: Annotated[int, Query(ge=1, le=200)] = 100,
                       fee_offset: Annotated[int, Query(ge=0)] = 0,
                       notification_offset: Annotated[int, Query(ge=0)] = 0):
    return await loan_collection.activity(db, loan_id, user, limit=limit,
                                          fee_offset=fee_offset, notification_offset=notification_offset)


@router.post("/{loan_id}/late-fees/{fee_id}/waive")
async def post_waiver(loan_id: UUID, fee_id: UUID, payload: LateFeeWaiver,
                      user: CurrentUser, db: Database):
    return await loan_collection.waive_fee(db, loan_id, fee_id, payload.reason, user)


@router.post("/{loan_id}/collection-notifications/{notice_id}/retry")
async def retry_notification(loan_id: UUID, notice_id: UUID, payload: CollectionNotificationRetry,
    request: Request, user: CurrentUser, db: Database):
    return await loan_collection.retry_notification(db, loan_id, notice_id, payload, user, request)


@router.get("/{loan_id}/collection-notifications/deliveries/{idempotency_key}")
async def get_notification_delivery(loan_id: UUID, idempotency_key: UUID, user: CurrentUser, db: Database):
    return await loan_collection.delivery_status(db, loan_id, idempotency_key, user)
