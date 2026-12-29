"""The contractual loan schedule and its cash ledger. Creating a schedule never initiates a debit."""

from __future__ import annotations

import asyncio
import hashlib
import io
from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import batched

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.bucket import BucketFile
from app.models.coverage_closing import CoverageClosing
from app.models.loan_collection import LoanCollectionPolicy
from app.models.payments import (
    PaymentInstallment,
    PaymentRefund,
    PaymentTransfer,
    PrivateFundingPaymentPlan,
    ServicingInstallment,
    ServicingManualPayment,
)
from app.models.production_package import ProductionPackage, ProductionTermSheet
from app.services import loan_schedule
from app.services import payments as pay
from app.services.payment_authorization import _private_s3_client
from app.services.production_term_structure import CADENCE_PERIODS_PER_YEAR, period_count
from app.services.upload_validation import DEFAULT_MAX_UPLOAD_BYTES

PENDING = pay.PROCESSING_TRANSFER_STATUSES | {"action_required"}
MANUAL_STATES = {"manual_paid", "manual_partial", "refinanced", "credited_elsewhere"}


def _cents(value):
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _due_dates(first, count, frequency):
    current = first
    for index in range(count):
        if frequency == "daily":
            current = pay.next_banking_day(first if index == 0 else current + timedelta(days=1))
        elif frequency in {"weekly", "biweekly"}:
            current = first + timedelta(days=index * (7 if frequency == "weekly" else 14))
        elif frequency in {"monthly", "quarterly", "annually"}:
            current = pay._add_months(
                first, index * {"monthly": 1, "quarterly": 3, "annually": 12}[frequency]
            )
        elif frequency == "semimonthly":
            if index:
                current = (
                    current.replace(day=15)
                    if current.day < 15
                    else pay._add_months(current.replace(day=1), 1)
                )
        else:
            raise ValueError("Record an explicit supported payment cadence on the term sheet")
        yield current


def build_contractual_schedule(facility):
    terms = facility.terms
    frozen = terms.get("production_schedule") or {}
    try:
        if (
            not facility.first_payment_date
            or not facility.closing_date
            or facility.first_payment_date <= facility.closing_date
        ):
            raise ValueError("Record a first payment date after closing")
        if (
            frozen.get("first_payment_date")
            and str(frozen["first_payment_date"]) != facility.first_payment_date.isoformat()
        ):
            raise ValueError("First payment date must match the signed term sheet")
        if frozen.get("rate_structure") in {"variable", "custom"} and not frozen.get(
            "lender_payment_override"
        ):
            raise ValueError(
                "Record a fixed contractual payment schedule before closing variable-payment terms"
            )
        frequency = str(
            frozen.get("payment_frequency") or terms.get("repayment_frequency") or "monthly"
        )
        if frequency == "custom":
            frequency = (
                str(
                    frozen.get("custom_payment_frequency")
                    or terms.get("custom_payment_frequency")
                    or ""
                )
                .lower()
                .replace(" ", "")
                .replace("-", "")
            )
            frequency = {"twiceamonth": "semimonthly", "annual": "annually"}.get(
                frequency, frequency
            )
        ppy = float(terms["payments_per_year"])
        if ppy != {
            **CADENCE_PERIODS_PER_YEAR,
            "semimonthly": 24,
            "quarterly": 4,
            "annually": 1,
        }.get(frequency):
            raise ValueError("Payment cadence and periods per year must agree")
        structure = terms.get("structure")
        if structure not in loan_schedule.STRUCTURES:
            raise ValueError("Record a supported repayment structure on the term sheet")
        if not terms.get("term_months") or terms.get("rate_pct") is None:
            raise ValueError("Record the maturity and contractual rate on the term sheet")
        schedule = loan_schedule.build_schedule(
            frozen.get("payment_basis_amount") or terms["amount"],
            frozen.get("effective_rate_pct")
            if frozen.get("effective_rate_pct") is not None
            else terms["rate_pct"],
            terms["term_months"],
            structure=structure,
            interest_only_months=terms.get("interest_only_months") or 0,
            periods_per_year=ppy,
            repayment_config=terms.get("repayment_config"),
        )
        if not schedule or not schedule["rows"]:
            raise ValueError("Record a complete repayment schedule on the term sheet")
        amounts = [_cents(row["cash_payment"]) for row in schedule["rows"]]
        principals = [_cents(row["total_principal"]) for row in schedule["rows"]]
        if frozen and not terms.get("repayment_config"):
            # Production terms can use a disclosed periodic override, balloon or IO step-up.
            # Take the signed payment amounts and assign rounding residue to the last cash flow.
            count = int(frozen["payment_count"])
            if not 0 < count <= loan_schedule.MAX_PERIODS:
                raise ValueError("Invalid contractual payment count")
            periodic = _cents(frozen["periodic_payment"])
            fixed = [periodic] * count
            if frozen.get("repayment_structure") == "interest_only_then_amortizing":
                io_count = period_count(int(terms["interest_only_months"]), ppy)
                if not 0 < io_count < count or frozen.get("post_io_payment") is None:
                    raise ValueError("Record both payment phases before closing")
                fixed[io_count:] = [_cents(frozen["post_io_payment"])] * (count - io_count)
            fixed[-1] = _cents(frozen["total_repayment"]) - sum(fixed[:-1])
            if fixed != amounts or _cents(
                frozen.get("payment_basis_amount") or terms["amount"]
            ) != _cents(terms["amount"]):
                principals = [None] * count
            amounts = fixed
        if any(amount < 0 for amount in amounts) or not any(amounts):
            raise ValueError("The recorded payments must form a positive repayment schedule")
        rows = [
            ServicingInstallment(
                facility_id=facility.id,
                sequence=i,
                due_date=due,
                amount_cents=amount,
                principal_cents=principal,
            )
            for i, (due, amount, principal) in enumerate(
                zip(
                    _due_dates(facility.first_payment_date, len(amounts), frequency),
                    amounts,
                    principals,
                    strict=True,
                ),
                1,
            )
        ]
        if terms.get("maturity_date_mode") == "manual" and terms.get("maturity_date"):
            maturity = date.fromisoformat(str(terms["maturity_date"]))
            previous_due = rows[-2].due_date if len(rows) > 1 else facility.closing_date
            if maturity <= previous_due or maturity < facility.first_payment_date:
                raise ValueError(
                    "The contractual maturity conflicts with the first payment date or prior installment"
                )
            rows[-1].due_date = maturity
        return rows
    except (ArithmeticError, KeyError, ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, f"Cannot build the recorded loan schedule. {exc}") from exc


def _plan_matches(plan, facility):
    if (
        facility.profile_id != plan.application_profile_id
        or not facility.creditor_name
        or plan.creditor_name.strip().casefold() != facility.creditor_name.strip().casefold()
    ):
        return False
    if getattr(plan, "filed_contract_id", None):
        snapshot = plan.schedule_snapshot or {}
        return (
            facility.term_kind == "application_term_sheet" and plan.servicing_facility_id == facility.id
            and snapshot.get("application_term_sheet_id") == str(facility.term_sheet_id)
            and snapshot.get("application_term_sheet_version") == facility.term_sheet_version
        )
    if facility.term_kind == "production_term_sheet":
        return (
            (facility.terms.get("funder_name") or "").strip().casefold()
            == plan.creditor_name.strip().casefold()
            and facility.term_sheet_id == plan.production_term_sheet_id
            and facility.term_sheet_version == plan.production_term_sheet_version
        )
    return (
        facility.servicing_agreement_id == plan.production_term_sheet_id
        and facility.servicing_agreement_version == plan.production_term_sheet_version
        and facility.servicing_agreement_package_revision_id == plan.production_package_revision_id
        and facility.servicing_agreement_sha256 == plan.agreement_sha256
    )


async def servicing_facility_for_sheet(db, profile_id, sheet_id, *, lock=False):
    query = select(CoverageClosing).where(
        CoverageClosing.profile_id == profile_id,
        CoverageClosing.status == "closed",
        or_(
            and_(
                CoverageClosing.term_kind == "production_term_sheet",
                CoverageClosing.term_sheet_id == sheet_id,
            ),
            CoverageClosing.servicing_agreement_id == sheet_id,
        ),
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await db.scalars(query)).one_or_none()


async def _installments(db, ids, *, lock=False):
    query = (
        select(ServicingInstallment)
        .where(ServicingInstallment.facility_id.in_(ids))
        .order_by(ServicingInstallment.facility_id, ServicingInstallment.sequence)
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return list((await db.scalars(query)).all())


async def _ach_rows(db, ids, *, lock=False):
    query = (
        select(PaymentInstallment)
        .where(PaymentInstallment.servicing_installment_id.in_(ids))
        .order_by(PaymentInstallment.id)
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return list((await db.scalars(query)).all())


async def _bind(db, plan, contractual, ach, *, new_plan):
    if (
        not contractual
        or len(contractual) != len(ach)
        or any(
            raw.sequence != row.sequence
            or pay.next_banking_day(raw.due_date) != row.due_date
            or raw.amount_cents != row.amount_cents
            for raw, row in zip(contractual, ach, strict=True)
        )
    ):
        raise HTTPException(
            409,
            "ACH schedule differs from the signed closing schedule. Review the amount, first date and cadence.",
        )
    facility_id = contractual[0].facility_id
    if plan.servicing_facility_id not in (None, facility_id):
        raise HTTPException(409, "This collection plan is assigned to a different loan")
    plan.servicing_facility_id = facility_id
    if new_plan:
        receipts = await _entries(db, [r.id for r in contractual])
    for raw, installment in zip(contractual, ach, strict=True):
        if installment.servicing_installment_id not in (None, raw.id):
            raise HTTPException(409, "ACH installment already belongs to another loan")
        if new_plan:
            paid, processing = _credits(receipts.get(raw.id, []))
            if processing:
                raise HTTPException(
                    409,
                    "Reconcile the existing ACH transfer before preparing another collection schedule",
                )
            if paid:
                installment.status = "credited_elsewhere"
        installment.servicing_installment_id = raw.id


async def initialize_servicing_schedule(db: AsyncSession, facility):
    if await _installments(db, [facility.id]):
        return
    rows = build_contractual_schedule(facility)
    db.add_all(rows)
    await db.flush()
    if facility.term_kind == "production_term_sheet":
        if (
            await db.scalars(
                select(CoverageClosing.id).where(
                    CoverageClosing.servicing_agreement_id == facility.term_sheet_id
                )
            )
        ).first():
            raise HTTPException(409, "This agreement already services another closed loan")
        plans = (
            await db.scalars(
                select(PrivateFundingPaymentPlan)
                .where(
                    PrivateFundingPaymentPlan.application_profile_id == facility.profile_id,
                    PrivateFundingPaymentPlan.production_term_sheet_id == facility.term_sheet_id,
                    PrivateFundingPaymentPlan.production_term_sheet_version
                    == facility.term_sheet_version,
                )
                .order_by(PrivateFundingPaymentPlan.version)
                .with_for_update()
            )
        ).all()
        await _bind_existing_plans(db, facility, rows, plans)


async def _bind_existing_plans(db, facility, rows, plans):
    for plan in plans:
        if not _plan_matches(plan, facility):
            raise HTTPException(409, "A collection plan is bound to another agreement revision")
        ach = (
            await db.scalars(
                select(PaymentInstallment)
                .where(PaymentInstallment.plan_id == plan.id)
                .order_by(PaymentInstallment.sequence)
                .with_for_update()
            )
        ).all()
        await _bind(db, plan, rows, ach, new_plan=False)
    if plans:
        # A replacement plan may coexist with receipts on an earlier version or manual payments.
        await db.flush()
        entries = await _entries(db, [r.id for r in rows])
        for item in await _ach_rows(db, list(entries)):
            paid, processing = _credits(entries[item.servicing_installment_id])
            if item.status == "scheduled" and (paid or processing):
                item.status = "credited_elsewhere"


async def bind_new_ach_plan(db, plan, ach):
    facility = await servicing_facility_for_sheet(
        db, plan.application_profile_id, plan.production_term_sheet_id, lock=True
    )
    if facility:
        if not _plan_matches(plan, facility) or facility.refinanced_by_id:
            raise HTTPException(
                409,
                "This loan is refinanced or the authorized term version differs from the closing",
            )
        rows = await _installments(db, [facility.id], lock=True)
        await _bind(db, plan, rows, ach, new_plan=True)


async def _entries(db, ids):
    result = defaultdict(list)
    if not ids:
        return result
    from app.services.servicing_economics import credit_entries

    for installment_id, credits in (await credit_entries(db, ids)).items():
        result[installment_id].extend(credits)
    from app.services.loan_portal_allocation import credit_entries as portal_credit_entries
    for installment_id, credits in (await portal_credit_entries(db, ids)).items():
        result[installment_id].extend(credits)
    manual = (
        await db.execute(
            select(ServicingManualPayment, BucketFile.bucket_id)
            .outerjoin(BucketFile, BucketFile.id == ServicingManualPayment.pdf_bucket_file_id)
            .where(ServicingManualPayment.installment_id.in_(ids))
        )
    ).all()
    from app.services.loan_portal_allocation import managed_source_ids
    managed_manual = await managed_source_ids(db, "legacy_manual", [r.id for r, _bucket in manual])
    for receipt, bucket_id in manual:
        if receipt.id in managed_manual:
            continue
        result[receipt.installment_id].append(
            dict(
                id=receipt.id,
                installment_id=receipt.installment_id,
                method="manual",
                amount_cents=receipt.amount_cents,
                credited_cents=receipt.amount_cents,
                status="received",
                date=receipt.received_on,
                reference=receipt.reference,
                pdf_bucket_file_id=receipt.pdf_bucket_file_id,
                bucket_id=bucket_id,
            )
        )
    refunds = (
        select(PaymentRefund.transfer_id, func.sum(PaymentRefund.amount_cents).label("refunded"))
        .join(PaymentTransfer, PaymentTransfer.id == PaymentRefund.transfer_id)
        .join(PaymentInstallment, PaymentInstallment.id == PaymentTransfer.installment_id)
        .where(
            PaymentInstallment.servicing_installment_id.in_(ids),
            PaymentRefund.status.in_(pay.REFUND_COMPLETED_STATUSES),
        )
        .group_by(PaymentRefund.transfer_id)
        .subquery()
    )
    transfers = (
        await db.execute(
            select(PaymentInstallment.servicing_installment_id, PaymentTransfer, refunds.c.refunded)
            .select_from(PaymentInstallment)
            .join(PaymentTransfer, PaymentTransfer.installment_id == PaymentInstallment.id)
            .outerjoin(refunds, refunds.c.transfer_id == PaymentTransfer.id)
            .where(PaymentInstallment.servicing_installment_id.in_(ids))
        )
    ).all()
    managed_ach = await managed_source_ids(db, "ach", [transfer.id for _row, transfer, _refund in transfers])
    for row_id, transfer, refunded in transfers:
        if transfer.id in managed_ach:
            continue
        credited = (
            max(0, transfer.amount_cents - int(refunded or 0))
            if transfer.status == pay.COLLECTED_TRANSFER_STATUS
            else 0
        )
        event = transfer.returned_at or transfer.funds_available_at or transfer.created_at
        result[row_id].append(
            dict(
                id=transfer.id,
                installment_id=row_id,
                method="plaid_ach",
                amount_cents=transfer.amount_cents,
                refunded_cents=int(refunded or 0),
                credited_cents=credited,
                status=transfer.status,
                date=event.astimezone(pay.FIRM_TIMEZONE).date(),
                reference=transfer.plaid_transfer_id,
            )
        )
    return result


def _credits(entries):
    return sum(e["credited_cents"] for e in entries), any(e["status"] in PENDING for e in entries)


async def servicing_collection_blocker(db, installment, *, ignore_transfer_id=None):
    """A late Plaid event can change ACH row status. Always check actual receipts before charging."""
    if installment.status in MANUAL_STATES:
        return "A manual receipt, earlier credit or refinance payoff prevents this debit"
    row_id = getattr(installment, "servicing_installment_id", None)
    if not row_id:
        return None
    from app.services.loan_portal_holds import active_hold
    if await active_hold(db, row_id):
        transfer = await db.get(PaymentTransfer, ignore_transfer_id) if ignore_transfer_id else None
        if transfer is None or pay._transfer_is_locally_cancellable(transfer):
            return "A customer wire report holds this scheduled debit until staff resolves it"
    # Callers lock the ACH installment; manual reports and refinance lock the same row before posting.
    records = (await _entries(db, [row_id]))[row_id]
    paid, pending = _credits([e for e in records if e["id"] != ignore_transfer_id])
    if paid or pending:
        return "Reconcile the earlier receipt or ACH attempt before collecting this installment"
    return None


def _installment_view(row, entries, as_of, refinanced):
    paid, processing = _credits(entries)
    unpaid = max(0, row.amount_cents - paid)
    remaining = 0 if refinanced else unpaid
    late_days = max(0, (as_of - row.due_date).days) if remaining else 0
    if refinanced and unpaid:
        status = "refinanced"
    elif not remaining:
        status = "paid"
    elif processing:
        status = "processing"
    elif late_days:
        status = "overdue"
    elif paid:
        status = "partial"
    elif row.due_date == as_of:
        status = "due_today"
    else:
        status = "upcoming"
    blocker = (
        "This loan was refinanced"
        if refinanced
        else "This installment is paid"
        if not remaining
        else "Reconcile the pending ACH transfer before recording a manual payment"
        if processing
        else None
    )
    return dict(
        id=row.id,
        sequence=row.sequence,
        due_date=row.due_date,
        amount_cents=row.amount_cents,
        principal_cents=row.principal_cents,
        allocated_principal_cents=sum(e.get("principal_credit_cents", 0) for e in entries),
        allocated_regular_cents=sum(e["credited_cents"] for e in entries if e.get("allocation_managed")),
        extra_principal_cents=sum(e.get("extra_principal_cents", 0) for e in entries),
        paid_cents=paid,
        remaining_cents=remaining,
        refinanced_cents=unpaid if refinanced else 0,
        status=status,
        days_past_due=late_days,
        can_record_manual=not blocker,
        manual_blocker=blocker,
    )


def _summary(rows, today, facility):
    open_rows = [r for r in rows if r["remaining_cents"]]
    late = [r for r in open_rows if r.get("is_late", r["due_date"] < today)]
    principal = _cents(facility.terms["amount"]) if rows else None
    for row in rows:
        received, scheduled = row["paid_cents"], row["principal_cents"]
        if row.get("allocated_principal_cents") or row.get("allocated_regular_cents"):
            principal -= row.get("allocated_principal_cents", 0)
            received -= row.get("allocated_regular_cents", 0)
        if not received or scheduled == 0:
            continue
        if scheduled is None or (row["remaining_cents"] and scheduled != row["amount_cents"]):
            # A partial mixed payment needs an explicit lender allocation to determine principal.
            principal = None
            break
        principal -= min(received, scheduled)
    return dict(
        scheduled_cents=sum(r["amount_cents"] for r in rows),
        paid_cents=sum(r["paid_cents"] + r.get("extra_principal_cents", 0) for r in rows),
        remaining_scheduled_cents=sum(r["remaining_cents"] for r in open_rows),
        refinanced_cents=sum(r["refinanced_cents"] for r in rows),
        past_due_cents=sum(r["remaining_cents"] for r in late),
        past_due_count=len(late),
        next_due_date=open_rows[0]["due_date"] if open_rows else None,
        next_due_cents=open_rows[0]["remaining_cents"] if open_rows else 0,
        oldest_past_due_date=late[0]["due_date"] if late else None,
        installment_count=len(rows),
        last_due_date=rows[-1]["due_date"] if rows else None,
        due_this_month_cents=sum(
            r["remaining_cents"]
            for r in open_rows
            if (r["due_date"].year, r["due_date"].month) == (today.year, today.month)
        ),
        remaining_principal_cents=(
            0 if rows and not open_rows else None if principal is None else max(0, principal)
        ),
    )


async def _views(db, facilities, today):
    ids = {f.id: f for f in facilities}
    entries = defaultdict(list)
    views = defaultdict(list)
    for facility_batch in batched(ids, 500):
        rows = await _installments(db, facility_batch)
        for batch in batched(rows, 1000):
            receipts = await _entries(db, [r.id for r in batch])
            entries.update(receipts)
            for row in batch:
                views[row.facility_id].append(
                    _installment_view(
                        row, receipts[row.id], today, ids[row.facility_id].refinanced_by_id
                    )
                )
    if ids:
        from app.services.loan_collection import apply_late_threshold, settings_for

        for facility_batch in batched(ids, 500):
            policies = (await db.scalars(select(LoanCollectionPolicy).where(
                LoanCollectionPolicy.facility_id.in_(facility_batch)
            ))).all()
            for policy in policies:
                apply_late_threshold(views[policy.facility_id], settings_for(policy), today)
    return views, entries


async def servicing_summaries(db, facilities, as_of=None):
    today = as_of or pay._firm_today()
    views, _ = await _views(db, facilities, today)
    return {f.id: _summary(views[f.id], today, f) for f in facilities}


async def refresh_servicing_plan(db, plan, *, facility=None, returned=False):
    """Set the next authorized collection date. Completion requires full cash settlement."""
    if plan.status in {"cancelled", "superseded"}:
        return
    if facility is None:
        facility = await db.get(CoverageClosing, plan.servicing_facility_id)
    if not facility or facility.refinanced_by_id:
        return
    views, _ = await _views(db, [facility], pay._firm_today())
    rows = views[facility.id]
    due_dates = dict(
        (
            await db.execute(
                select(PaymentInstallment.status, func.min(PaymentInstallment.due_date))
                .where(
                    PaymentInstallment.plan_id == plan.id,
                    PaymentInstallment.status.in_({"scheduled", "processing"}),
                )
                .group_by(PaymentInstallment.status)
            )
        ).all()
    )
    next_date = due_dates.get("scheduled")
    state = plan.status
    if rows and all(row["remaining_cents"] == 0 for row in rows):
        state, next_date = "completed", None
    elif returned or (state == "active" and not due_dates):
        state = "paused"
    if (plan.status, plan.next_due_date) != (state, next_date):
        if state == "paused":
            plan.paused_at = pay._now()
        plan.status, plan.next_due_date = state, next_date
        plan.record_version += 1


async def settle_refinanced_facility(db, facility, *, closing_id):
    closing = await db.get(CoverageClosing, closing_id)
    if (
        not closing
        or closing.id == facility.id
        or closing.profile_id != facility.profile_id
        or not closing.closing_date
    ):
        raise HTTPException(409, "A closing for the same business is required to settle this loan")
    if facility.refinanced_by_id == closing.id:
        return
    if (
        facility.refinanced_by_id
        or facility.status != "closed"
        or closing.closing_date < facility.closing_date
    ):
        raise HTTPException(409, "This loan cannot be settled by this closing")
    rows = await _installments(db, [facility.id], lock=True)
    ids = [r.id for r in rows]
    linked = await _ach_rows(db, ids, lock=True)
    entries = await _entries(db, ids)
    if any(_credits(events)[1] for events in entries.values()):
        raise HTTPException(409, "Reconcile pending ACH collections before refinancing this loan")
    for ach in linked:
        if ach.status not in {"completed", "cancelled"}:
            ach.status = "refinanced"
    plan_ids = {item.plan_id for item in linked}
    if plan_ids:
        for plan in (
            await db.scalars(
                select(PrivateFundingPaymentPlan)
                .where(PrivateFundingPaymentPlan.id.in_(plan_ids))
                .with_for_update()
            )
        ).all():
            if plan.status in {"draft", "authorized", "active", "paused"}:
                plan.status = "cancelled"
                plan.record_version += 1
                plan.next_due_date = None
    facility.refinanced_by_id = closing.id
    facility.refinanced_on = closing.closing_date
    facility.revision += 1


def read_private_pdf(file, *, version_id, expected_hash=None):
    if not file.s3_key or file.size_bytes > DEFAULT_MAX_UPLOAD_BYTES:
        raise HTTPException(422, "Choose a PDF document of 100 MB or less")
    params = {"Bucket": get_settings().s3_bucket, "Key": file.s3_key}
    if version_id:
        params["VersionId"] = version_id
    try:
        obj = _private_s3_client().get_object(**params)
        body = obj["Body"]
        try:
            data = body.read(DEFAULT_MAX_UPLOAD_BYTES + 1)
        finally:
            body.close()
    except Exception as exc:
        raise HTTPException(
            503, "Private document storage is unavailable. Retry after the upload finishes."
        ) from exc
    digest = hashlib.sha256(data).hexdigest()
    if expected_hash and digest != expected_hash:
        raise HTTPException(409, "The PDF differs from its recorded content")
    if len(data) > DEFAULT_MAX_UPLOAD_BYTES or not data.startswith(b"%PDF-"):
        raise HTTPException(422, "Attach a readable PDF document of 100 MB or less")
    from pypdf import PdfReader

    try:
        if not len(PdfReader(io.BytesIO(data)).pages):
            raise ValueError("empty PDF")
    except Exception as exc:
        raise HTTPException(
            422, "Attach a readable PDF document containing at least one page"
        ) from exc
    return data, digest, obj.get("VersionId") or version_id


async def record_manual(db, facility, profile, installment_id, payload, user):
    pay.require_manager(user)
    row = (
        await db.scalars(
            select(ServicingInstallment)
            .where(
                ServicingInstallment.id == installment_id,
                ServicingInstallment.facility_id == facility.id,
            )
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "Loan installment not found")
    replay = (
        await db.scalars(
            select(ServicingManualPayment).where(
                ServicingManualPayment.idempotency_key == payload.idempotency_key
            )
        )
    ).one_or_none()
    fields = dict(
        installment_id=row.id,
        amount_cents=payload.amount_cents,
        received_on=payload.received_on,
        reference=payload.reference,
        pdf_bucket_file_id=payload.pdf_bucket_file_id,
    )
    if replay:
        if any(getattr(replay, key) != value for key, value in fields.items()):
            raise HTTPException(409, "Payment reference was reused for a different report")
        return
    today = pay._firm_today()
    if not facility.closing_date <= payload.received_on <= today:
        raise HTTPException(422, "Receipt date must be between the closing date and today")
    linked = await _ach_rows(db, [row.id], lock=True)
    view = _installment_view(
        row, (await _entries(db, [row.id]))[row.id], today, facility.refinanced_by_id
    )
    if not view["can_record_manual"]:
        raise HTTPException(409, view["manual_blocker"])
    if payload.amount_cents > view["remaining_cents"]:
        raise HTTPException(422, "Payment exceeds the outstanding installment amount")
    from app.models.loan_portal_payments import LoanPortalPayment
    portal_receipts = (await db.scalars(select(LoanPortalPayment).where(
        LoanPortalPayment.facility_id == facility.id))).all()
    if any("".join(p.reference.casefold().split()) == "".join(payload.reference.casefold().split()) for p in portal_receipts):
        raise HTTPException(409, "This bank transfer is already recorded through the customer portal")
    file = (
        await db.scalars(
            select(BucketFile)
            .where(
                BucketFile.id == payload.pdf_bucket_file_id,
                BucketFile.bucket_id == profile.primary_bucket_id,
                BucketFile.deleted_at.is_(None),
                BucketFile.status == "uploaded",
            )
            .with_for_update()
        )
    ).one_or_none()
    if not file:
        raise HTTPException(422, "Attach an uploaded PDF from this business's bucket")
    _, digest, version = await asyncio.to_thread(
        read_private_pdf, file, version_id=file.s3_version_id, expected_hash=file.content_hash
    )
    if (
        await db.scalars(
            select(ServicingManualPayment.id).where(
                ServicingManualPayment.installment_id == row.id,
                ServicingManualPayment.pdf_sha256 == digest,
                ServicingManualPayment.amount_cents == payload.amount_cents,
                ServicingManualPayment.received_on == payload.received_on,
                ServicingManualPayment.reference == payload.reference,
            )
        )
    ).first():
        raise HTTPException(409, "This payment and receipt have already been recorded")
    receipt = ServicingManualPayment(
        **fields,
        pdf_sha256=digest,
        pdf_version_id=version,
        recorded_by_user_id=user.id,
        idempotency_key=payload.idempotency_key,
    )
    db.add(receipt)
    for item in linked:
        if item.status not in {"completed", "cancelled"}:
            item.status = (
                "manual_paid"
                if payload.amount_cents == view["remaining_cents"]
                else "manual_partial"
            )
    await db.flush()
    from app.services.loan_portal_allocation import apply_external_receipt
    await apply_external_receipt(db, facility, source_kind="legacy_manual", source_id=receipt.id,
        amount_cents=receipt.amount_cents, received_on=receipt.received_on, reference=receipt.reference, actor_id=user.id)
    if linked:
        plans = (
            await db.scalars(
                select(PrivateFundingPaymentPlan)
                .where(
                    PrivateFundingPaymentPlan.id.in_({item.plan_id for item in linked}),
                    PrivateFundingPaymentPlan.servicing_facility_id == facility.id,
                )
                .with_for_update()
            )
        ).all()
        for plan in plans:
            await refresh_servicing_plan(db, plan, facility=facility)
    await pay.log_event(
        db,
        profile_id=profile.id,
        actor_id=user.id,
        event_type="servicing.manual_payment",
        entity_type="servicing_manual_payment",
        entity_id=receipt.id,
        summary="Recorded a manual loan payment",
        metadata={
            "facility_id": str(facility.id),
            "installment_id": str(row.id),
            "amount_cents": payload.amount_cents,
            "pdf_bucket_file_id": str(file.id),
        },
    )


async def manual_proof(db, facility, receipt_id):
    pair = (
        await db.execute(
            select(ServicingManualPayment, BucketFile)
            .join(BucketFile, BucketFile.id == ServicingManualPayment.pdf_bucket_file_id)
            .join(
                ServicingInstallment,
                ServicingInstallment.id == ServicingManualPayment.installment_id,
            )
            .where(
                ServicingManualPayment.id == receipt_id,
                ServicingInstallment.facility_id == facility.id,
            )
        )
    ).one_or_none()
    if not pair:
        raise HTTPException(404, "Manual payment receipt not found")
    receipt, file = pair
    data, _, _ = await asyncio.to_thread(
        read_private_pdf, file, version_id=receipt.pdf_version_id, expected_hash=receipt.pdf_sha256
    )
    return data


def _agreement_blocker(facility, rows, sheet, package):
    from app.services.production_term_sheets import sheet_structure

    if (
        sheet.profile_id != facility.profile_id
        or package.profile_id != facility.profile_id
        or sheet.consumed_by_package_id != package.id
        or package.term_sheet_id != sheet.id
        or package.stage != 2
        or package.status != "executed"
        or not package.executed_at
        or not package.frozen_revision_id
        or not package.executed_pdf_s3_key
        or not pay._is_sha256(package.executed_pdf_sha256)
    ):
        return "Select the executed stage-two agreement on this business file"
    if sheet.status != "current":
        return "This production term sheet was replaced"
    if (
        not facility.creditor_name
        or sheet.funding_party_name.strip().casefold() != facility.creditor_name.strip().casefold()
    ):
        return "The creditor on the executed agreement differs from the creditor at closing"
    details = sheet_structure(sheet)
    if _cents(details["payment_basis_amount"]) != _cents(facility.terms["amount"]):
        return "Funded principal differs from the closing"
    preview = pay.preview_private_term_sheet(sheet)
    if not preview.eligible:
        return "; ".join(preview.blockers)
    if (
        len(rows) != len(preview.installments)
        or not rows
        or preview.first_due_date != facility.first_payment_date
        or any(
            str(pay.next_banking_day(row["due_date"])) != str(item["due_date"])
            or row["amount_cents"] != item["amount_cents"]
            for row, item in zip(rows, preview.installments, strict=True)
        )
    ):
        return "The signed amounts and dates must match every contractual installment on this loan"
    return None


async def _agreement_options(db, facility, rows):
    query = (
        select(ProductionTermSheet, ProductionPackage)
        .join(ProductionPackage, ProductionPackage.id == ProductionTermSheet.consumed_by_package_id)
        .where(
            ProductionTermSheet.profile_id == facility.profile_id,
            ProductionPackage.stage == 2,
            ProductionPackage.status == "executed",
        )
    )
    options = []
    for sheet, package in (await db.execute(query)).all():
        existing = await servicing_facility_for_sheet(db, facility.profile_id, sheet.id)
        blocker = (
            "This agreement already services another closed loan"
            if existing and existing.id != facility.id
            else _agreement_blocker(facility, rows, sheet, package)
        )
        options.append(
            dict(
                production_term_sheet_id=sheet.id,
                version=sheet.version,
                creditor_name=sheet.funding_party_name,
                agreement_reference=f"production-package:{package.id}",
                eligible=not blocker,
                reason=blocker,
            )
        )
    return options


async def attach_ach_agreement(db, facility, profile, sheet_id, user):
    pay.require_manager(user)
    if facility.term_kind != "application_term_sheet" or facility.refinanced_by_id:
        raise HTTPException(409, "Attach an executed agreement to an active client-term loan")
    if facility.servicing_agreement_id:
        if facility.servicing_agreement_id == sheet_id:
            return
        raise HTTPException(409, "A different executed agreement is already attached to this loan")
    if getattr(profile, "vertical", None) not in (None, "dealer"):
        from app.services.filed_loan_ach import latest_plan

        prior = await latest_plan(db, facility)
        if prior and prior.filed_contract_id:
            raise HTTPException(409, "Manage the payment plan for the filed executed agreement on this loan.")
    sheet = (
        await db.scalars(
            select(ProductionTermSheet)
            .where(ProductionTermSheet.id == sheet_id, ProductionTermSheet.profile_id == profile.id)
            .with_for_update()
        )
    ).one_or_none()
    if not sheet:
        raise HTTPException(404, "Production term sheet not found on this business file")
    package = await pay._executed_stage_two_package(db, profile_id=profile.id, sheet=sheet)
    if not package:
        raise HTTPException(409, "Select an executed stage-two agreement")
    owner = await servicing_facility_for_sheet(db, profile.id, sheet_id)
    if owner and owner.id != facility.id:
        raise HTTPException(409, "This agreement already services another closed loan")
    rows = await _installments(db, [facility.id], lock=True)
    blocker = _agreement_blocker(
        facility,
        [dict(due_date=r.due_date, amount_cents=r.amount_cents) for r in rows],
        sheet,
        package,
    )
    if blocker:
        raise HTTPException(409, blocker)
    facility.servicing_agreement_id = sheet.id
    facility.servicing_agreement_version = sheet.version
    facility.servicing_agreement_package_revision_id = package.frozen_revision_id
    facility.servicing_agreement_sha256 = package.executed_pdf_sha256.lower()
    facility.revision += 1
    plans = (
        await db.scalars(
            select(PrivateFundingPaymentPlan)
            .where(
                PrivateFundingPaymentPlan.application_profile_id == profile.id,
                PrivateFundingPaymentPlan.production_term_sheet_id == sheet.id,
            )
            .order_by(PrivateFundingPaymentPlan.version)
            .with_for_update()
        )
    ).all()
    await _bind_existing_plans(db, facility, rows, plans)
    await pay.log_event(
        db,
        profile_id=profile.id,
        actor_id=user.id,
        event_type="servicing.agreement_linked",
        entity_type="coverage_closing",
        entity_id=facility.id,
        summary="Linked the executed servicing agreement to a closed loan",
        metadata={
            "term_sheet_id": str(sheet.id),
            "revision_id": str(package.frozen_revision_id),
            "sha256": facility.servicing_agreement_sha256,
        },
    )


async def payment_detail(db, facility, profile, user):
    today = pay._firm_today()
    views, entries = await _views(db, [facility], today)
    rows = views[facility.id]
    for row in rows:
        if row["can_record_manual"] and user.role not in pay.MANAGE_ROLES:
            row.update(can_record_manual=False, manual_blocker="Loan Executive access required")
    history = [item for group in entries.values() for item in group]
    for item in history:
        if item["method"] == "manual":
            item["proof_path"] = (
                f"/servicing/loans/{facility.id}/manual-payments/{item.get('receipt_id', item['id'])}/proof"
            )
    history.sort(key=lambda e: (e["date"], str(e["id"])), reverse=True)
    production = facility.term_kind == "production_term_sheet"
    sheet_id = facility.term_sheet_id if production else facility.servicing_agreement_id
    ach = dict(
        plan_id=None,
        status=None,
        eligible=False,
        reason="Attach an eligible executed servicing agreement",
        next_action=None,
        production_term_sheet_id=sheet_id,
        production_term_sheet_version=(
            facility.term_sheet_version if production else facility.servicing_agreement_version
        ),
        agreements=[],
    )
    if facility.refinanced_by_id:
        ach["reason"] = "This loan was refinanced"
    elif not sheet_id:
        if any(row["remaining_cents"] for row in rows):
            ach["agreements"] = await _agreement_options(db, facility, rows)
            if not any(item["eligible"] for item in ach["agreements"]):
                if profile.vertical == "dealer":
                    ach.update(
                        next_action="prepare_dealer_agreement",
                        reason="Execute a stage-two agreement matching this loan's creditor and fixed installments.",
                    )
                else:
                    from app.services.filed_loan_ach import latest_plan

                    filed = await latest_plan(db, facility)
                    if filed and filed.filed_contract_id and filed.status in {"draft", "authorized", "active", "paused"}:
                        ach.update(next_action="manage_filed_plan", plan_id=filed.id, status=filed.status, eligible=True,
                                   reason="Manage the payment plan for this executed agreement.")
                    else:
                        ach.update(next_action="review_filed_agreement",
                                   reason="Review the executed private agreement and future fixed installments for ACH.")
        else:
            ach["reason"] = "This loan has no remaining installments"
    else:
        latest = (
            await db.scalars(
                select(PrivateFundingPaymentPlan)
                .where(
                    PrivateFundingPaymentPlan.application_profile_id == profile.id,
                    PrivateFundingPaymentPlan.production_term_sheet_id == sheet_id,
                )
                .order_by(PrivateFundingPaymentPlan.version.desc())
                .limit(1)
            )
        ).one_or_none()
        if (
            latest
            and latest.servicing_facility_id == facility.id
            and _plan_matches(latest, facility)
        ):
            ach.update(plan_id=latest.id, status=latest.status)
        if not any(row["remaining_cents"] for row in rows):
            ach["reason"] = "This loan has no remaining installments"
        elif ach["status"] in {"authorized", "active", "paused", "draft"}:
            ach.update(eligible=True, reason=None)
        else:
            preview = await pay.private_schedule_preview(
                db, profile_id=profile.id, production_term_sheet_id=sheet_id
            )
            ach.update(eligible=preview.eligible, reason="; ".join(preview.blockers) or None)
    return dict(
        as_of=today,
        summary=_summary(rows, today, facility),
        installments=rows,
        history=history,
        ach=ach,
    )
