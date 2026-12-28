"""Separate projections for current QC balances and recorded cash, without borrower details.

Each child ledger is reduced at its own grain before joining. Current funding and
fees are independently unique per profile. Never join fee receipts to raw refunds,
signatures or campaign rows, all of which can be one-to-many.
"""

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import Date, DateTime, and_, case, cast, func, literal, null, or_, select, union_all

from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketDocumentSignature, BucketFile, BucketRequestedDocument
from app.models.payments import (
    ActualFundingConfirmation,
    BankDirectFeeReceipt,
    FeeObligation,
    FeeObligationLine,
    PaymentRefund,
    PaymentTransfer,
)
from app.services.payments import COLLECTED_TRANSFER_STATUS, REFUND_COMPLETED_STATUSES


def _ach(fees, as_of):
    transfer = PaymentTransfer
    refund = PaymentRefund
    refunds = (
        select(refund.transfer_id, func.sum(refund.amount_cents).label("amount"))
        .join(transfer, transfer.id == refund.transfer_id)
        .join(fees, fees.c.id == transfer.fee_obligation_id)
        .where(
            refund.status.in_(REFUND_COMPLETED_STATUSES),
            or_(refund.completed_at.is_(None), refund.completed_at <= as_of),
        )
        .group_by(refund.transfer_id)
        .subquery()
    )
    received = and_(
        transfer.status == COLLECTED_TRANSFER_STATUS,
        transfer.returned_at.is_(None),
        transfer.cancelled_at.is_(None),
        or_(transfer.funds_available_at.is_(None), transfer.funds_available_at <= as_of),
    )
    refunded = func.coalesce(refunds.c.amount, 0)
    amount = case((received, transfer.amount_cents), else_=0)
    mismatch = or_(
        transfer.application_profile_id != fees.c.profile_id,
        transfer.installment_id.is_not(None),
        refunded > amount,
    )
    return (
        select(
            transfer.fee_obligation_id.label("id"),
            func.sum(amount - refunded).label("ach"),
            func.sum(refunded).label("refunded"),
            func.max(case((mismatch, 1), else_=0)).label("invalid"),
        )
        .join(fees, fees.c.id == transfer.fee_obligation_id)
        .outerjoin(refunds, refunds.c.transfer_id == transfer.id)
        .group_by(transfer.fee_obligation_id)
        .subquery()
    )


def _receipts(fees, through):
    receipt = BankDirectFeeReceipt
    bank = receipt.receipt_type == "bank_direct"
    external = receipt.receipt_type == "external_manual"
    return (
        select(
            receipt.obligation_id.label("id"),
            func.sum(case((bank, receipt.amount_cents), else_=0)).label("bank"),
            func.sum(case((external, receipt.amount_cents), else_=0)).label("external"),
            func.max(case((or_(bank, external), 0), else_=1)).label("invalid"),
        )
        .join(fees, fees.c.id == receipt.obligation_id)
        .where(receipt.received_on <= through)
        .group_by(receipt.obligation_id)
        .subquery()
    )


def _component_evidence(fees, as_of):
    # Mirror payments.fee_lines_have_current_governing_agreements without loading
    # document contents, signer information, or a profile ORM object per line.
    line = FeeObligationLine
    signature = BucketDocumentSignature
    request = BucketRequestedDocument
    kind = case(
        (line.line_type == "origination", "success_fee_agreement"),
        (line.line_type == "consulting", "contract_consulting_addendum"),
    )
    signed = (
        select(1)
        .select_from(signature)
        .join(request, request.id == signature.requested_document_id)
        .where(
            signature.result_file_id == line.governing_agreement_document_id,
            signature.signed_at <= as_of,
            signature.esign_consent.is_(True),
            request.signature_kind == kind,
        )
        .exists()
    )
    valid = and_(
        signed,
        line.agreement_component_scope == line.line_type,
        line.governing_agreement_sha256.regexp_match("^[a-fA-F0-9]{64}$"),
        BucketFile.bucket_id == ApplicationProfile.primary_bucket_id,
        BucketFile.deleted_at.is_(None),
        func.lower(BucketFile.content_hash) == func.lower(line.governing_agreement_sha256),
        line.amount_cents > 0,
        or_(
            and_(
                line.line_type == "origination", line.amount_cents == fees.c.origination_fee_cents
            ),
            and_(
                line.line_type == "consulting",
                line.amount_cents == fees.c.consulting_fee_cents,
                line.earned_confirmed_at <= as_of,
            ),
        ),
    )
    return (
        select(
            line.obligation_id.label("id"),
            func.sum(line.amount_cents).label("components"),
            func.min(case((valid, 1), else_=0)).label("verified"),
        )
        .join(fees, fees.c.id == line.obligation_id)
        .outerjoin(ApplicationProfile, ApplicationProfile.id == fees.c.profile_id)
        .outerjoin(BucketFile, BucketFile.id == line.governing_agreement_document_id)
        .group_by(line.obligation_id)
        .subquery()
    )


def ledger_statement(as_of: datetime, through: date, profile_ids: list[UUID] | None):
    confirmation = ActualFundingConfirmation
    fee = FeeObligation
    funding = select(
        confirmation.application_profile_id.label("profile_id"),
        confirmation.actual_funding_date,
        confirmation.actual_funded_amount,
        confirmation.production_package_id.label("funding_package"),
    ).where(
        confirmation.superseded_at.is_(None),
        confirmation.actual_funded_amount > 0,
        confirmation.actual_funding_date <= through,
        confirmation.confirmed_at <= as_of,
    )
    fees = select(
        fee.id,
        fee.application_profile_id.label("profile_id"),
        fee.production_package_id.label("fee_package"),
        fee.currency,
        fee.origination_fee_cents,
        fee.consulting_fee_cents,
        fee.gross_fee_cents,
        fee.client_ach_cents,
        fee.bank_direct_cents,
        fee.external_cents,
        fee.deferred_cents,
        fee.waived_cents,
    ).where(fee.superseded_at.is_(None), fee.status != "cancelled")
    if profile_ids is not None:
        funding = funding.where(confirmation.application_profile_id.in_(profile_ids))
        fees = fees.where(fee.application_profile_id.in_(profile_ids))
    funding = funding.subquery()
    fees = fees.cte("current_fees")
    ach = _ach(fees, as_of)
    receipts = _receipts(fees, through)
    evidence = _component_evidence(fees, as_of)
    return (
        select(
            func.coalesce(funding.c.profile_id, fees.c.profile_id).label("profile_key"),
            funding.c.actual_funding_date,
            funding.c.actual_funded_amount,
            funding.c.funding_package,
            fees,
            func.coalesce(ach.c.ach, 0).label("ach"),
            func.coalesce(ach.c.refunded, 0).label("refunded"),
            func.coalesce(receipts.c.bank, 0).label("bank"),
            func.coalesce(receipts.c.external, 0).label("external"),
            ach.c.invalid.label("invalid_ach"),
            receipts.c.invalid.label("invalid_receipts"),
            evidence.c.components,
            evidence.c.verified,
        )
        .select_from(funding.join(fees, fees.c.profile_id == funding.c.profile_id, full=True))
        .outerjoin(ach, ach.c.id == fees.c.id)
        .outerjoin(receipts, receipts.c.id == fees.c.id)
        .outerjoin(evidence, evidence.c.id == fees.c.id)
    )


def cash_statement(start: datetime, as_of: datetime, through: date):
    """Posted fee activity, regardless of the lifecycle of the underlying obligation.

    Keep date-only receipts and UTC instants separate. A refund or return in range
    can relate to an older debit, so check lineage *before* trimming the window.
    Never select a free-text reference, transaction ID, or raw provider event.
    """
    fee = FeeObligation
    receipt = BankDirectFeeReceipt
    transfer = PaymentTransfer
    refund = PaymentRefund
    no_date = cast(null(), Date)
    no_time = cast(null(), DateTime(timezone=True))

    # A reference is unique only within a single version. Reuse on a replacement
    # version of the same profile is ambiguous, not evidence of a second payment.
    reference = func.lower(func.trim(receipt.reference))
    allocation = case(
        (receipt.receipt_type == "bank_direct", fee.bank_direct_cents),
        (receipt.receipt_type == "external_manual", fee.external_cents),
        else_=0,
    )
    manual = (
        select(
            literal("receipt").label("kind"),
            receipt.received_on.label("day"),
            no_time.label("stamp"),
            receipt.amount_cents.label("cents"),
            fee.currency,
            or_(
                reference == "",
                func.count().over(partition_by=(fee.application_profile_id, reference)) > 1,
                func.sum(receipt.amount_cents).over(
                    partition_by=(receipt.obligation_id, receipt.receipt_type)
                )
                > allocation,
            ).label("invalid"),
        )
        .join_from(receipt, fee, receipt.obligation_id == fee.id)
        .where(receipt.received_on <= through)
    )
    # Refund IDs are unique; keep each completion date but join the transfer
    # only once for its original receipt and potential subsequent ACH return.
    credits = (
        select(refund.transfer_id, refund.amount_cents, refund.completed_at, refund.status)
        .where(
            or_(refund.status.in_(REFUND_COMPLETED_STATUSES), refund.completed_at.is_not(None)),
            or_(refund.completed_at.is_(None), refund.completed_at <= as_of),
        )
        .cte("posted_refunds")
    )
    refunded = (
        select(credits.c.transfer_id, func.sum(credits.c.amount_cents).label("amount"))
        .group_by(credits.c.transfer_id)
        .subquery()
    )
    returned = transfer.status == "returned"
    paid = transfer.status == COLLECTED_TRANSFER_STATUS
    available = transfer.funds_available_at
    reversed_at = transfer.returned_at
    net = case((reversed_at <= as_of, 0), else_=transfer.amount_cents) - func.coalesce(
        refunded.c.amount, 0
    )
    charges = (
        select(
            transfer.id,
            transfer.amount_cents,
            fee.currency,
            available,
            reversed_at,
            returned.label("returned"),
            or_(
                transfer.application_profile_id != fee.application_profile_id,
                transfer.installment_id.is_not(None),
                transfer.cancelled_at.is_not(None),
                ~or_(paid, returned),
                and_(~returned, reversed_at.is_not(None)),
                and_(reversed_at.is_not(None), reversed_at < available),
                net < 0,
                func.sum(net).over(partition_by=fee.id) > fee.client_ach_cents,
            ).label("invalid"),
        )
        .join_from(transfer, fee, transfer.fee_obligation_id == fee.id)
        .outerjoin(refunded, refunded.c.transfer_id == transfer.id)
        .where(
            or_(
                paid,
                returned,
                available.is_not(None),
                reversed_at.is_not(None),
                refunded.c.amount.is_not(None),
            ),
            or_(available.is_(None), available <= as_of, refunded.c.amount.is_not(None)),
        )
        .cte("fee_charges")
    )
    charge = charges.c
    deposits = select(
        literal("receipt"),
        no_date,
        charge.funds_available_at,
        charge.amount_cents,
        charge.currency,
        charge.invalid,
    )
    returns = select(
        literal("return"),
        no_date,
        charge.returned_at,
        charge.amount_cents,
        charge.currency,
        or_(charge.invalid, charge.funds_available_at.is_(None)),
    ).where(or_(charge.returned, charge.returned_at.is_not(None)))
    refunds = select(
        literal("refund"),
        no_date,
        credits.c.completed_at,
        credits.c.amount_cents,
        charge.currency,
        or_(
            charge.invalid,
            charge.funds_available_at.is_(None),
            credits.c.status.not_in(REFUND_COMPLETED_STATUSES),
            credits.c.completed_at < charge.funds_available_at,
        ),
    ).join_from(credits, charges, credits.c.transfer_id == charge.id)
    postings = union_all(manual, deposits, returns, refunds).subquery()
    day, stamp = postings.c.day, postings.c.stamp
    return select(postings).where(
        or_(day >= start.date(), stamp.between(start, as_of), and_(day.is_(None), stamp.is_(None)))
    )
