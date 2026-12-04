"""Portfolio and file cockpit for funded coverage plans."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.services import application_profiles
from app.services import servicing_documents as documents
from app.services import servicing_portfolio as portfolio
from app.services import term_ledger_documents as ledger_documents

router = APIRouter(prefix="/servicing/loans", tags=["loan-servicing"])
Db = Annotated[AsyncSession, Depends(get_db)]
PortfolioStatus = Literal[
    "all", "current", "overdue", "paid_in_full", "refinanced", "needs_schedule"
]


class ContractFiling(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bucket_file_id: UUID
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]
    executed_on: date


@router.get("")
async def list_serviced_loans(
    user: CurrentUser,
    db: Db,
    q: Annotated[str, Query(max_length=180)] = "",
    status: PortfolioStatus = "all",
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict:
    return await portfolio.list_loans(db, user, q, status, offset, limit)


@router.get("/{loan_id}")
async def get_serviced_loan(loan_id: UUID, user: CurrentUser, db: Db) -> dict:
    return await portfolio.loan_detail(db, user, loan_id)


@router.get("/{loan_id}/investor-report.pdf")
async def download_investor_report(
    loan_id: UUID, user: CurrentUser, db: Db, from_date: date | None = None, to_date: date | None = None,
) -> Response:
    from app.services import loan_investor_reports
    facility, _ = await portfolio.load_servicing_file(db, loan_id, user)
    return await loan_investor_reports.pdf_response(db, facility, user.id, from_date=from_date, to_date=to_date)


@router.get("/{loan_id}/contracts/{kind}/{document_id}")
async def get_executed_document(
    loan_id: UUID,
    kind: Literal["dealer-document", "dealer-package"],
    document_id: UUID,
    response: Response,
    user: CurrentUser,
    db: Db,
) -> dict:
    _, profile = await portfolio.load_servicing_file(db, loan_id, user)
    result = await documents.dealer_document_url(db, profile, kind, document_id)
    await application_profiles.log_profile_action(
        db,
        profile,
        user,
        "servicing.contract_download",
        "Requested an executed document",
        target_type=kind,
        target_id=document_id,
        metadata={"loan_id": str(loan_id)},
    )
    await db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.get("/{loan_id}/terms-documents/{kind}.pdf")
async def download_servicing_terms_document(
    loan_id: UUID, kind: ledger_documents.DocumentKind, user: CurrentUser, db: Db,
) -> Response:
    loan, profile = await portfolio.load_servicing_file(db, loan_id, user)
    if not loan.term_sheet_id or not loan.term_sheet_version:
        raise HTTPException(404, "This loan has no recorded terms version")
    return await ledger_documents.pdf_response(
        db, profile.id, loan.term_kind, loan.term_sheet_id, kind, expected_version=loan.term_sheet_version,
    )


@router.get("/{loan_id}/contract-files")
async def list_contract_files(
    loan_id: UUID,
    user: CurrentUser,
    db: Db,
    search: Annotated[str, Query(max_length=180)] = "",
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    sort: Literal["newest", "oldest"] = "newest",
) -> dict:
    loan, profile = await portfolio.load_servicing_file(db, loan_id, user)
    return await documents.contract_files(db, loan, profile, search, offset, limit, sort)


@router.post("/{loan_id}/filed-contracts")
async def file_executed_contract(
    loan_id: UUID, payload: ContractFiling, user: CurrentUser, db: Db
) -> dict:
    loan, profile = await portfolio.load_servicing_file(db, loan_id, user, for_update=True)
    result = await documents.file_contract(
        db, loan, profile, user, payload.bucket_file_id, payload.title, payload.executed_on
    )
    await db.commit()
    return result


@router.get("/{loan_id}/filed-contracts/{contract_id}/document")
async def download_filed_contract(
    loan_id: UUID, contract_id: UUID, user: CurrentUser, db: Db
) -> Response:
    loan, profile = await portfolio.load_servicing_file(db, loan_id, user)
    content = await documents.filed_contract_pdf(db, loan.id, contract_id)
    await application_profiles.log_profile_action(
        db,
        profile,
        user,
        "servicing.contract_download",
        "Downloaded the filed executed agreement",
        target_type="servicing_contract",
        target_id=contract_id,
        metadata={"loan_id": str(loan_id)},
    )
    await db.commit()
    return Response(
        content=content,
        media_type="application/pdf",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'attachment; filename="Executed-contract-{contract_id}.pdf"',
        },
    )
