"""Servicing-only routes. No authorization, account link or payment initiation."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import CurrentUser
from app.models.coverage_closing import CoverageClosing
from app.models.loan_portal import LoanWireReport
from app.routers import loan_document_release
from app.schemas.loan_portal_payments import PaymentPolicyWrite
from app.services import loan_portal_allocation as allocation
from app.services import loan_portal_records as records
from app.services import loan_portal_support as support
from app.services import loan_portal_wires as wires
from app.services import loan_transfer_instructions as instructions
from app.services import payments
from app.services.loan_portal_access import accessible_loans, require_loan_access
from app.services.servicing_portfolio import _facilities, load_servicing_file

router = APIRouter(prefix="/loan-portal", tags=["loan portal"])
router.include_router(loan_document_release.router)
DB = Annotated[AsyncSession, Depends(get_db)]
MAX_CENTS = 9_007_199_254_740_991


class Policy(PaymentPolicyWrite):
    expected_version: int = Field(alias="version", ge=0)


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    email: bool
    sms: bool


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    body: str = Field(min_length=1, max_length=8000)


class Seen(BaseModel):
    message_ids: list[UUID] = Field(max_length=500)


@router.get("/loans")
async def loans(user: CurrentUser, db: DB):
    return {"items": await records.identities(db, await accessible_loans(db, user))}


@router.get("/loans/{facility_id}")
async def loan(facility_id: UUID, user: CurrentUser, db: DB):
    facility = await require_loan_access(db, user, facility_id)
    result = await records.detail(db, facility, user)
    result.update(instructions.flags(await instructions.latest(db, facility)))
    result["can_report"] = result["can_report"] and result["reporting_enabled"]
    return result


@router.get("/loans/{facility_id}/instructions")
async def customer_instructions(facility_id: UUID, user: CurrentUser, db: DB, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    facility = await require_loan_access(db, user, facility_id)
    if not (await records.ledger(db, facility))["can_report"]:
        raise HTTPException(409, "Contact servicing about this loan before sending a transfer.")
    return await instructions.read(db, facility)


@router.get("/staff/{facility_id}/instructions")
async def staff_instructions(facility_id: UUID, user: CurrentUser, db: DB, response: Response):
    payments.require_super_admin(user)
    response.headers["Cache-Control"] = "private, no-store"
    facility, _ = await load_servicing_file(db, facility_id, user)
    return {
        **await instructions.read(db, facility, staff=True),
        "customer_reference": records.customer_reference(facility),
    }


@router.put("/staff/{facility_id}/instructions")
async def publish_instructions(
    facility_id: UUID, payload: dict, user: CurrentUser, db: DB, response: Response
):
    payments.require_super_admin(user)
    response.headers["Cache-Control"] = "private, no-store"
    facility = await wires.locked_loan(db, user, facility_id, staff=True)
    return {
        **await instructions.publish(db, facility, user, payload),
        "customer_reference": records.customer_reference(facility),
    }


@router.post("/loans/{facility_id}/preview")
async def preview(facility_id: UUID, payload: wires.Amount, user: CurrentUser, db: DB):
    facility = await require_loan_access(db, user, facility_id)
    if facility.refinanced_by_id:
        raise HTTPException(409, "The loan has been refinanced.")
    result = await allocation.estimate_payment(
        db, facility, received_on=payments._firm_today(), **payload.model_dump()
    )
    data = {
        key: result[key]
        for key in (
            "applied_cents",
            "extra_cents",
            "next_due_on",
            "next_due_cents",
            "outstanding_principal_cents",
            "projected_payoff_on",
            "maturity_date",
            "final_payment_cents",
            "note",
        )
    }
    if result["warnings"]:
        data["note"] = " ".join(result["warnings"])
    return data


@router.post("/loans/{facility_id}/reports")
async def submit_report(
    facility_id: UUID,
    user: CurrentUser,
    db: DB,
    amount_cents: Annotated[int, Form(gt=0, le=MAX_CENTS)],
    sent_on: Annotated[date, Form()],
    reference: Annotated[str, Form(min_length=1, max_length=200)],
    idempotency_key: Annotated[UUID, Form()],
    proof: Annotated[UploadFile, File()],
    transfer_method: Annotated[Literal["wire", "ach"], Form()] = "wire",
    extra_to_principal: Annotated[bool, Form()] = False,
):
    facility = await require_loan_access(db, user, facility_id)
    upload = await wires.read_upload(proof)
    report = await wires.submit(
        db,
        user,
        facility_id,
        amount_cents=amount_cents,
        sent_on=sent_on,
        reference=reference,
        extra_to_principal=extra_to_principal,
        idempotency_key=idempotency_key,
        proof=upload,
        transfer_method=transfer_method,
    )
    return (await wires.reports(db, facility, customer_id=user.id, report_id=report.id))[0]


def _download_file(file):
    return records.download(
        file.content,
        "wire-" + file.kind + "." + file.name.rsplit(".", 1)[1].lower(),
        file.media_type,
    )


@router.get("/loans/{facility_id}/reports/{report_id}/proof")
async def customer_proof(facility_id: UUID, report_id: UUID, user: CurrentUser, db: DB):
    await require_loan_access(db, user, facility_id)
    return _download_file(
        await wires.evidence(db, facility_id, report_id, "proof", owner_id=user.id)
    )


@router.get("/loans/{facility_id}/documents/{document_id}")
async def document(facility_id: UUID, document_id: str, user: CurrentUser, db: DB):
    return await records.document(db, await require_loan_access(db, user, facility_id), document_id)


@router.get("/loans/{facility_id}/receipts/{payment_id}")
async def receipt(facility_id: UUID, payment_id: UUID, user: CurrentUser, db: DB):
    return await records.receipt(db, await require_loan_access(db, user, facility_id), payment_id)


@router.get("/loans/{facility_id}/statement")
async def statement(facility_id: UUID, start: date, end: date, user: CurrentUser, db: DB):
    return await records.statement(db, await require_loan_access(db, user, facility_id), start, end)


@router.put("/loans/{facility_id}/preferences")
async def preferences(facility_id: UUID, payload: Preferences, user: CurrentUser, db: DB):
    return await records.preferences(
        db, await require_loan_access(db, user, facility_id), user, payload
    )


@router.get("/messages")
async def threads(user: CurrentUser, db: DB):
    return await support.customer_threads(db, user, await accessible_loans(db, user))


@router.get("/loans/{facility_id}/messages")
async def messages(facility_id: UUID, user: CurrentUser, db: DB):
    await require_loan_access(db, user, facility_id)
    return await support.customer_messages(db, facility_id, user.id)


@router.post("/loans/{facility_id}/messages")
async def send(facility_id: UUID, payload: Message, user: CurrentUser, db: DB):
    facility = await require_loan_access(db, user, facility_id)
    await support.send(db, facility, user.id, user, payload.body)
    return await support.customer_messages(db, facility_id, user.id)


@router.post("/loans/{facility_id}/messages/seen")
async def seen(facility_id: UUID, payload: Seen, user: CurrentUser, db: DB):
    await require_loan_access(db, user, facility_id)
    await support.mark_seen(db, facility_id, user.id, payload.message_ids, staff=False)
    return {"ok": True}


@router.get("/staff")
async def queue(user: CurrentUser, db: DB):
    payments.require_manager(user)
    pending = (
        select(
            LoanWireReport.facility_id,
            func.count().label("pending_count"),
            func.min(LoanWireReport.submitted_at).label("oldest_submitted_at"),
        )
        .where(LoanWireReport.status.in_(wires.OPEN))
        .group_by(LoanWireReport.facility_id)
        .subquery()
    )
    stmt = (
        _facilities(user)
        .join(pending, pending.c.facility_id == CoverageClosing.id)
        .add_columns(pending.c.pending_count, pending.c.oldest_submitted_at)
        .order_by(None)
        .order_by(pending.c.oldest_submitted_at)
    )
    return {
        "items": [
            dict(
                id=row[0].id,
                business_name=row.business_name,
                closing_reference=row[0].closing_reference,
                pending_count=row.pending_count,
                oldest_submitted_at=row.oldest_submitted_at,
            )
            for row in await db.execute(stmt)
        ]
    }


@router.get("/staff/{facility_id}")
async def staff_detail(facility_id: UUID, user: CurrentUser, db: DB):
    payments.require_manager(user)
    facility, _ = await load_servicing_file(db, facility_id, user)
    policy = await allocation.get_policy(db, facility)
    return dict(
        reports=await wires.reports(db, facility),
        policy=policy if policy["version"] else None,
        as_of=payments._firm_today(),
        can_review=True,
    )


@router.put("/staff/{facility_id}/policy")
async def policy(facility_id: UUID, payload: Policy, user: CurrentUser, db: DB):
    return await allocation.save_policy(
        db, await wires.locked_loan(db, user, facility_id, staff=True), payload, user.id
    )


@router.get("/staff/{facility_id}/reports/{report_id}/{kind}")
async def staff_file(
    facility_id: UUID,
    report_id: UUID,
    kind: Literal["proof", "attachment"],
    user: CurrentUser,
    db: DB,
):
    payments.require_manager(user)
    await load_servicing_file(db, facility_id, user)
    return _download_file(
        await wires.evidence(
            db, facility_id, report_id, "staff" if kind == "attachment" else "proof"
        )
    )


@router.post("/staff/{facility_id}/reports/{report_id}/attachment")
async def attach(
    facility_id: UUID, report_id: UUID, staff_pdf: UploadFile, user: CurrentUser, db: DB
):
    payments.require_manager(user)
    pdf = await wires.read_upload(staff_pdf, staff=True)
    facility = await wires.locked_loan(db, user, facility_id, staff=True)
    await wires.attach(db, await wires.report_by_id(db, facility, report_id), user, pdf)
    return (await wires.reports(db, facility, report_id=report_id))[0]


@router.post("/staff/{facility_id}/reports/{report_id}/review")
async def review(
    facility_id: UUID,
    report_id: UUID,
    user: CurrentUser,
    db: DB,
    action: Annotated[Literal["confirm", "request_info", "reject", "duplicate", "reverse"], Form()],
    version: Annotated[str, Form(min_length=1, max_length=128)],
    idempotency_key: Annotated[UUID, Form()],
    note: Annotated[str | None, Form(max_length=2000)] = None,
    received_cents: Annotated[int | None, Form(gt=0, le=MAX_CENTS)] = None,
    received_on: Annotated[date | None, Form()] = None,
    bank_reference: Annotated[str | None, Form(max_length=200)] = None,
    staff_pdf: Annotated[UploadFile | None, File()] = None,
):
    payments.require_manager(user)
    pdf = await wires.read_upload(staff_pdf, staff=True) if staff_pdf else None
    facility = await wires.locked_loan(db, user, facility_id, staff=True)
    report = await wires.report_by_id(db, facility, report_id)
    await wires.review(
        db,
        user,
        facility,
        report,
        action=action,
        version=version,
        note=note,
        received_cents=received_cents,
        received_on=received_on,
        bank_reference=bank_reference,
        request_key=idempotency_key,
        staff_pdf=pdf,
    )
    return (await wires.reports(db, facility, report_id=report_id))[0]
