"""Staff portfolio of funded coverage plans. Balances come from the servicing ledger."""

from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.capital_partners import enums as capital_enums
from app.capital_partners.models import CpListing
from app.capital_partners.services.listings import member_view
from app.dealer_os.models import DealerBusiness, DealerOwner
from app.enums import Role
from app.models.application_offer_delivery import (
    ApplicationOfferDelivery,
    ApplicationOfferDeliveryItem,
)
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.coverage_closing import CoverageClosing
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.services import application_profiles
from app.services.loan_dates import firm_today
from app.services.loan_servicing_payments import servicing_summaries
from app.services.servicing_documents import executed_documents
from app.services.term_ledger_documents import for_loan as terms_documents_for_loan


def require_servicing_staff(user: User) -> None:
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(403, "Loan servicing requires staff access")


async def load_servicing_file(
    db: AsyncSession,
    loan_id: UUID,
    user: User,
    *,
    for_update: bool = False,
) -> tuple[CoverageClosing, ApplicationProfile]:
    require_servicing_staff(user)
    stmt = select(CoverageClosing).where(
        CoverageClosing.id == loan_id, CoverageClosing.status == "closed"
    )
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    facility = (await db.execute(stmt)).scalar_one_or_none()
    if facility is None:
        raise HTTPException(404, "Serviced loan not found")
    return facility, await application_profiles.load_profile(db, facility.profile_id, user)


def _first_text(*columns):
    return func.coalesce(*(func.nullif(column, "") for column in columns))


def facility_identities(q: str = ""):
    """Build the shared identity projection; callers must supply their access scope."""
    intake = PublicUnderwritingIntake
    profile = ApplicationProfile
    owner_id = (
        select(DealerOwner.id)
        .where(DealerOwner.dealer_id == profile.dealer_id)
        .order_by(DealerOwner.is_primary.desc(), DealerOwner.created_at, DealerOwner.id)
        .correlate(profile)
        .limit(1)
        .scalar_subquery()
    )
    business = _first_text(
        intake.business_name, DealerBusiness.legal_name, DealerBusiness.name, Client.name
    )
    borrower = _first_text(
        intake.full_name,
        func.trim(DealerOwner.first_name + " " + DealerOwner.last_name),
        Client.name,
    )
    email = _first_text(intake.email, DealerOwner.email, DealerBusiness.email, Client.email)
    phone = _first_text(intake.phone, DealerOwner.phone, DealerBusiness.phone, Client.phone)
    stmt = (
        select(
            CoverageClosing,
            Client.id.label("client_id"),
            business.label("business_name"),
            borrower.label("borrower_name"),
            email.label("email"),
            phone.label("phone"),
        )
        .join(profile, profile.id == CoverageClosing.profile_id)
        .outerjoin(intake, intake.id == profile.intake_id)
        .outerjoin(DealerBusiness, DealerBusiness.id == profile.dealer_id)
        .outerjoin(DealerOwner, DealerOwner.id == owner_id)
        .outerjoin(Client, Client.id == func.coalesce(profile.client_id, intake.client_id))
        .where(CoverageClosing.status == "closed")
    )
    if q.strip():
        needle = q.strip().lower()
        stmt = stmt.where(
            or_(
                *(
                    func.lower(field).contains(needle, autoescape=True)
                    for field in (
                        business,
                        borrower,
                        email,
                        DealerBusiness.case_ref,
                        CoverageClosing.closing_reference,
                    )
                )
            )
        )
    return stmt.order_by(CoverageClosing.closing_date.desc(), CoverageClosing.id)


def _facilities(user: User, q: str = ""):
    require_servicing_staff(user)
    stmt = facility_identities(q)
    if user.role != Role.SUPER_ADMIN:
        stmt = stmt.where(DealerBusiness.is_training.is_not(True))
    return stmt


def _cents(amount: Any) -> int:
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _row(identity, ledger: dict, today: date) -> dict:
    loan = identity[0]
    terms = loan.terms
    if loan.refinanced_by_id:
        status = "refinanced"
    elif not ledger["installment_count"] or not ledger["scheduled_cents"]:
        status = "needs_schedule"
    elif ledger["remaining_scheduled_cents"] == 0:
        status = "paid_in_full"
    elif ledger["past_due_cents"] > 0:
        status = "overdue"
    else:
        status = "current"
    overdue_since = ledger.get("oldest_past_due_date")
    maturity = ledger.get("last_due_date")
    if (
        maturity is None
        and terms.get("maturity_date")
        and terms.get("maturity_is_estimate") is False
    ):
        maturity = date.fromisoformat(terms["maturity_date"])
    return {
        "id": loan.id,
        "profile_id": loan.profile_id,
        "term_sheet_id": loan.term_sheet_id,
        "client_id": identity.client_id,
        "borrower_name": identity.borrower_name,
        "business_name": identity.business_name,
        "closed_on": loan.closing_date,
        "maturity_date": maturity,
        "original_principal_cents": _cents(terms["amount"]),
        "outstanding_principal_cents": ledger["remaining_principal_cents"],
        "rate_pct": terms.get("rate_pct"),
        "status": status,
        "next_due_on": ledger["next_due_date"],
        "next_due_cents": ledger["next_due_cents"],
        "past_due_cents": ledger["past_due_cents"],
        "days_past_due": (today - overdue_since).days if overdue_since else 0,
        "due_this_month_cents": ledger["due_this_month_cents"],
        "refinanced_by_id": loan.refinanced_by_id,
        "refinanced_on": loan.refinanced_on,
        "closing_reference": loan.closing_reference,
        "creditor_name": loan.creditor_name,
    }


def portfolio_page(rows: list[dict], today: date, status: str, offset: int, limit: int) -> dict:
    matched = [row for row in rows if status == "all" or row["status"] == status]
    active = [r for r in matched if r["status"] not in {"paid_in_full", "refinanced"}]
    known = [
        r["outstanding_principal_cents"]
        for r in matched
        if r["outstanding_principal_cents"] is not None
    ]
    unknown_count = len(matched) - len(known)
    summary = {
        "loan_count": len(matched),
        "active_loan_count": len(active),
        "client_count": len(
            {
                ("client", r["client_id"]) if r["client_id"] else ("profile", r["profile_id"])
                for r in matched
            }
        ),
        "original_principal_cents": sum(r["original_principal_cents"] for r in matched),
        "active_original_principal_cents": sum(r["original_principal_cents"] for r in active),
        "outstanding_principal_cents": None if unknown_count else sum(known),
        "known_outstanding_principal_cents": sum(known),
        "unallocated_principal_count": unknown_count,
        "overdue_count": sum(r["status"] == "overdue" for r in matched),
        "past_due_cents": sum(r["past_due_cents"] for r in matched),
        "due_this_month_cents": sum(r["due_this_month_cents"] for r in matched),
    }
    return {
        "as_of": today,
        "items": matched[offset : offset + limit],
        "total": len(matched),
        "summary": summary,
    }


async def portfolio_rows(
    db: AsyncSession, user: User, today: date, *, q: str = "", profile_id: UUID | None = None
) -> list[dict]:
    stmt = _facilities(user, q)
    if profile_id is not None:
        stmt = stmt.where(CoverageClosing.profile_id == profile_id)
    identities = (await db.execute(stmt)).all()
    if not identities:
        return []
    summaries = await servicing_summaries(db, [r[0] for r in identities], as_of=today)
    return [_row(r, summaries[r[0].id], today) for r in identities]


async def list_loans(
    db: AsyncSession, user: User, q: str, status: str, offset: int, limit: int
) -> dict:
    today = firm_today()
    rows = await portfolio_rows(db, user, today, q=q)
    return portfolio_page(rows, today, status, offset, limit)


async def _listings(db: AsyncSession, profile: ApplicationProfile, user: User) -> list[dict]:
    lineage = CpListing.profile_id == profile.id
    if profile.loan_id:
        lineage = or_(
            lineage, and_(CpListing.profile_id.is_(None), CpListing.loan_id == profile.loan_id)
        )
    stmt = select(CpListing).where(lineage).order_by(CpListing.ref)
    is_admin = user.role == Role.SUPER_ADMIN
    if not is_admin:
        stmt = stmt.where(
            CpListing.status.not_in(
                [capital_enums.ListingStatus.DRAFT, capital_enums.ListingStatus.WITHDRAWN]
            )
        )
    rows = (await db.scalars(stmt)).all()
    return [
        {
            "id": r.id,
            "name": r.name if is_admin else member_view(r).name,
            "ref": r.ref,
            "href": f"/admin/marketplace/{r.id}" if is_admin else None,
        }
        for r in rows
    ]


async def _term_sheet(db: AsyncSession, loan: CoverageClosing) -> dict | None:
    item, delivery = ApplicationOfferDeliveryItem, ApplicationOfferDelivery
    row = (
        await db.execute(
            select(item.id, item.delivery_id)
            .join(delivery, delivery.id == item.delivery_id)
            .where(
                item.id == loan.offer_item_id,
                delivery.profile_id == loan.profile_id,
                item.kind == loan.term_kind,
                item.source_id == loan.term_sheet_id,
                item.source_version == loan.term_sheet_version,
                item.decision_status == "accepted",
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return {
        "id": loan.term_sheet_id,
        "version": loan.term_sheet_version,
        "download_kind": "pdf",
        "download_path": f"/application-profiles/{loan.profile_id}/offer-deliveries/{row.delivery_id}/items/{row.id}/document",
    }


def _file_href(profile: ApplicationProfile) -> str | None:
    if profile.intake_id:
        return f"/files/{profile.intake_id}"
    if profile.loan_id:
        return f"/loans/{profile.loan_id}"
    if profile.deal_id:
        return f"/deals/{profile.deal_id}"
    return None


def _refinance(row: dict, today: date) -> dict:
    days = (row["maturity_date"] - today).days if row["maturity_date"] else None
    notes = []
    if row["status"] == "refinanced":
        notes.append("The replacement loan paid off this facility at closing.")
    elif row["status"] == "paid_in_full":
        notes.append("All scheduled installments are paid.")
    else:
        if days is not None:
            notes.append(
                f"Contractual maturity passed {abs(days)} days ago."
                if days < 0
                else "Contractual maturity is today."
                if days == 0
                else f"Contractual maturity is in {days} days."
            )
        if row["days_past_due"]:
            notes.append(f"The oldest unpaid installment is {row['days_past_due']} days overdue.")
        if row["outstanding_principal_cents"] is None:
            notes.append("Review principal allocation before sizing a refinance.")
    return {"days_to_maturity": days, "notes": notes}


async def loan_detail(db: AsyncSession, user: User, loan_id: UUID) -> dict:
    loan, profile = await load_servicing_file(db, loan_id, user)
    identity = (await db.execute(_facilities(user).where(CoverageClosing.id == loan.id))).one()
    today = firm_today()
    ledgers = await servicing_summaries(db, [loan], as_of=today)
    row = _row(identity, ledgers[loan.id], today)
    contact = None
    if any((identity.client_id, identity.borrower_name, identity.email, identity.phone)):
        contact = {
            "name": identity.borrower_name or identity.business_name,
            "email": identity.email,
            "phone": identity.phone,
            "href": f"/clients/{identity.client_id}" if identity.client_id else None,
        }
    bucket = None
    if profile.primary_bucket_id:
        bucket_name = await db.scalar(
            select(Bucket.name).where(Bucket.id == profile.primary_bucket_id)
        )
        if bucket_name is not None:
            bucket = {
                "id": profile.primary_bucket_id,
                "name": bucket_name,
                "href": (
                    f"/admin/buckets?bucket={profile.primary_bucket_id}"
                    if user.role == Role.SUPER_ADMIN
                    else f"/files/{profile.intake_id}?section=evidence"
                    if profile.intake_id
                    else None
                ),
            }
    return {
        **row,
        "as_of": today,
        "contact": contact,
        "file": {"id": profile.id, "href": _file_href(profile)},
        "bucket": bucket,
        "listings": await _listings(db, profile, user),
        "executed_contracts": await executed_documents(db, loan, profile),
        "terms_documents": await terms_documents_for_loan(db, loan),
        "term_sheet": await _term_sheet(db, loan),
        "paid_off_debts": [
            {
                "debt_id": p["debt_id"],
                "label": p["lender"],
                "amount_cents": _cents(p["amount"]),
                "basis": p.get("basis"),
                "payoff_date": p.get("payoff_date"),
            }
            for p in loan.payoffs
        ],
        "debt_id": loan.debt_id,
        "refinance": {
            **_refinance(row, today),
            "coverage_plan_href": f"/files/{profile.intake_id}/workspace?tool=coverage"
            if profile.intake_id
            else None,
            "debt_schedule_href": (
                f"/files/{profile.intake_id}/workspace?tool=forms&kind=debt_schedule"
                f"&view=worksheet&debtId={loan.debt_id}"
            )
            if profile.intake_id and loan.debt_id
            else None,
        },
    }
