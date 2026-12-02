"""Report boundaries and current-state activity accounting, without external PDF dependencies."""

import sys
from datetime import UTC, date, datetime
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pypdf import PdfReader
from sqlalchemy import func, select

from app.enums import Role
from app.models.activity import Activity
from app.models.loan_collection import LoanLateFee
from app.models.loan_economics import ServicingClientCredit
from app.models.payments import (
    PaymentInstallment,
    PaymentRefund,
    PaymentTransfer,
    ServicingInstallment,
    ServicingManualPayment,
)
from app.routers import servicing_portfolio
from app.services import loan_investor_reports as reports
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_investor_loan_access import Harness

TODAY = date(2026, 12, 2)


@pytest.fixture(scope="module")
def report_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "investor_report")


@pytest.fixture
async def h(report_database, tmp_path, monkeypatch):
    monkeypatch.setattr(reports, "firm_today", lambda: TODAY)
    monkeypatch.setattr("app.services.loan_servicing_payments.pay._firm_today", lambda: TODAY)
    async with sqlite_session(report_database, tmp_path) as db:
        harness = Harness(db)
        harness.app.include_router(servicing_portfolio.router, prefix="/api/v1")
        async with harness.client:
            yield harness


@pytest.fixture
def captured_pdf(monkeypatch):
    captured = []
    def render(snapshot):
        captured.append(snapshot)
        return b"%PDF test report"
    monkeypatch.setitem(sys.modules, "app.services.loan_investor_report_pdf", SimpleNamespace(render_report=render))
    return captured


async def seed_activity(h):
    loan, profile = await h.facility()
    installment = ServicingInstallment(id=uuid4(), facility_id=loan.id, sequence=1,
        due_date=date(2026, 11, 1), amount_cents=40000, principal_cents=None)
    proof = await h.file(profile.primary_bucket_id)
    ach = PaymentInstallment(id=uuid4(), plan_id=uuid4(), servicing_installment_id=installment.id,
                             sequence=1, due_date=installment.due_date, amount_cents=40000)
    h.db.add_all([installment, ach,
        ServicingManualPayment(installment_id=installment.id, amount_cents=2000, received_on=date(2026, 11, 1),
            reference="Wire", pdf_bucket_file_id=proof.id, pdf_sha256="a" * 64, idempotency_key=uuid4()),
        ServicingClientCredit(facility_id=loan.id, installment_id=installment.id, idempotency_key=uuid4(), amount_cents=1000,
                               reason="Customer adjustment", effective_on=date(2026, 11, 30))])
    transfers = []
    for status, amount, timestamp in (
        ("funds_available", 8000, datetime(2026, 11, 10, 17, tzinfo=UTC)),
        ("returned", 3000, datetime(2026, 11, 15, 17, tzinfo=UTC)),
        ("pending", 4000, datetime(2026, 11, 20, 17, tzinfo=UTC)),
    ):
        transfer = PaymentTransfer(id=uuid4(), application_profile_id=profile.id, installment_id=ach.id,
            funding_source_id=uuid4(), mandate_id=uuid4(), amount_cents=amount, ach_class="CCD", status=status,
            idempotency_key=str(uuid4()), plaid_transfer_id=f"private-provider-{uuid4()}", created_at=timestamp,
            funds_available_at=timestamp if status == "funds_available" else None,
            returned_at=timestamp if status == "returned" else None)
        transfers.append(transfer)
        h.db.add(transfer)
    refund = PaymentRefund(id=uuid4(), transfer_id=transfers[0].id, idempotency_key=str(uuid4()),
        operation_fingerprint="f" * 64, provider_idempotency_key=str(uuid4()), amount_cents=2000,
        status="completed", reason="private internal refund note", plaid_refund_id=f"private-refund-{uuid4()}",
        completed_at=datetime(2026, 12, 1, 16, tzinfo=UTC))
    fee = LoanLateFee(facility_id=loan.id, installment_id=installment.id, policy_revision=1, amount_cents=500,
        basis_cents=40000, assessed_on=date(2026, 10, 15), policy_snapshot={}, status="waived",
        waived_at=datetime(2026, 11, 1, 2, tzinfo=UTC), waiver_reason="Courtesy waiver")
    h.db.add_all([refund, fee])
    await h.db.flush()
    return loan, installment, refund, fee


async def test_period_uses_current_net_posting_state_and_refund_effective_dates(h):
    loan, installment, refund, fee = await seed_activity(h)
    november = await reports.build_snapshot(h.db, loan, date(2026, 11, 1), date(2026, 11, 30))
    summary = november["period_summary"]
    assert summary["gross_settled_cash_cents"] == 10000
    assert summary["completed_refunds_cents"] == 2000  # December refund already affects current net credit.
    assert summary["net_cash_credited_cents"] == 8000 and summary["noncash_credits_cents"] == 1000
    assert summary["pending_cents"] == 4000 and summary["returned_cents"] == 3000
    assert summary["refunds_recorded_cents"] == 0 and november["period_refunds"] == []
    # 02:00 UTC on Nov 1 is still Oct 31 in New York.
    assert summary["late_fees_waived_cents"] == 0
    assert len(november["period_history"]) == 5  # Both interval endpoints are inclusive.
    assert november["loan"]["outstanding_principal_cents"] is None
    assert any("not assumed to be zero" in note for note in november["notes"])
    assert "private-provider" not in str(november) and "private-refund" not in str(november)
    assert "private internal refund note" not in str(november)
    december = await reports.build_snapshot(h.db, loan, date(2026, 12, 1))
    assert december["period_summary"]["refunds_recorded_cents"] == 2000
    assert december["period_summary"]["net_cash_credited_cents"] == 0
    assert december["period_refunds"][0]["date"] == "2026-12-01"
    assert december["loan"]["outstanding_principal_cents"] == november["loan"]["outstanding_principal_cents"]
    assert december["ledger"]["summary"] == november["ledger"]["summary"]
    october = await reports.build_snapshot(h.db, loan, None, date(2026, 10, 31))
    assert october["period_summary"]["late_fees_assessed_cents"] == 500
    assert october["period_summary"]["late_fees_waived_cents"] == 500


async def test_missing_dates_and_missing_schedule_remain_unknown(h):
    loan, installment, refund, fee = await seed_activity(h)
    refund.completed_at = None
    fee.waived_at = None
    await h.db.flush()
    snapshot = await reports.build_snapshot(h.db, loan)
    assert snapshot["period_summary"]["refunds_recorded_cents"] is None
    assert snapshot["period_summary"]["late_fees_waived_cents"] is None
    assert snapshot["period_summary"]["undated_refund_count"] == 1
    assert snapshot["period_summary"]["undated_waiver_count"] == 1
    empty, _ = await h.facility()
    no_schedule = await reports.build_snapshot(h.db, empty)
    assert no_schedule["loan"]["status"] == "needs_schedule"
    assert no_schedule["loan"]["outstanding_principal_cents"] is None
    assert any("No contractual installment schedule" in note for note in no_schedule["notes"])


async def test_reports_authorize_exact_facility_and_audit_without_financial_writes(h, captured_pdf):
    investor, member = await h.user()
    loan, installment, refund, fee = await seed_activity(h)
    sibling, _ = await h.facility()
    await h.grant(loan, member)
    h.current = investor
    route = f"/api/v1/capital/loans/{loan.id}/report.pdf"
    response = await h.client.get(route)
    assert response.status_code == 200 and response.content == b"%PDF test report"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-disposition"].startswith("attachment; filename=\"investor-loan-")
    assert captured_pdf[0]["period"]["from_date"] is None and captured_pdf[0]["period"]["to_date"] == "2026-12-02"
    assert (await h.client.get(f"/api/v1/capital/loans/{sibling.id}/report.pdf")).status_code == 404
    assert (await h.client.get(f"/api/v1/servicing/loans/{loan.id}/investor-report.pdf")).status_code == 403
    assert installment.amount_cents == 40000 and refund.amount_cents == 2000 and fee.status == "waived"
    assert await h.db.scalar(select(func.count()).select_from(Activity).where(Activity.kind == "capital.loan.report_generated")) == 1
    for role in (Role.SUPER_ADMIN, Role.LOAN_EXEC):
        h.current = await h.user(role)
        assert (await h.client.get(f"/api/v1/servicing/loans/{loan.id}/investor-report.pdf")).status_code == 200
        assert (await h.client.get(route)).status_code == 403  # Operator preview cannot retrieve investor reports.
    h.current = investor
    access = await h.db.scalar(select(reports.loans.CpLoanAccess).where(reports.loans.CpLoanAccess.facility_id == loan.id))
    access.active = False
    await h.db.flush()
    assert (await h.client.get(route)).status_code == 404


async def test_authenticated_report_route_renders_shareable_pdf_from_actual_ledger(h):
    investor, member = await h.user()
    loan, _, _, _ = await seed_activity(h)
    await h.grant(loan, member)
    h.current = investor
    response = await h.client.get(f"/api/v1/capital/loans/{loan.id}/report.pdf?from_date=2026-11-01&to_date=2026-11-30")
    assert response.status_code == 200 and response.content.startswith(b"%PDF-")
    reader = PdfReader(BytesIO(response.content))
    text = "\n".join(page.extract_text() for page in reader.pages)
    assert "Investor loan report" in text and "Customer adjustment" in text
    assert "Cash credited - net" in text and "$80.00" in text
    assert "private-provider" not in text and "private-refund" not in text
    assert "private internal refund note" not in text


@pytest.mark.parametrize("query", [
    "from_date=2026-12-03", "to_date=2026-12-03", "from_date=2026-11-30&to_date=2026-11-01",
    "from_date=invalid", "to_date=2026-02-30",
])
async def test_invalid_or_future_activity_ranges_are_rejected(h, captured_pdf, query):
    investor, member = await h.user()
    loan, _ = await h.facility()
    await h.grant(loan, member)
    h.current = investor
    response = await h.client.get(f"/api/v1/capital/loans/{loan.id}/report.pdf?{query}")
    assert response.status_code == 422
    assert captured_pdf == []


@pytest.mark.parametrize("status", ["suspended", "requested", "waiting"])
async def test_report_requires_active_cleared_membership(h, captured_pdf, status):
    investor, member = await h.user(status=status)
    if status == "waiting":
        member.waiting_period_ends_at = datetime(2027, 1, 1, tzinfo=UTC)
    loan, _ = await h.facility()
    await h.grant(loan, member)
    await h.db.flush()
    h.current = investor
    assert (await h.client.get(f"/api/v1/capital/loans/{loan.id}/report.pdf")).status_code == 403
    assert captured_pdf == []
