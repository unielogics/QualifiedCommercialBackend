from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.schemas.financial_debt_actions import FinancialDebtAction, FinancialDebtDocumentImport
from app.services import application_profiles as profiles
from app.services.financial_debt_actions import (
    PAYOFF_REVIEW_KEY,
    apply_debt_action,
    reviewed_payoff_transition,
)

router = APIRouter(prefix="/application-profiles/{profile_id}/financial-workspace/debts", tags=["financial-workspace"])


@router.post("/actions")
async def reconcile_debt(profile_id: UUID, payload: FinancialDebtAction, user: CurrentUser,
                         db: AsyncSession = Depends(get_db)) -> dict:  # noqa: B008
    from app.routers.application_profiles import _require_statement_staff
    from app.services import financial_workspace

    _require_statement_staff(user)
    profile = await profiles.load_profile(db, profile_id, user)
    if payload.file_id is not None:
        evidence = await profiles.evidence_state(db, profile)
        if payload.file_id not in {file.id for file in evidence.files}:
            raise HTTPException(404, "Document not found on this file")
    snapshot = await financial_workspace.load_workspace(db, profile, kind="debt_schedule", family_id=payload.family_id, actor=user)
    body = apply_debt_action(snapshot["body"], payload.model_dump(mode="json", exclude_unset=True),
                             actor_id=str(user.id), actor_name=getattr(user, "name", None))
    if payload.op == "mark_paid_off" and body == snapshot["body"]:
        # Replaying a successful request must not create another revision or audit event.
        return snapshot
    row = next(row for row in body["debts"] if str(row["id"]) == str(payload.row_id))
    review = None
    if payload.op == "select_payoff" or payload.op == "unlink_document" and row.get("payoff_amount") is None:
        review = {"kind": "legacy_document" if row.get("payoff_amount") is not None else "cleared",
            "amount": row.get("payoff_amount"), "quoted_on": row.get("payoff_date"), "good_through": None,
            "source_file_id": str(payload.file_id) if row.get("payoff_amount") is not None else None,
            "reviewed_at": datetime.now(UTC).isoformat(), "reviewed_by": user.name, "reviewed_by_user_id": str(user.id)}
        row["evidence"] = {**(row.get("evidence") or {}), PAYOFF_REVIEW_KEY: review}
    with reviewed_payoff_transition(db, profile.id, payload.row_id, review):
        result = await financial_workspace.save_draft(db, profile, kind="debt_schedule", family_id=UUID(snapshot["family_id"]),
                                                     body=body, expected_revision=payload.expected_revision, actor=user)
    await profiles.log_profile_action(db, profile, user, f"financial_debt.{payload.op}", "Updated a financial obligation draft",
                                     target_type="financial_debt", target_id=payload.row_id)
    await db.commit()
    return result


@router.post("/{row_id}/document-imports")
async def read_loan_document_terms(profile_id: UUID, row_id: UUID, payload: FinancialDebtDocumentImport,
                                  user: CurrentUser, db: AsyncSession = Depends(get_db)) -> dict:  # noqa: B008
    from app.routers.application_profiles import _require_statement_staff
    from app.services.financial_debt_document_imports import propose_document_import

    _require_statement_staff(user)
    profile = await profiles.load_profile(db, profile_id, user)
    result = await propose_document_import(db, profile, row_id=row_id, actor=user, **payload.model_dump())
    await db.commit()
    return result
