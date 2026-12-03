"""Real-ORM queue, financial isolation, acknowledgements and desk-only API."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import db as database
from app.dealer_os.models import DealerBusiness
from app.deps import get_current_user
from app.enums import LoanStage, LoanType, Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.file_event import FileEvent
from app.models.file_team_member import SEAT_AGENT, SEAT_UNDERWRITER, FileTeamMember
from app.models.funding_opportunity import FundingOpportunityEvaluation, FundingOpportunityState
from app.models.loan import Loan
from app.models.notification import Notification
from app.models.payments import ActualFundingConfirmation
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.routers import funding_opportunities as routes
from app.services import funding_opportunities as service
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "funding_opportunities")


@pytest.fixture
async def db(template_database, tmp_path):
    async with sqlite_session(template_database, tmp_path) as session:
        yield session


async def _file(db, *, status="in_underwriting", archived=False, training=False):
    bucket = Bucket(name="Example Fabrication room", archived_at=datetime.now(UTC) if archived else None)
    db.add(bucket)
    await db.flush()
    intake = PublicUnderwritingIntake(bucket_id=bucket.id, token_hash=uuid.uuid4().hex,
        full_name="Jordan Example", email=f"{uuid.uuid4().hex}@example.com", business_name="Example Fabrication LLC",
        variant="main_street_v1", status="reviewing", outcome_status="submitted", intake_state={})
    db.add(intake)
    await db.flush()
    dealer = None
    if training:
        dealer = DealerBusiness(name="Fictional training business", is_training=True)
        db.add(dealer)
        await db.flush()
    profile = ApplicationProfile(intake_id=intake.id, primary_bucket_id=bucket.id, underwriting_status=status,
        vertical="main_street", dealer_id=dealer.id if dealer else None)
    db.add(profile)
    await db.flush()
    return profile, intake, bucket


async def _user(db, role=Role.SUPER_ADMIN):
    user = User(name="Example Operator", email=f"{uuid.uuid4().hex}@example.com", role=role)
    db.add(user)
    await db.flush()
    return user


def _result(label="baseline", *, state="watch", positive=False, amount=50_000):
    return {"state": state, "label": "Review funding" if state == "opportunity" else "Monitor coverage",
        "reason": "Trusted current evidence supports review." if positive else "Monitor current evidence.",
        "reasons": [{"code": "test", "message": "Example source-bound result."}],
        "metrics": {"earnings_annual": amount, "dscr": 1.3 if positive else 1.0},
        "changes": [{"metric": "earnings_annual", "before": 50_000, "after": amount, "comparable": True}] if positive else [],
        "supported_programs": [{"key": "term_loan", "name": "Term loan", "policy_version": 3}] if state == "opportunity" else [],
        "requires_review": state != "opportunity", "material_positive": positive,
        "signature": hashlib.sha256(label.encode()).hexdigest()}


async def _evaluate(db, profile, monkeypatch, result, *, event="save", now=None):
    await service.mark_dirty(db, profile.id, reason="saved_financial_version", event_key=event)
    monkeypatch.setattr(service, "_read_inputs", AsyncMock(return_value=result))
    return await service.evaluate_profile(db, profile.id, now=now)


async def test_enqueue_masks_old_green_and_replays_do_not_append_receipts(db, monkeypatch):
    profile, _, _ = await _file(db)
    first = await service.mark_dirty(db, profile.id, reason="publication", event_key="version-1")
    await service.mark_dirty(db, profile.id, reason="publication", event_key="version-1")
    assert first.requested_generation == 1
    pending = (await service.bulk_summaries(db, [profile.id]))[profile.id]
    assert pending["state"] == "pending" and pending["metrics"] == {}
    # Defense in depth: even a positive evaluator result cannot announce the
    # first saved baseline.
    value = _result(state="opportunity", positive=True)
    monkeypatch.setattr(service, "_read_inputs", AsyncMock(return_value=value))
    assert await service.evaluate_profile(db, profile.id) == "evaluated"
    assert (await service.detail(db, profile.id))["summary"]["is_new"] is False
    await service.mark_dirty(db, profile.id, reason="staff_refresh", event_key="version-2")
    pending = (await service.detail(db, profile.id))["summary"]
    assert pending["state"] == "pending" and pending["metrics"] == {} and pending["changes"] == []
    assert await service.evaluate_profile(db, profile.id) == "unchanged"
    detail = await service.detail(db, profile.id)
    assert detail["summary"]["state"] == "opportunity" and detail["summary"]["revision"] == 1
    assert len(detail["history"]) == 1
    assert list((await db.execute(select(FileEvent))).scalars()) == []
    assert list((await db.execute(select(Notification))).scalars()) == []


async def test_real_positive_transition_only_notifies_active_authorized_desk_in_app(db, monkeypatch):
    profile, _, _ = await _file(db)
    admin = await _user(db)
    exec_user = await _user(db, Role.LOAN_EXEC)
    broker = await _user(db, Role.BROKER)
    suspended = await _user(db)
    suspended.account_status = "suspended"
    db.add_all([FileTeamMember(profile_id=profile.id, user_id=exec_user.id, seat=SEAT_UNDERWRITER),
                FileTeamMember(profile_id=profile.id, user_id=broker.id, seat=SEAT_AGENT)])
    await db.flush()
    assert await _evaluate(db, profile, monkeypatch, _result(), event="first") == "evaluated"
    assert await _evaluate(db, profile, monkeypatch,
        _result("improved", state="opportunity", positive=True, amount=60_000), event="second") == "evaluated"
    lines = list((await db.execute(select(FileEvent).where(FileEvent.kind == service.ALERT_KIND))).scalars())
    notices = list((await db.execute(select(Notification))).scalars())
    assert len(lines) == 1 and lines[0].visibility == "desk" and lines[0].notice_status == "none"
    assert {row.recipient_user_id for row in notices} == {admin.id, exec_user.id}
    assert all(row.channels == ["in_app"] and row.emailed_at is None and row.pushed_at is None for row in notices)
    assert (await service.detail(db, profile.id))["summary"]["is_new"] is True
    # A different positive receipt inside the quiet period creates history,
    # without repeating the desk notification.
    await _evaluate(db, profile, monkeypatch,
        _result("improved-again", state="opportunity", positive=True, amount=65_000), event="third")
    assert len(list((await db.execute(select(Notification))).scalars())) == 2
    assert len((await service.detail(db, profile.id))["history"]) == 3


async def test_review_is_exact_revision_bound_and_does_not_rewrite_financial_evaluation(db, monkeypatch):
    profile, _, _ = await _file(db)
    user = await _user(db)
    await _evaluate(db, profile, monkeypatch, _result(), event="baseline")
    await _evaluate(db, profile, monkeypatch, _result("positive", state="opportunity", positive=True), event="next")
    before = (await service.detail(db, profile.id))["current"]
    with pytest.raises(HTTPException) as mismatch:
        await service.review(db, profile.id, user.id, expected_revision=1)
    assert mismatch.value.status_code == 409
    await service.review(db, profile.id, user.id, expected_revision=2)
    result = await service.detail(db, profile.id)
    assert result["summary"]["reviewed_at"] is not None and result["summary"]["is_new"] is False
    assert result["current"]["metrics"] == before["metrics"] and result["current"]["input_signature"] == before["input_signature"]
    original_review = result["current"]["reviewed_at"]
    await service.review(db, profile.id, uuid.uuid4(), expected_revision=2)
    assert (await service.detail(db, profile.id))["current"]["reviewed_at"] == original_review
    await _evaluate(db, profile, monkeypatch, _result("positive", state="opportunity", positive=True), event="same-inputs")
    assert (await service.detail(db, profile.id))["current"]["reviewed_at"] == original_review
    await service.mark_dirty(db, profile.id, reason="new_source")
    with pytest.raises(HTTPException) as pending:
        await service.review(db, profile.id, user.id, expected_revision=2)
    assert pending.value.status_code == 409


@pytest.mark.parametrize("prior_state", ["watch", "unavailable", "needs_review"])
async def test_new_supported_fit_is_announced_without_claiming_comparable_earnings_improvement(db, monkeypatch, prior_state):
    profile, _, _ = await _file(db)
    admin = await _user(db)
    await _evaluate(db, profile, monkeypatch, _result(state=prior_state), event="baseline")
    supported = _result("accepted-new-year", state="opportunity", positive=False)
    supported["changes"] = [{"metric": "earnings_annual", "before": 50000, "after": 50000, "comparable": False}]
    await _evaluate(db, profile, monkeypatch, supported, event="accepted-current-source")
    detail = await service.detail(db, profile.id)
    assert detail["summary"]["is_new"] is True
    lines = list((await db.execute(select(FileEvent).where(FileEvent.kind == service.ALERT_KIND))).scalars())
    notices = list((await db.execute(select(Notification))).scalars())
    assert len(lines) == len(notices) == 1
    assert lines[0].title == notices[0].title == "Funding review opportunity"
    assert lines[0].meta["transition"] == "became_supported"
    assert notices[0].recipient_user_id == admin.id and notices[0].channels == ["in_app"]
    await _evaluate(db, profile, monkeypatch, supported, event="repeat-same-input")
    assert len(list((await db.execute(select(Notification))).scalars())) == 1


async def test_stale_evaluation_degrades_and_cannot_be_acknowledged(db, monkeypatch):
    profile, _, _ = await _file(db)
    user = await _user(db)
    await _evaluate(db, profile, monkeypatch, _result(state="opportunity"), now=datetime.now(UTC) - timedelta(days=3))
    summary = (await service.detail(db, profile.id))["summary"]
    assert summary["state"] == "pending" and summary["metrics"] == {}
    with pytest.raises(HTTPException) as stale:
        await service.review(db, profile.id, user.id, expected_revision=1)
    assert stale.value.status_code == 409


async def test_failed_calculation_masks_previous_signal_and_retries_without_new_history(db, monkeypatch):
    profile, _, _ = await _file(db)
    await _evaluate(db, profile, monkeypatch, _result(state="opportunity"))
    await service.mark_dirty(db, profile.id, reason="new_source")
    monkeypatch.setattr(service, "_read_inputs", AsyncMock(side_effect=ValueError("fictional calculation failure")))
    now = datetime.now(UTC)
    assert await service.evaluate_profile(db, profile.id, now=now) == "failed"
    row = await db.get(FundingOpportunityState, profile.id)
    assert row.retry_at is not None and row.requested_generation > row.completed_generation
    summary = (await service.detail(db, profile.id))["summary"]
    assert summary["state"] == "error" and summary["metrics"] == {} and summary["changes"] == []
    assert "fictional" not in summary["reason"]
    assert await service.evaluate_profile(db, profile.id, now=now) == "skipped"
    monkeypatch.setattr(service, "_read_inputs", AsyncMock(return_value=_result(state="opportunity")))
    assert await service.evaluate_profile(db, profile.id, now=now + timedelta(minutes=6)) == "unchanged"
    assert len((await service.detail(db, profile.id))["history"]) == 1


async def test_generation_recheck_never_overwrites_a_newer_source_request(db, monkeypatch):
    profile, _, _ = await _file(db)
    await service.mark_dirty(db, profile.id, reason="first")

    async def raced(session, owner, previous):
        await service.mark_dirty(session, owner.id, reason="newer_source", event_key="newer")
        return _result(state="opportunity")

    monkeypatch.setattr(service, "_read_inputs", raced)
    assert await service.evaluate_profile(db, profile.id) == "superseded"
    row = await db.get(FundingOpportunityState, profile.id)
    assert row.state == "pending" and row.revision == 0 and row.completed_generation == 0
    assert row.requested_generation == 2
    assert (await service.detail(db, profile.id))["history"] == []


async def test_calculation_rollback_discards_incidental_legacy_financial_writes(db, monkeypatch):
    from app.services import application_programs, financial_cockpit, funding_opportunity_rules

    profile, _, _ = await _file(db)
    profile.underwriting_current_dscr = 1
    await db.flush()

    async def source_read(session, owner):
        owner.underwriting_current_dscr = 9
        owner.use_of_funds = [{"category": "working_capital", "amount": 999_999}]
        await session.flush()
        return {}

    monkeypatch.setattr(financial_cockpit, "load_cockpit", source_read)
    monkeypatch.setattr(application_programs, "published_candidates", AsyncMock(return_value=[]))
    monkeypatch.setattr(funding_opportunity_rules, "evaluate", lambda *_args: _result())
    profile_id = profile.id
    await service.mark_dirty(db, profile_id, reason="publication")
    assert await service.evaluate_profile(db, profile_id) == "evaluated"
    await db.refresh(profile)
    assert profile.underwriting_current_dscr == 1 and profile.use_of_funds == []
    assert len((await service.detail(db, profile_id))["history"]) == 1


@pytest.mark.parametrize("inactive", ["archive", "funded", "actual_funding", "delete"])
async def test_lifecycle_recheck_suppresses_cached_green_and_skips_math(db, monkeypatch, inactive):
    profile, intake, bucket = await _file(db)
    await _evaluate(db, profile, monkeypatch, _result(state="opportunity"))
    user = await _user(db)
    if inactive == "archive":
        bucket.archived_at = datetime.now(UTC)
    elif inactive == "funded":
        profile.underwriting_status = "closed_won"
    elif inactive == "delete":
        intake.delete_requested_at = datetime.now(UTC)
    else:
        db.add(ActualFundingConfirmation(application_profile_id=profile.id, version=1,
            actual_funding_date=datetime.now(UTC).date(), actual_funded_amount=100_000,
            funding_party_name="Example Funding", confirmed_at=datetime.now(UTC)))
    await db.flush()
    assert (await service.detail(db, profile.id))["summary"]["state"] == "inactive"
    with pytest.raises(HTTPException) as rejected:
        await service.review(db, profile.id, user.id, expected_revision=1)
    assert rejected.value.status_code == 409
    await service.mark_dirty(db, profile.id, reason="lifecycle")
    forbidden_math = AsyncMock(side_effect=AssertionError("inactive file must not calculate"))
    monkeypatch.setattr(service, "_read_inputs", forbidden_math)
    assert await service.evaluate_profile(db, profile.id) == "evaluated"
    forbidden_math.assert_not_called()
    assert (await db.get(FundingOpportunityState, profile.id)).state == "inactive"


async def test_recovery_seeds_only_eligible_files_silently_and_drain_is_bounded(db, monkeypatch):
    eligible, _, _ = await _file(db)
    denied, _, _ = await _file(db, status="denied")
    archived, _, _ = await _file(db, archived=True)
    funded, _, _ = await _file(db, status="closed_won")
    await db.commit()
    monkeypatch.setattr(database, "SessionLocal", async_sessionmaker(db.bind, expire_on_commit=False))
    monkeypatch.setattr(service, "_read_inputs", AsyncMock(return_value=_result(state="opportunity")))
    assert await service.run_recovery(limit=100) == {"queued": 2}
    assert await service.run_recovery(limit=100) == {"queued": 0}
    assert (await service.drain_pending(limit=1))["evaluated"] == 1
    assert (await service.drain_pending(limit=1))["evaluated"] == 1
    assert sum((await service.drain_pending(limit=1)).values()) == 0
    rows = list((await db.execute(select(FundingOpportunityState))).scalars())
    assert {row.profile_id for row in rows} == {eligible.id, denied.id}
    assert archived.id not in {row.profile_id for row in rows} and funded.id not in {row.profile_id for row in rows}
    assert list((await db.execute(select(Notification))).scalars()) == []


async def test_recovery_includes_a_generic_pipeline_profile_with_no_intake(db, monkeypatch):
    profile = ApplicationProfile(vertical="main_street", underwriting_status="in_underwriting")
    db.add(profile)
    await db.commit()
    monkeypatch.setattr(database, "SessionLocal", async_sessionmaker(db.bind, expire_on_commit=False))
    assert await service.run_recovery(limit=100) == {"queued": 1}
    assert (await service.bulk_summaries(db, [profile.id]))[profile.id]["state"] == "pending"


async def test_moving_primary_bucket_does_not_revive_archived_intake_opportunity(db, monkeypatch):
    profile, _, original = await _file(db, archived=True)
    active_room = Bucket(name="Example replacement primary room")
    db.add(active_room)
    await db.flush()
    profile.primary_bucket_id = active_room.id
    await db.flush()
    assert original.archived_at is not None
    assert (await service.bulk_summaries(db, [profile.id]))[profile.id]["state"] == "inactive"
    await db.commit()
    monkeypatch.setattr(database, "SessionLocal", async_sessionmaker(db.bind, expire_on_commit=False))
    assert await service.run_recovery(limit=100) == {"queued": 0}
    await service.mark_dirty(db, profile.id, reason="bucket_relinked")
    never_calculate = AsyncMock(side_effect=AssertionError("archived intake must remain inactive"))
    monkeypatch.setattr(service, "_read_inputs", never_calculate)
    assert await service.evaluate_profile(db, profile.id) == "evaluated"
    never_calculate.assert_not_called()


@pytest.mark.parametrize("link", ["profile", "source_intake", "promoted"])
async def test_authoritative_loan_funding_follows_only_recorded_file_links(db, monkeypatch, link):
    profile, intake, _ = await _file(db)
    sibling, _, _ = await _file(db)
    loan = Loan(deal_id=f"QC-{uuid.uuid4().hex[:10]}", client_id=uuid.uuid4(), address="101 Fictional Road",
        type=LoanType.DSCR, amount=10000, stage=LoanStage.FUNDED)
    db.add(loan)
    await db.flush()
    if link == "profile":
        profile.loan_id = loan.id
    elif link == "source_intake":
        loan.source_intake_id = intake.id
    else:
        intake.promoted_loan_id = loan.id
    await db.flush()
    values = await service.bulk_summaries(db, [profile.id, sibling.id])
    assert values[profile.id]["state"] == "inactive"
    assert values[sibling.id]["state"] == "unavailable"
    await db.commit()
    monkeypatch.setattr(database, "SessionLocal", async_sessionmaker(db.bind, expire_on_commit=False))
    assert await service.run_recovery(limit=100) == {"queued": 1}


async def test_dealer_handoff_funding_does_not_deactivate_a_stale_sibling_profile(db):
    funded, intake, _ = await _file(db)
    sibling, _, _ = await _file(db)
    historical, _, _ = await _file(db)
    dealer = DealerBusiness(name="Example funded dealer", handoff_intake_id=intake.id, status="complete", funded_amount=12000)
    legacy = DealerBusiness(name="Example historical dealer", status="complete", funded_amount=20000)
    db.add_all([dealer, legacy])
    await db.flush()
    sibling.dealer_id = dealer.id
    historical.dealer_id = legacy.id
    await db.flush()
    values = await service.bulk_summaries(db, [funded.id, sibling.id, historical.id])
    assert values[funded.id]["state"] == values[historical.id]["state"] == "inactive"
    assert values[sibling.id]["state"] == "unavailable"


async def test_worker_failure_isolated_from_other_profiles(db, monkeypatch):
    bad, _, _ = await _file(db)
    good, _, _ = await _file(db)
    await service.mark_dirty(db, bad.id, reason="first")
    await service.mark_dirty(db, good.id, reason="second")
    await db.commit()
    monkeypatch.setattr(database, "SessionLocal", async_sessionmaker(db.bind, expire_on_commit=False))

    async def calculate(_db, profile, _previous):
        if profile.id == bad.id:
            raise ValueError("fictional bad source")
        return _result()

    monkeypatch.setattr(service, "_read_inputs", calculate)
    result = await service.drain_pending(limit=10)
    assert result["evaluated"] == 1 and result["failed"] == 1
    rows = (await db.execute(select(FundingOpportunityState).execution_options(populate_existing=True))).scalars().all()
    assert {row.profile_id: row.state for row in rows} == {bad.id: "error", good.id: "watch"}


async def test_real_empty_saved_file_evaluates_without_materializing_program_workflow(db):
    from app.models.application_profile import ApplicationRequirementState

    profile, _, _ = await _file(db)
    await service.mark_dirty(db, profile.id, reason="initial")
    assert await service.evaluate_profile(db, profile.id) == "evaluated"
    data = await service.detail(db, profile.id)
    assert data["summary"]["state"] in {"unavailable", "needs_review"}
    assert data["summary"]["is_new"] is False
    assert list((await db.execute(select(ApplicationRequirementState))).scalars()) == []


async def test_authorized_routes_are_persisted_reads_and_revision_bound_writes(db, monkeypatch):
    profile, _, _ = await _file(db)
    user = await _user(db)
    app = FastAPI()
    app.include_router(routes.router)

    async def session():
        yield db

    app.dependency_overrides[database.get_db] = session
    app.dependency_overrides[get_current_user] = lambda: user
    unavailable_math = AsyncMock(side_effect=AssertionError("table API cannot compute"))
    monkeypatch.setattr(service, "_read_inputs", unavailable_math)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        base = f"/operator-files/funding-opportunities/{profile.id}"
        initial = await client.get(base)
        assert initial.status_code == 200 and initial.json()["summary"]["state"] == "unavailable"
        refreshed = await client.post(f"{base}/refresh")
        assert refreshed.status_code == 202 and refreshed.json()["summary"]["state"] == "pending"
        assert (await client.post(f"{base}/review", json={"expected_revision": 1})).status_code == 409
        assert (await client.get(f"/operator-files/funding-opportunities/{uuid.uuid4()}")).status_code == 404
        assert (await client.post(f"{base}/review", json={"expected_revision": True})).status_code == 422
    unavailable_math.assert_not_called()


@pytest.mark.parametrize("role", [Role.CLIENT, Role.BROKER, Role.CAPITAL_PARTNER, Role.FIELD_REP])
async def test_non_desk_roles_cannot_read_refresh_or_review(db, role):
    profile, _, _ = await _file(db)
    user = await _user(db, role)
    app = FastAPI()
    app.include_router(routes.router)

    async def session():
        yield db

    app.dependency_overrides[database.get_db] = session
    app.dependency_overrides[get_current_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        base = f"/operator-files/funding-opportunities/{profile.id}"
        assert (await client.get(base)).status_code == 403
        assert (await client.post(f"{base}/refresh")).status_code == 403
        assert (await client.post(f"{base}/review", json={"expected_revision": 1})).status_code == 403


async def test_loan_exec_cannot_access_training_profile_but_super_admin_can(db):
    profile, _, _ = await _file(db, training=True)
    user = await _user(db, Role.LOAN_EXEC)
    app = FastAPI()
    app.include_router(routes.router)

    async def session():
        yield db

    app.dependency_overrides[database.get_db] = session
    app.dependency_overrides[get_current_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        base = f"/operator-files/funding-opportunities/{profile.id}"
        assert (await client.get(base)).status_code == 404
        assert (await client.post(f"{base}/refresh")).status_code == 404
        user.role = Role.SUPER_ADMIN
        assert (await client.get(base)).status_code == 200


async def test_advisory_enqueue_failure_never_loses_the_saved_file(db, monkeypatch):
    profile, _, _ = await _file(db)
    monkeypatch.setattr(service, "mark_dirty", AsyncMock(side_effect=RuntimeError("projection unavailable")))
    profile.industry = "Fictional saved industry"
    assert await service.advisory_mark_dirty(db, profile.id, reason="saved") is None
    await db.commit()
    await db.refresh(profile)
    assert profile.industry == "Fictional saved industry"


async def test_retired_policy_masks_green_and_recovery_refreshes_before_daily_age(db, monkeypatch):
    from app.models.funding_program import FundingProgramCatalog

    profile, _, _ = await _file(db)
    admin = await _user(db)
    policy = FundingProgramCatalog(program_key="example_term", public_slug="example-term", name="Example term")
    db.add(policy)
    await db.flush()
    await _evaluate(db, profile, monkeypatch, _result(state="opportunity"))
    row = await db.get(FundingOpportunityState, profile.id)
    before = row.policy_signature
    assert before and (await service.detail(db, profile.id))["summary"]["state"] == "opportunity"
    policy.status = "retired"
    await db.flush()
    summary = (await service.detail(db, profile.id))["summary"]
    assert summary["state"] == "pending" and summary["metrics"] == {}
    with pytest.raises(HTTPException) as stale:
        await service.review(db, profile.id, admin.id, expected_revision=1)
    assert stale.value.status_code == 409
    await db.commit()
    monkeypatch.setattr(database, "SessionLocal", async_sessionmaker(db.bind, expire_on_commit=False))
    assert await service.run_recovery(limit=100) == {"queued": 1}
    assert (await service.drain_pending(limit=1))["evaluated"] == 1
    await db.refresh(row)
    assert row.policy_signature != before and row.revision == 2
    receipts = (await db.execute(select(FundingOpportunityEvaluation).where(
        FundingOpportunityEvaluation.profile_id == profile.id).order_by(FundingOpportunityEvaluation.revision))).scalars().all()
    assert receipts[0].evaluation["_policy_signature"] == before
    assert receipts[1].evaluation["_policy_signature"] == row.policy_signature


@pytest.mark.parametrize("change", ["catalog", "scope", "playbook", "commercial"])
async def test_global_policy_stamp_tracks_all_screening_policy_surfaces(db, change):
    from app.models.ai_playbook import AIPlaybookTemplate
    from app.models.funding_program import (
        FundingProgramCatalog,
        FundingProgramCommercialTerms,
        FundingProgramScope,
    )

    catalog = FundingProgramCatalog(program_key="stamp_example", public_slug="stamp-example", name="Example stamp")
    db.add(catalog)
    await db.flush()
    scope = FundingProgramScope(program_id=catalog.id, vertical="main_street")
    playbook = AIPlaybookTemplate(owner_type="platform", playbook_type="loan_product", funding_program_id=catalog.id,
        name="Example policy", status="published", version=1, rules={"fit": {"field": "dscr", "op": "gte", "value": 1.25}})
    terms = FundingProgramCommercialTerms(program_id=catalog.id, version=1, status="published")
    db.add_all([scope, playbook, terms])
    await db.flush()
    before = await service.current_policy_signature(db)
    if change == "catalog":
        catalog.status = "retired"
    elif change == "scope":
        scope.required_fact_keys = ["reviewed_current_dscr"]
    elif change == "playbook":
        playbook.rules = {"fit": {"field": "dscr", "op": "gte", "value": 1.5}}
    else:
        terms.status = "retired"
    await db.flush()
    assert await service.current_policy_signature(db) != before


async def test_policy_change_during_calculation_keeps_pending_generation(db, monkeypatch):
    profile, _, _ = await _file(db)
    await service.mark_dirty(db, profile.id, reason="source_saved")
    monkeypatch.setattr(service, "_read_inputs", AsyncMock(return_value=_result(state="opportunity")))
    monkeypatch.setattr(service, "current_policy_signature", AsyncMock(side_effect=["a" * 64, "b" * 64]))
    assert await service.evaluate_profile(db, profile.id) == "superseded"
    row = await db.get(FundingOpportunityState, profile.id)
    assert row.state == "pending" and row.completed_generation == 0 and row.revision == 0
    assert row.policy_signature is None


@pytest.mark.parametrize("latest", ["absent", "stale"])
async def test_unavailable_current_readiness_cannot_supply_old_verified_margins(db, monkeypatch, latest):
    from app.models.capital_readiness import ApplicationCapitalReadinessSnapshot
    from app.services import (
        application_programs,
        capital_readiness,
        financial_cockpit,
        funding_opportunity_rules,
    )

    profile, _, _ = await _file(db)
    stale = ApplicationCapitalReadinessSnapshot(formula_version=capital_readiness.FORMULA_VERSION,
        source_manifest=[{"kind": "financial_calculation_authority", "signature": "0" * 64,
                          "policy_version": "old", "underwriting_assumption_stamp": "old"}])
    monkeypatch.setattr(capital_readiness, "latest_snapshot", AsyncMock(return_value=stale if latest == "stale" else None))
    monkeypatch.setattr(financial_cockpit, "load_cockpit", AsyncMock(return_value={}))
    candidates = AsyncMock(return_value=[])
    monkeypatch.setattr(application_programs, "published_candidates", candidates)
    monkeypatch.setattr(funding_opportunity_rules, "evaluate", lambda *_args: _result())
    await service._read_inputs(db, profile, None)
    kwargs = candidates.await_args.kwargs
    assert kwargs["readiness_metric_overrides"] == {"gross_margin_pct": None, "net_margin_pct": None}
    assert all(value["verification_status"] == "unknown" for value in kwargs["readiness_metric_sources"].values())


def test_scheduler_integrates_bounded_drain_and_recovery():
    from pathlib import Path

    source = (Path(__file__).parents[1] / "services" / "scheduler.py").read_text(encoding="utf-8")
    for name in ("funding_opportunity_drain", "funding_opportunity_recovery", "funding_opportunity_first_reading", "funding_opportunity_catchup"):
        assert source.count(f'id="{name}"') == 1
