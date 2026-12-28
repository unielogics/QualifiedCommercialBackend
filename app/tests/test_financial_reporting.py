"""Synthetic staff reports and acquisition outcomes. No real files or providers."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.dialects import postgresql

from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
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
from app.routers import reports
from app.services.financial_ledger import cash_statement, ledger_statement
from app.services.financial_reporting import financial_report, profile_financials
from app.tests._sqlite_schema import sqlite_session, sqlite_template

URL = "/api/v1/reports/financials"
NOW = datetime(2025, 3, 1, 4, 59, tzinfo=UTC)
DAY = date(2025, 2, 28)
PAST = NOW - timedelta(minutes=1)
LATER = NOW + timedelta(minutes=1)


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "financial_reporting")


@pytest.fixture
async def db(template_database, tmp_path):
    async with sqlite_session(template_database, tmp_path) as session:
        yield session


@pytest.fixture
async def staff(db):
    app = FastAPI()
    app.include_router(reports.router, prefix="/api/v1")
    user = SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN, account_status="active")
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    async with AsyncClient(transport=ASGITransport(app), base_url="https://qc.test") as client:
        yield user, client


def confirmation(profile, amount="91234.56", day=DAY, **overrides):
    values = dict(
        application_profile_id=profile,
        version=1,
        actual_funding_date=day,
        actual_funded_amount=Decimal(amount),
        funding_party_name="synthetic-lender",
        confirmed_at=PAST,
    )
    return ActualFundingConfirmation(**(values | overrides))


def obligation(*, ach=0, bank=0, external=0, waived=0, deferred=0, **overrides):
    gross = ach + bank + external + waived + deferred
    values = dict(
        id=uuid4(),
        application_profile_id=uuid4(),
        version=1,
        gross_fee_cents=gross,
        origination_fee_cents=gross,
        consulting_fee_cents=0,
        client_ach_cents=ach,
        origination_client_ach_cents=ach,
        bank_direct_cents=bank,
        external_cents=external,
        deferred_cents=deferred,
        waived_cents=waived,
        client_email_snapshot="synthetic@example.test",
    )
    return FeeObligation(**(values | overrides))


def transfer(fee, amount, status="funds_available", **overrides):
    values = dict(
        id=uuid4(),
        application_profile_id=fee.application_profile_id,
        fee_obligation_id=fee.id,
        amount_cents=amount,
        status=status,
        idempotency_key=str(uuid4()),
        funding_source_id=uuid4(),
        mandate_id=uuid4(),
        ach_class="WEB",
        funds_available_at=PAST if status == "funds_available" else None,
    )
    return PaymentTransfer(**(values | overrides))


def refund(payment, amount, status="settled", **overrides):
    return PaymentRefund(
        transfer_id=payment.id,
        idempotency_key=str(uuid4()),
        operation_fingerprint=str(uuid4()),
        provider_idempotency_key=str(uuid4()),
        amount_cents=amount,
        status=status,
        reason="synthetic-refund",
        **overrides,
    )


def receipt(fee, amount, kind="bank_direct", day=DAY):
    return BankDirectFeeReceipt(
        obligation_id=fee.id,
        amount_cents=amount,
        receipt_type=kind,
        received_on=day,
        reference=str(uuid4()),
    )


def test_narrow_postgres_projection():
    compiled = "\n".join(
        str(statement.compile(dialect=postgresql.dialect()))
        for statement in (ledger_statement(NOW, DAY, [uuid4()]), cash_statement(PAST, NOW, DAY))
    )
    for private in (
        "funding_party_name",
        "funding_reference",
        "client_email",
        "client_name",
        "typed_name",
        "file_name",
        "s3_key",
        "applicant_data",
        "agreement_snapshot",
        "economics_snapshot",
        "forecast_fee",
        "underwriting_funded_amount",
        "plaid_transfer_id",
    ):
        assert private not in compiled


async def test_staff_route_authorization_and_empty_coverage(db, staff):
    user, client = staff
    statements = []
    event.listen(
        db.bind.sync_engine,
        "before_cursor_execute",
        lambda _c, _cursor, sql, *_args: statements.append(sql),
    )
    for role in Role:
        if role in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
            continue
        user.role = role
        assert (await client.get(URL)).status_code == 403
    user.role = Role.SUPER_ADMIN
    user.account_status = "inactive"
    assert (await client.get(URL)).status_code == 403
    user.account_status = "active"
    user.deleted_at = PAST
    assert (await client.get(URL)).status_code == 403
    user.deleted_at = None
    assert statements == []
    response = await client.get(URL)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert "Authorization" in response.headers["vary"]
    assert len(statements) == 2 and all(sql.startswith("WITH") for sql in statements)
    data = response.json()
    assert data["timezone"] == "America/New_York" and data["currency"] == "USD"
    assert data["funding"]["profiles"] == 0 and data["funding"]["principal_usd"] is None
    assert data["funding"]["ytd_principal_usd"] is None
    assert data["cash"]["status"] == "no_postings" and data["cash"]["ytd_net_usd"] is None
    assert len(data["cash"]["months"]) == 12
    assert all(month["net_usd"] is None for month in data["cash"]["months"])
    assert data["fees"]["included"] == data["fees"]["obligations"] == 0
    assert all(value is None for key, value in data["fees"].items() if key.endswith("_usd"))


async def test_confirmation_versions_business_dates_and_cohort_join(db):
    first, other, prior, old, future, pending, unknown = [uuid4() for _ in range(7)]
    db.add_all(
        [
            confirmation(first, "200000", superseded_at=PAST),
            confirmation(first, version=2),
            confirmation(other, "0.01", date(2025, 1, 1)),
            confirmation(prior, "100", date(2024, 3, 1)),
            confirmation(old, "200", date(2024, 2, 29)),
            confirmation(future, day=date(2025, 3, 1)),
            confirmation(pending, confirmed_at=LATER),
            ApplicationProfile(id=unknown, underwriting_funded_amount=Decimal("99999")),
        ]
    )
    await db.commit()
    report = await financial_report(db, as_of=NOW)
    assert report.through == DAY and report.as_of == NOW
    funding = report.funding
    assert (funding.profiles, funding.principal_usd) == (4, 91534.57)
    assert (funding.ytd_profiles, funding.ytd_principal_usd) == (2, 91234.57)
    assert len(funding.months) == 12
    assert [m.month for m in funding.months if m.profiles] == ["2024-03", "2025-01", "2025-02"]
    assert [m.principal_usd for m in funding.months] == [100] + [None] * 9 + [0.01, 91234.56]
    assert await profile_financials(db, [], as_of=NOW) == {}
    outcomes = await profile_financials(db, [first, first, future, unknown, pending], as_of=NOW)
    assert list(outcomes) == [first]
    current = outcomes[first]
    assert current.principal_cents == 9123456 and current.funded
    assert not current.has_obligation and current.collected_cents is current.earned_cents is None
    assert (await financial_report(db, as_of=LATER)).funding.profiles == 6
    with pytest.raises(ValueError):
        await financial_report(db, as_of=NOW.replace(tzinfo=None))


async def test_current_receipts_not_projections_or_servicing_and_no_fanout(db, staff):
    fee = obligation(ach=10011, bank=2000, external=1000, waived=500, deferred=500, version=2)
    prior = obligation(
        ach=9900, application_profile_id=fee.application_profile_id, superseded_at=PAST
    )
    cancelled = obligation(ach=9900, status="cancelled")
    paid = obligation(bank=125, currency="USD")
    unpaid = obligation(ach=100)
    waived = obligation(waived=1000)
    first = transfer(fee, 6000)
    db.add_all(
        [
            fee,
            prior,
            cancelled,
            paid,
            unpaid,
            waived,
            first,
            confirmation(fee.application_profile_id),
            transfer(prior, 9900),
            transfer(cancelled, 9900),
            transfer(fee, 4011),
            transfer(fee, 9999, "returned", returned_at=PAST),
            transfer(fee, 9999, "failed"),
            transfer(fee, 9999, "pending"),
            transfer(fee, 9999, "settled"),
            transfer(fee, 9999, "cancelled", cancelled_at=PAST),
            transfer(fee, 9999, fee_obligation_id=None, installment_id=uuid4()),
            refund(first, 800, completed_at=PAST),
            refund(first, 201, "completed"),
            refund(first, 300, "pending"),
            refund(first, 400, "failed"),
            receipt(fee, 500),
            receipt(fee, 1500),
            receipt(fee, 225, "external_manual"),
            receipt(paid, 125),
        ]
    )
    await db.commit()
    user, client = staff
    user.role = Role.LOAN_EXEC
    response = await client.get(URL)
    assert response.status_code == 200
    assert all(
        secret not in response.text
        for secret in ("synthetic", str(fee.application_profile_id), str(fee.id), str(first.id))
    )
    assert response.json()["funding"]["principal_usd"] == 91234.56
    assert response.json()["fees"] == dict(
        obligations=4,
        included=4,
        excluded_currency=0,
        unreconciled=0,
        gross_usd=152.36,
        waived_usd=15,
        deferred_usd=5,
        collectible_usd=132.36,
        collected_usd=113.60,
        ach_usd=90.10,
        bank_direct_usd=21.25,
        external_usd=2.25,
        refunded_usd=10.01,
        outstanding_usd=18.76,
        fully_collected=1,
        partly_collected=1,
        unpaid=1,
        noncollectible=1,
        earned_usd=None,
        earned_unresolved=4,
    )
    ids = [row.application_profile_id for row in (fee, fee, paid, unpaid, waived, cancelled)]
    outcomes = await profile_financials(db, ids, as_of=NOW)
    assert len(outcomes) == 4
    combined = outcomes[fee.application_profile_id]
    assert combined.has_obligation and combined.funded
    assert combined.earned_cents is None and combined.collected_cents == 11235
    assert outcomes[unpaid.application_profile_id].collected_cents == 0
    assert outcomes[paid.application_profile_id].principal_cents is None
    assert outcomes[paid.application_profile_id].collected_cents == 125


async def test_excluded_and_unreconciled_do_not_become_zero_or_cross_offset(db):
    foreign = obligation(bank=1000, currency="cad")
    over = obligation(bank=1000, ach=5000)
    wrong = obligation(ach=1000)
    unknown = obligation(external=1000)
    negative = obligation(ach=1000)
    payment = transfer(negative, 500)
    fees = [foreign, over, wrong, unknown, negative]
    db.add_all(
        [
            *fees,
            receipt(foreign, 1000),
            receipt(over, 1100),
            receipt(unknown, 100, "other"),
            transfer(wrong, 100, application_profile_id=uuid4()),
            payment,
            refund(payment, 501),
            confirmation(foreign.application_profile_id),
        ]
    )
    await db.commit()
    totals = (await financial_report(db, as_of=NOW)).fees
    assert totals.obligations == 5 and totals.excluded_currency == 1
    assert totals.unreconciled == 4 and totals.included == totals.earned_unresolved == 0
    assert totals.collected_usd is totals.outstanding_usd is totals.earned_usd is None
    values = await profile_financials(db, [f.application_profile_id for f in fees], as_of=NOW)
    assert values[foreign.application_profile_id].funded
    assert all(
        f.has_obligation and f.collected_cents is f.earned_cents is None for f in values.values()
    )
    valid = obligation(ach=3500)
    db.add_all([valid, transfer(valid, 1200)])
    await db.commit()
    totals = (await financial_report(db, as_of=NOW)).fees
    assert totals.included == 1 and totals.collected_usd == 12 and totals.outstanding_usd == 23


async def test_dates_on_received_amounts(db):
    fee = obligation(ach=2000, bank=1000)
    posted = transfer(fee, 1000)
    db.add_all(
        [
            fee,
            posted,
            transfer(fee, 1000, funds_available_at=LATER),
            refund(posted, 500, completed_at=LATER),
            receipt(fee, 1000, day=date(2025, 3, 1)),
        ]
    )
    await db.commit()
    assert (await financial_report(db, as_of=NOW)).fees.collected_usd == 10
    assert (await financial_report(db, as_of=LATER)).fees.collected_usd == 25


def signed_component(db, bucket, fee, component, amount):
    consulting = component == "consulting"
    digest = "a" * 64
    document = BucketFile(
        id=uuid4(),
        bucket_id=bucket,
        file_name="synthetic",
        s3_key="unused",
        content_hash=digest,
    )
    request = BucketRequestedDocument(
        id=uuid4(),
        bucket_id=bucket,
        name="synthetic",
        signature_kind="contract_consulting_addendum" if consulting else "success_fee_agreement",
    )
    signature = BucketDocumentSignature(
        requested_document_id=request.id,
        result_file_id=document.id,
        document_version="1",
        document_hash=digest,
        typed_name="synthetic",
        signed_at=PAST,
        esign_consent=True,
    )
    line = FeeObligationLine(
        obligation_id=fee.id,
        line_type=component,
        amount_cents=amount,
        governing_agreement_document_id=document.id,
        governing_agreement_sha256=digest,
        agreement_component_scope=component,
        earned_confirmed_at=PAST if consulting else None,
    )
    db.add_all([line, document, request, signature])
    return line, document, signature


async def test_earned_requires_matching_signed_component_and_milestone_evidence(db):
    profile, bucket, package = uuid4(), uuid4(), uuid4()
    fee = obligation(
        bank=15000,
        deferred=2000,
        waived=1000,
        origination_fee_cents=13000,
        consulting_fee_cents=5000,
        application_profile_id=profile,
        production_package_id=package,
    )
    db.add_all([fee, ApplicationProfile(id=profile, primary_bucket_id=bucket), receipt(fee, 9000)])
    _, document, _ = signed_component(db, bucket, fee, "origination", 13000)
    line, _, signature = signed_component(db, bucket, fee, "consulting", 5000)

    async def check(expected):
        await db.commit()
        totals = (await financial_report(db, as_of=NOW)).fees
        assert totals.earned_usd == expected
        assert totals.earned_unresolved == int(expected is None)
        assert totals.collected_usd == 90 and totals.outstanding_usd == 60

    await check(None)
    funding = confirmation(profile, production_package_id=uuid4())
    db.add(funding)
    await check(None)
    funding.production_package_id = package
    await check(150)
    row = (await profile_financials(db, [profile], as_of=NOW))[profile]
    assert row.earned_cents == 15000 and row.collected_cents == 9000
    line.earned_confirmed_at = LATER
    await check(None)
    line.earned_confirmed_at = PAST
    signature.esign_consent = False
    await check(None)
    signature.esign_consent = True
    document.content_hash = "b" * 64
    await check(None)
    document.content_hash = "a" * 64
    document.deleted_at = PAST
    await check(None)
    document.deleted_at = None
    await check(150)
    db.add(obligation(bank=1))
    await db.commit()
    totals = (await financial_report(db, as_of=NOW)).fees
    assert totals.earned_usd is None and totals.earned_unresolved == 1
    assert totals.collected_usd == 90 and totals.outstanding_usd == 60.01


async def test_current_version_matches_partner_collection_basis(db):
    from app.services.partner_workspace import collection_facts

    current = obligation(bank=500, external=1000, ach=4000, version=2)
    profile = current.application_profile_id
    old = obligation(ach=3000, bank=1000, application_profile_id=profile, superseded_at=PAST)
    cancelled = obligation(ach=2000, external=1000, status="cancelled")
    ach = transfer(current, 4000)
    old_ach = transfer(old, 3000)
    cancelled_ach = transfer(cancelled, 2000)
    db.add_all(
        [
            current,
            old,
            cancelled,
            ach,
            old_ach,
            cancelled_ach,
            refund(ach, 400),
            refund(ach, 700, "completed"),
            refund(ach, 100, "pending"),
            refund(old_ach, 1000),
            refund(cancelled_ach, 1500),
            receipt(current, 500),
            receipt(current, 200, "external_manual"),
            receipt(old, 1000),
            receipt(cancelled, 500, "external_manual"),
        ]
    )
    await db.commit()
    ids = [profile, cancelled.application_profile_id]
    partner = await collection_facts(db, ids)
    report = await profile_financials(db, ids, as_of=NOW)
    assert set(partner) == set(report) == {profile}
    assert partner[profile][0]["collected_cents"] == report[profile].collected_cents == 3600
    assert (await financial_report(db, as_of=NOW)).fees.refunded_usd == 11


async def test_cash_distinguishes_all_versions_refunds_returns_and_ny_boundaries(db):
    current = obligation(bank=1200, version=2)
    old = obligation(
        ach=8000,
        bank=2000,
        application_profile_id=current.application_profile_id,
        superseded_at=PAST,
    )
    retired = obligation(ach=1000, external=900, status="cancelled")
    prior_year = datetime(2025, 1, 1, 4, 59, tzinfo=UTC)
    this_year = prior_year + timedelta(minutes=1)
    charge = transfer(old, 8000, funds_available_at=prior_year)
    returned = transfer(retired, 1000, "returned", funds_available_at=this_year, returned_at=PAST)
    db.add_all(
        [
            current,
            old,
            retired,
            charge,
            returned,
            receipt(current, 1200),
            receipt(old, 2000, day=date(2024, 12, 1)),
            receipt(retired, 900, "external_manual"),
            refund(charge, 3000, completed_at=this_year),
            refund(charge, 1500, "completed", completed_at=PAST),
            refund(charge, 1000, "pending"),
            transfer(retired, 1000, installment_id=uuid4(), fee_obligation_id=None),
        ]
    )
    await db.commit()
    report = await financial_report(db, as_of=NOW)
    cash = report.cash
    assert report.fees.collected_usd == 12
    assert cash.status == "recorded" and cash.ytd_net_usd == -24
    assert [m.month for m in cash.months] == [m.month for m in report.funding.months]
    assert [m.net_usd for m in cash.months] == [None] * 9 + [100, -20, -4]
    assert cash.months[-1].model_dump() == dict(
        month="2025-02",
        receipts_usd=21,
        refunds_usd=15,
        returns_usd=10,
        net_usd=-4,
    )
    assert cash.months[-2].returns_usd == cash.months[-3].refunds_usd == 0
    assert cash.missing_dates == cash.unreconciled == cash.excluded_currency == 0


async def test_cash_supports_earlier_debit_refund_and_net_zero(db):
    fee = obligation(ach=5500, bank=5500)
    historical = datetime(2024, 3, 1, 4, 59, tzinfo=UTC)
    charge = transfer(fee, 5500, funds_available_at=historical)
    db.add_all([fee, charge])
    await db.commit()
    assert (await financial_report(db, as_of=NOW)).cash.status == "no_postings"
    db.add(refund(charge, 5500, completed_at=PAST))
    await db.commit()
    assert (await financial_report(db, as_of=NOW)).cash.ytd_net_usd == -55
    db.add(receipt(fee, 5500))
    await db.commit()
    cash = (await financial_report(db, as_of=NOW)).cash
    assert cash.status == "recorded" and cash.ytd_net_usd == cash.months[-1].net_usd == 0
    assert cash.months[0].net_usd is None


async def test_cash_withholds_missing_dates_or_ambiguous_reference(db):
    fee = obligation(ach=1500, bank=300, version=2)
    old = obligation(
        bank=300, application_profile_id=fee.application_profile_id, superseded_at=PAST
    )
    other = obligation(bank=500, currency="eur")
    ach = transfer(fee, 1500, funds_available_at=None)
    credit = refund(ach, 500)
    current = receipt(fee, 300)
    db.add_all([fee, old, other, ach, credit, current, receipt(other, 500)])
    await db.commit()
    report = await financial_report(db, as_of=NOW)
    assert report.fees.collected_usd == 13
    assert report.cash.status == "incomplete" and report.cash.missing_dates == 2
    assert report.cash.excluded_currency == 1 and report.cash.ytd_net_usd is None
    assert all(
        m.receipts_usd is m.refunds_usd is m.returns_usd is m.net_usd is None
        for m in report.cash.months
    )
    ach.funds_available_at = PAST
    credit.completed_at = NOW
    await db.commit()
    assert (await financial_report(db, as_of=NOW)).cash.ytd_net_usd == 13
    duplicate = receipt(old, 300)
    duplicate.reference = f" {current.reference.upper()} "
    db.add(duplicate)
    await db.commit()
    cash = (await financial_report(db, as_of=NOW)).cash
    assert cash.status == "incomplete" and cash.unreconciled == 2 and cash.ytd_net_usd is None


async def test_cash_excludes_future_and_rejects_inconsistent_return_or_refund(db):
    fee = obligation(ach=4000, bank=500)
    charge = transfer(fee, 3000)
    credit = refund(charge, 2500, completed_at=LATER)
    later = transfer(fee, 1000, funds_available_at=LATER)
    db.add_all([fee, charge, credit, later, receipt(fee, 500, day=date(2025, 3, 1))])
    await db.commit()
    assert (await financial_report(db, as_of=NOW)).cash.ytd_net_usd == 30
    assert (await financial_report(db, as_of=LATER)).cash.ytd_net_usd == 20
    credit.completed_at = PAST - timedelta(minutes=1)
    await db.commit()
    assert (await financial_report(db, as_of=NOW)).cash.status == "incomplete"
    credit.completed_at = PAST
    charge.status = "returned"
    charge.returned_at = NOW
    await db.commit()
    cash = (await financial_report(db, as_of=NOW)).cash
    assert cash.status == "incomplete" and cash.unreconciled and cash.ytd_net_usd is None


async def test_cash_foreign_only_and_prior_year_only_do_not_create_ytd_zero(db):
    foreign = obligation(bank=1000, currency="eur")
    db.add_all([foreign, receipt(foreign, 1000)])
    await db.commit()
    cash = (await financial_report(db, as_of=NOW)).cash
    assert cash.status == "no_postings" and cash.excluded_currency == 1
    old = obligation(bank=1000)
    db.add_all([old, receipt(old, 1000, day=date(2024, 11, 1))])
    await db.commit()
    cash = (await financial_report(db, as_of=NOW)).cash
    assert cash.status == "recorded" and cash.ytd_net_usd is None
    assert cash.months[-4].net_usd == 10
