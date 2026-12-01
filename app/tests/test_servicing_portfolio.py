import hashlib
from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import Column, MetaData, Table, Uuid
from sqlalchemy.dialects.postgresql import UUID

from app.dealer_os.models import ContractDocument, DealerBusiness
from app.enums import Role
from app.models import message_send  # noqa: F401 - offer-delivery evidence references this table
from app.models.application_offer_delivery import (
    ApplicationOfferDelivery,
    ApplicationOfferDeliveryItem,
)
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketFile
from app.models.client import Client
from app.models.coverage_closing import CoverageClosing
from app.models.payments import PaymentTransfer, ServicingInstallment, ServicingManualPayment
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.services import servicing_documents as documents
from app.services import servicing_portfolio as portfolio
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "servicing_portfolio")


@pytest.fixture
async def db(database, tmp_path):
    async with sqlite_session(database, tmp_path) as session:
        # SQLite omits tables with PostgreSQL-specific check expressions.
        supplemental = MetaData()
        for model in (PaymentTransfer, ApplicationOfferDelivery, ApplicationOfferDeliveryItem):
            Table(
                model.__tablename__,
                supplemental,
                *(
                    Column(
                        c.name,
                        Uuid() if isinstance(c.type, UUID) else c.type,
                        primary_key=c.primary_key,
                    )
                    for c in model.__table__.columns
                ),
            )
        await (await session.connection()).run_sync(supplemental.create_all)
        yield session


AS_OF = date(2027, 1, 15)
EXEC = SimpleNamespace(role=Role.LOAN_EXEC)
ADMIN = SimpleNamespace(role=Role.SUPER_ADMIN)


def facility(profile_id, status="closed", **extra):
    return CoverageClosing(
        id=uuid4(),
        profile_id=profile_id,
        term_kind="application_term_sheet",
        term_sheet_id=uuid4(),
        term_sheet_version=1,
        offer_item_id=uuid4(),
        decision_at=datetime(2026, 10, 15, tzinfo=UTC),
        terms={"amount": "2500.00", "rate_pct": 5},
        payoffs=[],
        status=status,
        revision=1,
        closing_date=date(2026, 11, 1),
        first_payment_date=date(2026, 12, 1),
        **extra,
    )


async def test_filter_acl_totals_and_history_use_the_actual_ledger(db, monkeypatch):
    monkeypatch.setattr(portfolio, "firm_today", lambda: AS_OF)
    client = Client(id=uuid4(), name="Example LLC")
    training = DealerBusiness(id=uuid4(), name="Training desk", is_training=True)
    profile = ApplicationProfile(id=uuid4(), client_id=client.id)
    training_profile = ApplicationProfile(id=uuid4(), dealer_id=training.id)
    current = facility(profile.id)
    retired = facility(profile.id, refinanced_by_id=current.id, refinanced_on=date(2027, 1, 1))
    late = facility(profile.id)
    bucket = Bucket(id=uuid4(), name="Example facility")
    proof = BucketFile(
        id=uuid4(),
        bucket_id=bucket.id,
        file_name="Payment.pdf",
        s3_key="example/manual-receipt",
        content_type="application/pdf",
        size_bytes=100,
    )
    profile.primary_bucket_id = bucket.id
    scheduled = facility(profile.id, status="scheduled")
    hidden = facility(training_profile.id)
    db.add_all(
        [
            client,
            training,
            bucket,
            proof,
            profile,
            training_profile,
            current,
            retired,
            late,
            scheduled,
            hidden,
        ]
    )
    first = ServicingInstallment(
        id=uuid4(),
        facility_id=late.id,
        sequence=1,
        amount_cents=2500,
        principal_cents=1800,
        due_date=date(2026, 12, 1),
    )
    db.add_all(
        [
            first,
            ServicingInstallment(
                facility_id=late.id,
                sequence=2,
                amount_cents=2500,
                principal_cents=1750,
                due_date=date(2027, 1, 20),
            ),
            ServicingInstallment(
                facility_id=current.id,
                sequence=1,
                amount_cents=250000,
                principal_cents=250000,
                due_date=date(2027, 2, 1),
            ),
            ServicingInstallment(
                facility_id=retired.id,
                sequence=1,
                amount_cents=250000,
                principal_cents=250000,
                due_date=date(2027, 1, 1),
            ),
        ]
    )
    db.add(
        ServicingManualPayment(
            installment_id=first.id,
            amount_cents=500,
            received_on=date(2026, 12, 1),
            reference="Deposit",
            pdf_bucket_file_id=proof.id,
            pdf_sha256="a" * 64,
            recorded_by_user_id=uuid4(),
            idempotency_key=uuid4(),
        )
    )
    await db.flush()
    page = await portfolio.list_loans(db, EXEC, "eXaMpLe", "all", 1, 1)
    assert page["total"] == 3 and len(page["items"]) == 1
    summary = page["summary"]
    assert (summary["loan_count"], summary["active_loan_count"], summary["client_count"]) == (
        3,
        2,
        1,
    )
    assert summary["outstanding_principal_cents"] is None
    assert (
        summary["known_outstanding_principal_cents"] == 250000
        and summary["unallocated_principal_count"] == 1
    )
    assert summary["past_due_cents"] == 2000 and summary["due_this_month_cents"] == 2500
    overdue = (await portfolio.list_loans(db, EXEC, "", "overdue", 0, 50))["items"]
    assert [(r["id"], r["next_due_cents"], r["days_past_due"]) for r in overdue] == [
        (late.id, 2000, 45)
    ]
    history = await portfolio.list_loans(db, EXEC, "", "refinanced", 0, 50)
    assert history["items"][0]["refinanced_by_id"] == current.id
    assert history["summary"]["active_loan_count"] == 0
    assert (await portfolio.list_loans(db, EXEC, "training", "all", 0, 50))["total"] == 0
    assert (await portfolio.list_loans(db, ADMIN, "training", "all", 0, 50))["total"] == 1
    for forbidden in (hidden, scheduled):
        with pytest.raises(HTTPException) as exc:
            await portfolio.load_servicing_file(db, forbidden.id, EXEC)
        assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        await portfolio.list_loans(db, SimpleNamespace(role=Role.VENDOR), "", "all", 0, 50)
    assert exc.value.status_code == 403


async def test_file_sources_and_executed_contracts_stay_with_their_business(db, monkeypatch):
    monkeypatch.setattr(portfolio, "firm_today", lambda: AS_OF)
    bucket = Bucket(id=uuid4(), name="Example closing")
    client = Client(id=uuid4(), name="Client record")
    dealer = DealerBusiness(id=uuid4(), name="Example")
    intake = PublicUnderwritingIntake(
        id=uuid4(),
        bucket_id=bucket.id,
        client_id=client.id,
        token_hash="folio" * 12,
        business_name="Example LLC",
        full_name="Example Owner",
        email="example@example.com",
    )
    profile = ApplicationProfile(
        id=uuid4(), intake_id=intake.id, dealer_id=dealer.id, primary_bucket_id=bucket.id
    )
    funded = facility(profile.id, debt_id=uuid4())
    funded.payoffs = [
        {
            "debt_id": str(uuid4()),
            "lender": "Earlier lender",
            "amount": "512.18",
            "balance": "500.00",
            "basis": "payoff_amount",
        }
    ]
    signed_at = datetime(2026, 10, 10, tzinfo=UTC)
    signed = ContractDocument(
        id=uuid4(),
        dealer_id=dealer.id,
        template_key="financing_agreement",
        status="executed",
        signed_at=signed_at,
        executed_s3_key="private/file.pdf",
    )
    foreign = ContractDocument(
        id=uuid4(),
        dealer_id=uuid4(),
        template_key="financing_agreement",
        status="executed",
        signed_at=signed_at,
        executed_s3_key="unrelated/private.pdf",
    )
    draft = ContractDocument(id=uuid4(), dealer_id=dealer.id, template_key="draft", status="draft")
    db.add_all([bucket, client, dealer, intake, profile, funded, signed, foreign, draft])
    await db.flush()
    detail = await portfolio.loan_detail(db, EXEC, funded.id)
    assert detail["file"]["href"] == f"/files/{intake.id}"
    assert detail["bucket"]["id"] == bucket.id
    assert (
        detail["borrower_name"] == "Example Owner"
        and detail["contact"]["href"] == f"/clients/{client.id}"
    )
    assert detail["paid_off_debts"][0]["amount_cents"] == 51218
    assert detail["debt_id"] == funded.debt_id
    assert (
        detail["refinance"]["coverage_plan_href"] == f"/files/{intake.id}/workspace?tool=coverage"
    )
    assert detail["term_sheet"] is None
    delivery = ApplicationOfferDelivery(
        id=uuid4(),
        profile_id=profile.id,
        idempotency_key=uuid4(),
        request_fingerprint="a" * 64,
        room_token_hash="b" * 64,
        access_passcode_hash="synthetic",
        to_contact_id="applicant",
        recipient_emails=["example@example.com"],
        cc_emails=[],
        subject="Terms",
        personal_message="",
        body="Terms",
        body_html="Terms",
        provider_correlation_id="folio-fixture",
    )
    item = ApplicationOfferDeliveryItem(
        id=funded.offer_item_id,
        delivery_id=delivery.id,
        item_key="term-sheet",
        source_id=funded.term_sheet_id,
        kind=funded.term_kind,
        source_version=funded.term_sheet_version,
        label="Loan terms",
        title="Loan terms",
        file_name="terms.pdf",
        size_bytes=4,
        sha256="e" * 64,
        content_type="application/pdf",
        document_bytes=b"test",
        decision_status="accepted",
    )
    db.add_all([delivery, item])
    await db.flush()
    archived = await portfolio._term_sheet(db, funded)
    assert archived["download_path"].endswith(f"/{delivery.id}/items/{item.id}/document")
    funded.term_sheet_version += 1
    assert await portfolio._term_sheet(db, funded) is None
    assert [d["id"] for d in detail["executed_contracts"]] == [signed.id]
    assert detail["executed_contracts"][0]["scope"] == "file"
    assert "private/file.pdf" not in str(detail)
    for denied in (foreign, draft):
        with pytest.raises(HTTPException) as exc:
            await documents.dealer_document_url(db, profile, "dealer-document", denied.id)
        assert exc.value.status_code == 404


async def test_filing_wet_signed_pdf_keeps_exact_loan_copy_and_is_retry_safe(db, monkeypatch):
    bucket = Bucket(id=uuid4(), name="Loan documents")
    profile = ApplicationProfile(id=uuid4(), primary_bucket_id=bucket.id)
    loan = facility(profile.id)
    other_loan = facility(profile.id)
    source = BucketFile(
        id=uuid4(),
        bucket_id=bucket.id,
        file_name="Signed note.pdf",
        s3_key="private/note",
        content_type="application/pdf",
        size_bytes=100,
    )
    wrong_file = BucketFile(
        id=uuid4(),
        bucket_id=uuid4(),
        file_name="Another note.pdf",
        s3_key="different/note",
        content_type="application/pdf",
        size_bytes=110,
    )
    db.add_all([bucket, profile, loan, other_loan, source, wrong_file])
    await db.flush()
    source_bytes = b"%PDF-synthetic executed test fixture"
    digest = hashlib.sha256(source_bytes).hexdigest()
    reads = []

    def read_exact_version(file, *, version_id, expected_hash):
        reads.append(file.id)
        return source_bytes, digest, "source-version-1"

    monkeypatch.setattr(documents, "read_private_pdf", read_exact_version)
    monkeypatch.setattr(documents, "firm_today", lambda: AS_OF)
    user = SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC, name="Staff", email="staff@example.com")
    options = await documents.contract_files(db, loan, profile, "note", 0, 50)
    assert [r["id"] for r in options["items"]] == [source.id]
    with pytest.raises(HTTPException) as exc:
        await documents.file_contract(db, loan, profile, user, wrong_file.id, "Agreement", AS_OF)
    assert exc.value.status_code == 404 and not reads
    with pytest.raises(HTTPException) as exc:
        await documents.file_contract(
            db, loan, profile, user, source.id, "Agreement", date(2027, 2, 1)
        )
    assert exc.value.status_code == 422 and not reads
    archived = await documents.file_contract(db, loan, profile, user, source.id, "Agreement", AS_OF)
    assert archived == await documents.file_contract(
        db, loan, profile, user, source.id, "Agreement", AS_OF
    )
    assert reads == [source.id]
    assert not (await documents.contract_files(db, loan, profile, "", 0, 50))["items"]
    with pytest.raises(HTTPException) as exc:
        await documents.file_contract(db, loan, profile, user, source.id, "Different", AS_OF)
    assert exc.value.status_code == 409
    source.deleted_at = datetime.now(UTC)
    source.s3_key = "replaced"
    await db.flush()
    assert await documents.filed_contract_pdf(db, loan.id, archived["id"]) == source_bytes
    assert [r["id"] for r in await documents.executed_documents(db, loan, profile)] == [
        archived["id"]
    ]
    assert await documents.executed_documents(db, other_loan, profile) == []
    with pytest.raises(HTTPException) as exc:
        await documents.filed_contract_pdf(db, other_loan.id, archived["id"])
    assert exc.value.status_code == 404
