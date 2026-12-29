"""Customer-safe ledger views and loan-scoped documents. No bucket browsing."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import UTC
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace

from fastapi import HTTPException
from fastapi.responses import Response
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import and_, func, select

from app.config import get_settings
from app.models.application_offer_delivery import ApplicationOfferDeliveryItem
from app.models.bucket import BucketFile
from app.models.coverage_closing import CoverageClosing
from app.models.loan_portal import LoanReminderPreference, LoanSupportMessage
from app.models.loan_portal_payments import (
    LoanPaymentAllocation,
    LoanPortalPayment,
    LoanScheduleRevision,
)
from app.models.payments import AchMandate, PrivateFundingPaymentPlan
from app.models.production_package import ProductionPackage, ProductionPackageRevision
from app.models.servicing_contract import ServicingContract
from app.services import (
    loan_portal_wires,
    payments,
    servicing_documents,
)
from app.services import (
    loan_servicing_payments as servicing,
)
from app.services.application_offer_deliveries import snapshot_bytes
from app.services.contact_safety import SUPPORT_EMAIL, is_retired_phone
from app.services.servicing_portfolio import _term_sheet, facility_identities


def download(data, filename, media="application/pdf"):
    return Response(
        data,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        },
    )


async def identities(db, loans):
    if not loans:
        return []
    stmt = facility_identities().where(CoverageClosing.id.in_([loan.id for loan in loans]))
    return [
        dict(
            id=row[0].id,
            closing_reference=row[0].closing_reference,
            business_name=row.business_name,
        )
        for row in await db.execute(stmt)
    ]


async def preferences(db, facility, user, payload=None):
    current = await db.get(LoanReminderPreference, (facility.id, user.id))
    if payload:
        if not current:
            current = LoanReminderPreference(facility_id=facility.id, user_id=user.id)
            db.add(current)
        current.email, current.sms = payload.email, payload.sms
        await db.flush()
    # True means allow the existing collection policy. It never grants consent.
    return dict(email=current.email, sms=current.sms) if current else dict(email=True, sms=True)


async def ledger(db, facility):
    today = payments._firm_today()
    views, entries = await servicing._views(db, [facility], today)
    rows = views[facility.id]
    summary = servicing._summary(rows, today, facility)
    sequence = {r["id"]: r["sequence"] for r in rows}
    base = f"/loan-portal/loans/{facility.id}"
    history = []
    for group in entries.values():
        for item in group:
            if item.get("allocation_managed") or item["method"] == "wire":
                continue
            safe = {
                k: item[k]
                for k in (
                    "id",
                    "installment_id",
                    "method",
                    "amount_cents",
                    "credited_cents",
                    "status",
                    "date",
                )
            }
            safe.update(
                reference=None,
                refunded_cents=item.get("refunded_cents", 0),
                receipt_path=f"{base}/receipts/{item['id']}"
                if item["credited_cents"] > 0
                else None,
            )
            history.append(safe)
    cash = list(
        await db.scalars(
            select(LoanPortalPayment).where(LoanPortalPayment.facility_id == facility.id)
        )
    )
    if cash:
        splits = defaultdict(list)
        for part in await db.scalars(
            select(LoanPaymentAllocation)
            .where(LoanPaymentAllocation.payment_id.in_([p.id for p in cash]))
            .order_by(LoanPaymentAllocation.id)
        ):
            splits[part.payment_id].append(part)
        for p in cash:
            allocated = splits[p.id]
            credit = 0 if p.reversed_at else p.amount_cents - p.unapplied_cents
            reversed_at = p.reversed_at
            if reversed_at and reversed_at.tzinfo is None:
                reversed_at = reversed_at.replace(tzinfo=UTC)
            history.append(
                dict(
                    id=p.id,
                    installment_id=allocated[0].installment_id if allocated else None,
                    method={"legacy_manual": "manual", "ach": "plaid_ach", "wire": "wire"}[
                        p.source_kind
                    ],
                    amount_cents=p.amount_cents,
                    date=p.received_on,
                    reversed_on=reversed_at.astimezone(payments.FIRM_TIMEZONE).date()
                    if reversed_at
                    else None,
                    reference=None,
                    status="received" if p.status == "applied" else p.status,
                    credited_cents=credit,
                    unapplied_cents=p.unapplied_cents if not p.reversed_at else 0,
                    allocations=sorted(
                        [
                            dict(
                                sequence=sequence[a.installment_id],
                                component=a.component,
                                amount_cents=a.amount_cents,
                            )
                            for a in allocated
                        ],
                        key=lambda x: x["sequence"],
                    ),
                    receipt_path=f"{base}/receipts/{p.id}" if credit > 0 or p.reversed_at else None,
                )
            )
    history.sort(key=lambda e: (e["date"], str(e["id"])), reverse=True)
    due = next((r for r in rows if r["remaining_cents"]), None)
    fees = await loan_portal_wires.fee_balance(db, facility.id)
    # Scheduled payments and principal remain contractual figures. Fees
    # are included once in the suggested payment and itemized separately.
    scheduled_due = sum(row["remaining_cents"] for row in rows if row["due_date"] <= today)
    if not scheduled_due and not fees:
        scheduled_due = summary["next_due_cents"]
    return dict(
        as_of=today,
        outstanding_fee_cents=fees,
        amount_due_cents=scheduled_due + fees,
        closed_on=facility.closing_date,
        maturity_date=summary["last_due_date"],
        outstanding_principal_cents=summary["remaining_principal_cents"],
        remaining_scheduled_cents=summary["remaining_scheduled_cents"],
        past_due_cents=summary["past_due_cents"],
        next_due_on=summary["next_due_date"],
        next_due_cents=summary["next_due_cents"],
        interest_only=facility.terms.get("structure") == "interest_only"
        or bool(due and due["principal_cents"] == 0),
        can_report=bool((due or fees) and not facility.refinanced_by_id),
        installments=[
            {
                k: r[k]
                for k in (
                    "id",
                    "sequence",
                    "due_date",
                    "amount_cents",
                    "paid_cents",
                    "remaining_cents",
                    "status",
                )
            }
            for r in rows
        ],
        history=history,
    )


async def detail(db, facility, user):
    (identity,) = await identities(db, [facility])
    settings = get_settings()
    phone = (settings.loan_portal_support_phone or "").strip()
    email = (settings.loan_portal_support_email or "").strip()
    docs = await documents(db, facility)
    return {
        **identity,
        **await ledger(db, facility),
        "documents": [
            {"title": title, "download_path": f"/loan-portal/loans/{facility.id}/documents/{key}"}
            for key, title in docs.items()
        ],
        "reports": await loan_portal_wires.reports(db, facility, customer_id=user.id),
        "support": {
            "unread_count": await db.scalar(
                select(func.count())
                .select_from(LoanSupportMessage)
                .where(
                    LoanSupportMessage.facility_id == facility.id,
                    LoanSupportMessage.customer_id == user.id,
                    LoanSupportMessage.sender_id != user.id,
                    LoanSupportMessage.seen_at.is_(None),
                )
            ),
            "phone": phone if phone and not is_retired_phone(phone) else None,
            "email": email if email and not is_retired_phone(email) else SUPPORT_EMAIL,
        },
        "preferences": await preferences(db, facility, user),
    }


def _agreements(facility):
    package, rev = ProductionPackage, ProductionPackageRevision
    query = (
        select(
            package.id, rev.document_title, package.executed_pdf_s3_key, package.executed_pdf_sha256
        )
        .join(rev, and_(rev.id == package.frozen_revision_id, rev.package_id == package.id))
        .where(
            package.profile_id == facility.profile_id,
            package.status == "executed",
            package.voided_at.is_(None),
            package.executed_at.is_not(None),
            package.executed_pdf_s3_key.is_not(None),
            package.executed_pdf_sha256.is_not(None),
        )
    )
    if facility.term_kind == "production_term_sheet":
        return query.where(package.term_sheet_id == facility.term_sheet_id)
    return query.where(
        package.term_sheet_id == facility.servicing_agreement_id,
        rev.id == facility.servicing_agreement_package_revision_id,
        func.lower(package.executed_pdf_sha256) == facility.servicing_agreement_sha256,
    )


def _certificates(facility):
    plan, m = PrivateFundingPaymentPlan, AchMandate
    return (
        select(m.id, BucketFile, m.certificate_sha256)
        .join(plan, plan.id == m.private_plan_id)
        .join(BucketFile, BucketFile.id == m.certificate_bucket_file_id)
        .where(
            plan.servicing_facility_id == facility.id,
            m.application_profile_id == facility.profile_id,
            m.certificate_s3_key == BucketFile.s3_key,
            m.certificate_sha256.is_not(None),
            BucketFile.deleted_at.is_(None),
        )
    )


async def documents(db, facility):
    items = {"current": "Current payment schedule", "original": "Original payment schedule"}
    if await _term_sheet(db, facility):
        items["terms"] = "Accepted loan terms"
    for record in await db.execute(
        select(ServicingContract.id, ServicingContract.title).where(
            ServicingContract.facility_id == facility.id
        )
    ):
        items[f"filed-{record.id}"] = record.title
    for r in await db.execute(_agreements(facility)):
        items[f"agreement-{r.id}"] = r.document_title or "Executed loan agreement"
    for r in await db.execute(_certificates(facility)):
        items[f"authorization-{r[0]}"] = "Signed ACH authorization"
    for doc in await db.execute(
        select(LoanScheduleRevision.id, LoanScheduleRevision.version)
        .where(LoanScheduleRevision.facility_id == facility.id)
        .order_by(LoanScheduleRevision.version.desc())
    ):
        items[f"schedule-{doc.id}"] = f"Payment schedule · revision {doc.version}"
    return items


async def document(db, facility, key):
    docs = await documents(db, facility)
    if key not in docs:
        raise HTTPException(404, "Loan document not found.")
    kind, _, identifier = key.partition("-")
    if kind == "terms":
        # _term_sheet matched the exact profile, offer, source and version.
        item = await db.get(ApplicationOfferDeliveryItem, facility.offer_item_id)
        if item is None or item.decision_status != "accepted":
            raise HTTPException(404, "Accepted terms not found.")
        raw = await snapshot_bytes(item)
    elif kind == "filed":
        from uuid import UUID

        raw = await servicing_documents.filed_contract_pdf(db, facility.id, UUID(identifier))
    elif kind in ("agreement", "authorization"):
        if kind == "agreement":
            record = next(
                r for r in await db.execute(_agreements(facility)) if str(r.id) == identifier
            )
            file = SimpleNamespace(s3_key=record.executed_pdf_s3_key, size_bytes=0)
            version, digest = None, record.executed_pdf_sha256
        else:
            _, file, digest = next(
                r for r in await db.execute(_certificates(facility)) if str(r[0]) == identifier
            )
            version = file.s3_version_id
        raw, _, _ = await asyncio.to_thread(
            servicing.read_private_pdf, file, version_id=version, expected_hash=digest.lower()
        )
    else:
        query = select(LoanScheduleRevision).where(LoanScheduleRevision.facility_id == facility.id)
        if kind == "schedule":
            from uuid import UUID

            schedule = (
                (await db.scalars(query.where(LoanScheduleRevision.id == UUID(identifier))))
                .one()
                .after_schedule
            )
        else:
            original = (
                await db.scalar(query.order_by(LoanScheduleRevision.version).limit(1))
                if key == "original"
                else None
            )
            schedule = (
                original.before_schedule
                if original
                else (await ledger(db, facility))["installments"]
            )
        raw = pdf(
            facility,
            docs[key],
            [],
            ["No.", "Due date", "Scheduled"],
            [[str(r["sequence"]), str(r["due_date"]), money(r["amount_cents"])] for r in schedule],
        )
    return download(raw, kind + ".pdf")


def money(cents):
    return f"${Decimal(cents) / 100:,.2f}" if cents is not None else "Awaiting allocation"


def pdf(facility, title, lines, headers, rows):
    from html import escape

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        leftMargin=40,
        rightMargin=40,
        topMargin=40,
        bottomMargin=40,
        title=title,
    )
    style = getSampleStyleSheet()
    style["Title"].alignment = 0
    style["Title"].textColor = colors.HexColor("#14334b")
    elements = [
        Paragraph("QUALIFIED COMMERCIAL    /    LOAN SERVICING", style["Heading5"]),
        Paragraph(escape(title), style["Title"]),
        Paragraph(escape(f"Loan {facility.closing_reference or facility.id}"), style["Normal"]),
    ]
    for line in lines:
        elements.append(Paragraph(escape(line), style["Normal"]))
    elements.append(Spacer(1, 18))
    style["BodyText"].fontSize = 9
    body = [[Paragraph(escape(str(c)), style["BodyText"]) for c in r] for r in [headers, *rows]]
    table = Table(
        body, repeatRows=1, hAlign="LEFT", colWidths=[doc.width / len(headers)] * len(headers)
    )
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#daf1ee")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f4f7fa")]),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ]
        )
    )
    elements.append(table)
    doc.build(elements)
    return buffer.getvalue()


async def statement(db, facility, start, end):
    data = await ledger(db, facility)
    if start > end or end > data["as_of"]:
        raise HTTPException(422, "Choose an activity period ending on or before today.")
    rows = []
    for entry in data["history"]:
        method = entry["method"].replace("_", " ")
        amount = money(entry["amount_cents"])
        if start <= entry["date"] <= end:
            rows.append(
                [
                    str(entry["date"]),
                    method,
                    entry["status"].replace("_", " "),
                    amount,
                    money(entry["credited_cents"]),
                ]
            )
        # A February return of a January receipt belongs in February activity
        # even when the statement excludes the original payment.
        if (returned := entry.get("reversed_on")) and start <= returned <= end:
            rows.append([str(returned), method, "Reversal", f"-{amount}", "—"])
    rows.sort(key=lambda row: row[0], reverse=True)
    return download(
        pdf(
            facility,
            "Loan statement",
            [
                f"Activity from {start} to {end}",
                f"Outstanding principal as of {data['as_of']}    {money(data['outstanding_principal_cents'])}",
                f"Remaining scheduled payments as of {data['as_of']}    {money(data['remaining_scheduled_cents'])}",
                f"Assessed fees still due as of {data['as_of']}    {money(data['outstanding_fee_cents'])}",
                "Credit shown reflects the current payment status. This statement is not a payoff quote.",
            ],
            ["Date", "Method", "Status", "Amount", "Credited"],
            rows or [["No activity", "", "", "", ""]],
        ),
        "statement.pdf",
    )


async def receipt(db, facility, payment_id):
    data = await ledger(db, facility)
    e = next((r for r in data["history"] if r["id"] == payment_id and r["receipt_path"]), None)
    if not e:
        raise HTTPException(404, "Receipt not found on this loan.")
    rows = [
        [a["sequence"], a["component"].replace("_", " "), money(a["amount_cents"])]
        for a in e.get("allocations", [])
    ]
    if not rows:
        number = next(
            (r["sequence"] for r in data["installments"] if r["id"] == e["installment_id"]), ""
        )
        rows = [[number, "Installment", money(e["credited_cents"])]]
    return download(
        pdf(
            facility,
            "Payment receipt" if e["status"] != "reversed" else "Reversed payment",
            [
                f"Receipt {payment_id}",
                f"{e['date']}    {e['method'].replace('_', ' ')}    {e['status']}",
                f"Amount received    {money(e['amount_cents'])}",
                *([f"Reversed on    {e['reversed_on']}"] if e.get("reversed_on") else []),
                f"Current credit    {money(e['credited_cents'])}",
            ],
            ["Installment", "Original allocation", "Amount"],
            rows,
        ),
        "receipt.pdf",
    )
