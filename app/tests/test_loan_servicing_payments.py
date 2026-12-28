"""Exercise loan schedules, actual ledger queries, and evidence without provider calls."""

import io
from datetime import UTC, date, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pypdf import PdfWriter
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.enums import Role
from app.models.bucket import BucketFile
from app.models.coverage_closing import CoverageClosing
from app.models.loan_collection import LoanCollectionPolicy, LoanLateFee
from app.models.loan_economics import ServicingClientCredit
from app.models.loan_portal_payments import (
    LoanPaymentAllocation,
    LoanPaymentPolicy,
    LoanPortalPayment,
    LoanScheduleRevision,
    ServicingDebitHold,
)
from app.models.payments import (
    PaymentInstallment,
    PaymentRefund,
    PaymentTransfer,
    PrivateFundingPaymentPlan,
    ServicingInstallment,
    ServicingManualPayment,
)
from app.routers.loan_servicing_payments import ManualPaymentReport
from app.services import loan_servicing_payments as svc


def facility(**changes):
    terms = dict(
        amount=1200,
        rate_pct=0,
        term_months=3,
        structure="amortizing",
        repayment_frequency="monthly",
        payments_per_year=12,
    )
    terms.update(changes)
    return SimpleNamespace(
        id=uuid4(),
        profile_id=uuid4(),
        term_kind="application_term_sheet",
        terms=terms,
        closing_date=date(2026, 1, 2),
        first_payment_date=date(2026, 1, 31),
        status="closed",
        refinanced_by_id=None,
        refinanced_on=None,
        revision=1,
        creditor_name="QC",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("vertical", "eligible_agreement", "due", "next_action"), [
    ("main_street", False, 500, "review_filed_agreement"),
    ("dealer", False, 500, "prepare_dealer_agreement"),
    ("dealer", True, 500, None),
    ("main_street", False, 0, None),
])
async def test_cockpit_shows_only_supported_ach_next_steps(monkeypatch, vertical, eligible_agreement, due, next_action):
    loan = facility()
    loan.servicing_agreement_id = loan.servicing_agreement_version = None
    rows = [{"can_record_manual": True, "remaining_cents": due}]
    monkeypatch.setattr(svc, "_views", AsyncMock(return_value=({loan.id: rows}, {})))
    monkeypatch.setattr(svc, "_summary", lambda *args: {})
    agreements = AsyncMock(return_value=[{"eligible": True}] if eligible_agreement else [])
    monkeypatch.setattr(svc, "_agreement_options", agreements)
    monkeypatch.setattr("app.services.filed_loan_ach.latest_plan", AsyncMock(return_value=None))
    detail = await svc.payment_detail(object(), loan, SimpleNamespace(vertical=vertical), SimpleNamespace(role=Role.LOAN_EXEC))
    assert detail["ach"]["next_action"] == next_action
    assert not detail["ach"]["eligible"]
    if not due:
        agreements.assert_not_awaited()
    if vertical == "main_street" and due:
        assert "executed private agreement" in detail["ach"]["reason"]


def test_month_end_phase_balloon_weekly_and_manual_maturity():
    f = facility(structure="interest_only", rate_pct=12)
    rows = svc.build_contractual_schedule(f)
    assert [r.due_date.day for r in rows] == [31, 28, 31]
    assert [r.amount_cents for r in rows] == [1200, 1200, 121200]
    assert [r.principal_cents for r in rows] == [0, 0, 120000]
    week = facility(repayment_frequency="weekly", payments_per_year=51.96, term_months=12)
    rows = svc.build_contractual_schedule(week)
    assert len(rows) == 52 and (rows[-1].due_date - rows[-2].due_date).days == 7
    f.terms.update(maturity_date_mode="manual", maturity_date="2026-03-20")
    assert svc.build_contractual_schedule(f)[-1].due_date == date(2026, 3, 20)
    f.terms["maturity_date"] = "2026-01-31"
    with pytest.raises(HTTPException, match="contractual maturity"):
        svc.build_contractual_schedule(f)


def test_disclosed_override_and_signed_stepup_are_frozen():
    f = facility(
        production_schedule=dict(
            payment_count=3,
            periodic_payment="25.30",
            total_repayment="1320.80",
            first_payment_date="2026-01-31",
            rate_structure="fixed",
            repayment_structure="interest_only_then_amortizing",
            post_io_payment="647.74",
        ),
        interest_only_months=1,
    )
    rows = svc.build_contractual_schedule(f)
    assert [r.amount_cents for r in rows] == [2530, 64774, 64776]
    assert all(r.principal_cents is None for r in rows)
    f.terms["production_schedule"]["rate_structure"] = "variable"
    with pytest.raises(HTTPException, match="variable-payment terms"):
        svc.build_contractual_schedule(f)


def test_advanced_balloon_included_once():
    from app.services.loan_schedule import build_schedule

    actual_config = {
        "balloons": [{"id": "curtailment", "month": 6, "type": "amount", "value": 1000}],
        "after_balloon": "recast",
    }
    f = facility(amount=10000, rate_pct=10, term_months=12, repayment_config=actual_config)
    expected = build_schedule(10000, 10, 12, structure="amortizing", repayment_config=actual_config)
    rows = svc.build_contractual_schedule(f)
    assert len(rows) == expected["periods"]
    assert sum(r.amount_cents for r in rows) == svc._cents(expected["total_paid"])
    assert sum(r.principal_cents for r in rows) == 1000000


def pdf_bytes():
    output = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(output)
    return output.getvalue()


def test_private_pdf_is_scoped_versioned_parsed_and_hashed(monkeypatch):
    data = pdf_bytes()
    requested = {}

    def fetch(**kwargs):
        requested.update(kwargs)
        return {"Body": io.BytesIO(data), "VersionId": "v2"}

    monkeypatch.setattr(svc, "_private_s3_client", lambda: SimpleNamespace(get_object=fetch))
    monkeypatch.setattr(svc, "get_settings", lambda: SimpleNamespace(s3_bucket="test-private"))
    file = SimpleNamespace(size_bytes=len(data), s3_key="private/receipt")
    digest = sha256(data).hexdigest()
    assert svc.read_private_pdf(file, version_id="v2", expected_hash=digest) == (data, digest, "v2")
    assert requested == {"Bucket": "test-private", "Key": "private/receipt", "VersionId": "v2"}
    with pytest.raises(HTTPException, match="recorded content"):
        svc.read_private_pdf(file, version_id="v2", expected_hash="0" * 64)
    data = b"%PDF- fake receipt"
    with pytest.raises(HTTPException, match="readable PDF"):
        svc.read_private_pdf(file, version_id=None)


class LocalLedger:
    """Use real ORM selects/joins and writes against memory, with the async session interface."""

    def __init__(self):
        self.engine = create_engine("sqlite://")
        self.session = Session(self.engine, expire_on_commit=False)
        for model in (
            CoverageClosing,
            LoanLateFee,
            LoanPaymentAllocation,
            LoanPaymentPolicy,
            LoanPortalPayment,
            LoanScheduleRevision,
            ServicingDebitHold,
            ServicingInstallment,
            LoanCollectionPolicy,
            ServicingClientCredit,
            ServicingManualPayment,
            PaymentInstallment,
            PaymentTransfer,
            PaymentRefund,
            PrivateFundingPaymentPlan,
            BucketFile,
        ):
            columns = []
            for col in model.__table__.columns:
                kind = col.type.__class__.__name__.lower()
                data_type = (
                    "INTEGER"
                    if "integer" in kind or kind == "boolean"
                    else "DATETIME"
                    if "datetime" in kind
                    else "DATE"
                    if kind == "date"
                    else "TEXT"
                )
                default = (
                    " DEFAULT CURRENT_TIMESTAMP" if col.name in ("created_at", "updated_at") else ""
                )
                columns.append(f'"{col.name}" {data_type}{default}')
            self.session.connection().exec_driver_sql(
                f'CREATE TABLE "{model.__tablename__}" ({", ".join(columns)})'
            )

    async def scalars(self, query):
        return self.session.scalars(query)

    async def execute(self, query):
        return self.session.execute(query)

    async def get(self, model, identity, **kwargs):
        return self.session.get(model, identity)

    async def flush(self):
        self.session.flush()

    def add(self, row):
        self.session.add(row)

    def add_all(self, rows):
        self.session.add_all(rows)


@pytest.fixture
def ledger():
    db = LocalLedger()
    yield db
    db.session.close()
    db.engine.dispose()


@pytest.mark.asyncio
async def test_manual_partial_replay_pdf_scope_aging_and_ach_return(ledger, monkeypatch):
    f = facility()
    profile = SimpleNamespace(id=f.profile_id, primary_bucket_id=uuid4())
    user = SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC)
    monkeypatch.setattr(svc.pay, "_firm_today", lambda: date(2026, 2, 3))
    monkeypatch.setattr(svc.pay, "log_event", AsyncMock())

    async def local_read(fn, *args, **kwargs):
        return b"verified", "f" * 64, "s3-version"

    monkeypatch.setattr(svc.asyncio, "to_thread", local_read)
    await svc.initialize_servicing_schedule(ledger, f)
    await svc.initialize_servicing_schedule(ledger, f)
    rows = await svc._installments(ledger, [f.id])
    assert len(rows) == 3
    ach = PaymentInstallment(
        plan_id=uuid4(),
        servicing_installment_id=rows[0].id,
        sequence=1,
        due_date=rows[0].due_date,
        amount_cents=40000,
    )
    ledger.add(ach)
    file = BucketFile(
        bucket_id=uuid4(),
        file_name="receipt.pdf",
        s3_key="private/object",
        content_type="application/pdf",
    )
    ledger.add(file)
    await ledger.flush()
    report = ManualPaymentReport(
        amount_cents=10000,
        reference="Check 22",
        received_on=date(2026, 2, 2),
        pdf_bucket_file_id=file.id,
        idempotency_key=uuid4(),
    )
    with pytest.raises(HTTPException, match="business's bucket"):
        await svc.record_manual(ledger, f, profile, rows[0].id, report, user)
    file.bucket_id = profile.primary_bucket_id
    transfer = PaymentTransfer(
        application_profile_id=f.profile_id,
        installment_id=ach.id,
        amount_cents=40000,
        funding_source_id=uuid4(),
        mandate_id=uuid4(),
        idempotency_key="ach-1",
        ach_class="CCD",
        status="pending",
        created_at=datetime.now(UTC),
    )
    ledger.add(transfer)
    await ledger.flush()
    with pytest.raises(HTTPException, match="pending ACH"):
        await svc.record_manual(ledger, f, profile, rows[0].id, report, user)
    transfer.status = "funds_available"
    assert (await svc.servicing_summaries(ledger, [f]))[f.id]["paid_cents"] == 40000
    transfer.status = "returned"
    assert (await svc.servicing_summaries(ledger, [f]))[f.id]["past_due_cents"] == 40000
    await svc.record_manual(ledger, f, profile, rows[0].id, report, user)
    assert ach.status == "manual_partial"
    await svc.record_manual(ledger, f, profile, rows[0].id, report, user)
    with pytest.raises(HTTPException, match="already been recorded"):
        await svc.record_manual(
            ledger,
            f,
            profile,
            rows[0].id,
            report.model_copy(update={"idempotency_key": uuid4()}),
            user,
        )
    ach.status = (
        "returned"  # even an out-of-order provider update cannot authorize another full debit
    )
    assert await svc.servicing_collection_blocker(ledger, ach)
    summary = (await svc.servicing_summaries(ledger, [f]))[f.id]
    assert summary["paid_cents"] == 10000 and summary["remaining_principal_cents"] == 110000
    assert summary["past_due_cents"] == 30000 and summary["due_this_month_cents"] == 40000
    receipt = (await svc._entries(ledger, [rows[0].id]))[rows[0].id][0]
    assert receipt["method"] == "manual" and receipt["bucket_id"] == profile.primary_bucket_id
    with pytest.raises(HTTPException, match="receipt not found"):
        await svc.manual_proof(ledger, facility(), receipt["id"])


@pytest.mark.asyncio
async def test_cannot_assign_other_loans_ach_or_wrong_installments():
    f = facility()
    rows = svc.build_contractual_schedule(f)
    ach = [
        PaymentInstallment(
            sequence=r.sequence,
            due_date=svc.pay.next_banking_day(r.due_date),
            amount_cents=r.amount_cents,
        )
        for r in rows
    ]
    plan = SimpleNamespace(servicing_facility_id=uuid4())
    with pytest.raises(HTTPException, match="different loan"):
        await svc._bind(None, plan, rows, ach, new_plan=False)
    plan.servicing_facility_id = None
    ach[0].amount_cents += 1
    with pytest.raises(HTTPException, match="differs"):
        await svc._bind(None, plan, rows, ach, new_plan=False)


@pytest.mark.asyncio
async def test_refinance_rejects_pending_and_preserves_cash_history(ledger, monkeypatch):
    f = facility()
    new = SimpleNamespace(id=uuid4(), profile_id=f.profile_id, closing_date=date(2026, 5, 1))
    monkeypatch.setattr(ledger, "get", AsyncMock(return_value=new), raising=False)
    await svc.initialize_servicing_schedule(ledger, f)
    rows = await svc._installments(ledger, [f.id])
    proof = BucketFile(bucket_id=uuid4(), file_name="proof.pdf", s3_key="proof")
    ledger.add(proof)
    await ledger.flush()
    ledger.add(
        ServicingManualPayment(
            installment_id=rows[0].id,
            idempotency_key=uuid4(),
            amount_cents=10000,
            received_on=date(2026, 2, 1),
            reference="cash",
            pdf_bucket_file_id=proof.id,
            pdf_sha256="a" * 64,
        )
    )
    original_entries = svc._entries
    monkeypatch.setattr(
        svc,
        "_entries",
        AsyncMock(return_value={rows[0].id: [{"credited_cents": 0, "status": "submitted"}]}),
    )
    with pytest.raises(HTTPException, match="pending ACH"):
        await svc.settle_refinanced_facility(ledger, f, closing_id=new.id)
    assert not f.refinanced_by_id
    monkeypatch.setattr(svc, "_entries", original_entries)
    await svc.settle_refinanced_facility(ledger, f, closing_id=new.id)
    await svc.settle_refinanced_facility(ledger, f, closing_id=new.id)
    summary = (await svc.servicing_summaries(ledger, [f]))[f.id]
    assert f.refinanced_on == new.closing_date and f.refinanced_by_id == new.id
    assert summary["remaining_principal_cents"] == 0 and summary["remaining_scheduled_cents"] == 0
    assert summary["paid_cents"] == 10000 and summary["refinanced_cents"] == 110000


def test_agreement_attachment_requires_exact_executed_agreement_and_receivable(monkeypatch):
    from app.services import production_term_sheets

    f = facility()
    sheet = SimpleNamespace(
        id=uuid4(),
        profile_id=f.profile_id,
        consumed_by_package_id=uuid4(),
        status="current",
        funding_party_name=f.creditor_name,
    )
    package = SimpleNamespace(
        id=sheet.consumed_by_package_id,
        term_sheet_id=sheet.id,
        profile_id=f.profile_id,
        stage=2,
        status="executed",
        executed_at=datetime.now(UTC),
        frozen_revision_id=uuid4(),
        executed_pdf_s3_key="private/executed",
        executed_pdf_sha256="c" * 64,
    )
    rows = [
        dict(due_date=r.due_date, amount_cents=r.amount_cents)
        for r in svc.build_contractual_schedule(f)
    ]
    preview = SimpleNamespace(
        eligible=True,
        first_due_date=f.first_payment_date,
        installments=[
            dict(due_date=svc.pay.next_banking_day(r["due_date"]), amount_cents=r["amount_cents"])
            for r in rows
        ],
    )
    monkeypatch.setattr(svc.pay, "preview_private_term_sheet", lambda s: preview)
    monkeypatch.setattr(
        production_term_sheets, "sheet_structure", lambda s: {"payment_basis_amount": 1200}
    )
    assert svc._agreement_blocker(f, rows, sheet, package) is None
    rows[-1]["amount_cents"] -= 1
    assert "every contractual installment" in svc._agreement_blocker(f, rows, sheet, package)
    sheet.funding_party_name = "Different creditor"
    assert "creditor" in svc._agreement_blocker(f, rows, sheet, package)
    package.executed_pdf_sha256 = ""
    assert "executed" in svc._agreement_blocker(f, rows, sheet, package)


def test_no_blank_or_fractional_manual_post_and_no_empty_pdf_id():
    from pydantic import ValidationError

    valid = dict(
        amount_cents=200,
        received_on=date(2026, 1, 31),
        reference="Check A",
        pdf_bucket_file_id=uuid4(),
        idempotency_key=uuid4(),
    )
    for value in (
        {"amount_cents": 0},
        {"amount_cents": 0.1},
        {"reference": "  "},
        {"pdf_bucket_file_id": None},
    ):
        with pytest.raises(ValidationError):
            ManualPaymentReport.model_validate({**valid, **value})


@pytest.mark.asyncio
async def test_mixed_payment_plan_remains_open_until_cash_is_received(ledger, monkeypatch):
    f = facility()
    plan = SimpleNamespace(
        id=uuid4(), status="active", next_due_date=f.first_payment_date, record_version=1
    )
    # One authorized debit is processing and the other obligation has only a partial manual receipt.
    ach = PaymentInstallment(
        plan_id=plan.id,
        sequence=1,
        due_date=f.first_payment_date,
        status="processing",
        amount_cents=100,
    )
    ledger.add(ach)
    views = {f.id: [{"remaining_cents": 40}, {"remaining_cents": 0}]}
    monkeypatch.setattr(svc, "_views", AsyncMock(return_value=(views, {})))
    await svc.refresh_servicing_plan(ledger, plan, facility=f)
    assert plan.status == "active" and plan.next_due_date is None
    ach.status = "completed"
    await svc.refresh_servicing_plan(ledger, plan, facility=f)
    assert plan.status == "paused"
    views[f.id][0]["remaining_cents"] = 0
    await svc.refresh_servicing_plan(ledger, plan, facility=f)
    assert plan.status == "completed"
    views[f.id][0]["remaining_cents"] = 100
    await svc.refresh_servicing_plan(ledger, plan, facility=f, returned=True)
    assert plan.status == "paused"
