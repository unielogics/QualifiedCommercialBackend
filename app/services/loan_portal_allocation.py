"""Contract-backed, integer-cent wire allocation. Callers own the transaction.

Receipt confirmation is not bank authorization. Original receipts, allocation
rows and schedule revisions are retained when a payment is reversed.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.models.coverage_closing import CoverageClosing
from app.models.loan_collection import LoanLateFee
from app.models.loan_portal_payments import (
    LoanPaymentAllocation,
    LoanPaymentPolicy,
    LoanPortalPayment,
    LoanScheduleRevision,
)
from app.models.payments import (
    PaymentInstallment,
    PaymentTransfer,
    PrivateFundingPaymentPlan,
    ServicingInstallment,
    ServicingManualPayment,
)
from app.schemas.loan_portal_payments import PaymentPolicyWrite


def _hash(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).hexdigest()


def _round(value):
    return int(Decimal(str(value)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


async def lock_facility(db, facility):
    from app.services.loan_portal_holds import financial_lock

    await financial_lock(db)
    row = (
        await db.scalars(
            select(CoverageClosing)
            .where(CoverageClosing.id == facility.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).first()
    if row is None:
        raise HTTPException(404, "Loan not found")
    if row.status != "closed" or row.refinanced_by_id:
        raise HTTPException(409, "This loan is not available for payment allocation")
    return row


async def _policy(db, facility):
    return (
        await db.scalars(
            select(LoanPaymentPolicy)
            .where(LoanPaymentPolicy.facility_id == facility.id)
            .order_by(LoanPaymentPolicy.version.desc())
        )
    ).first()


def _policy_view(policy, facility):
    if policy is None:
        return {
            "version": None,
            "ready": False,
            "allocation_order": [],
            "overdue_first": True,
            "extra_principal_method": "keep_payment",
            "agreement_reference": "",
        }
    return {
        **policy.settings,
        "version": policy.version,
        "ready": policy.terms_sha256 == _hash(facility.terms),
    }


async def get_policy(db, facility):
    return _policy_view(await _policy(db, facility), facility)


async def save_policy(db, facility, payload, actor_id=None):
    facility = await lock_facility(db, facility)
    payload = (
        payload
        if isinstance(payload, PaymentPolicyWrite)
        else PaymentPolicyWrite.model_validate(payload)
    )
    current = await _policy(db, facility)
    if payload.expected_version != (current.version if current else 0):
        raise HTTPException(409, "The allocation policy changed. Reload before saving.")
    policy = LoanPaymentPolicy(
        facility_id=facility.id,
        version=payload.expected_version + 1,
        settings=payload.model_dump(exclude={"expected_version"}),
        terms_sha256=_hash(facility.terms),
        created_by_user_id=actor_id,
    )
    db.add(policy)
    await db.flush()
    return _policy_view(policy, facility)


def _snapshot(rows):
    return [
        {
            "installment_id": str(r.id),
            "sequence": r.sequence,
            "due_date": str(r.due_date),
            "amount_cents": r.amount_cents,
            "principal_cents": r.principal_cents,
        }
        for r in rows
    ]


async def _state(db, facility, as_of=None):
    from app.services import loan_servicing_payments as servicing

    rows = list(
        (
            await db.scalars(
                select(ServicingInstallment)
                .where(ServicingInstallment.facility_id == facility.id)
                .order_by(ServicingInstallment.sequence)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    entries = await servicing._entries(db, [row.id for row in rows])
    # Queued local intents are reservable, not bank-submitted money. A report
    # holds them; confirmed allocations cancel only overlapping local intents.
    # Never ignore a provider-backed or already submitted authorizing row.
    queued = set(
        (
            await db.scalars(
                select(PaymentTransfer.id)
                .join(PaymentInstallment)
                .where(
                    PaymentInstallment.servicing_installment_id.in_([row.id for row in rows]),
                    PaymentTransfer.status == "authorizing",
                    PaymentTransfer.plaid_transfer_id.is_(None),
                    PaymentTransfer.submitted_at.is_(None),
                )
            )
        ).all()
    )
    entries = {key: [e for e in items if e["id"] not in queued] for key, items in entries.items()}
    active = list(
        (
            await db.execute(
                select(LoanPaymentAllocation, LoanPortalPayment)
                .join(LoanPortalPayment)
                .where(
                    LoanPortalPayment.facility_id == facility.id,
                    LoanPortalPayment.reversed_at.is_(None),
                )
            )
        ).all()
    )
    components = defaultdict(lambda: defaultdict(int))
    for allocation, _payment in active:
        components[allocation.installment_id][allocation.component] += allocation.amount_cents
    fees = {
        row.installment_id: row.amount_cents
        for row in (
            await db.scalars(
                select(LoanLateFee).where(
                    LoanLateFee.facility_id == facility.id, LoanLateFee.status == "assessed"
                )
            )
        ).all()
        if as_of is None or row.assessed_on <= as_of
    }
    return rows, entries, components, fees


def calculate_allocation(
    rows, entries, components, fees, policy, *, amount_cents, received_on, extra_to_principal=False
):
    """Pure deterministic allocation; never infer a legacy mixed partial split."""
    from app.services import loan_servicing_payments as servicing

    remaining = amount_cents
    result, warnings, available, blockers = [], [], [], {}
    for row in rows:
        paid, pending = servicing._credits(entries.get(row.id, []))
        if pending:
            blockers[row.id] = "Reconcile the pending ACH transfer before allocating this payment."
        own = components.get(row.id, {})
        legacy = paid - own.get("principal", 0) - own.get("interest", 0)
        if row.principal_cents is None or (0 < legacy < row.amount_cents):
            if paid < row.amount_cents:
                blockers[row.id] = (
                    "Record the contractual component split and reconcile earlier partial payments before allocating."
                )
        principal = row.principal_cents or 0
        interest = row.amount_cents - principal
        legacy_principal = principal if legacy >= row.amount_cents else 0
        legacy_interest = interest if legacy >= row.amount_cents else 0
        due = {
            "principal": max(0, principal - legacy_principal - own.get("principal", 0)),
            "interest": max(0, interest - legacy_interest - own.get("interest", 0)),
            "fees": max(0, fees.get(row.id, 0) - own.get("fees", 0)),
        }
        if any(due.values()):
            available.append((row, due))
    if not policy["overdue_first"]:
        available.sort(
            key=lambda pair: (pair[0].due_date < received_on, pair[0].due_date, pair[0].sequence)
        )
    # Principal direction first satisfies installments due by the received date,
    # or the next installment when none is due. It never labels regular cash as extra.
    required = [row.id for row, _ in available if row.due_date <= received_on]
    if not required and available:
        required = [available[0][0].id]
    for row, due in available:
        if extra_to_principal and row.id not in required:
            continue
        if row.id in blockers:
            return [], amount_cents, [blockers[row.id]]
        for component in policy["allocation_order"]:
            applied = min(remaining, due[component])
            if applied:
                result.append(
                    {"installment_id": str(row.id), "component": component, "amount_cents": applied}
                )
                remaining -= applied
        if remaining == 0:
            break
    return result, remaining, warnings


def recalculate_remaining_schedule(
    facility, rows, entries, allocations, *, extra_cents, received_on, method
):
    """Recalculate unpaid future periods, preserving dates and interest method.

    Amounts due on/before the effective date and already credited future rows are
    unchanged. Contractual balloon events remain explicit; they are not inferred
    from the last payment. Signed overrides with unknown splits fail closed.
    """
    from app.services import loan_schedule
    from app.services import loan_servicing_payments as servicing

    terms = facility.terms
    principal_paid = 0
    future = []
    allocated = defaultdict(lambda: defaultdict(int))
    for item in allocations:
        allocated[UUID(str(item["installment_id"]))][item["component"]] += item["amount_cents"]
    for row in rows:
        paid, pending = servicing._credits(entries.get(row.id, []))
        if pending or row.principal_cents is None:
            raise ValueError(
                "Reconcile payments and record the contractual principal split before recalculation."
            )
        row_entries = entries.get(row.id, [])
        legacy = [e for e in row_entries if not e.get("allocation_managed")]
        legacy_paid, _ = servicing._credits(legacy)
        if 0 < legacy_paid < row.amount_cents:
            raise ValueError(
                "An earlier partial payment needs its principal allocation before recalculation."
            )
        principal_paid += (
            row.principal_cents if legacy_paid >= row.amount_cents and row.amount_cents else 0
        )
        principal_paid += sum(
            e.get("principal_credit_cents", 0) for e in row_entries if e.get("allocation_managed")
        )
        principal_paid += allocated[row.id].get("principal", 0)
        if row.due_date > received_on and paid == 0 and not allocated[row.id]:
            future.append(row)
    balance = servicing._cents(terms["amount"]) - principal_paid - extra_cents
    if balance < 0:
        raise ValueError("Extra principal exceeds the outstanding principal.")
    if not future:
        raise ValueError(
            "There are no unpaid future periods to recalculate; review the final receipt."
        )
    # Principal still contractually due on excluded periods must not be re-billed.
    excluded_principal = sum(
        max(
            0,
            (r.principal_cents or 0)
            - sum(
                e.get("principal_credit_cents", 0)
                for e in entries.get(r.id, [])
                if e.get("allocation_managed") and e.get("component") == "principal"
            )
            - allocated[r.id].get("principal", 0),
        )
        for r in rows
        if r not in future and servicing._credits(entries.get(r.id, []))[0] < r.amount_cents
    )
    balance = max(0, balance - excluded_principal)
    original = loan_schedule.build_schedule(
        terms["amount"],
        terms["rate_pct"],
        terms["term_months"],
        structure=terms["structure"],
        interest_only_months=terms.get("interest_only_months", 0),
        periods_per_year=terms["payments_per_year"],
        repayment_config=terms.get("repayment_config"),
    )
    if not original or len(original["rows"]) != len(rows):
        raise ValueError("The filed schedule does not support automatic recalculation.")
    ppy = Decimal(str(terms["payments_per_year"]))
    rate = Decimal(str(terms["rate_pct"])) / 100 / ppy
    flat_interest = _round(Decimal(servicing._cents(terms["amount"])) * rate)
    config = terms.get("repayment_config") or {}
    io_periods = _round(Decimal(str(terms.get("interest_only_months", 0))) * ppy / 12)
    amortization_months = config.get("amortization_months") or (
        terms["term_months"] - terms.get("interest_only_months", 0)
    )
    amortization_periods = max(1, _round(Decimal(str(amortization_months)) * ppy / 12))
    periods_remaining = max(1, amortization_periods - max(0, future[0].sequence - 1 - io_periods))
    kind = terms["structure"]
    first_original = original["rows"][future[0].sequence - 1]
    old_payment = servicing._cents(
        first_original.get("regular_payment", first_original.get("payment", 0))
    )
    if method == "recast":
        payment = (
            (
                _round(Decimal(balance) * rate / (1 - (1 + rate) ** -periods_remaining))
                if rate
                else _round(Decimal(balance) / periods_remaining)
            )
            if kind == "amortizing"
            else _round(Decimal(balance) / periods_remaining) + flat_interest
        )
    else:
        payment = old_payment
    preview = _snapshot(rows)
    events = defaultdict(list)
    for event in config.get("balloons", []):
        events[min(len(rows), max(1, _round(Decimal(str(event["month"])) * ppy / 12)))].append(
            event
        )
    for row in future:
        index = row.sequence - 1
        original_row = original["rows"][index]
        interest = flat_interest if kind == "simple_interest" else _round(Decimal(balance) * rate)
        phase = original_row.get("phase")
        principal = 0 if phase == "interest_only" else min(balance, max(0, payment - interest))
        if phase != "interest_only" and principal == 0 and balance and interest >= payment:
            raise ValueError(
                "The configured regular payment cannot amortize the remaining balance."
            )
        balloon = 0
        for event in events.get(row.sequence, []):
            event_amount = (
                _round(Decimal(balance - principal - balloon) * Decimal(str(event["value"])) / 100)
                if event["type"] == "percent_balance"
                else servicing._cents(event["value"])
            )
            balloon += event_amount
        if balloon > balance - principal:
            raise ValueError(
                "Extra principal conflicts with a scheduled contractual balloon. Review the terms."
            )
        principal += balloon
        if index == len(rows) - 1:
            principal = balance
        preview[index]["principal_cents"] = principal
        preview[index]["amount_cents"] = principal + interest if balance else 0
        balance -= principal
        if balloon and config.get("after_balloon") == "recast" and balance:
            remaining_periods = max(1, amortization_periods - max(0, row.sequence - io_periods))
            payment = (
                (
                    _round(Decimal(balance) * rate / (1 - (1 + rate) ** -remaining_periods))
                    if rate
                    else _round(Decimal(balance) / remaining_periods)
                )
                if kind == "amortizing"
                else _round(Decimal(balance) / remaining_periods) + flat_interest
            )
    return preview


async def estimate_payment(db, facility, *, amount_cents, received_on, extra_to_principal=False):
    from app.services import loan_servicing_payments as servicing

    if type(amount_cents) is not int or amount_cents <= 0:
        raise HTTPException(422, "Enter a positive whole-cent amount")
    if received_on < facility.closing_date or received_on > servicing.pay._firm_today():
        raise HTTPException(422, "Receipt date must be between closing and today")
    rows, entries, components, fees = await _state(db, facility, received_on)
    policy = await get_policy(db, facility)
    preview, allocations, warnings, remaining = _snapshot(rows), [], [], amount_cents
    if not policy["ready"]:
        warnings.append("Staff must configure the allocation policy for the current loan terms.")
    else:
        # Pure IO prepayment covers regular interest only; never its principal balloon.
        io_count = _round(
            Decimal(str(facility.terms.get("interest_only_months", 0)))
            * Decimal(str(facility.terms.get("payments_per_year", 12)))
            / 12
        )
        hybrid_io = bool(
            io_count and rows and received_on <= rows[min(io_count, len(rows)) - 1].due_date
        )
        io_only = facility.terms.get("structure") == "interest_only" or hybrid_io
        allocation_rows = rows
        if io_only:
            from types import SimpleNamespace

            allocation_rows = [
                SimpleNamespace(
                    id=r.id,
                    sequence=r.sequence,
                    due_date=r.due_date,
                    amount_cents=r.amount_cents
                    if r.due_date <= received_on
                    else r.amount_cents - (r.principal_cents or 0),
                    principal_cents=r.principal_cents if r.due_date <= received_on else 0,
                )
                for r in (rows[:io_count] if hybrid_io else rows)
            ]
        allocations, remaining, warnings = calculate_allocation(
            allocation_rows,
            entries,
            components,
            fees,
            policy,
            amount_cents=amount_cents,
            received_on=received_on,
            extra_to_principal=extra_to_principal and not io_only,
        )
        if extra_to_principal and not io_only and remaining and not warnings:
            try:
                revised = recalculate_remaining_schedule(
                    facility,
                    rows,
                    entries,
                    allocations,
                    extra_cents=remaining,
                    received_on=received_on,
                    method=policy["extra_principal_method"],
                )
                target = next(r for r in rows if r.due_date > received_on)
                allocations.append(
                    {
                        "installment_id": str(target.id),
                        "component": "extra_principal",
                        "amount_cents": remaining,
                    }
                )
                remaining, preview = 0, revised
            except ValueError as exc:
                warnings.append(str(exc))
    totals = {
        key: sum(a["amount_cents"] for a in allocations if a["component"] == key)
        for key in ("principal", "interest", "fees", "extra_principal")
    }
    after_paid = defaultdict(int)
    for a in allocations:
        if a["component"] in {"principal", "interest"}:
            after_paid[a["installment_id"]] += a["amount_cents"]
    open_rows = [
        (
            r,
            max(
                0,
                r["amount_cents"]
                - servicing._credits(entries.get(UUID(r["installment_id"]), []))[0]
                - after_paid[r["installment_id"]],
            ),
        )
        for r in preview
    ]
    open_rows = [(r, unpaid) for r, unpaid in open_rows if unpaid]
    current_views = [
        servicing._installment_view(row, entries.get(row.id, []), received_on, False)
        for row in rows
    ]
    current_principal = servicing._summary(current_views, received_on, facility)[
        "remaining_principal_cents"
    ]
    affected = {a["installment_id"] for a in allocations}
    original_by_id = {str(r.id): r for r in rows}
    affected.update(
        r["installment_id"]
        for r in preview
        if (r["amount_cents"], r["principal_cents"])
        != (
            original_by_id[r["installment_id"]].amount_cents,
            original_by_id[r["installment_id"]].principal_cents,
        )
    )
    # A blocked/unconfigured estimate still identifies the installments the
    # report would cover, without pretending that money has been allocated.
    if not allocations:
        budget = amount_cents
        target_rows = (
            sorted(rows, key=lambda r: (r.due_date < received_on, r.due_date))
            if policy["ready"] and not policy["overdue_first"]
            else rows
        )
        for row in target_rows:
            unpaid = max(0, row.amount_cents - servicing._credits(entries.get(row.id, []))[0])
            fee_due = max(0, fees.get(row.id, 0) - components.get(row.id, {}).get("fees", 0))
            if unpaid + fee_due and budget > 0:
                affected.add(str(row.id))
                budget -= unpaid + fee_due
    if extra_to_principal and (remaining or totals["extra_principal"]):
        affected.update(
            str(r.id)
            for r in rows
            if r.due_date > received_on
            and servicing._credits(entries.get(r.id, []))[0] < r.amount_cents
        )
    return {
        "amount_cents": amount_cents,
        "applied_cents": amount_cents - remaining,
        "unapplied_cents": remaining,
        "principal_cents": totals["principal"] + totals["extra_principal"],
        "interest_cents": totals["interest"],
        "fees_cents": totals["fees"],
        "extra_cents": totals["extra_principal"],
        "allocations": allocations,
        "schedule_preview": preview,
        "warnings": warnings,
        "note": "Projected until staff confirms received funds and allocation.",
        "policy_version": policy["version"],
        "projection": True,
        "affected_installment_ids": sorted(affected),
        "next_due_on": open_rows[0][0]["due_date"] if open_rows else None,
        "next_due_cents": open_rows[0][1] if open_rows else 0,
        "maturity_date": preview[-1]["due_date"] if preview else None,
        "projected_payoff_on": open_rows[-1][0]["due_date"] if open_rows else str(received_on),
        "final_payment_cents": open_rows[-1][1] if open_rows else 0,
        "outstanding_principal_cents": max(
            0, current_principal - totals["principal"] - totals["extra_principal"]
        )
        if current_principal is not None
        else None,
    }


async def _revise(db, facility, payment, preview, reason, policy):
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
    before = _snapshot(rows)
    if before == preview:
        return None
    latest = (
        await db.scalars(
            select(LoanScheduleRevision)
            .where(LoanScheduleRevision.facility_id == facility.id)
            .order_by(LoanScheduleRevision.version.desc())
        )
    ).first()
    revision = LoanScheduleRevision(
        facility_id=facility.id,
        payment_id=payment.id,
        version=(latest.version if latest else 0) + 1,
        reason=reason,
        before_schedule=before,
        after_schedule=preview,
        policy_snapshot=policy,
    )
    db.add(revision)
    for row, projected in zip(rows, preview, strict=True):
        if str(row.id) != projected["installment_id"]:
            raise HTTPException(409, "Schedule changed during allocation")
        row.amount_cents, row.principal_cents = (
            projected["amount_cents"],
            projected["principal_cents"],
        )
    # A different economic schedule never inherits authorization from its predecessor.
    from app.services import payments

    plans = (
        await db.scalars(
            select(PrivateFundingPaymentPlan)
            .where(
                PrivateFundingPaymentPlan.servicing_facility_id == facility.id,
                PrivateFundingPaymentPlan.status.in_({"active", "authorized", "paused", "draft"}),
            )
            .with_for_update()
        )
    ).all()
    for plan in plans:
        await payments._supersede_private_plan(db, plan=plan)
    await db.flush()
    return revision.id


async def _apply(db, facility, payment):
    estimate = await estimate_payment(
        db,
        facility,
        amount_cents=payment.amount_cents,
        received_on=payment.received_on,
        extra_to_principal=payment.extra_to_principal,
    )
    policy = await _policy(db, facility)
    payment.policy_id = policy.id if policy else None
    payment.unapplied_cents = estimate["unapplied_cents"]
    payment.status = "unapplied" if payment.unapplied_cents else "applied"
    for allocation in estimate["allocations"]:
        db.add(
            LoanPaymentAllocation(
                payment_id=payment.id,
                policy_id=policy.id if policy else None,
                installment_id=UUID(allocation["installment_id"]),
                component=allocation["component"],
                amount_cents=allocation["amount_cents"],
            )
        )
    revision_id = await _revise(
        db,
        facility,
        payment,
        estimate["schedule_preview"],
        "wire_payment",
        _policy_view(policy, facility),
    )
    await db.flush()
    return {
        **estimate,
        "projection": False,
        "payment_id": str(payment.id),
        "status": payment.status,
        "schedule_revision_id": str(revision_id) if revision_id else None,
    }


async def _payment_view(db, payment):
    allocations = list(
        (
            await db.scalars(
                select(LoanPaymentAllocation).where(LoanPaymentAllocation.payment_id == payment.id)
            )
        ).all()
    )
    return {
        "payment_id": str(payment.id),
        "status": payment.status,
        "amount_cents": payment.amount_cents,
        "applied_cents": payment.amount_cents - payment.unapplied_cents
        if not payment.reversed_at
        else 0,
        "unapplied_cents": payment.unapplied_cents if not payment.reversed_at else 0,
        "allocations": [
            {
                "installment_id": str(a.installment_id),
                "component": a.component,
                "amount_cents": a.amount_cents,
                "policy_id": str(a.policy_id) if a.policy_id else None,
            }
            for a in allocations
        ],
        "projection": False,
    }


async def _require_no_inflight(db, facility, installment_ids):
    from app.services.loan_portal_holds import in_flight_condition

    if not installment_ids:
        return
    in_flight = (
        await db.scalars(
            select(PaymentTransfer.id)
            .join(PaymentInstallment)
            .join(
                ServicingInstallment,
                ServicingInstallment.id == PaymentInstallment.servicing_installment_id,
            )
            .where(
                ServicingInstallment.facility_id == facility.id,
                ServicingInstallment.id.in_([UUID(str(i)) for i in installment_ids]),
                in_flight_condition(),
            )
            .limit(1)
        )
    ).first()
    if in_flight:
        raise HTTPException(
            409, "Reconcile the in-flight ACH transfer before changing this payment"
        )


async def _cancel_covered_local_intents(db, estimate):
    ids = {
        UUID(a["installment_id"])
        for a in estimate["allocations"]
        if a["component"] in {"principal", "interest", "extra_principal"}
    }
    if estimate.get("extra_cents"):
        ids.update(UUID(i) for i in estimate["affected_installment_ids"])
    if not ids:
        return
    for transfer in (
        await db.scalars(
            select(PaymentTransfer)
            .join(PaymentInstallment)
            .where(
                PaymentInstallment.servicing_installment_id.in_(ids),
                PaymentTransfer.status == "authorizing",
                PaymentTransfer.plaid_transfer_id.is_(None),
                PaymentTransfer.submitted_at.is_(None),
            )
            .with_for_update()
        )
    ).all():
        transfer.status, transfer.cancelled_at, transfer.claimed_at = (
            "cancelled",
            datetime.now(UTC),
            None,
        )
        transfer.provider_failure_code = "wire_payment_credited"
        transfer.provider_failure_message = (
            "A confirmed bank transfer superseded this unsent scheduled debit"
        )
    await db.flush()


async def _reconcile_credited_installments(db, facility, allocations):
    from app.services import loan_servicing_payments as servicing

    ids = {
        UUID(a["installment_id"])
        for a in allocations
        if a["component"] in {"principal", "interest"}
    }
    if not ids:
        return
    await db.flush()
    entries = await servicing._entries(db, ids)
    rows = {
        row.id: row
        for row in (
            await db.scalars(select(ServicingInstallment).where(ServicingInstallment.id.in_(ids)))
        ).all()
    }
    plans = set()
    for item in (
        await db.scalars(
            select(PaymentInstallment)
            .where(
                PaymentInstallment.servicing_installment_id.in_(ids),
                PaymentInstallment.status.in_({"scheduled", "processing", "action_required"}),
            )
            .with_for_update()
        )
    ).all():
        paid, pending = servicing._credits(entries.get(item.servicing_installment_id, []))
        if pending or not paid:
            continue
        item.status = (
            "manual_paid"
            if paid >= rows[item.servicing_installment_id].amount_cents
            else "manual_partial"
        )
        plans.add(item.plan_id)
    for plan in (
        await db.scalars(
            select(PrivateFundingPaymentPlan).where(PrivateFundingPaymentPlan.id.in_(plans))
        )
    ).all():
        await servicing.refresh_servicing_plan(db, plan, facility=facility)


async def apply_confirmed_wire(
    db,
    facility,
    *,
    report_id,
    amount_cents,
    received_on,
    reference,
    extra_to_principal=False,
    actor_id=None,
    transfer_method="wire",
):
    kind = "external_ach" if transfer_method == "ach" else "wire"
    facility = await lock_facility(db, facility)
    await db.scalars(
        select(ServicingInstallment)
        .where(ServicingInstallment.facility_id == facility.id)
        .order_by(ServicingInstallment.sequence)
        .with_for_update()
    )
    reference = " ".join(reference.split())
    if not reference or len(reference) > 200:
        raise HTTPException(422, "Record the bank transfer reference")
    existing = (
        await db.scalars(select(LoanPortalPayment).where(LoanPortalPayment.report_id == report_id))
    ).first()
    if existing:
        if (
            existing.facility_id,
            existing.amount_cents,
            existing.received_on,
            existing.reference,
            existing.extra_to_principal,
            existing.source_kind,
        ) != (facility.id, amount_cents, received_on, reference, extra_to_principal, kind):
            raise HTTPException(
                409, "The confirmed report cannot be reused for a different payment"
            )
        return await _payment_view(db, existing)
    duplicate_key = _hash([str(facility.id), "".join(reference.casefold().split())])
    duplicates = (
        await db.scalars(
            select(LoanPortalPayment).where(LoanPortalPayment.duplicate_key == duplicate_key)
        )
    ).first()
    legacy = (
        await db.scalars(
            select(ServicingManualPayment)
            .join(ServicingInstallment)
            .where(ServicingInstallment.facility_id == facility.id)
        )
    ).all()
    if duplicates or any(
        "".join(row.reference.casefold().split()) == "".join(reference.casefold().split())
        for row in legacy
    ):
        raise HTTPException(
            409, "This bank transfer is already recorded. Link the existing receipt instead."
        )
    estimate = await estimate_payment(
        db,
        facility,
        amount_cents=amount_cents,
        received_on=received_on,
        extra_to_principal=extra_to_principal,
    )
    await _require_no_inflight(db, facility, estimate["affected_installment_ids"])
    await _cancel_covered_local_intents(db, estimate)
    payment = LoanPortalPayment(
        facility_id=facility.id,
        report_id=report_id,
        source_kind=kind,
        duplicate_key=duplicate_key,
        amount_cents=amount_cents,
        unapplied_cents=amount_cents,
        received_on=received_on,
        reference=reference,
        extra_to_principal=extra_to_principal,
        status="unapplied",
        recorded_by_user_id=actor_id,
    )
    db.add(payment)
    await db.flush()
    result = await _apply(db, facility, payment)
    await _reconcile_credited_installments(db, facility, result["allocations"])
    return result


async def retry_allocation(db, facility, payment_id, actor_id=None):
    facility = await lock_facility(db, facility)
    payment = (
        await db.scalars(
            select(LoanPortalPayment)
            .where(LoanPortalPayment.id == payment_id, LoanPortalPayment.facility_id == facility.id)
            .with_for_update()
        )
    ).first()
    if payment is None:
        raise HTTPException(404, "Payment not found")
    if payment.reversed_at or not payment.unapplied_cents:
        return await _payment_view(db, payment)
    # A partial prior allocation is retained and only its unapplied remainder is retried.
    remainder = payment.unapplied_cents
    estimate = await estimate_payment(
        db,
        facility,
        amount_cents=remainder,
        received_on=payment.received_on,
        extra_to_principal=payment.extra_to_principal,
    )
    await _require_no_inflight(db, facility, estimate["affected_installment_ids"])
    await _cancel_covered_local_intents(db, estimate)
    policy = await _policy(db, facility)
    if payment.policy_id is None and policy:
        payment.policy_id = policy.id
    for a in estimate["allocations"]:
        db.add(
            LoanPaymentAllocation(
                payment_id=payment.id,
                policy_id=policy.id if policy else None,
                installment_id=UUID(a["installment_id"]),
                component=a["component"],
                amount_cents=a["amount_cents"],
            )
        )
    payment.unapplied_cents = estimate["unapplied_cents"]
    payment.status = "unapplied" if payment.unapplied_cents else "applied"
    await _revise(
        db,
        facility,
        payment,
        estimate["schedule_preview"],
        "allocation_completed",
        await get_policy(db, facility),
    )
    await db.flush()
    await _reconcile_credited_installments(db, facility, estimate["allocations"])
    return await _payment_view(db, payment)


async def reverse_payment(db, facility, payment_id, reason, actor_id=None):
    facility = await lock_facility(db, facility)
    payment = (
        await db.scalars(
            select(LoanPortalPayment)
            .where(LoanPortalPayment.id == payment_id, LoanPortalPayment.facility_id == facility.id)
            .with_for_update()
        )
    ).first()
    if payment is None:
        raise HTTPException(404, "Payment not found")
    if not reason.strip():
        raise HTTPException(422, "Record why this payment is reversed")
    if payment.reversed_at:
        return await _payment_view(db, payment)
    rows, entries, _components, _fees = await _state(db, facility)
    allocations = list(
        (
            await db.scalars(
                select(LoanPaymentAllocation).where(LoanPaymentAllocation.payment_id == payment.id)
            )
        ).all()
    )
    extra = sum(a.amount_cents for a in allocations if a.component == "extra_principal")
    affected = {a.installment_id for a in allocations}
    if extra:
        affected.update(r.id for r in rows if r.due_date > payment.received_on)
    await _require_no_inflight(db, facility, affected)
    preview = None
    if extra:
        extra_policy_id = next(
            (a.policy_id for a in allocations if a.component == "extra_principal"),
            payment.policy_id,
        )
        policy = await db.get(LoanPaymentPolicy, extra_policy_id) if extra_policy_id else None
        if policy is None or policy.terms_sha256 != _hash(facility.terms):
            raise HTTPException(
                409, "Review the changed loan terms before reversing the principal adjustment"
            )
        try:
            preview = recalculate_remaining_schedule(
                facility,
                rows,
                entries,
                [],
                extra_cents=-extra,
                received_on=payment.received_on,
                method=policy.settings["extra_principal_method"],
            )
        except ValueError as exc:
            raise HTTPException(
                409, f"Review the revised schedule before reversing: {exc}"
            ) from exc
    payment.reversed_at, payment.reversed_by_user_id = datetime.now(UTC), actor_id
    payment.reversal_reason, payment.status = reason.strip(), "reversed"
    if preview:
        await _revise(
            db, facility, payment, preview, "payment_reversed", _policy_view(policy, facility)
        )
    from app.services import loan_servicing_payments as servicing

    for plan in (
        await db.scalars(
            select(PrivateFundingPaymentPlan).where(
                PrivateFundingPaymentPlan.servicing_facility_id == facility.id
            )
        )
    ).all():
        await servicing.refresh_servicing_plan(db, plan, facility=facility, returned=True)
    await db.flush()
    return await _payment_view(db, payment)


async def overview(db, facility):
    payments = list(
        (
            await db.scalars(
                select(LoanPortalPayment)
                .where(LoanPortalPayment.facility_id == facility.id)
                .order_by(LoanPortalPayment.created_at.desc())
            )
        ).all()
    )
    return {
        "policy": await get_policy(db, facility),
        "unapplied_cents": sum(p.unapplied_cents for p in payments if not p.reversed_at),
        "payments": [
            {
                **await _payment_view(db, p),
                "report_id": str(p.report_id)
                if p.source_kind in {"wire", "external_ach"}
                else None,
                "source_kind": p.source_kind,
                "received_on": str(p.received_on),
                "reference": p.reference,
            }
            for p in payments
        ],
    }


async def apply_external_receipt(
    db, facility, *, source_kind, source_id, amount_cents, received_on, reference, actor_id=None
):
    """New legacy/ACH receipts use the same configured rule; history is untouched.

    Caller already holds the facility/ACH transaction locks. The new source link
    is flushed before reading balances so its original raw credit is suppressed.
    """
    policy = await get_policy(db, facility)
    if not policy["ready"]:
        return None
    if source_kind not in {"legacy_manual", "ach"}:
        raise ValueError("Unsupported external servicing receipt")
    existing = (
        await db.scalars(
            select(LoanPortalPayment).where(
                LoanPortalPayment.source_kind == source_kind,
                LoanPortalPayment.source_id == source_id,
            )
        )
    ).first()
    if existing:
        return await _payment_view(db, existing)
    payment = LoanPortalPayment(
        facility_id=facility.id,
        report_id=source_id,
        source_kind=source_kind,
        source_id=source_id,
        duplicate_key=_hash([source_kind, str(source_id)]),
        amount_cents=amount_cents,
        unapplied_cents=amount_cents,
        received_on=received_on,
        reference=reference,
        extra_to_principal=False,
        status="unapplied",
        recorded_by_user_id=actor_id,
    )
    db.add(payment)
    await db.flush()
    return await _apply(db, facility, payment)


async def reverse_external_receipt(db, *, source_kind, source_id, reason, reversed_at=None):
    payment = (
        await db.scalars(
            select(LoanPortalPayment)
            .where(
                LoanPortalPayment.source_kind == source_kind,
                LoanPortalPayment.source_id == source_id,
            )
            .with_for_update()
        )
    ).first()
    if payment and not payment.reversed_at:
        # External receipts never create extra-principal revisions; reverse the
        # original component entries by changing their retained source state.
        payment.reversed_at, payment.status = reversed_at or datetime.now(UTC), "reversed"
        payment.reversal_reason = reason
        await db.flush()


async def managed_source_ids(db, kind, ids):
    if not ids:
        return set()
    return set(
        (
            await db.scalars(
                select(LoanPortalPayment.source_id).where(
                    LoanPortalPayment.source_kind == kind, LoanPortalPayment.source_id.in_(ids)
                )
            )
        ).all()
    )


async def fee_credits(db, facility_id):
    result = defaultdict(int)
    rows = (
        await db.execute(
            select(LoanPaymentAllocation.installment_id, LoanPaymentAllocation.amount_cents)
            .join(LoanPortalPayment)
            .where(
                LoanPortalPayment.facility_id == facility_id,
                LoanPortalPayment.reversed_at.is_(None),
                LoanPaymentAllocation.component == "fees",
            )
        )
    ).all()
    for installment_id, amount in rows:
        result[installment_id] += amount
    return result


async def credit_entries(db, installment_ids):
    result = defaultdict(list)
    if not installment_ids:
        return result
    records = (
        await db.execute(
            select(LoanPaymentAllocation, LoanPortalPayment)
            .join(LoanPortalPayment)
            .where(LoanPaymentAllocation.installment_id.in_(installment_ids))
        )
    ).all()
    for allocation, payment in records:
        active = payment.reversed_at is None
        from app.services.payments import FIRM_TIMEZONE

        result[allocation.installment_id].append(
            {
                "id": allocation.id,
                "payment_id": payment.id,
                "installment_id": allocation.installment_id,
                "method": {
                    "wire": "wire",
                    "external_ach": "external_ach",
                    "legacy_manual": "manual",
                    "ach": "plaid_ach",
                }[payment.source_kind],
                "allocation_managed": True,
                "receipt_id": payment.source_id or payment.id,
                "amount_cents": allocation.amount_cents,
                "credited_cents": allocation.amount_cents
                if active and allocation.component in {"principal", "interest"}
                else 0,
                "cash_credited_cents": allocation.amount_cents if active else 0,
                "principal_credit_cents": allocation.amount_cents
                if active and allocation.component in {"principal", "extra_principal"}
                else 0,
                "extra_principal_cents": allocation.amount_cents
                if active and allocation.component == "extra_principal"
                else 0,
                "component": allocation.component,
                "status": ("funds_available" if payment.source_kind == "ach" else "received")
                if active
                else "returned",
                "date": payment.received_on
                if active
                else payment.reversed_at.astimezone(FIRM_TIMEZONE).date(),
                "received_on": payment.received_on,
                "reversed_at": payment.reversed_at,
                "reference": payment.reference,
            }
        )
    return result
