from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import JSON, MetaData, create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from app.enums import Role
from app.models.coverage_closing import CoverageClosing
from app.models.payments import ServicingInstallment
from app.routers import coverage_closing as routes
from app.services import coverage_closing as closing
from app.services.application_offer_deliveries import ResolvedOffer
from app.services.loan_terms_visuals import coverage_payoffs_html


class Database:
    """Use real transactions and uniqueness constraints in the isolated test database."""

    def __init__(self, session):
        self.session = session

    def add(self, row):
        self.session.add(row)

    def add_all(self, rows):
        self.session.add_all(rows)

    async def execute(self, stmt):
        return self.session.execute(stmt)

    async def scalars(self, stmt):
        return self.session.scalars(stmt)

    async def flush(self):
        self.session.flush()


@pytest.fixture
def file(monkeypatch):
    meta = MetaData()
    for model in (CoverageClosing, ServicingInstallment):
        table = model.__table__.to_metadata(meta)
        for constraint in list(table.foreign_key_constraints):
            table.constraints.remove(constraint)
        table.foreign_keys.clear()
        for col in table.columns:
            col.foreign_keys.clear()
            if isinstance(col.type, JSONB):
                col.type = JSON()
    engine = create_engine("sqlite://")
    meta.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        db = Database(session)
        debt_id = str(uuid4())
        payoffs = [
            {
                "debt_id": debt_id,
                "lender": "A & B",
                "amount": "40.00",
                "balance": "44.00",
                "payoff_file_id": str(uuid4()),
            }
        ]
        snapshot = {"retire": [f"row:{debt_id}"], "payoffs": payoffs, "blockers": []}
        sheet = SimpleNamespace(
            id=uuid4(),
            profile_id=uuid4(),
            version=2,
            is_current=True,
            coverage_plan_snapshot=snapshot,
            amount=120,
            apr_pct=0,
            term_months=2,
            program_name="Term loan",
            funder_name="Funding LLC",
            custom_repayment_label=None,
            repayment_frequency="monthly",
            payments_per_year=12,
            periodic_payment=60,
            payment_count=2,
            conditions=["Verify insurance"],
        )
        ref = {"id": str(sheet.id), "version": sheet.version}
        profile = SimpleNamespace(
            id=sheet.profile_id,
            financial_plan={"terms_ref": ref, "retire": snapshot["retire"]},
            accepted_terms_ref=ref,
            underwriting_status="approved",
            underwriting_accepted_amount=120,
            estimated_close_date=None,
            closing_stipulations=[],
        )
        item = SimpleNamespace(
            id=uuid4(),
            source_id=sheet.id,
            source_version=2,
            kind=closing.CLIENT,
            canonical_summary={"coverage_plan_sha256": closing.plan_digest(snapshot)},
        )
        user = SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC)
        monkeypatch.setattr(closing, "get_sheet", AsyncMock(return_value=sheet))
        monkeypatch.setattr(closing, "lock_financial_profile", AsyncMock())
        db.refresh = AsyncMock()
        monkeypatch.setattr(closing.profiles, "log_profile_action", AsyncMock())
        monkeypatch.setattr("app.services.servicing_funding.record_funding_at_close", AsyncMock())
        monkeypatch.setattr("app.capital_partners.services.funding_lifecycle.sync_funding", AsyncMock())
        monkeypatch.setattr(
            "app.routers.application_profiles.apply_underwriting_changes", AsyncMock()
        )
        yield SimpleNamespace(
            db=db, session=session, sheet=sheet, profile=profile, item=item, user=user
        )
    engine.dispose()


DECIDED = datetime(2026, 1, 2, 15, tzinfo=UTC)


def schedule(file, revision=1, **kwargs):
    values = dict(
        kind=closing.CLIENT,
        term_sheet_id=file.sheet.id,
        expected_revision=revision,
        closing_date=date(2026, 1, 3),
        first_payment_date=date(2026, 2, 3),
    )
    return routes.ScheduleClosing(**{**values, **kwargs})


def posting(file, **kwargs):
    values = dict(
        kind=closing.CLIENT,
        term_sheet_id=file.sheet.id,
        expected_revision=2,
        confirm_funding=True,
        reference="TEST-RECEIPT-24",
    )
    return routes.RecordClosing(**{**values, **kwargs})


async def decide(file, decision="accepted"):
    await closing.record_decision(file.db, file.profile, file.item, decision, DECIDED)
    file.session.commit()


@pytest.mark.asyncio
async def test_decision_is_per_disclosed_sheet_and_refuses_conflict(file):
    file.item.canonical_summary = {"coverage_plan_sha256": "different"}
    with pytest.raises(HTTPException, match="Send the term sheet"):
        await decide(file)
    file.item.canonical_summary = {
        "coverage_plan_sha256": closing.plan_digest(file.sheet.coverage_plan_snapshot)
    }
    await decide(file, "declined")
    file.item.id = uuid4()  # Another delivery of the same version
    await decide(file, "declined")
    with pytest.raises(HTTPException, match="different decision"):
        await decide(file)
    facility = file.session.scalars(select(CoverageClosing)).one()
    assert facility.status == "declined" and facility.debt_id is None
    with pytest.raises(HTTPException, match="acceptance"):
        await closing.schedule(file.db, file.profile, file.user, schedule(file))
    file.sheet.is_current = False
    with pytest.raises(HTTPException, match="replaced"):
        await decide(file)


@pytest.mark.asyncio
async def test_schedule_rejects_prior_dates_stale_updates_and_changed_payoffs(file):
    await decide(file)
    with pytest.raises(HTTPException, match="precede"):
        await closing.schedule(
            file.db, file.profile, file.user, schedule(file, closing_date=date(2026, 1, 1))
        )
    result = await closing.schedule(file.db, file.profile, file.user, schedule(file))
    assert result["loan_principal"] == "120.00"
    assert result["revision"] == 2 and result["funding_blockers"]
    assert await closing.schedule(file.db, file.profile, file.user, schedule(file)) == result
    with pytest.raises(HTTPException, match="another session"):
        await closing.schedule(
            file.db, file.profile, file.user, schedule(file, closing_date=date(2026, 1, 4))
        )
    file.profile.financial_plan = {**file.profile.financial_plan, "retire": []}
    with pytest.raises(HTTPException, match="payoff loans changed"):
        await closing.close(file.db, file.profile, file.user, posting(file))
    file.sheet.is_current = False
    _, _, state = await closing.context(file.db, file.profile, closing.CLIENT, file.sheet.id)
    assert state["status"] == "superseded"


@pytest.mark.asyncio
async def test_funding_is_atomic_and_retries_do_not_double_post(file, monkeypatch):
    await decide(file)
    await closing.schedule(file.db, file.profile, file.user, schedule(file))
    file.session.commit()
    with pytest.raises(HTTPException, match="stipulations"):
        await closing.close(file.db, file.profile, file.user, posting(file))
    file.profile.closing_stipulations[0]["status"] = "received"
    with pytest.raises(HTTPException, match="creditor"):
        await closing.close(
            file.db, file.profile, file.user, posting(file, creditor_name="Other Bank")
        )
    debt_post = AsyncMock(side_effect=HTTPException(409, "payoff has changed"))
    monkeypatch.setattr("app.services.closing_debts.post_closing_debts", debt_post)
    with pytest.raises(HTTPException, match="payoff has changed"):
        await closing.close(file.db, file.profile, file.user, posting(file))
    file.session.rollback()
    assert file.session.scalars(select(ServicingInstallment)).all() == []
    facility = file.session.scalars(select(CoverageClosing)).one()
    assert (
        facility.status == "scheduled" and facility.closed_at is None and facility.debt_id is None
    )
    new_debt = uuid4()
    debt_post.side_effect, debt_post.return_value = None, new_debt
    result = await closing.close(file.db, file.profile, file.user, posting(file))
    file.session.commit()
    retry = await closing.close(file.db, file.profile, file.user, posting(file))
    assert retry["servicing_loan_id"] == result["servicing_loan_id"] == facility.id
    assert retry["revision"] == result["revision"] == 3 and facility.debt_id == new_debt
    rows = file.session.scalars(
        select(ServicingInstallment).order_by(ServicingInstallment.sequence)
    ).all()
    assert [(r.due_date, r.amount_cents) for r in rows] == [
        (date(2026, 2, 3), 6000),
        (date(2026, 3, 3), 6000),
    ]
    assert debt_post.await_count == 2  # One rolled-back attempt and one completed closing.
    with pytest.raises(HTTPException):
        await closing.close(file.db, file.profile, file.user, posting(file, reference="DIFFERENT"))


def test_borrower_disclosure_uses_payoff_and_omits_internal_evidence(file):
    snapshot = file.sheet.coverage_plan_snapshot
    safe = closing.public_payoffs(snapshot)
    assert safe == [{"lender": "A & B", "balance": "40.00"}]
    html = coverage_payoffs_html(snapshot)
    assert (
        "A &amp; B" in html
        and "$40.00" in html
        and snapshot["payoffs"][0]["payoff_file_id"] not in html
    )
    offer = ResolvedOffer(
        kind=closing.CLIENT,
        source_id=file.sheet.id,
        version=2,
        source=file.sheet,
        label="",
        title="",
        file_name="",
        lines=[],
    )
    summary = offer.canonical_summary()
    assert summary["coverage_plan_sha256"] == closing.plan_digest(snapshot)
    assert summary["coverage_payoffs"] == safe


@pytest.mark.asyncio
async def test_stale_legacy_payee_selection_never_becomes_a_payoff():
    profile = SimpleNamespace(
        financial_plan={"retire": ["payee:check"], "exclude": ["payee:transfer"]}
    )
    frozen = await closing.freeze_plan(Mock(), profile)
    assert frozen["payoffs"] == [] and frozen["blockers"]
    assert frozen["retire"] == ["payee:check"]


@pytest.mark.asyncio
async def test_permission_and_explicit_funding_confirmation(file):
    with pytest.raises(HTTPException) as denied:
        await routes.read_closing(
            file.profile.id,
            closing.CLIENT,
            file.sheet.id,
            SimpleNamespace(role=Role.CLIENT),
            Mock(),
        )
    assert denied.value.status_code == 403
    with pytest.raises(ValidationError):
        posting(file, confirm_funding=False)
    with pytest.raises(ValidationError):
        posting(file, reference="  ")


@pytest.mark.asyncio
async def test_generic_pipeline_edits_cannot_fund_a_covered_loan(file, monkeypatch):
    from app.enums import LoanStage

    profile = file.profile
    profile.underwriting_funded_amount = None
    profile.underwriting_close_outcome = None
    governed = AsyncMock(return_value=True)
    monkeypatch.setattr(closing, "has_governed_terms", governed)
    await closing.guard_legacy_edit(
        file.db, profile, {"accepted_amount": 120, "forecast_consulting_fee": 50}
    )
    governed.assert_not_awaited()
    with pytest.raises(HTTPException, match="term-sheet response"):
        await closing.guard_legacy_edit(file.db, profile, {"funded_amount": 100})
    file.db.scalars = AsyncMock(return_value=SimpleNamespace(all=lambda: [profile]))
    loan = SimpleNamespace(id=uuid4(), stage=LoanStage.CLOSING)
    with pytest.raises(HTTPException, match="term-sheet response"):
        await closing.guard_linked_funding_stage(file.db, loan, LoanStage.FUNDED)
    assert loan.stage == LoanStage.CLOSING


def test_approved_revolver_limit_is_not_posted_as_borrowed_principal():
    sheet = SimpleNamespace(
        id=uuid4(),
        version=1,
        funding_party_name="Recorded bank",
        facility_type="HELOC",
        rate_pct=10,
        term_months=24,
        approved_amount=500000,
        monthly_debt_service=833.33,
        debt_service_is_level_payment=False,
        extra={
            "facility_kind": "heloc",
            "repayment_structure": "revolving_interest_only",
            "rate_structure": "fixed",
            "payment_frequency": "monthly",
            "initial_draw_amount": 100000,
            "payment_basis_amount": 100000,
            "first_payment_date": "2026-11-01",
        },
    )
    sheet.coverage_plan_snapshot = {"assumptions": {}}
    terms = closing.terms_snapshot(closing.PRODUCTION, sheet)
    assert terms["amount"] == 100000 and terms["approved_amount"] == 500000
    assert terms["production_schedule"]["first_payment_date"] == "2026-11-01"
