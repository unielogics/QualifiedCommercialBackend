"""Funded economics, prospective fee projections and explicit noncash adjustments."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.schemas.deal_budget import DealCostRow
from app.services import servicing_economics

router = APIRouter(prefix="/servicing/loans", tags=["loan economics"])
Db = Annotated[AsyncSession, Depends(get_db)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]


class LoanFeePolicyWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=0)
    effective_from: date
    rows: list[DealCostRow] = Field(max_length=100)
    reason: Reason


class ClientCreditWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    installment_id: UUID
    amount_cents: int = Field(strict=True, gt=0, le=9_223_372_036_854_775_807)
    reason: Reason
    idempotency_key: UUID


class LoanSaleDraftWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    investor_payment_frequency: Literal["monthly", "quarterly", "at_maturity"] | None = None


@router.get("/{loan_id}/economics")
async def get_loan_economics(loan_id: UUID, user: CurrentUser, db: Db, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return await servicing_economics.read_economics(db, loan_id, user)


@router.put("/{loan_id}/economics")
async def put_loan_economics(loan_id: UUID, payload: LoanFeePolicyWrite, user: CurrentUser, db: Db):
    await servicing_economics.save_fee_policy(db, loan_id, user, payload)
    await db.commit()
    return await servicing_economics.read_economics(db, loan_id, user)


@router.post("/{loan_id}/credits")
async def post_loan_credit(loan_id: UUID, payload: ClientCreditWrite, user: CurrentUser, db: Db):
    await servicing_economics.record_credit(db, loan_id, user, payload)
    await db.commit()
    return await servicing_economics.read_economics(db, loan_id, user)


@router.post("/{loan_id}/marketplace/draft")
async def draft_loan_sale(
    loan_id: UUID, user: CurrentUser, db: Db, payload: LoanSaleDraftWrite | None = None
):
    result = await servicing_economics.marketplace_draft(db, loan_id, user, payload)
    await db.commit()
    return result
