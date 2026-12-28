"""Real local ledger queries; no provider or storage calls."""

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models.coverage_closing import CoverageClosing
from app.models.loan_portal_payments import (
    LoanPortalPayment,
    LoanScheduleRevision,
)
from app.models.payments import (
    PaymentInstallment,
    PaymentTransfer,
    PrivateFundingPaymentPlan,
    ServicingManualPayment,
)
from app.services import loan_portal_allocation as allocation
from app.services import loan_portal_holds as holds
from app.services import loan_servicing_payments as servicing
from app.tests.test_loan_servicing_payments import LocalLedger, facility


@pytest.fixture
def db():
    ledger = LocalLedger()
    yield ledger
    ledger.session.close()
    ledger.engine.dispose()


async def setup(db, **terms):
    f = facility(**terms)
    entity = CoverageClosing(
        id=f.id,
        profile_id=f.profile_id,
        term_kind=f.term_kind,
        term_sheet_id=uuid4(),
        term_sheet_version=1,
        offer_item_id=uuid4(),
        decision_at=datetime.now(UTC),
        terms=f.terms,
        payoffs=[],
        status="closed",
        revision=1,
        closing_date=f.closing_date,
        first_payment_date=f.first_payment_date,
    )
    db.add(entity)
    rows = servicing.build_contractual_schedule(entity)
    db.add_all(rows)
    await db.flush()
    await allocation.save_policy(
        db,
        entity,
        {
            "expected_version": 0,
            "allocation_order": ["fees", "interest", "principal"],
            "overdue_first": True,
            "extra_principal_method": "keep_payment",
            "agreement_reference": "Signed loan terms",
        },
    )
    return entity, rows


def test_policy_permutation_and_unknown_legacy_partial():
    from pydantic import ValidationError

    from app.schemas.loan_portal_payments import PaymentPolicyWrite

    with pytest.raises(ValidationError):
        PaymentPolicyWrite(
            expected_version=0,
            allocation_order=["principal"] * 3,
            extra_principal_method="recast",
            agreement_reference="terms",
        )
    row = SimpleNamespace(
        id=uuid4(), principal_cents=900, amount_cents=1000, due_date=date(2026, 1, 31), sequence=1
    )
    results, remainder, warnings = allocation.calculate_allocation(
        [row],
        {row.id: [{"credited_cents": 200, "status": "received"}]},
        {},
        {},
        {"overdue_first": True, "allocation_order": ["interest", "principal", "fees"]},
        amount_cents=300,
        received_on=date(2026, 2, 1),
    )
    assert results == [] and remainder == 300 and warnings


@pytest.mark.asyncio
async def test_partial_post_idempotency_and_exact_principal(db):
    f, rows = await setup(db, rate_pct=12)
    report = uuid4()
    result = await allocation.apply_confirmed_wire(
        db,
        f,
        report_id=report,
        amount_cents=10000,
        received_on=date(2026, 1, 31),
        reference="BANK-1",
    )
    assert result["principal_cents"] == 8800 and result["interest_cents"] == 1200
    again = await allocation.apply_confirmed_wire(
        db,
        f,
        report_id=report,
        amount_cents=10000,
        received_on=date(2026, 1, 31),
        reference="BANK-1",
    )
    assert result["payment_id"] == again["payment_id"]
    with pytest.raises(HTTPException, match="already recorded"):
        await allocation.apply_confirmed_wire(
            db,
            f,
            report_id=uuid4(),
            amount_cents=10000,
            received_on=date(2026, 1, 31),
            reference="bank-1",
        )
    summary = (await servicing.servicing_summaries(db, [f]))[f.id]
    assert summary["paid_cents"] == 10000 and summary["remaining_principal_cents"] == 111200
    assert len((await db.scalars(select(LoanPortalPayment))).all()) == 1


@pytest.mark.asyncio
async def test_io_prepayment_never_reduces_principal(db):
    f, rows = await setup(db, structure="interest_only", rate_pct=12)
    result = await allocation.apply_confirmed_wire(
        db, f, report_id=uuid4(), amount_cents=3000, received_on=date(2026, 1, 20), reference="IO"
    )
    assert result["principal_cents"] == 0 and result["interest_cents"] == 3000
    summary = (await servicing.servicing_summaries(db, [f]))[f.id]
    assert summary["remaining_principal_cents"] == 120000
    assert rows[-1].principal_cents == 120000


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["keep_payment", "recast"])
async def test_extra_principal_revision_and_reversal(db, method):
    f, rows = await setup(db, rate_pct=12, term_months=6)
    if method == "recast":
        await allocation.save_policy(
            db,
            f,
            {
                "expected_version": 1,
                "allocation_order": ["fees", "interest", "principal"],
                "overdue_first": True,
                "extra_principal_method": method,
                "agreement_reference": "Signed terms",
            },
        )
    original = [r.amount_cents for r in rows]
    result = await allocation.apply_confirmed_wire(
        db,
        f,
        report_id=uuid4(),
        amount_cents=original[0] + 10000,
        received_on=date(2026, 1, 31),
        reference="EXTRA",
        extra_to_principal=True,
    )
    assert result["extra_cents"] == 10000 and result["schedule_revision_id"]
    assert (
        rows[1].amount_cents < original[1]
        if method == "recast"
        else rows[1].amount_cents == original[1]
    )
    assert (await servicing.servicing_summaries(db, [f]))[f.id][
        "remaining_principal_cents"
    ] == 120000 - result["principal_cents"]
    reversed_result = await allocation.reverse_payment(
        db, f, UUID(result["payment_id"]), "Bank rejected transfer"
    )
    assert reversed_result["status"] == "reversed"
    assert (await servicing.servicing_summaries(db, [f]))[f.id]["paid_cents"] == 0
    assert len((await db.scalars(select(LoanScheduleRevision))).all()) == 2


@pytest.mark.asyncio
async def test_unapplied_receipt_can_allocate_after_policy_setup(db):
    f, rows = await setup(db)
    f.terms = {**f.terms, "memo": "amended"}
    result = await allocation.apply_confirmed_wire(
        db,
        f,
        report_id=uuid4(),
        amount_cents=1000,
        received_on=date(2026, 1, 31),
        reference="UNAPPLIED",
    )
    assert result["unapplied_cents"] == 1000 and not result["allocations"]
    await allocation.save_policy(
        db,
        f,
        {
            "expected_version": 1,
            "allocation_order": ["fees", "interest", "principal"],
            "overdue_first": True,
            "extra_principal_method": "keep_payment",
            "agreement_reference": "Amended terms",
        },
    )
    applied = await allocation.retry_allocation(db, f, UUID(result["payment_id"]))
    assert applied["status"] == "applied" and applied["unapplied_cents"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("transfer_state", ["submitting", "submitted", "pending"])
async def test_report_owned_holds_and_inflight_boundary(db, transfer_state):
    f, rows = await setup(db)
    one, two = uuid4(), uuid4()
    await holds.create_wire_holds(db, f, one, amount_cents=1000, received_on=date(2026, 1, 31))
    await holds.create_wire_holds(db, f, two, amount_cents=1000, received_on=date(2026, 1, 31))
    await holds.resolve_wire_holds(db, one, "Not received")
    assert await holds.active_hold(db, rows[0].id)
    ach = PaymentInstallment(
        id=uuid4(),
        plan_id=uuid4(),
        servicing_installment_id=rows[0].id,
        sequence=1,
        due_date=rows[0].due_date,
        amount_cents=rows[0].amount_cents,
        status="processing",
    )
    db.add(ach)
    transfer = PaymentTransfer(
        id=uuid4(),
        application_profile_id=f.profile_id,
        installment_id=ach.id,
        funding_source_id=uuid4(),
        mandate_id=uuid4(),
        amount_cents=ach.amount_cents,
        status=transfer_state,
        ach_class="CCD",
        idempotency_key="inflight",
    )
    db.add(transfer)
    await db.flush()
    status = await holds.report_hold_status(db, two)
    assert (
        status["in_flight_installment_ids"] == [str(rows[0].id)]
        and not status["held_installment_ids"]
    )
    with pytest.raises(HTTPException, match="in-flight ACH"):
        await allocation.apply_confirmed_wire(
            db, f, report_id=two, amount_cents=1000, received_on=date(2026, 1, 31), reference="RACE"
        )


@pytest.mark.asyncio
async def test_legacy_duplicate_refuses_portal_post(db):
    f, rows = await setup(db)
    db.add(
        ServicingManualPayment(
            installment_id=rows[0].id,
            idempotency_key=uuid4(),
            amount_cents=1000,
            received_on=date(2026, 1, 31),
            reference="LEGACY",
            pdf_bucket_file_id=uuid4(),
            pdf_sha256="a" * 64,
        )
    )
    await db.flush()
    with pytest.raises(HTTPException, match="already recorded"):
        await allocation.apply_confirmed_wire(
            db,
            f,
            report_id=uuid4(),
            amount_cents=1000,
            received_on=date(2026, 1, 31),
            reference="legacy",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("structure,io_months", [("simple_interest", 0), ("amortizing", 2)])
async def test_flat_interest_and_hybrid_phase_preserved(db, structure, io_months):
    f, rows = await setup(
        db, structure=structure, interest_only_months=io_months, rate_pct=12, term_months=6
    )
    before = [(r.amount_cents, r.principal_cents) for r in rows]
    received = rows[io_months].due_date
    amount = sum(r.amount_cents for r in rows[: io_months + 1]) + 5000
    result = await allocation.apply_confirmed_wire(
        db,
        f,
        report_id=uuid4(),
        amount_cents=amount,
        received_on=received,
        reference="PHASE",
        extra_to_principal=True,
    )
    assert result["extra_cents"] == 5000
    if io_months:
        assert [(r.amount_cents, r.principal_cents) for r in rows[:io_months]] == before[:io_months]
    if structure == "simple_interest":
        assert all(r.amount_cents - r.principal_cents == 1200 for r in rows if r.amount_cents)


@pytest.mark.asyncio
async def test_held_intent_is_not_cancelled_or_submitted(db, monkeypatch):
    from app.services import payments

    f, rows = await setup(db)
    plan = PrivateFundingPaymentPlan(
        id=uuid4(), application_profile_id=f.profile_id, servicing_facility_id=f.id, status="active"
    )
    db.add(plan)
    ach = PaymentInstallment(
        id=uuid4(),
        plan_id=plan.id,
        servicing_installment_id=rows[0].id,
        sequence=1,
        due_date=rows[0].due_date,
        amount_cents=rows[0].amount_cents,
        status="scheduled",
    )
    db.add(ach)
    transfer = PaymentTransfer(
        id=uuid4(),
        application_profile_id=f.profile_id,
        installment_id=ach.id,
        funding_source_id=uuid4(),
        mandate_id=uuid4(),
        amount_cents=ach.amount_cents,
        status="authorizing",
        ach_class="CCD",
        idempotency_key="held-intent",
    )
    db.add(transfer)
    await db.flush()
    await holds.create_wire_holds(db, f, uuid4(), [rows[0].id])
    ready = AsyncMock()
    monkeypatch.setattr(payments, "transfer_dispatch_readiness", ready)
    monkeypatch.setattr(payments, "_firm_today", lambda: rows[0].due_date)
    assert await payments.claim_due_transfers(db) == []
    assert await payments.materialize_due_installment_transfers(db) == 0
    ready.assert_not_awaited()
    assert ach.status == "scheduled" and transfer.status == "authorizing"


@pytest.mark.asyncio
async def test_fee_allocation_and_return_restore_outstanding(db):
    from app.models.loan_collection import LoanLateFee

    f, rows = await setup(db, rate_pct=12)
    db.add(
        LoanLateFee(
            id=uuid4(),
            facility_id=f.id,
            installment_id=rows[0].id,
            policy_revision=1,
            amount_cents=1000,
            basis_cents=rows[0].amount_cents,
            assessed_on=date(2026, 2, 1),
            policy_snapshot={},
            status="assessed",
        )
    )
    await db.flush()
    result = await allocation.apply_confirmed_wire(
        db, f, report_id=uuid4(), amount_cents=1500, received_on=date(2026, 2, 1), reference="FEE"
    )
    assert (
        result["fees_cents"] == 1000
        and result["interest_cents"] == 500
        and result["principal_cents"] == 0
    )
    assert (await allocation.fee_credits(db, f.id))[rows[0].id] == 1000
    await allocation.reverse_payment(db, f, UUID(result["payment_id"]), "Returned wire")
    assert not await allocation.fee_credits(db, f.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_kind", ["legacy_manual", "ach"])
async def test_existing_rails_use_same_policy_once_without_raw_double_credit(db, source_kind):
    from app.models.loan_collection import LoanLateFee

    f, rows = await setup(db, rate_pct=12)
    source_id = uuid4()
    if source_kind == "legacy_manual":
        db.add(
            ServicingManualPayment(
                id=source_id,
                installment_id=rows[0].id,
                idempotency_key=uuid4(),
                amount_cents=1500,
                received_on=date(2026, 2, 1),
                reference="EXTERNAL",
                pdf_bucket_file_id=uuid4(),
                pdf_sha256="a" * 64,
            )
        )
    else:
        ach = PaymentInstallment(
            id=uuid4(),
            plan_id=uuid4(),
            servicing_installment_id=rows[0].id,
            sequence=1,
            due_date=rows[0].due_date,
            amount_cents=1500,
            status="completed",
        )
        db.add(ach)
        db.add(
            PaymentTransfer(
                id=source_id,
                application_profile_id=f.profile_id,
                installment_id=ach.id,
                funding_source_id=uuid4(),
                mandate_id=uuid4(),
                amount_cents=1500,
                status="funds_available",
                funds_available_at=datetime(2026, 2, 1, tzinfo=UTC),
                ach_class="CCD",
                idempotency_key="external-ach",
            )
        )
    db.add(
        LoanLateFee(
            id=uuid4(),
            facility_id=f.id,
            installment_id=rows[0].id,
            policy_revision=1,
            amount_cents=1000,
            basis_cents=rows[0].amount_cents,
            assessed_on=date(2026, 2, 1),
            policy_snapshot={},
            status="assessed",
        )
    )
    await db.flush()
    result = await allocation.apply_external_receipt(
        db,
        f,
        source_kind=source_kind,
        source_id=source_id,
        amount_cents=1500,
        received_on=date(2026, 2, 1),
        reference="EXTERNAL",
    )
    assert result["fees_cents"] == 1000 and result["interest_cents"] == 500
    await allocation.apply_external_receipt(
        db,
        f,
        source_kind=source_kind,
        source_id=source_id,
        amount_cents=1500,
        received_on=date(2026, 2, 1),
        reference="EXTERNAL",
    )
    summary = (await servicing.servicing_summaries(db, [f]))[f.id]
    assert summary["paid_cents"] == 500 and summary["remaining_principal_cents"] == 120000
    assert (await allocation.fee_credits(db, f.id))[rows[0].id] == 1000
    await allocation.reverse_external_receipt(
        db, source_kind=source_kind, source_id=source_id, reason="Returned"
    )
    assert (await servicing.servicing_summaries(db, [f]))[f.id]["paid_cents"] == 0
    assert not await allocation.fee_credits(db, f.id)
    history = (await servicing._entries(db, [rows[0].id]))[rows[0].id]
    assert sum(e["amount_cents"] for e in history if e["status"] == "returned") == 1500
    assert sum(e["credited_cents"] for e in history) == 0


@pytest.mark.asyncio
async def test_hybrid_io_phase_preserves_balloon_and_leaves_excess_unapplied(db):
    f, rows = await setup(
        db, structure="amortizing", interest_only_months=2, rate_pct=12, term_months=6
    )
    before = [(r.amount_cents, r.principal_cents) for r in rows]
    result = await allocation.apply_confirmed_wire(
        db,
        f,
        report_id=uuid4(),
        amount_cents=10000,
        received_on=date(2026, 1, 20),
        reference="HYBRID-IO",
        extra_to_principal=True,
    )
    assert (
        result["principal_cents"] == 0
        and result["interest_cents"] == 2400
        and result["unapplied_cents"] == 7600
    )
    assert [(r.amount_cents, r.principal_cents) for r in rows] == before


async def queued_plan(db, f, rows, statuses):
    plan = PrivateFundingPaymentPlan(
        id=uuid4(),
        application_profile_id=f.profile_id,
        servicing_facility_id=f.id,
        status="active",
        record_version=1,
    )
    db.add(plan)
    installments, transfers = [], []
    for index, transfer_status in enumerate(statuses):
        ach = PaymentInstallment(
            id=uuid4(),
            plan_id=plan.id,
            servicing_installment_id=rows[index].id,
            sequence=index + 1,
            due_date=rows[index].due_date,
            amount_cents=rows[index].amount_cents,
            status="processing",
        )
        db.add(ach)
        transfer = PaymentTransfer(
            id=uuid4(),
            application_profile_id=f.profile_id,
            installment_id=ach.id,
            funding_source_id=uuid4(),
            mandate_id=uuid4(),
            amount_cents=ach.amount_cents,
            status=transfer_status,
            ach_class="CCD",
            idempotency_key=f"queue-{index}",
            created_at=datetime(2026, 1, index + 1, tzinfo=UTC),
        )
        db.add(transfer)
        installments.append(ach)
        transfers.append(transfer)
    await db.flush()
    return plan, installments, transfers


@pytest.mark.asyncio
@pytest.mark.parametrize("unrelated_status", ["authorizing", "submitted"])
async def test_confirm_held_queued_debit_credits_wire_only_cancels_overlap(db, unrelated_status):
    f, rows = await setup(db, rate_pct=12)
    plan, ach, transfers = await queued_plan(db, f, rows, ["authorizing", unrelated_status])
    report = uuid4()
    held = await holds.create_wire_holds(
        db, f, report, amount_cents=10000, received_on=rows[0].due_date
    )
    assert held["held_installment_ids"] == [str(rows[0].id)]
    result = await allocation.apply_confirmed_wire(
        db,
        f,
        report_id=report,
        amount_cents=10000,
        received_on=rows[0].due_date,
        reference="CONFIRMED-QUEUED",
    )
    assert (
        result["status"] == "applied"
        and result["applied_cents"] == 10000
        and result["unapplied_cents"] == 0
    )
    assert transfers[0].status == "cancelled" and ach[0].status == "manual_partial"
    assert transfers[1].status == unrelated_status and ach[1].status == "processing"
    assert (await servicing.servicing_summaries(db, [f]))[f.id]["paid_cents"] == 10000


@pytest.mark.asyncio
async def test_held_first_intent_does_not_starve_claim_limit(db, monkeypatch):
    from app.services import payments

    f, rows = await setup(db)
    _plan, _ach, transfers = await queued_plan(db, f, rows, ["authorizing", "authorizing"])
    await holds.create_wire_holds(db, f, uuid4(), [rows[0].id])
    source = SimpleNamespace(plaid_account_id="bank-account", access_token_ciphertext="encrypted")
    ready = AsyncMock(return_value=(source, SimpleNamespace(), None))
    monkeypatch.setattr(payments, "transfer_dispatch_readiness", ready)
    claimed = await payments.claim_due_transfers(db, limit=1)
    assert len(claimed) == 1 and claimed[0].transfer_id == transfers[1].id
    assert transfers[0].status == "authorizing" and transfers[1].status == "submitting"
    ready.assert_awaited_once()
