"""Exercise the posted loan and the actual underwriting projections in the same transaction."""
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.dealer_os.models import DealerDebt
from app.enums import LoanStage, Role
from app.models.application_profile import ApplicationProfile
from app.models.application_terms import ApplicationTermSheet
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.coverage_closing import CoverageClosing
from app.models.financial_form_version import (
    FinancialFormDraft,
    FinancialFormFamily,
    FinancialFormVersion,
)
from app.models.message_send import MessageSend
from app.models.payments import (
    ActualFundingConfirmation,
    PaymentInstallment,
    PaymentTransfer,
    ServicingInstallment,
)
from app.models.production_package import (
    ProductionPackage,
    ProductionPackageRevision,
    ProductionTermSheet,
)
from app.routers.coverage_closing import RecordClosing, ScheduleClosing
from app.schemas.application_offer_delivery import ApplicationTermSheetItemRef
from app.services import (
    application_offer_deliveries,
    closing_debts,
    coverage_closing,
    loan_servicing_payments,
    payments,
    plan_terms_link,
    production_packages,
    production_term_sheets,
    servicing_funding,
    servicing_portfolio,
)
from app.services import financial_workspace as workspace
from app.services.financial_version_selection import (
    accepted_debt_schedule_snapshot,
    debt_schedule_monthly,
)
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "closing_posting")


async def test_client_decision_closes_one_loan_without_a_marketplace_listing(template, tmp_path, monkeypatch):
    actor = SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN, name="Example officer", email="staff@example.test")
    # SQLite drops the timezone on UTC timestamp reads. PostgreSQL returns
    # an aware decision timestamp; preserve that contract at the test seam
    # so a run after midnight UTC still schedules today's New York closing.
    firm_today = coverage_closing.firm_today

    def sqlite_firm_today(now=None):
        if now is not None and now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        return firm_today(now)

    monkeypatch.setattr(coverage_closing, "firm_today", sqlite_firm_today)
    monkeypatch.setattr(application_offer_deliveries, "render_base_pdf", AsyncMock(return_value=b"%PDF-1.4 terms"))
    monkeypatch.setattr(application_offer_deliveries, "archive_snapshot", AsyncMock(return_value=None))
    monkeypatch.setattr(workspace, "_render", lambda *_: b"%PDF-1.4 schedule")
    monkeypatch.setattr(workspace, "_write_pdf", lambda *_: None)
    monkeypatch.setattr("app.routers.buckets._bucket_storage_config", lambda: ("test", "test", None))
    async with sqlite_session(template, tmp_path) as db:
        client = Client(id=uuid4(), name="Example business", email="owner@example.test")
        profile = ApplicationProfile(id=uuid4(), client_id=client.id)
        selected = DealerDebt(id=uuid4(), profile_id=profile.id, origin="admin", status="active",
                              lender="Example payoff", balance=5000, monthly_payment=300)
        retained = DealerDebt(id=uuid4(), profile_id=profile.id, origin="admin", status="active",
                              lender="Retained creditor", balance=3000, monthly_payment=250)
        profile.financial_plan = {"retire": [f"row:{selected.id}"]}
        db.add_all([client, profile, selected, retained])
        await db.flush()
        term_values = dict(
            profile_id=profile.id, program_key="term", program_name="Term loan",
            amount=12000, apr_pct=0, term_months=12, funder_type="other", funder_name="Example bank",
            repayment_frequency="monthly", payments_per_year=12, debt_service_treatment="refinance",
            periodic_payment=1000, payment_count=12, annual_new_debt_service=12000,
            cash_flow_label="Reviewed earnings", dscr_method="cash_flow", dscr_status="reviewed",
            dscr_explanation="Example", dscr_source="Reviewed", expiration_days=30, closing_estimate_days=2,
        )
        sheet = ApplicationTermSheet(id=uuid4(), version=1, **term_values,
                                     coverage_plan_snapshot=await coverage_closing.freeze_plan(db, profile))
        db.add(sheet)
        await db.flush()
        await plan_terms_link.adopt_for_profile(db, profile, plan_terms_link.recorded_from_client_terms(sheet), user=actor)
        ref = ApplicationTermSheetItemRef(kind=coverage_closing.CLIENT, term_sheet_id=sheet.id, expected_version=sheet.version)
        delivery, item = await application_offer_deliveries.record_desk_decision(
            db, profile=profile, user=actor, ref=ref, response="accepted", basis="client_outside_system",
            note="Client confirmed version 1 by phone.", idempotency_key=uuid4(),
            request_fingerprint="f" * 64, ip_address=None, user_agent=None,
        )
        await db.flush()
        assert delivery.published_at is None and item.decision_status == "accepted"
        assert not await db.scalar(select(ServicingInstallment.id))
        today = coverage_closing.firm_today()
        scheduled = await coverage_closing.schedule(db, profile, actor, ScheduleClosing(
            kind=ref.kind, term_sheet_id=sheet.id, expected_revision=1, closing_date=today,
            first_payment_date=today + timedelta(days=30),
        ))
        assert scheduled["debt_id"] is None and scheduled["servicing_loan_id"] is None
        assert selected.status == "active" and retained.status == "active"
        posting = RecordClosing(kind=ref.kind, term_sheet_id=sheet.id, expected_revision=scheduled["revision"],
                                confirm_funding=True, reference="Example funding receipt")
        funded = await coverage_closing.close(db, profile, actor, posting)
        await db.commit()
        replay = await coverage_closing.close(db, profile, actor, posting)
        assert (replay["revision"], replay["debt_id"], replay["servicing_loan_id"]) == (
            funded["revision"], funded["debt_id"], funded["servicing_loan_id"]
        )

        posted = await accepted_debt_schedule_snapshot(db, profile.id)
        balances = {row["id"]: (row["status"], Decimal(row["balance"])) for row in posted.body["debts"]}
        assert balances == {
            str(selected.id): ("paid_off", Decimal("0")),
            str(retained.id): ("active", Decimal("3000")),
            str(funded["debt_id"]): ("active", Decimal("12000")),
        }
        assert debt_schedule_monthly(posted.body) == Decimal("1250.00")
        assert profile.financial_plan["retire"] == []
        assert not profile.financial_plan["terms_ref"]
        assert profile.financial_plan["new_payment_monthly"] is None
        assert profile.financial_plan["new_payment_source"] is None
        assert profile.financial_plan["new_loan_amount"] is None
        portfolio = await servicing_portfolio.loan_detail(db, actor, funded["servicing_loan_id"])
        assert portfolio["debt_id"] == funded["debt_id"]
        assert portfolio["contact"]["email"] == client.email and portfolio["bucket"]["id"] == profile.primary_bucket_id
        assert portfolio["listings"] == [] and portfolio["term_sheet"]["id"] == sheet.id
        assert len((await db.scalars(select(ActualFundingConfirmation))).all()) == 1
        installments = (await db.scalars(select(ServicingInstallment).order_by(ServicingInstallment.sequence))).all()
        assert len(installments) == 12 and all(row.facility_id == funded["servicing_loan_id"] for row in installments)
        assert sum(row.amount_cents for row in installments) == 1_200_000
        assert not await db.scalar(select(PaymentTransfer.id))
        assert not await db.scalar(select(MessageSend.id))
        assert profile.underwriting_status == "closed_won"
        with pytest.raises(HTTPException, match="already been posted"):
            await coverage_closing.guard_legacy_edit(db, profile, {"underwriting_status": "in_underwriting"})
        with pytest.raises(HTTPException, match="already been posted"):
            await coverage_closing.guard_legacy_edit(db, profile, {"close_outcome": "lost"})
        profile.loan_id = uuid4()
        await db.flush()
        with pytest.raises(HTTPException, match="already been posted"):
            await coverage_closing.guard_linked_funding_stage(db, SimpleNamespace(id=profile.loan_id, stage=LoanStage.FUNDED), LoanStage.PROCESSING)
        sheet.is_current = False
        await db.flush()
        second = ApplicationTermSheet(id=uuid4(), version=2, **term_values,
                                      coverage_plan_snapshot=await coverage_closing.freeze_plan(db, profile))
        db.add(second)
        await db.flush()
        await plan_terms_link.adopt_for_profile(db, profile, plan_terms_link.recorded_from_client_terms(second), user=actor)
        await coverage_closing.guard_legacy_edit(db, profile, {"underwriting_status": "in_underwriting"})


async def test_funding_reference_remains_assigned_after_an_independent_closing(template, tmp_path):
    actor = SimpleNamespace(id=uuid4())
    async with sqlite_session(template, tmp_path) as db:
        profile = ApplicationProfile(id=uuid4())
        db.add(profile)
        await db.flush()

        def facility(reference):
            return CoverageClosing(
                id=uuid4(), profile_id=profile.id, term_kind="application_term_sheet",
                term_sheet_id=uuid4(), offer_item_id=uuid4(), term_sheet_version=1,
                decision_at=datetime.now(UTC), closing_date=date(2026, 1, 5),
                creditor_name="Test creditor", closing_reference=reference, status="closed",
                terms={"amount": 1000}, payoffs=[],
            )

        for ref in ("Transfer A", "Transfer B"):
            loan = facility(ref)
            db.add(loan)
            await servicing_funding.record_funding_at_close(db, profile, loan, actor)
            await db.flush()

        with pytest.raises(HTTPException, match="already belongs to another loan"):
            async with db.begin_nested():
                third = facility("Transfer A")
                db.add(third)
                await servicing_funding.record_funding_at_close(db, profile, third, actor)

        assert len((await db.scalars(select(ActualFundingConfirmation))).all()) == 2
        assert len((await db.scalars(select(CoverageClosing))).all()) == 2


async def test_separate_funded_agreements_keep_terms_and_authorizations_on_each_loan(template, tmp_path, monkeypatch):
    monkeypatch.setattr(production_packages, "load_file_context", AsyncMock(return_value={}))
    monkeypatch.setattr(production_packages.profiles, "log_profile_action", AsyncMock())
    async with sqlite_session(template, tmp_path) as db:
        profile = ApplicationProfile(id=uuid4(), vertical="dealer")
        parent = ProductionPackage(id=uuid4(), profile_id=profile.id, stage=1, status="executed", frozen_revision_id=uuid4())
        revision = ProductionPackageRevision(
            id=parent.frozen_revision_id, package_id=parent.id, revision_no=1, stage=1, status="executed",
            document_key="test", document_title="Commitment", document_version="1", content_sha256="b" * 64,
        )

        def terms(version):
            return ProductionTermSheet(
                id=uuid4(), profile_id=profile.id, version=version, status="current",
                funding_party_kind="private", funding_party_name="Test creditor", facility_type="term_loan",
                approved_amount=1000, min_activation_amount=1000, rate_pct=5, term_months=12, monthly_debt_service=85,
            )

        def agreement(sheet, state):
            return ProductionPackage(
                id=uuid4(), profile_id=profile.id, parent_package_id=parent.id, source_revision_id=uuid4(),
                stage=2, status=state, term_sheet_id=sheet.id, frozen_revision_id=uuid4(),
                executed_at=datetime.now(UTC), executed_pdf_s3_key=str(uuid4()), executed_pdf_sha256="a" * 64,
            )

        old = terms(1)
        original = agreement(old, "executed")
        old.consumed_by_package_id = original.id
        db.add_all([profile, parent, revision, old, original])
        await db.flush()
        assert not await production_term_sheets.executed_facility_terms(db, profile.id, old, original)
        loan = CoverageClosing(
            id=uuid4(), profile_id=profile.id, term_kind="production_term_sheet", term_sheet_id=old.id,
            term_sheet_version=1, offer_item_id=uuid4(), decision_at=datetime.now(UTC), status="closed",
            creditor_name="Test creditor", terms={"amount": 1000, "funder_name": "Test creditor"}, payoffs=[],
        )
        db.add(loan)
        await db.flush()
        assert await production_term_sheets.executed_facility_terms(db, profile.id, old, original)
        old.status = "superseded"
        await db.flush()
        new = terms(2)
        db.add(new)
        await db.flush()

        actor = SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC)
        access = production_packages.PackageAccess(package=parent, profile=profile, user=actor, mode="operator")
        latest = (await production_packages.draft_final(db, access)).package
        assert new.consumed_by_package_id == latest.id and original.status == "executed"
        assert latest.status == "draft" and latest.term_sheet_id == new.id
        await production_packages._load_family(db, access)
        assert access.child.id == latest.id and access.term_sheet.id == new.id
        access.package = original
        await production_packages._load_family(db, access)
        assert access.term_sheet.id == old.id

        due = date(2030, 4, 10)
        snapshot = {
            "agreement_sha256": original.executed_pdf_sha256,
            "creditor_name": loan.creditor_name,
            "payee_name": loan.creditor_name,
            "settlement_destination_ref": None,
            "installments": [{"due_date": due.isoformat(), "amount_cents": 8500}],
        }
        plan = SimpleNamespace(
            id=uuid4(), installment_count=1, total_amount_cents=8500,
            schedule_snapshot=snapshot, schedule_sha256=payments._canonical_hash(snapshot),
            payee_name=loan.creditor_name, settlement_destination_ref=None,
            application_profile_id=profile.id, servicing_facility_id=loan.id, creditor_name=loan.creditor_name,
            production_term_sheet_id=old.id, production_term_sheet_version=1, production_package_id=original.id,
            production_package_revision_id=original.frozen_revision_id, agreement_sha256=original.executed_pdf_sha256,
            agreement_executed_at=original.executed_at,
        )
        installment = PaymentInstallment(plan_id=plan.id, sequence=1, due_date=due, amount_cents=8500)
        db.add(installment)
        await db.flush()
        assert await payments._sheet_supports_collection(db, old, profile.id, plan=plan)
        assert await payments._private_agreement_is_current(db, plan=plan)
        installment.due_date += timedelta(days=1)
        assert not await payments._private_agreement_is_current(db, plan=plan)
        installment.due_date = due
        assert await payments._private_agreement_is_current(db, plan=plan)
        assert not await payments._sheet_supports_collection(db, new, profile.id, plan=plan)
        assert not await payments._sheet_supports_collection(db, old, uuid4(), plan=plan)
        plan.production_package_id = latest.id
        assert not await payments._private_agreement_is_current(db, plan=plan)
        plan.servicing_facility_id = uuid4()
        assert not await payments._sheet_supports_collection(db, old, profile.id, plan=plan)

        with pytest.raises(IntegrityError):
            async with db.begin_nested():
                db.add(agreement(old, "executed"))
                await db.flush()
        loan.refinanced_by_id = uuid4()
        await db.flush()
        assert not await payments._sheet_supports_collection(db, old, profile.id)


async def test_post_funding_schedule_ledger_and_version_together(template, tmp_path, monkeypatch):
    actor = SimpleNamespace(id=uuid4(), name="Test officer")
    saved_pdfs = []
    monkeypatch.setattr(workspace, "_render", lambda *_: b"%PDF-1.4 test schedule")
    monkeypatch.setattr("app.routers.buckets._bucket_storage_config", lambda: ("test", "test", None))
    monkeypatch.setattr(workspace, "_write_pdf", lambda _, data: saved_pdfs.append(data))
    monkeypatch.setattr(workspace, "load_workspace", AsyncMock(return_value={}))
    monkeypatch.setattr("app.routers.application_profiles._requested_slot", AsyncMock(return_value=None))
    monkeypatch.setattr("app.routers.application_profiles._ensure_legacy_form_slot", AsyncMock())
    monkeypatch.setattr("app.services.financial_publication.after_publication", AsyncMock())
    monkeypatch.setattr("app.services.debt_balance_dates.date_from_documents", AsyncMock())
    async with sqlite_session(template, tmp_path) as db:
        profile = ApplicationProfile(id=uuid4())
        profile_id = profile.id
        original = DealerDebt(id=uuid4(), profile_id=profile.id, origin="admin", status="active", lender="Prior note",
                              balance=Decimal("5000.00"), monthly_payment=Decimal("300.00"))
        family = FinancialFormFamily(id=uuid4(), profile_id=profile.id, kind="debt_schedule", label="Debt schedule",
                                     identity_key="business", identity={})
        body = workspace.validate_body("debt_schedule", {"debts": [{"id": str(original.id), "lender": original.lender,
                                      "balance": "5000.00", "monthly_payment": "300.00", "origin": "admin"}]})
        previous = FinancialFormVersion(id=uuid4(), family_id=family.id, version_number=1, schema_version=1,
                                       body=deepcopy(body), key_facts={}, body_sha256=workspace.body_hash(body),
                                       source="form", status="filed")
        family.current_version_id = previous.id
        draft = FinancialFormDraft(family_id=family.id, base_version_id=previous.id, body=deepcopy(body))
        db.add_all([profile, original, family, previous, draft])
        await db.flush()
        selections = ["row:" + str(original.id)]
        sheet_id = uuid4()
        profile.financial_plan = {"terms_ref": {"id": str(sheet_id), "version": 1}, "retire": selections}
        loan = CoverageClosing(id=uuid4(), profile_id=profile.id, term_kind="application_term_sheet", term_sheet_id=sheet_id,
                               offer_item_id=uuid4(), term_sheet_version=1, decision_at=datetime.now(UTC),
                               closing_date=date(2026, 10, 15), first_payment_date=date(2026, 11, 15),
                               creditor_name="New creditor", closing_reference="Test closing 31", status="closed",
                               terms={"amount": 12000, "structure": "amortizing", "term_months": 12, "rate_pct": 0,
                                      "payments_per_year": 12, "repayment_frequency": "monthly", "payment_monthly": 1000},
                               payoffs=await closing_debts.snapshot_payoffs(db, profile, selections))
        db.add(loan)
        await db.flush()
        async def post():
            await servicing_funding.record_funding_at_close(db, profile, loan, actor)
            await loan_servicing_payments.initialize_servicing_schedule(db, loan)
            loan.debt_id = await closing_debts.post_closing_debts(db, profile=profile, facility=loan, user=actor)

        with monkeypatch.context() as failure:
            def fail_storage(*_):
                raise OSError("Test storage unavailable")

            failure.setattr(workspace, "_write_pdf", fail_storage)
            with pytest.raises(HTTPException, match="PDF could not") as error:
                async with db.begin_nested():
                    await post()
            assert error.value.status_code == 502
        await db.refresh(loan)
        await db.refresh(profile)
        assert loan.funding_confirmation_id is None
        assert profile.primary_bucket_id is None
        assert not await loan_servicing_payments._installments(db, [loan.id])
        await post()
        await db.commit()
        db.expire_all()
        current = await accepted_debt_schedule_snapshot(db, profile_id)
        assert debt_schedule_monthly(current.body) == Decimal("1000.00")
        assert (await db.scalars(select(Bucket))).one().id == (await db.get(ApplicationProfile, profile_id)).primary_bucket_id
        stored = await db.scalar(select(CoverageClosing))
        prior_debt, new_debt = (await db.scalars(select(DealerDebt).order_by(DealerDebt.balance))).all()
        assert prior_debt.balance == 0 and prior_debt.status == "paid_off"
        assert new_debt.id == stored.debt_id and new_debt.balance == 12000 and new_debt.balance_as_of == stored.closing_date
        assert stored.funding_confirmation_id and stored.payoffs[0]["amount"] == "5000.00"
        installments = await loan_servicing_payments._installments(db, [stored.id])
        assert len(installments) == 12 and sum(row.amount_cents for row in installments) == 1_200_000
        assert len(saved_pdfs) == 1 and saved_pdfs[0].startswith(b"%PDF")
        assert (await db.scalar(select(FinancialFormVersion).where(FinancialFormVersion.version_number == 1))).body == body
