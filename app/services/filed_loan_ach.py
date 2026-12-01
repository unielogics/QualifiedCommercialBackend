"""Verify a funded facility's executed private agreement before offering fixed CCD debits."""

from datetime import UTC, date, datetime
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.models.application_terms import ApplicationTermSheet
from app.models.coverage_closing import CoverageClosing
from app.models.payments import (
    PaymentInstallment,
    PaymentServicingAuthority,
    PrivateFundingPaymentPlan,
    ServicingInstallment,
)
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.servicing_contract import ServicingContract
from app.services import loan_servicing_payments as ledger
from app.services import payments as pay
from app.services import servicing_documents, servicing_funding

QC_CREDITORS = {"qualified commercial", "qualified commercial llc"}


class FiledAgreementReview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    contract_id: UUID
    expected_contract_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_schedule_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    borrower_name: str = Field(min_length=1, max_length=240)
    creditor_name: str = Field(min_length=1, max_length=180)
    funder_type: str = Field(min_length=1, max_length=40)
    servicing_authority_id: UUID | None = None
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=180)
    attest_parties: Literal[True]
    attest_fixed_schedule: Literal[True]
    attest_private_funding: Literal[True]


async def latest_plan(db, loan):
    return await db.scalar(
        select(PrivateFundingPaymentPlan)
        .where(
            PrivateFundingPaymentPlan.application_profile_id == loan.profile_id,
            PrivateFundingPaymentPlan.servicing_facility_id == loan.id,
        )
        .order_by(PrivateFundingPaymentPlan.version.desc())
        .limit(1)
    )


async def preview(db, loan, profile):
    blockers = []
    sheet = (
        await db.get(ApplicationTermSheet, loan.term_sheet_id)
        if loan.term_kind == "application_term_sheet"
        else None
    )
    if (
        profile.vertical == "dealer"
        or loan.profile_id != profile.id
        or loan.status != "closed"
        or loan.refinanced_by_id
        or loan.servicing_agreement_id
    ):
        blockers.append("Use an active nondealer loan without a linked production agreement.")
    kind = (
        sheet.funder_type
        if sheet and sheet.profile_id == profile.id and sheet.version == loan.term_sheet_version
        else None
    )
    if kind not in pay.PRIVATE_FUNDER_TYPES:
        blockers.append("The accepted terms must identify an eligible private funding source.")
    confirmation = await servicing_funding.loan_confirmation(db, profile.id, loan)
    if not confirmation:
        blockers.append("Reconcile the recorded funding confirmation for this loan.")
    intake = (
        await db.get(PublicUnderwritingIntake, profile.intake_id) if profile.intake_id else None
    )
    borrower = (intake.business_name if intake else None) or (
        await pay._profile_identity(db, profile)
    )[0]
    creditor = loan.creditor_name or ""
    if not borrower or not creditor:
        blockers.append("Identify the borrowing business and the funding creditor on this file.")
    external = creditor.strip().casefold() not in QC_CREDITORS
    authorities = (
        await db.scalars(
            select(PaymentServicingAuthority).where(
                PaymentServicingAuthority.application_profile_id == profile.id,
                func.lower(func.trim(PaymentServicingAuthority.creditor_name))
                == creditor.strip().lower(),
            )
        )
    ).all()
    today = pay._firm_today()
    authorities = [
        a
        for a in authorities
        if pay._servicing_authority_is_effective(a, profile_id=profile.id, on_date=today)
        and pay._is_sha256(a.agreement_sha256)
        and a.agreement_reference.strip()
        and a.payee_name.strip()
        and a.settlement_destination_ref.strip()
    ]
    if external and not authorities:
        blockers.append("Record active servicing authority for the creditor on this loan.")
    contracts = (
        await db.scalars(
            select(ServicingContract)
            .where(ServicingContract.facility_id == loan.id)
            .order_by(ServicingContract.executed_on.desc(), ServicingContract.id)
        )
    ).all()
    if not contracts:
        blockers.append("File the executed loan agreement in Contracts before reviewing ACH.")
    views, _ = await ledger._views(db, [loan], today)
    rows = views[loan.id]
    schedule = []
    for row in rows:
        due = pay.next_banking_day(row["due_date"])
        if (
            due > today
            and row["remaining_cents"] == row["amount_cents"]
            and row["remaining_cents"]
            and row["status"] != "processing"
        ):
            schedule.append(
                {
                    "installment_id": str(row["id"]),
                    "sequence": row["sequence"],
                    "due_date": due.isoformat(),
                    "amount_cents": row["amount_cents"],
                }
            )
    if not schedule:
        blockers.append("There are no unpaid future fixed installments available for ACH.")
    elif (
        len(schedule) > 2000
        or len({i["due_date"] for i in schedule}) != len(schedule)
        or len({i["amount_cents"] for i in schedule[:-1]}) > 1
    ):
        blockers.append(
            "The agreement must provide a fixed payment schedule with distinct banking dates."
        )
    previous = await latest_plan(db, loan)
    return {
        "eligible": not blockers,
        "blockers": blockers,
        "borrower_name": borrower,
        "creditor_name": creditor,
        "funder_type": kind,
        "external_creditor": external,
        "contracts": [
            {"id": c.id, "title": c.title, "executed_on": c.executed_on, "sha256": c.sha256}
            for c in contracts
        ],
        "authorities": [
            {
                "id": a.id,
                "payee_name": a.payee_name,
                "settlement_destination_ref": a.settlement_destination_ref,
            }
            for a in authorities
        ],
        "installments": schedule,
        "schedule_sha256": pay._canonical_hash(
            {"facility_id": str(loan.id), "installments": schedule}
        ),
        "plan_id": previous.id if previous else None,
        "plan_status": previous.status if previous else None,
    }


async def prepare(db, loan, profile, review, actor):
    """Caller locks the profile and facility. Preparing the plan never authorizes or releases a debit."""
    pay.require_manager(actor)
    fingerprint = pay._canonical_hash(review.model_dump(mode="json", exclude={"idempotency_key"}))
    if review.idempotency_key:
        replay = await db.scalar(
            select(PrivateFundingPaymentPlan)
            .where(
                PrivateFundingPaymentPlan.application_profile_id == profile.id,
                PrivateFundingPaymentPlan.schedule_snapshot["review_operation_id"].as_string()
                == review.idempotency_key,
            )
            .limit(1)
        )
        if replay:
            if (
                replay.servicing_facility_id != loan.id
                or replay.schedule_snapshot.get("review_fingerprint") != fingerprint
            ):
                raise HTTPException(
                    409, "This payment request key belongs to a different agreement review."
                )
            return replay
    info = await preview(db, loan, profile)
    contract = await db.get(
        ServicingContract, review.contract_id, with_for_update=True, populate_existing=True
    )
    if (
        not contract
        or contract.facility_id != loan.id
        or contract.sha256 != review.expected_contract_sha256
    ):
        raise HTTPException(
            409, "Select the retained executed agreement for this loan and review its current copy."
        )
    previous = await latest_plan(db, loan)
    if previous and previous.status in {"draft", "authorized", "active", "paused"}:
        old = previous.schedule_snapshot or {}
        if (
            previous.filed_contract_id == review.contract_id
            and previous.agreement_sha256 == review.expected_contract_sha256
            and old.get("reviewed_schedule_sha256") == review.expected_schedule_sha256
            and old.get("borrower_name") == review.borrower_name
            and previous.creditor_name == review.creditor_name
            and old.get("funder_type") == review.funder_type
            and previous.servicing_authority_id == review.servicing_authority_id
        ):
            return previous
        raise HTTPException(
            409,
            "A different payment plan is already open for this loan. Review it before preparing another.",
        )
    if not info["eligible"]:
        raise HTTPException(409, info["blockers"][0])
    if (
        review.expected_schedule_sha256 != info["schedule_sha256"]
        or review.borrower_name != info["borrower_name"]
        or review.creditor_name != info["creditor_name"]
        or review.funder_type != info["funder_type"]
    ):
        raise HTTPException(
            409,
            "The borrower, creditor, funding source or installments changed. Review the loan again.",
        )
    authority = next(
        (a for a in info["authorities"] if a["id"] == review.servicing_authority_id), None
    )
    if (info["external_creditor"] or review.servicing_authority_id) and not authority:
        raise HTTPException(
            409, "Select the effective servicing authority for this creditor and business."
        )
    await servicing_documents.filed_contract_pdf(db, loan.id, contract.id)
    reviewed = datetime.now(UTC)
    if not contract.ach_reviewed_at:
        try:
            async with db.begin_nested():
                contract.ach_reviewed_at = reviewed
                await db.flush()
        except IntegrityError as exc:
            if "uq_servicing_verified_contract_sha" not in str(
                exc.orig
            ) and "servicing_contracts.sha256" not in str(exc.orig):
                raise
            raise HTTPException(
                409, "This executed agreement already supports a separate loan filing."
            ) from exc
    amounts = info["installments"]
    version = 1 + (
        await db.scalar(
            select(func.max(PrivateFundingPaymentPlan.version)).where(
                PrivateFundingPaymentPlan.application_profile_id == profile.id
            )
        )
        or 0
    )
    snapshot = {
        "agreement_source": "filed_contract",
        "review_operation_id": review.idempotency_key,
        "review_fingerprint": fingerprint,
        "agreement_version": contract.source_version_id or f"sha256:{contract.sha256}",
        "filed_contract_id": str(contract.id),
        "agreement_sha256": contract.sha256,
        "agreement_executed_on": contract.executed_on.isoformat(),
        "servicing_facility_id": str(loan.id),
        "application_term_sheet_id": str(loan.term_sheet_id),
        "application_term_sheet_version": loan.term_sheet_version,
        "funder_type": info["funder_type"],
        "borrower_name": info["borrower_name"],
        "creditor_name": info["creditor_name"],
        "payee_name": authority["payee_name"] if authority else loan.creditor_name,
        "settlement_destination_ref": authority["settlement_destination_ref"]
        if authority
        else None,
        "servicing_authority_id": str(review.servicing_authority_id) if authority else None,
        "reviewed_by": str(actor.id),
        "reviewed_at": reviewed.isoformat(),
        "attest_parties": True,
        "attest_fixed_schedule": True,
        "attest_private_funding": True,
        "reviewed_schedule_sha256": info["schedule_sha256"],
        "installments": amounts,
    }
    first = date.fromisoformat(amounts[0]["due_date"])
    plan = PrivateFundingPaymentPlan(
        application_profile_id=profile.id,
        client_id=profile.client_id,
        loan_id=profile.loan_id,
        servicing_facility_id=loan.id,
        filed_contract_id=contract.id,
        agreement_sha256=contract.sha256,
        agreement_reference=f"{contract.title} ({contract.id})",
        funding_party_kind=info["funder_type"],
        creditor_name=loan.creditor_name,
        payee_name=snapshot["payee_name"],
        settlement_destination_ref=snapshot["settlement_destination_ref"],
        funding_confirmation_id=loan.funding_confirmation_id,
        servicing_authority_id=review.servicing_authority_id,
        version=version,
        status="draft",
        cadence="custom",
        total_amount_cents=sum(r["amount_cents"] for r in amounts),
        installment_count=len(amounts),
        first_due_date=first,
        next_due_date=first,
        schedule_snapshot=snapshot,
        schedule_sha256=pay._canonical_hash(snapshot),
        created_by_user_id=actor.id,
        supersedes_id=previous.id if previous else None,
    )
    db.add(plan)
    await db.flush()
    db.add_all(
        [
            PaymentInstallment(
                plan_id=plan.id,
                servicing_installment_id=UUID(r["installment_id"]),
                sequence=i,
                due_date=date.fromisoformat(r["due_date"]),
                amount_cents=r["amount_cents"],
            )
            for i, r in enumerate(amounts, 1)
        ]
    )
    await pay.log_event(
        db,
        profile_id=profile.id,
        actor_id=actor.id,
        event_type="servicing.ach_agreement_reviewed",
        entity_type="private_funding_payment_plan",
        entity_id=plan.id,
        summary="Verified the executed private funding agreement and prepared its fixed ACH schedule",
        metadata={
            "facility_id": str(loan.id),
            "contract_id": str(contract.id),
            "agreement_sha256": contract.sha256,
            "schedule_sha256": plan.schedule_sha256,
        },
    )
    await db.flush()
    return plan


async def is_current(db, plan):
    snap = plan.schedule_snapshot or {}
    if (
        snap.get("agreement_source") != "filed_contract"
        or pay._canonical_hash(snap) != plan.schedule_sha256
        or not (snap.get("reviewed_by") and snap.get("reviewed_at"))
        or not all(
            snap.get(k) is True
            for k in ("attest_parties", "attest_fixed_schedule", "attest_private_funding")
        )
    ):
        return False
    loan = await db.get(CoverageClosing, plan.servicing_facility_id)
    contract = await db.get(ServicingContract, plan.filed_contract_id)
    if (
        not loan
        or not contract
        or not contract.ach_reviewed_at
        or contract.facility_id != loan.id
        or loan.profile_id != plan.application_profile_id
        or loan.term_kind != "application_term_sheet"
        or loan.status != "closed"
        or loan.refinanced_by_id
        or loan.servicing_agreement_id
        or loan.creditor_name != plan.creditor_name
        or contract.sha256 != plan.agreement_sha256
        or snap.get("filed_contract_id") != str(contract.id)
        or snap.get("servicing_facility_id") != str(loan.id)
        or snap.get("agreement_sha256") != contract.sha256
        or snap.get("agreement_executed_on") != contract.executed_on.isoformat()
        or snap.get("agreement_version")
        != (contract.source_version_id or f"sha256:{contract.sha256}")
        or snap.get("funder_type") != plan.funding_party_kind
        or snap.get("creditor_name") != plan.creditor_name
        or snap.get("payee_name") != plan.payee_name
        or snap.get("settlement_destination_ref") != plan.settlement_destination_ref
        or snap.get("servicing_authority_id")
        != (str(plan.servicing_authority_id) if plan.servicing_authority_id else None)
        or snap.get("application_term_sheet_id") != str(loan.term_sheet_id)
        or snap.get("application_term_sheet_version") != loan.term_sheet_version
    ):
        return False
    sheet = await db.get(ApplicationTermSheet, loan.term_sheet_id)
    if (
        not sheet
        or sheet.profile_id != loan.profile_id
        or sheet.version != loan.term_sheet_version
        or sheet.funder_type != snap.get("funder_type")
        or sheet.funder_type not in pay.PRIVATE_FUNDER_TYPES
    ):
        return False
    bound = (
        await db.execute(
            select(PaymentInstallment, ServicingInstallment)
            .join(
                ServicingInstallment,
                ServicingInstallment.id == PaymentInstallment.servicing_installment_id,
            )
            .where(
                PaymentInstallment.plan_id == plan.id, ServicingInstallment.facility_id == loan.id
            )
            .order_by(PaymentInstallment.sequence)
        )
    ).all()
    if (
        not bound
        or len(bound) != plan.installment_count
        or len(bound) != len(snap["installments"])
        or plan.total_amount_cents != sum(row.amount_cents for row, _ in bound)
    ):
        return False
    return all(
        r.amount_cents == signed.amount_cents == frozen["amount_cents"]
        and str(r.servicing_installment_id) == frozen["installment_id"]
        and signed.sequence == frozen["sequence"]
        and r.due_date == pay.next_banking_day(signed.due_date)
        and r.due_date.isoformat() == frozen["due_date"]
        for (r, signed), frozen in zip(bound, snap["installments"], strict=True)
    )
