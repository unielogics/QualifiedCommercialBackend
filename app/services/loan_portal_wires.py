"""Wire intake, review and evidence. The caller owns the database transaction."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from io import BytesIO
from uuid import UUID, uuid4

from fastapi import HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from pypdf import PdfReader
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import undefer

from app.models.loan_collection import LoanLateFee
from app.models.loan_portal import LoanWireFile, LoanWireReport, LoanWireReview
from app.models.loan_portal_payments import ServicingDebitHold
from app.models.user import User
from app.services import loan_servicing_payments as servicing
from app.services import payments
from app.services.financial_source_images import validated_image_media
from app.services.loan_portal_access import require_loan_access
from app.services.loan_portal_holds import financial_lock, in_flight_condition
from app.services.servicing_portfolio import load_servicing_file
from app.services.upload_validation import validate_pdf_bytes

MAX_BYTES = 10 * 1024 * 1024
OPEN = ("pending", "needs_info", "unapplied")
MEDIA = {
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
}


class Amount(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_cents: int = Field(strict=True, gt=0, le=9_007_199_254_740_991)
    extra_to_principal: bool = False


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _version(*items) -> str:
    return _digest(json.dumps(items, sort_keys=True, default=str).encode())


def validate_file(data: bytes, name: str, *, staff=False) -> dict:
    name = re.split(r"[\\/]", name)[-1].strip()
    ext = "." + name.rsplit(".", 1)[-1].casefold()
    if not data or len(data) > MAX_BYTES:
        raise HTTPException(422, "Select a nonempty file up to 10 MB.")
    if (
        not name
        or "." not in name
        or len(name) > 200
        or not name.isprintable()
        or ext not in MEDIA
        or (staff and ext != ".pdf")
    ):
        raise HTTPException(
            422, "Attach a PDF." if staff else "Attach a PDF, JPEG, PNG or WebP image."
        )
    if ext == ".pdf":
        try:
            if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
                raise ValueError
            validate_pdf_bytes(data, file_name=name)
            reader = PdfReader(BytesIO(data))
            if reader.is_encrypted or not reader.pages:
                raise ValueError
            for page in reader.pages:
                if page.mediabox.width <= 0 or page.mediabox.height <= 0:
                    raise ValueError
        except Exception as exc:
            raise HTTPException(422, "Choose a readable PDF without a password.") from exc
    elif validated_image_media(data) != MEDIA[ext]:
        raise HTTPException(422, "Select a readable image matching its filename.")
    return dict(name=name, media_type=MEDIA[ext], sha256=_digest(data), content=data)


async def read_upload(upload: UploadFile, *, staff=False) -> dict:
    data = await upload.read(MAX_BYTES + 1)
    return await asyncio.to_thread(validate_file, data, upload.filename or "", staff=staff)


async def locked_loan(db, user, facility_id, *, staff=False):
    if staff:
        payments.require_manager(user)
        facility, _ = await load_servicing_file(db, facility_id, user)
    else:
        facility = await require_loan_access(db, user, facility_id)
    await financial_lock(db)
    await payments._lock_profile(db, facility.profile_id)
    if staff:
        return (await load_servicing_file(db, facility_id, user, for_update=True))[0]
    await db.refresh(facility, with_for_update=True)
    return await require_loan_access(db, user, facility_id)


async def report_by_id(db, facility, report_id):
    report = await db.scalar(
        select(LoanWireReport)
        .where(LoanWireReport.facility_id == facility.id, LoanWireReport.id == report_id)
        .with_for_update()
    )
    if not report:
        raise HTTPException(404, "Wire report not found.")
    return report


async def file_for(db, report_id, kind):
    return await db.scalar(
        select(LoanWireFile).where(LoanWireFile.report_id == report_id, LoanWireFile.kind == kind)
    )


async def evidence(db, facility_id, report_id, kind, *, owner_id=None):
    query = (
        select(LoanWireFile)
        .options(undefer(LoanWireFile.content))
        .join(LoanWireReport, LoanWireReport.id == LoanWireFile.report_id)
        .where(
            LoanWireReport.facility_id == facility_id,
            LoanWireReport.id == report_id,
            LoanWireFile.kind == kind,
        )
    )
    if owner_id:
        query = query.where(
            LoanWireReport.user_id == owner_id,
            LoanWireFile.uploader_id == owner_id,
            LoanWireFile.kind == "proof",
        )
    file = await db.scalar(query)
    if not file:
        raise HTTPException(404, "Transfer proof not found.")
    if _digest(file.content) != file.sha256:
        raise HTTPException(409, "The transfer proof differs from the original.")
    return file


async def fee_balance(db, facility_id):
    from app.services.loan_portal_allocation import fee_credits

    fees = await db.scalar(
        select(func.sum(LoanLateFee.amount_cents)).where(
            LoanLateFee.facility_id == facility_id, LoanLateFee.status == "assessed"
        )
    )
    if not fees:
        return 0
    paid = await fee_credits(db, facility_id)
    return max(0, fees - sum(paid.values()))


async def submit(
    db,
    user,
    facility_id,
    *,
    amount_cents,
    sent_on,
    reference,
    extra_to_principal,
    idempotency_key,
    proof,
    transfer_method="wire",
):
    from app.services import loan_portal_holds as holds
    from app.services import loan_transfer_instructions as instructions

    facility = await locked_loan(db, user, facility_id)
    reference = reference.strip()
    if not reference or not reference.isprintable() or sent_on > payments._firm_today():
        raise HTTPException(422, "Enter a bank reference and the date the transfer was sent.")
    report = await db.scalar(
        select(LoanWireReport).where(
            LoanWireReport.user_id == user.id, LoanWireReport.idempotency_key == idempotency_key
        )
    )
    if report:
        if (
            report.facility_id,
            report.amount_cents,
            report.sent_on,
            report.reference,
            report.extra_to_principal,
            report.transfer_method,
        ) == (
            facility.id,
            amount_cents,
            sent_on,
            reference,
            extra_to_principal,
            transfer_method,
        ) and (await file_for(db, report.id, "proof")).sha256 == proof["sha256"]:
            return report
        raise HTTPException(409, "This submission key belongs to another transfer.")
    settings = instructions.flags(await instructions.latest(db, facility))
    if not settings["reporting_enabled"]:
        raise HTTPException(409, "Payment reporting is paused. Contact servicing.")
    if transfer_method == "ach" and not settings["ach_available"]:
        raise HTTPException(409, "Bank ACH reporting is unavailable. Contact servicing.")
    if facility.refinanced_by_id:
        raise HTTPException(409, "This loan has been refinanced.")
    rows = (await servicing._views(db, [facility], payments._firm_today()))[0][facility.id]
    due = next((r for r in rows if r["remaining_cents"]), None)
    if not due and not await fee_balance(db, facility.id):
        raise HTTPException(409, "No active installment. Contact loan support about this transfer.")
    if extra_to_principal and (
        not due or due["principal_cents"] == 0 or facility.terms.get("structure") == "interest_only"
    ):
        raise HTTPException(422, "Interest-only prepayments go to the next payment.")
    report = LoanWireReport(
        id=uuid4(),
        user_id=user.id,
        facility_id=facility.id,
        amount_cents=amount_cents,
        sent_on=sent_on,
        reference=reference,
        extra_to_principal=extra_to_principal,
        idempotency_key=idempotency_key,
        transfer_method=transfer_method,
    )
    db.add(report)
    await db.flush()
    db.add(LoanWireFile(report_id=report.id, kind="proof", uploader_id=user.id, **proof))
    await holds.create_wire_holds(
        db,
        facility,
        report.id,
        actor_id=user.id,
        amount_cents=amount_cents,
        received_on=sent_on,
        extra_to_principal=extra_to_principal,
    )
    await db.flush()
    return report


async def activity_version(db, facility):
    from app.services import loan_portal_allocation as allocation

    rows, entries = await servicing._views(db, [facility], payments._firm_today())
    history = sorted(
        (str(e["id"]), e["status"], e["credited_cents"])
        for group in entries.values()
        for e in group
    )
    return _version(
        facility.revision,
        rows[facility.id],
        history,
        await allocation.get_policy(db, facility),
        await fee_balance(db, facility.id),
    )


async def reports(db, facility, *, customer_id=None, report_id=None):
    query = (
        select(LoanWireReport, User.name, User.email)
        .join(User, User.id == LoanWireReport.user_id)
        .where(LoanWireReport.facility_id == facility.id)
    )
    if customer_id:
        query = query.where(LoanWireReport.user_id == customer_id)
    if report_id:
        query = query.where(LoanWireReport.id == report_id)
    rows = (await db.execute(query.order_by(LoanWireReport.submitted_at.desc()))).all()
    if not rows:
        return []
    ids = [r.id for r, *_ in rows]
    files = {
        (f.report_id, f.kind): f
        for f in await db.scalars(select(LoanWireFile).where(LoanWireFile.report_id.in_(ids)))
    }
    active = list(
        await db.scalars(
            select(ServicingDebitHold).where(
                ServicingDebitHold.report_id.in_(ids), ServicingDebitHold.resolved_at.is_(None)
            )
        )
    )
    held = set()
    in_flight = set()
    if active:
        from app.models.payments import PaymentInstallment, PaymentTransfer

        matching = (
            await db.execute(
                select(
                    PaymentInstallment.servicing_installment_id,
                    PaymentInstallment.status,
                    in_flight_condition(),
                )
                .outerjoin(PaymentTransfer, PaymentTransfer.installment_id == PaymentInstallment.id)
                .where(
                    PaymentInstallment.servicing_installment_id.in_(
                        {h.installment_id for h in active}
                    )
                )
            )
        ).all()
        pending = {i for i, _, processing in matching if processing}
        scheduled = {i for i, status, _ in matching if status in {"scheduled", "processing"}}
        in_flight = {h.report_id for h in active if h.installment_id in pending}
        held = {h.report_id for h in active if h.installment_id in scheduled}
    state = await activity_version(db, facility) if not customer_id else None
    result = []
    for r, name, email in rows:
        proof = files.get((r.id, "proof"))
        if proof is None:
            raise HTTPException(409, "Customer proof is missing. Contact servicing.")
        base = f"/loan-portal/{'loans' if customer_id else 'staff'}/{facility.id}/reports/{r.id}"
        data = {
            k: getattr(r, k)
            for k in (
                "id",
                "amount_cents",
                "sent_on",
                "reference",
                "transfer_method",
                "extra_to_principal",
                "status",
                "submitted_at",
                "note",
                "received_cents",
                "received_on",
            )
        }
        data.update(
            proof_name=proof.name,
            proof_path=f"{base}/proof",
            ach_status="processing" if r.id in in_flight else "held" if r.id in held else None,
        )
        if not customer_id:
            data.update(
                customer_name=name or email,
                bank_reference=r.bank_reference,
                version=_version(state, r.id, r.revision, proof.sha256),
                staff_pdf_path=f"{base}/attachment" if (r.id, "staff") in files else None,
            )
        result.append(data)
    return result


async def attach(db, report, user, pdf):
    existing = await file_for(db, report.id, "staff")
    if existing:
        if existing.sha256 != pdf["sha256"]:
            raise HTTPException(409, "A staff PDF is already on file.")
        return
    db.add(LoanWireFile(report_id=report.id, kind="staff", uploader_id=user.id, **pdf))
    report.revision += 1
    await db.flush()


async def review(
    db,
    user,
    facility,
    report,
    *,
    action,
    version,
    note,
    received_cents,
    received_on,
    bank_reference,
    request_key,
    staff_pdf,
):
    from app.services import loan_portal_allocation as allocation
    from app.services import loan_portal_holds as holds

    note = (note or "").strip() or None
    reference = (bank_reference or "").strip()
    fingerprint = _version(
        report.id,
        action,
        note,
        received_cents,
        received_on,
        reference,
        staff_pdf["sha256"] if staff_pdf else None,
    )
    prior = await db.scalar(
        select(LoanWireReview).where(
            LoanWireReview.actor_id == user.id, LoanWireReview.request_key == request_key
        )
    )
    if prior:
        if prior.fingerprint != fingerprint:
            raise HTTPException(409, "This review key has already been used.")
        return
    proof = await evidence(db, facility.id, report.id, "proof", owner_id=report.user_id)
    if version != _version(
        await activity_version(db, facility), report.id, report.revision, proof.sha256
    ):
        raise HTTPException(
            409, "The report or loan changed. Reload and review the updated figures."
        )
    if action != "confirm" and not note:
        raise HTTPException(422, "Tell the customer why the report status is changing.")
    if action == "reverse" and report.status in {"confirmed", "unapplied"}:
        await allocation.reverse_payment(db, facility, report.payment_id, note, actor_id=user.id)
        report.status = "reversed"
    elif report.status == "unapplied" and action == "confirm":
        result = await allocation.retry_allocation(
            db, facility, report.payment_id, actor_id=user.id
        )
        report.status = "unapplied" if result["unapplied_cents"] else "confirmed"
    elif report.status not in {"pending", "needs_info"}:
        raise HTTPException(409, "This report has already been reviewed.")
    elif action == "confirm":
        if (
            not received_cents
            or not received_on
            or not reference
            or not reference.isprintable()
            or received_on > payments._firm_today()
        ):
            raise HTTPException(
                422, "Verify the amount, actual receipt date and unique bank transaction ID."
            )
        if (received_cents != report.amount_cents or received_on < report.sent_on) and not note:
            raise HTTPException(422, "Explain how the discrepancy was resolved.")
        report.bank_key = _digest("".join(reference.casefold().split()).encode())
        report.bank_reference = reference
        report.received_cents, report.received_on = received_cents, received_on
        try:
            await db.flush()
            result = await allocation.apply_confirmed_wire(
                db,
                facility,
                report_id=report.id,
                amount_cents=received_cents,
                received_on=received_on,
                reference=reference,
                extra_to_principal=report.extra_to_principal,
                transfer_method=report.transfer_method,
                actor_id=user.id,
            )
        except IntegrityError as exc:
            if not any(
                k in str(exc.orig)
                for k in (
                    "uq_loan_wire_bank",
                    "uq_loan_portal_payment_duplicate",
                    "loan_wire_reports.bank_key",
                )
            ):
                raise
            raise HTTPException(
                409, "This transfer is already recorded. Reconcile the original payment."
            ) from exc
        report.payment_id = UUID(str(result["payment_id"]))
        report.status = "unapplied" if result["unapplied_cents"] else "confirmed"
    elif action in {"request_info", "reject", "duplicate"}:
        if action == "duplicate":
            originals = list(
                await db.scalars(
                    select(LoanWireReport)
                    .where(
                        LoanWireReport.id != report.id,
                        LoanWireReport.facility_id == facility.id,
                        LoanWireReport.reference == report.reference,
                        LoanWireReport.amount_cents == report.amount_cents,
                        LoanWireReport.sent_on == report.sent_on,
                        LoanWireReport.status.in_(("confirmed", "unapplied")),
                    )
                    .limit(2)
                )
            )
            report.duplicate_of_id = originals[0].id if len(originals) == 1 else None
        report.status = {
            "request_info": "needs_info",
            "reject": "declined",
            "duplicate": "duplicate",
        }[action]
    else:
        raise HTTPException(422, "Invalid review action.")
    if report.status not in OPEN:
        await holds.resolve_wire_holds(db, report.id, report.status, actor_id=user.id)
    if staff_pdf:
        await attach(db, report, user, staff_pdf)
    report.note = note
    report.revision += 1
    db.add(
        LoanWireReview(
            report_id=report.id,
            actor_id=user.id,
            request_key=request_key,
            fingerprint=fingerprint,
            action=action,
            result=report.status,
            note=note,
        )
    )
    await db.flush()
