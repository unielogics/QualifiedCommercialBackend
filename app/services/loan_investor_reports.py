"""Shareable loan statements from current, allowlisted servicing projections."""

from datetime import UTC, date, datetime

from fastapi import HTTPException, Response
from fastapi.encoders import jsonable_encoder
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.capital_partners.services import loans
from app.models.payments import (
    PaymentInstallment,
    PaymentRefund,
    PaymentTransfer,
    ServicingInstallment,
)
from app.services import payments as payment_service
from app.services.loan_dates import firm_today


def activity_period(from_date: date | None, to_date: date | None, today: date):
    end = to_date or today
    if end > today or (from_date is not None and from_date > today):
        raise HTTPException(422, "Activity dates cannot be in the future")
    if from_date is not None and from_date > end:
        raise HTTPException(422, "Activity start date must be on or before the end date")
    return {"from_date": from_date, "to_date": end,
            "label": f"{from_date.isoformat()} through {end.isoformat()}" if from_date else f"All activity through {end.isoformat()}"}


def _firm_date(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(payment_service.FIRM_TIMEZONE).date()
    return value


def _in_period(value, period):
    return value is not None and value <= period["to_date"] and (
        period["from_date"] is None or value >= period["from_date"]
    )


async def _refund_activity(db, facility, period):
    # Exact installment/facility join; never include other refunds on the same profile.
    rows = (await db.execute(select(PaymentRefund, ServicingInstallment.id)
        .join(PaymentTransfer, PaymentTransfer.id == PaymentRefund.transfer_id)
        .join(PaymentInstallment, PaymentInstallment.id == PaymentTransfer.installment_id)
        .join(ServicingInstallment, ServicingInstallment.id == PaymentInstallment.servicing_installment_id)
        .where(ServicingInstallment.facility_id == facility.id,
               PaymentRefund.status.in_(payment_service.REFUND_COMPLETED_STATUSES)))).all()
    events = []
    undated = 0
    for refund, installment_id in rows:
        if refund.completed_at is None:
            undated += 1
        elif _in_period(_firm_date(refund.completed_at), period):
            events.append({"id": refund.id, "installment_id": installment_id, "amount_cents": refund.amount_cents,
                           "date": _firm_date(refund.completed_at), "status": refund.status})
    events.sort(key=lambda row: (row["date"], str(row["id"])), reverse=True)
    return events, undated


async def build_snapshot(db, facility, from_date=None, to_date=None):
    """Balances are current; the inclusive interval selects activity at its current posting state."""
    today = firm_today()
    period = activity_period(from_date, to_date, today)
    ledger = await loans.payments(db, facility)
    loan = await loans.detail(db, facility, summary=ledger["summary"], today=ledger["as_of"])
    history = [row for row in ledger["history"] if _in_period(row["date"], period)]
    cash = [row for row in history if row["method"] != "client_credit"]
    credits = [row for row in history if row["method"] == "client_credit"]
    settled = [row for row in cash if (row["method"] in {"manual", "wire", "external_ach"} and row["status"] == "received") or row["status"] == payment_service.COLLECTED_TRANSFER_STATUS]
    pending_states = payment_service.PROCESSING_TRANSFER_STATUSES | {"action_required"}
    late_events = []
    undated_waivers = 0
    for fee in ledger["late_fees"]:
        common = {key: fee[key] for key in ("id", "installment_id", "amount_cents", "status")}
        if _in_period(fee["assessed_on"], period):
            late_events.append({**common, "date": fee["assessed_on"], "activity_type": "assessed"})
        if fee["status"] == "waived":
            waived_on = _firm_date(fee["waived_at"])
            if waived_on is None:
                undated_waivers += 1
            elif _in_period(waived_on, period):
                late_events.append({**common, "date": waived_on, "activity_type": "waived", "waiver_reason": fee["waiver_reason"]})
    late_events.sort(key=lambda row: (row["date"], str(row["id"]), row["activity_type"]), reverse=True)
    refunds, undated_refunds = await _refund_activity(db, facility, period)
    recorded_refunds = sum(row["amount_cents"] for row in refunds)
    waived = sum(row["amount_cents"] for row in late_events if row["activity_type"] == "waived")
    summary = {
        "gross_settled_cash_cents": sum(row["amount_cents"] for row in settled),
        "net_cash_credited_cents": sum(row.get("cash_credited_cents", row["credited_cents"]) for row in cash),
        "completed_refunds_cents": sum(row.get("refunded_cents", 0) for row in cash),
        "noncash_credits_cents": sum(row["credited_cents"] for row in credits),
        "pending_cents": sum(row["amount_cents"] for row in cash if row["status"] in pending_states),
        "returned_cents": sum(row["amount_cents"] for row in cash if row["status"] == "returned"),
        "failed_cents": sum(row["amount_cents"] for row in cash if row["status"] in {"failed", "cancelled"}),
        "refunds_recorded_cents": None if undated_refunds else recorded_refunds,
        "known_refunds_recorded_cents": recorded_refunds,
        "undated_refund_count": undated_refunds,
        "late_fees_assessed_cents": sum(row["amount_cents"] for row in late_events if row["activity_type"] == "assessed"),
        "late_fees_waived_cents": None if undated_waivers else waived,
        "known_late_fees_waived_cents": waived,
        "undated_waiver_count": undated_waivers,
        "activity_count": len(history), "payment_count": len(cash), "credit_count": len(credits),
    }
    notes = [
        "Balances, loan status, installment status and credited amounts are current at generation. The activity interval does not produce a historical balance or historical cash-flow statement.",
        "Gross settled cash and net cash credited describe the current posting state of payments dated in the selected interval. Completed refunds attached to those payments may have occurred outside the interval.",
        "Refund activity uses the recorded completion date in New York time. Do not subtract these refund activity totals again from net cash credited, which already includes completed refunds.",
        "Pending, returned, failed and cancelled payment attempts are not cash collected. Noncash client credits are adjustments and are separate from cash.",
        "Cash collected on a loan does not establish a payment or distribution to an investor. Investor distributions are not reported here.",
        "The full contractual installment schedule includes future scheduled amounts at their current status. A scheduled payment is not a received payment.",
        "Approved charges are contractual disclosures, not evidence of fee payment. Recorded late fees and waivers are shown separately and do not amend the contractual installment schedule.",
    ]
    if loan["outstanding_principal_cents"] is None:
        notes.append("Outstanding principal is unavailable because the recorded principal allocation or installment schedule is incomplete; it is not assumed to be zero.")
    if not ledger["summary"]["installment_count"]:
        notes.append("No contractual installment schedule is recorded for this loan.")
    if facility.refinanced_by_id:
        notes.append("This loan was refinanced. Its contractual history is retained; the replacement loan is a separate facility.")
    if undated_refunds:
        notes.append(f"{undated_refunds} completed refund record(s) have no completion timestamp. The in-period refund total is unknown; dated records are listed separately.")
    if undated_waivers:
        notes.append(f"{undated_waivers} waived fee record(s) have no waiver timestamp. The in-period waived-fee total is unknown.")
    future_count = sum(row["date"] > today for row in ledger["history"])
    if future_count:
        notes.append(f"{future_count} activity record(s) are future-dated and excluded from selected activity. Current balances retain the source ledger's treatment of these records.")
    return jsonable_encoder({"loan": loan, "ledger": ledger, "period": period, "period_history": history,
        "period_late_fees": late_events, "period_refunds": refunds, "period_summary": summary,
        "generated_at": datetime.now(UTC), "notes": notes})


async def pdf_response(db, facility, actor_id, *, from_date=None, to_date=None, member_id=None):
    from app.services.loan_investor_report_pdf import render_report
    snapshot = await build_snapshot(db, facility, from_date, to_date)
    content = await run_in_threadpool(render_report, snapshot)
    loans.audit(db, actor_id, facility.id, "report_generated", member_id=member_id,
                from_date=snapshot["period"]["from_date"], to_date=snapshot["period"]["to_date"])
    filename = f"investor-loan-{facility.id}-{snapshot['period']['to_date']}.pdf"
    return Response(content, media_type="application/pdf", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'attachment; filename="{filename}"',
    })
