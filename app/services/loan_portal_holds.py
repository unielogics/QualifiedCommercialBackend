"""Report-owned debit holds. No hold can recall an in-flight bank transfer."""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, or_, select, text

from app.models.loan_portal_payments import ServicingDebitHold
from app.models.payments import PaymentInstallment, PaymentTransfer, ServicingInstallment

IN_FLIGHT = {"submitting", "submitted", "pending", "posted", "settled", "action_required"}


def in_flight_condition():
    return or_(
        PaymentTransfer.status.in_(IN_FLIGHT),
        and_(
            PaymentTransfer.status == "authorizing",
            or_(
                PaymentTransfer.plaid_transfer_id.is_not(None),
                PaymentTransfer.submitted_at.is_not(None),
            ),
        ),
    )


async def financial_lock(db):
    """Serialize short servicing dispatch/hold transactions, never network I/O.

    The lock is acquired before row locks. SQLite test ledgers use their own
    transaction serialization. This namespace is dedicated to loan servicing.
    """
    bind = (
        db.get_bind()
        if hasattr(db, "get_bind")
        else getattr(getattr(db, "session", None), "bind", None)
    )
    if bind is not None and bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(746582901)"))


async def active_hold(db, installment_id):
    if installment_id is None:
        return False
    return (
        await db.scalars(
            select(ServicingDebitHold.id)
            .where(
                ServicingDebitHold.installment_id == installment_id,
                ServicingDebitHold.status == "active",
            )
            .limit(1)
        )
    ).first() is not None


async def report_hold_status(db, report_id):
    holds = (
        await db.scalars(
            select(ServicingDebitHold).where(ServicingDebitHold.report_id == report_id)
        )
    ).all()
    ids = [h.installment_id for h in holds]
    inflight = (
        set(
            (
                await db.scalars(
                    select(PaymentInstallment.servicing_installment_id)
                    .join(PaymentTransfer)
                    .where(
                        PaymentInstallment.servicing_installment_id.in_(ids), in_flight_condition()
                    )
                )
            ).all()
        )
        if ids
        else set()
    )
    return {
        "held_installment_ids": [
            str(h.installment_id)
            for h in holds
            if h.status == "active" and h.installment_id not in inflight
        ],
        "in_flight_installment_ids": [str(i) for i in inflight],
        "holds": [
            {
                "installment_id": str(h.installment_id),
                "status": h.status,
                "resolution": h.resolution,
            }
            for h in holds
        ],
    }


async def create_wire_holds(
    db,
    facility,
    report_id,
    installment_ids=None,
    actor_id=None,
    *,
    amount_cents=None,
    received_on=None,
    extra_to_principal=False,
):
    await financial_lock(db)
    from app.services.loan_portal_allocation import estimate_payment, lock_facility
    from app.services.payments import _firm_today

    await lock_facility(db, facility)
    rows = list(
        (
            await db.scalars(
                select(ServicingInstallment)
                .where(ServicingInstallment.facility_id == facility.id)
                .order_by(ServicingInstallment.sequence)
                .with_for_update()
            )
        ).all()
    )
    if installment_ids is None:
        if amount_cents:
            estimate = await estimate_payment(
                db,
                facility,
                amount_cents=amount_cents,
                received_on=received_on or _firm_today(),
                extra_to_principal=extra_to_principal,
            )
            installment_ids = {UUID(i) for i in estimate["affected_installment_ids"]}
        else:
            installment_ids = {r.id for r in rows}
    ids = {UUID(str(i)) for i in installment_ids}
    if not ids.issubset({r.id for r in rows}):
        raise HTTPException(404, "Loan installment not found")
    existing = {
        h.installment_id: h
        for h in (
            await db.scalars(
                select(ServicingDebitHold).where(ServicingDebitHold.report_id == report_id)
            )
        ).all()
    }
    if existing and set(existing) != ids:
        raise HTTPException(409, "This wire report already holds a different set of installments")
    for installment_id in ids:
        if installment_id not in existing:
            db.add(
                ServicingDebitHold(
                    facility_id=facility.id,
                    installment_id=installment_id,
                    report_id=report_id,
                    created_by_user_id=actor_id,
                    reason="Customer wire report awaiting review",
                    status="active",
                )
            )
    await db.flush()
    return await report_hold_status(db, report_id)


async def resolve_wire_holds(db, report_id, resolution, actor_id=None):
    await financial_lock(db)
    if not resolution or not resolution.strip():
        raise HTTPException(422, "Record the hold resolution")
    for hold in (
        await db.scalars(
            select(ServicingDebitHold)
            .where(ServicingDebitHold.report_id == report_id)
            .with_for_update()
        )
    ).all():
        if hold.status == "active":
            hold.status, hold.resolution = "resolved", resolution.strip()
            hold.resolved_by_user_id, hold.resolved_at = actor_id, datetime.now(UTC)
    await db.flush()
    # Never resume a plan or change an authorized date here. The existing due-date
    # gate decides whether an untouched future debit is still eligible.
    return await report_hold_status(db, report_id)
