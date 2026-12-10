import sys
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from html import unescape
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.application_terms import ApplicationTermSheet
from app.models.client import Client
from app.models.coverage_closing import CoverageClosing
from app.models.payments import (
    AchMandate,
    ActualFundingConfirmation,
    PaymentFundingSource,
    PaymentInstallment,
    PaymentServicingAuthority,
    PaymentTransfer,
    PrivateFundingPaymentPlan,
    ServicingInstallment,
)
from app.models.servicing_contract import ServicingContract
from app.services import ach_authorization, payments
from app.services import filed_loan_ach as filed
from app.services.servicing_funding import plan_confirmation
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    # Register the foreign-key target of the mandate proof delivery record.
    from app.models import message_send  # noqa: F401

    return sqlite_template(tmp_path_factory, "filed_schedule")


def test_reviewed_agreement_certificate_identifies_source_and_preserves_the_ccd_consent(
    monkeypatch,
):
    def capture_html(*, string):
        return SimpleNamespace(write_pdf=lambda: string.encode())

    monkeypatch.setitem(sys.modules, "weasyprint", SimpleNamespace(HTML=capture_html))
    signed_text = ach_authorization.private_schedule_authorization_text(
        total_amount_cents=100, account_mask="1111", account_subtype="checking",
    )
    mandate = SimpleNamespace(
        id=uuid4(),
        payer_name="Test Owner",
        payer_email="test@example.com",
        typed_name="Test Owner",
        authorization_text_version=ach_authorization.PRIVATE_SCHEDULE_AUTHORIZATION_TEXT_VERSION,
        authorization_text_snapshot=signed_text,
        funding_source_snapshot={"account_name": "Original account", "account_mask": "1111", "account_subtype": "checking"},
        signed_at=datetime.now(UTC),
        ip_address=None,
        user_agent=None,
        funding_source_sha256="a" * 64,
        obligation_sha256="c" * 64,
        authorized_amount_cents=100,
    )
    args = dict(
        mandate=mandate,
        funding_source=SimpleNamespace(account_name="Test", account_mask="1111"),
        business_name="Test Company",
        client_name="Owner",
        client_email="test@example.com",
        creditor_name="Credit",
        payee_name="Payee",
        settlement_destination_ref="Example",
        agreement_reference="Filed executed note",
        production_term_sheet_id=None,
        production_term_sheet_version=None,
        schedule_sha256="c" * 64,
        cadence="custom",
        installments=[(1, "2031-01-03", 100)],
    )
    filed_source = dict(
        facility_id=str(uuid4()),
        contract_id=str(uuid4()),
        version="v3",
        sha256="b" * 64,
        executed_on="2030-12-01",
        term_sheet_id=str(uuid4()),
        term_sheet_version=4,
    )
    text = unescape(
        ach_authorization.render_private_schedule_certificate_pdf(
            **args, filed_agreement=filed_source
        ).decode()
    )
    assert (
        filed_source["contract_id"] in text
        and filed_source["sha256"] in text
        and filed_source["executed_on"] in text
    )
    assert "Production Term Sheet ID" not in text and "Accepted term sheet version" in text
    assert signed_text in text
    assert "Business checking (demand deposit)" in text
    assert "Original account ending 1111" in text
    assert "support@qualifiedcommercial.com" in text
    assert "Nacha Operating Rules" in text
    args.update(production_term_sheet_id=uuid4(), production_term_sheet_version=1)
    mandate.authorization_text_version = "ach-private-schedule-2026-10-05-v1"
    mandate.authorization_text_snapshot = "Previously accepted CCD terms."
    mandate.funding_source_snapshot = {}
    old = ach_authorization.render_private_schedule_certificate_pdf(**args).decode()
    assert "Production Term Sheet ID" in old and "Filed agreement ID" not in old
    assert "Previously accepted CCD terms." in old
    assert "Nacha Operating Rules" not in old
    assert "Business checking (demand deposit)" not in old


async def file_and_loan(db):
    today = payments._firm_today()
    client = Client(id=uuid4(), name="Test Corporation")
    profile = ApplicationProfile(id=uuid4(), vertical="main_street", client_id=client.id)
    sheet = ApplicationTermSheet(
        id=uuid4(),
        profile_id=profile.id,
        version=1,
        program_key="test",
        program_name="Test funding",
        amount=1200,
        apr_pct=0,
        term_months=2,
        funder_type="private_fund",
        funder_name="Test Credit",
        repayment_frequency="monthly",
        payments_per_year=12,
        debt_service_treatment="additive",
        periodic_payment=600,
        payment_count=2,
        annual_new_debt_service=1200,
        cash_flow_label="Test",
        dscr_method="test",
        dscr_status="test",
        dscr_explanation="test",
        dscr_source="test",
        expiration_days=30,
        closing_estimate_days=1,
    )
    funded = ActualFundingConfirmation(
        id=uuid4(),
        application_profile_id=profile.id,
        version=1,
        actual_funding_date=today,
        actual_funded_amount=1200,
        funding_party_name="Test Credit",
        confirmed_at=datetime.now(UTC),
    )
    loan = CoverageClosing(
        id=uuid4(),
        profile_id=profile.id,
        term_kind="application_term_sheet",
        term_sheet_id=sheet.id,
        term_sheet_version=1,
        offer_item_id=uuid4(),
        decision_at=datetime.now(UTC),
        status="closed",
        terms={"amount": 1200},
        creditor_name="Test Credit",
        closing_date=today,
        funding_confirmation_id=funded.id,
        payoffs=[],
    )
    data = b"%PDF-1.4 retained fixture"
    contract = ServicingContract(
        id=uuid4(),
        facility_id=loan.id,
        source_file_id=uuid4(),
        title="Test executed note",
        executed_on=today,
        document_bytes=data,
        sha256=sha256(data).hexdigest(),
    )
    authority = PaymentServicingAuthority(
        id=uuid4(),
        application_profile_id=profile.id,
        agreement_reference="Authority",
        agreement_sha256="b" * 64,
        creditor_name=loan.creditor_name,
        payee_name="Test Servicer",
        settlement_destination_ref="Test settlement",
        effective_from=today,
    )
    rows = [
        ServicingInstallment(
            id=uuid4(),
            facility_id=loan.id,
            sequence=i,
            due_date=today + timedelta(days=i * 30),
            principal_cents=60000,
            amount_cents=60000,
        )
        for i in (1, 2)
    ]
    db.add_all([client, profile, sheet, funded, loan, contract, authority, *rows])
    await db.flush()
    return profile, sheet, loan, contract, authority, rows


def affirmation(view, contract, authority):
    return filed.FiledAgreementReview(
        contract_id=contract.id,
        expected_contract_sha256=contract.sha256,
        expected_schedule_sha256=view["schedule_sha256"],
        borrower_name=view["borrower_name"],
        creditor_name=view["creditor_name"],
        funder_type=view["funder_type"],
        servicing_authority_id=authority.id,
        attest_parties=True,
        attest_fixed_schedule=True,
        attest_private_funding=True,
        idempotency_key=f"review:{contract.id}:{uuid4()}",
    )


async def test_filed_agreement_requires_review_and_separate_current_borrower_consent(
    template, tmp_path
):
    actor = SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC)
    async with sqlite_session(template, tmp_path) as db:
        profile, sheet, loan, contract, authority, rows = await file_and_loan(db)
        view = await filed.preview(db, loan, profile)
        assert view["eligible"] and len(view["installments"]) == 2 and view["external_creditor"]
        request = affirmation(view, contract, authority)
        with pytest.raises(ValidationError):
            filed.FiledAgreementReview.model_validate(
                {**request.model_dump(), "attest_parties": False}
            )
        for change in (
            {"contract_id": uuid4()},
            {"expected_contract_sha256": "d" * 64},
            {"expected_schedule_sha256": "f" * 64},
            {"borrower_name": "Other borrower"},
            {"creditor_name": "Other creditor"},
            {"funder_type": "bank"},
            {"servicing_authority_id": uuid4()},
        ):
            with pytest.raises(HTTPException):
                await filed.prepare(db, loan, profile, request.model_copy(update=change), actor)
        sheet.funder_type = "bank"
        assert not (await filed.preview(db, loan, profile))["eligible"]
        with pytest.raises(HTTPException):
            await filed.prepare(db, loan, profile, request, actor)
        sheet.funder_type = "private_fund"
        with pytest.raises(HTTPException):
            await filed.prepare(db, loan, profile, request, SimpleNamespace(role=Role.BROKER))
        assert not (await db.scalars(select(PrivateFundingPaymentPlan))).all()
        assert contract.ach_reviewed_at is None
        plan = await filed.prepare(db, loan, profile, request, actor)
        assert (await filed.prepare(db, loan, profile, request, actor)).id == plan.id
        with pytest.raises(HTTPException, match="different agreement review"):
            await filed.prepare(
                db,
                loan,
                profile,
                request.model_copy(update={"borrower_name": "Different company"}),
                actor,
            )
        assert (
            plan.filed_contract_id == contract.id
            and plan.status == "draft"
            and plan.production_package_id is None
        )
        assert plan.schedule_snapshot["reviewed_by"] == str(actor.id)
        assert await payments._private_agreement_is_current(db, plan=plan)
        assert (await plan_confirmation(db, plan)).id == loan.funding_confirmation_id
        assert not (await db.scalars(select(AchMandate))).all()
        assert not (await db.scalars(select(PaymentTransfer))).all()
        with pytest.raises(HTTPException):
            await payments.activate_private_plan(
                db, plan_id=plan.id, expected_record_version=plan.record_version, actor=actor
            )
        assert (
            await payments.materialize_due_installment_transfers(db, through_date=rows[-1].due_date)
            == 0
        )
        bound = (
            await db.scalars(select(PaymentInstallment).order_by(PaymentInstallment.sequence))
        ).all()
        assert [r.servicing_installment_id for r in bound] == [r.id for r in rows]
        bound[0].amount_cents += 1
        assert not await filed.is_current(db, plan)
        bound[0].amount_cents -= 1
        source = PaymentFundingSource(
            id=uuid4(),
            application_profile_id=profile.id,
            status="verified",
            owner_type="business",
            ach_class="CCD",
            metadata_json={
                "business_account_attestation": {
                    "attested": True,
                    "attested_at": "recorded",
                    "room_link_id": str(uuid4()),
                }
            },
        )
        db.add(source)
        await db.flush()
        signed_source = payments._funding_source_snapshot(source)
        mandate = AchMandate(
            id=uuid4(),
            application_profile_id=profile.id,
            funding_source_id=source.id,
            private_plan_id=plan.id,
            status="active",
            ach_class="CCD",
            authorized_amount_cents=plan.total_amount_cents,
            authorization_text_version="test-fixed",
            obligation_sha256=plan.schedule_sha256,
            signed_at=datetime.now(UTC),
            funding_source_snapshot=signed_source,
            funding_source_sha256=payments._canonical_hash(signed_source),
            typed_name="Test Payer",
            payer_name="Test Payer",
        )
        db.add(mandate)
        await db.flush()
        assert (
            await payments.activate_private_plan(
                db, plan_id=plan.id, expected_record_version=plan.record_version, actor=actor
            )
        ).status == "active"
        assert (
            await payments._private_plan_runtime_blocker(
                db, plan=plan, mandate=mandate, source=source
            )
            is None
        )
        mandate.obligation_sha256 = "f" * 64
        assert await payments._private_plan_runtime_blocker(
            db, plan=plan, mandate=mandate, source=source
        )
        mandate.obligation_sha256 = plan.schedule_sha256
        authority.status = "revoked"
        assert await payments._private_plan_runtime_blocker(
            db, plan=plan, mandate=mandate, source=source
        )
        loan.refinanced_by_id = uuid4()
        assert not await filed.is_current(db, plan)


async def test_unusable_agreement_and_stale_schedule_are_rejected(template, tmp_path):
    async with sqlite_session(template, tmp_path) as db:
        profile, sheet, loan, contract, authority, rows = await file_and_loan(db)
        view = await filed.preview(db, loan, profile)
        request = affirmation(view, contract, authority)
        actor = SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN)
        rows[0].amount_cents += 1
        with pytest.raises(HTTPException):
            await filed.prepare(db, loan, profile, request, actor)
        rows[0].amount_cents -= 1
        contract.document_bytes = b"modified"
        with pytest.raises(HTTPException, match="differs from its recorded agreement"):
            await filed.prepare(db, loan, profile, request, actor)
        authority.effective_to = payments._firm_today() - timedelta(days=1)
        assert not (await filed.preview(db, loan, profile))["eligible"]


async def test_same_executed_copy_cannot_be_assigned_to_two_business_loans(template, tmp_path):
    actor = SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC)
    async with sqlite_session(template, tmp_path) as db:
        p1, _, l1, c1, a1, _ = await file_and_loan(db)
        p2, _, l2, c2, a2, _ = await file_and_loan(db)
        assert c1.id != c2.id and c1.sha256 == c2.sha256
        await filed.prepare(db, l1, p1, affirmation(await filed.preview(db, l1, p1), c1, a1), actor)
        with pytest.raises(HTTPException, match="separate loan filing"):
            await filed.prepare(
                db, l2, p2, affirmation(await filed.preview(db, l2, p2), c2, a2), actor
            )
        assert await filed.latest_plan(db, l2) is None
