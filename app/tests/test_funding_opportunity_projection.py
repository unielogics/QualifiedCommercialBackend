"""The staff lists project saved signals without calculating each file."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.dealer_os.models import DealerDebt
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.funding_opportunity import FundingOpportunityEvaluation, FundingOpportunityState
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import operator_files
from app.routers.dealer_ai_intake import list_dealer_ai_leads
from app.services import capital_readiness, financial_statements, funding_opportunities
from app.services.financial_publication import invalidate_financial_review_caches
from app.services.funding_opportunity_projection import matches_filter, summaries_for_intakes
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_file_clients import _file, _user
from app.tests.test_operator_files import _row


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "funding_projection")


@pytest.fixture
async def db(template_database, tmp_path):
    async with sqlite_session(template_database, tmp_path) as session:
        yield session


def _signal(profile_id, *, state="opportunity", **overrides):
    return FundingOpportunityState(
        profile_id=profile_id, state=state, revision=1,
        requested_generation=1, completed_generation=1,
        evaluated_at=datetime.now(UTC), current_data={"label": "Review funding", "reason": "Supported coverage"},
        **overrides,
    )


@pytest.mark.parametrize("summary,value,expected", [
    (None, "unavailable", True), ({}, "unavailable", True),
    ({"state": "error"}, "unavailable", True),
    ({"state": "unavailable"}, "unavailable", True),
    ({"state": "pending"}, "unavailable", False),
    ({"state": "inactive"}, "all", True),
    ({"state": "inactive"}, "opportunity", False),
    ({"state": "improving"}, "improving", True),
])
def test_filter_contract(summary, value, expected):
    assert matches_filter(summary, value) is expected


async def test_files_filter_before_total_and_pagination_beyond_pipeline_cap(db):
    staff = await _user(db)
    now = datetime.now(UTC)
    buckets = [Bucket(name=f"Opportunity room {i}") for i in range(503)]
    db.add_all(buckets)
    await db.flush()
    intakes = [PublicUnderwritingIntake(
        bucket_id=bucket.id, token_hash=uuid4().hex, full_name="Test Owner",
        email=f"file-{i}@qc.test", business_name=f"Business {i}",
        variant="main_street_v1", status="collecting", updated_at=now - timedelta(minutes=i),
    ) for i, bucket in enumerate(buckets)]
    db.add_all(intakes)
    await db.flush()
    profiles = [ApplicationProfile(intake_id=item.id, primary_bucket_id=item.bucket_id,
                                  underwriting_status="collecting_docs") for item in intakes]
    db.add_all(profiles)
    await db.flush()
    db.add_all([_signal(profiles[501].id), _signal(profiles[502].id)])
    await db.commit()
    db.expunge_all()

    first = await list_dealer_ai_leads(user=staff, db=db, opportunity_filter="opportunity", limit=1)
    second = await list_dealer_ai_leads(user=staff, db=db, opportunity_filter="opportunity", limit=1, offset=1)
    assert first.total == second.total == 2
    assert [first.items[0].id, second.items[0].id] == [intakes[501].id, intakes[502].id]
    assert first.items[0].funding_opportunity["profile_id"] == profiles[501].id
    assert first.items[0].funding_opportunity["state"] == "opportunity"
    unavailable = await list_dealer_ai_leads(user=staff, db=db, opportunity_filter="unavailable", limit=1)
    assert unavailable.total == 501
    assert unavailable.items[0].funding_opportunity["state"] == "unavailable"


async def test_exact_intake_projection_never_borrows_shared_bucket_signal(db):
    first, bucket, profile = await _file(db)
    second = PublicUnderwritingIntake(bucket_id=bucket.id, token_hash=uuid4().hex,
        full_name="Other Owner", email="other@qc.test", variant="main_street_v1")
    db.add_all([second, _signal(profile.id)])
    await db.flush()
    projected = await summaries_for_intakes(db, [first.id, second.id])
    assert projected[first.id]["state"] == "opportunity"
    assert second.id not in projected


async def test_four_financial_figures_reach_both_staff_tables_without_row_calculations(db, monkeypatch):
    staff = await _user(db)
    intake, _, profile = await _file(db)
    intake_id, profile_id = intake.id, profile.id
    metrics = {
        "monthly_responsibility": 10_000.0, "total_debt_balance": 250_000.0,
        "monthly_responsibility_complete": True, "total_debt_balance_complete": True,
        "debt_totals_currency": "USD", "debt_totals_basis": "accepted_debt_schedule",
        "ebitda_annual": 180_000.0, "dscr": 1.5, "currency": "USD",
    }
    signal = _signal(profile_id)
    signal.current_data = {**signal.current_data, "metrics": metrics}
    db.add(signal)
    await db.commit()
    db.expunge_all()
    monkeypatch.setattr("app.services.financial_cockpit.load_cockpit",
                        AsyncMock(side_effect=AssertionError("A list must not calculate each file")))
    directory = await list_dealer_ai_leads(user=staff, db=db)
    item = next(row for row in directory.items if row.id == intake_id)
    assert item.model_dump(mode="json")["funding_opportunity"]["metrics"] == metrics
    pipeline = _row(vertical="main_street", origin="ai_intake", stage="Applicant intake")
    pipeline.intake_id = intake_id
    await operator_files._decorate_pipeline_state([pipeline], staff, db)
    assert pipeline.model_dump(mode="json")["funding_opportunity"]["metrics"] == metrics
    await funding_opportunities.mark_dirty(db, profile_id, reason="debt_schedule_updated")
    pending = await summaries_for_intakes(db, [intake_id])
    assert pending[intake_id]["state"] == "pending"
    assert pending[intake_id]["metrics"] == {}


@pytest.mark.parametrize("role", [Role.SUPER_ADMIN, Role.LOAN_EXEC, Role.BROKER, Role.FIELD_REP, Role.CLIENT])
async def test_pipeline_batch_projection_is_staff_only_and_clears_old_payload(db, monkeypatch, role):
    intake, _, profile = await _file(db)
    row = _row(vertical="main_street", origin="ai_intake", stage="Applicant intake")
    row.intake_id = intake.id
    row.funding_opportunity = {"state": "opportunity", "reason": "Must be redacted"}
    summaries = AsyncMock(return_value={profile.id: {"profile_id": profile.id, "state": "improving"}})
    monkeypatch.setattr(funding_opportunities, "bulk_summaries", summaries)
    monkeypatch.setattr(operator_files, "_team_names_for_profiles", AsyncMock(return_value={}))
    await operator_files._decorate_pipeline_state([row], SimpleNamespace(role=role), db)
    if role in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        assert summaries.await_count == 1
        assert row.funding_opportunity["state"] == "improving"
    else:
        summaries.assert_not_awaited()
        assert row.funding_opportunity is None


async def test_directory_rejects_external_signal_reads(db):
    broker = await _user(db, role=Role.BROKER)
    with pytest.raises(HTTPException) as exc:
        await list_dealer_ai_leads(user=broker, db=db)
    assert exc.value.status_code == 403


async def test_current_debt_save_hides_green_in_source_transaction_and_rollback_restores_it(db, monkeypatch):
    _, _, profile = await _file(db)
    db.add(_signal(profile.id))
    await db.commit()
    monkeypatch.setattr("app.services.financial_workspace_legacy.protect_projection", AsyncMock())
    await financial_statements.save_debt_rows(db, profile,
        [{"lender": "Test loan", "balance": 10000, "monthly_payment": 500}], origin="admin")
    assert (await funding_opportunities.bulk_summaries(db, [profile.id]))[profile.id]["state"] == "pending"
    profile_id = profile.id
    await db.rollback()
    assert (await funding_opportunities.bulk_summaries(db, [profile_id]))[profile_id]["state"] == "opportunity"
    assert (await db.execute(select(DealerDebt).where(DealerDebt.profile_id == profile_id))).scalars().all() == []


async def test_monitor_failure_never_rolls_back_authoritative_schedule(db, monkeypatch):
    _, _, profile = await _file(db)
    profile_id = profile.id
    await db.commit()
    monkeypatch.setattr("app.services.financial_workspace_legacy.protect_projection", AsyncMock())
    monkeypatch.setattr(funding_opportunities, "mark_dirty", AsyncMock(side_effect=RuntimeError("monitor unavailable")))
    await financial_statements.save_debt_rows(db, profile,
        [{"lender": "Test loan", "balance": 10000, "monthly_payment": 500}], origin="admin")
    await db.commit()
    assert (await db.execute(select(DealerDebt).where(DealerDebt.profile_id == profile_id))).scalar_one().lender == "Test loan"


async def test_readiness_failure_still_queues_current_evidence(db, monkeypatch):
    _, _, profile = await _file(db)
    db.add(_signal(profile.id))
    await db.commit()
    monkeypatch.setattr(capital_readiness, "recompute", AsyncMock(side_effect=RuntimeError("policy unavailable")))
    await capital_readiness.advisory_recompute_profiles(db, [profile], event_key="accepted-source:test")
    await db.commit()
    summary = (await funding_opportunities.bulk_summaries(db, [profile.id]))[profile.id]
    assert summary["state"] == "pending"
    assert summary["metrics"] == {}


async def test_review_invalidation_is_outside_failed_advisory_savepoint(db):
    profile = ApplicationProfile(underwriting_status="collecting_docs")
    db.add(profile)
    await db.flush()
    db.add(_signal(profile.id))
    await db.commit()
    # A source correction owns the invalidation even on a file with no bucket.
    await invalidate_financial_review_caches(db, profile, correction_revision=2)
    try:
        async with db.begin_nested():
            raise RuntimeError("advisory projection failed")
    except RuntimeError:
        pass
    await db.commit()
    assert (await funding_opportunities.bulk_summaries(db, [profile.id]))[profile.id]["state"] == "pending"


async def test_detail_context_stays_on_summary_revision_when_worker_finishes_between_reads(db, monkeypatch):
    _, _, profile = await _file(db)
    for revision in (1, 2):
        db.add(FundingOpportunityEvaluation(profile_id=profile.id, revision=revision,
            generation=revision, input_signature=str(revision) * 64,
            evaluated_at=datetime.now(UTC), evaluation={"state": "watch", "label": "Monitor coverage",
                "reason": "Source-bound reading", "metrics": {"dscr": revision}}))
    await db.flush()
    monkeypatch.setattr(funding_opportunities, "bulk_summaries", AsyncMock(return_value={
        profile.id: {"profile_id": profile.id, "revision": 1, "state": "watch"}
    }))
    detail = await funding_opportunities.detail(db, profile.id)
    assert detail["current"]["revision"] == detail["summary"]["revision"] == 1
    assert detail["current"]["metrics"]["dscr"] == 1
    assert detail["history"][0]["revision"] == 2
