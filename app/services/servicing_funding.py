"""Identify the actual funding record that belongs to a serviced loan."""
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import or_, select

from app.models.coverage_closing import CoverageClosing
from app.models.payments import ActualFundingConfirmation
from app.models.production_package import ProductionPackage
from app.schemas.payments import FundingConfirmationCreate


def awaiting_close(sheet, plan):
    return (getattr(sheet, "coverage_plan_snapshot", None) is not None
            and getattr(plan, "servicing_facility_id", None) is None)


def _amount_and_party_match(row, loan):
    return (row.actual_funding_date == loan.closing_date
            and Decimal(str(row.actual_funded_amount)) == Decimal(str(loan.terms["amount"]))
            and row.funding_party_name.strip().casefold() == loan.creditor_name.strip().casefold())


async def record_funding_at_close(db, profile, facility, user):
    from app.services import payments

    # The closing workflow holds the profile lock. A subsequent independent
    # closing supersedes the file's current confirmation, but its transaction
    # reference still belongs to the loan where it was originally posted.
    reference = facility.closing_reference.strip()
    other_loan = await db.scalar(
        select(CoverageClosing.id)
        .outerjoin(ActualFundingConfirmation, ActualFundingConfirmation.id == CoverageClosing.funding_confirmation_id)
        .where(
            CoverageClosing.profile_id == profile.id,
            CoverageClosing.status == "closed",
            CoverageClosing.id != facility.id,
            or_(CoverageClosing.closing_reference == reference, ActualFundingConfirmation.funding_reference == reference),
        )
        .limit(1)
    )
    if other_loan is not None:
        raise HTTPException(409, "This funding transaction already belongs to another loan.")
    prior = await payments._current_confirmation(db, profile.id)
    if prior:
        owner = await db.scalar(select(CoverageClosing.id).where(CoverageClosing.funding_confirmation_id == prior.id))
        if owner is None or owner == facility.id:
            same_payment = bool(prior.funding_reference and prior.funding_reference.strip() == facility.closing_reference.strip())
            if prior.production_package_id:
                package = await db.get(ProductionPackage, prior.production_package_id)
                same_payment = bool(package and package.profile_id == profile.id and package.status == "executed"
                                    and package.stage == 2 and facility.term_kind == "production_term_sheet"
                                    and package.term_sheet_id == facility.term_sheet_id)
            if not same_payment or not _amount_and_party_match(prior, facility):
                raise HTTPException(409, "The funding confirmation on this file differs from this closing. Reconcile the transaction reference, date, creditor and amount in Payments.")
            facility.funding_confirmation_id = prior.id
            return
        if prior.funding_reference and prior.funding_reference.strip() == facility.closing_reference.strip():
            raise HTTPException(409, "This funding transaction already belongs to another loan.")
    row = await payments.confirm_actual_funding(db, profile=profile, actor=user, payload=FundingConfirmationCreate(
        actual_funding_date=facility.closing_date, actual_funded_amount=Decimal(str(facility.terms["amount"])),
        funding_party_name=facility.creditor_name, funding_reference=facility.closing_reference,
        note=f"Staff confirmed disbursement and the selected payoffs for closing {facility.id}.",
    ))
    facility.funding_confirmation_id = row.id


async def loan_confirmation(db, profile_id, loan):
    """Later independent closings can coexist. An unassigned correction still requires review."""
    if loan.status != "closed" or loan.refinanced_by_id or loan.profile_id != profile_id or not loan.funding_confirmation_id:
        return None
    confirmation = await db.get(ActualFundingConfirmation, loan.funding_confirmation_id)
    if not confirmation or confirmation.application_profile_id != profile_id or not _amount_and_party_match(confirmation, loan):
        return None
    if confirmation.superseded_at:
        newer = (await db.execute(select(ActualFundingConfirmation.id, CoverageClosing.id).outerjoin(
            CoverageClosing, CoverageClosing.funding_confirmation_id == ActualFundingConfirmation.id,
        ).where(ActualFundingConfirmation.application_profile_id == profile_id,
                ActualFundingConfirmation.version > confirmation.version))).all()
        if not newer or any(owner_id is None for _, owner_id in newer):
            return None
    return confirmation


async def plan_confirmation(db, plan):
    from app.services import payments

    facility_id = getattr(plan, "servicing_facility_id", None)
    if facility_id is None:
        return await payments._current_confirmation(db, plan.application_profile_id)
    loan = await db.get(CoverageClosing, facility_id)
    if not loan:
        return None
    from app.services.loan_servicing_payments import _plan_matches

    return await loan_confirmation(db, plan.application_profile_id, loan) if _plan_matches(plan, loan) else None
