"""The day a balance was stated, the weekly reading, and the desk's list.

Three things are pinned here, against the real ORM on an on-disk SQLite copy
of the schema (app/tests/_sqlite_schema.py):

* a debt row stamps the day its balance was written, for every writer at
  once, and only when the balance really changed;
* the weekly run (services/debt_outlook.py) carries each file's debts
  forward, keeps one reading per file, remembers since when a file has stood
  out, and writes nothing else;
* the desk's list shows the files that stand out, closed ones included,
  archived ones not.

Every name here is made up.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from app.dealer_os.models import DealerDebt
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketActivityLog
from app.models.debt_paydown_snapshot import DebtPaydownSnapshot
from app.models.file_event import FileEvent
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.services import debt_outlook, debt_paydown
from app.services import financial_cockpit as cockpit
from app.services import financial_plan as plans
from app.services.local_time import firm_today
from app.tests._sqlite_schema import sqlite_session, sqlite_template

TODAY = date(2026, 12, 1)
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "debt_outlook")


@pytest.fixture
async def db(template_database, tmp_path):
    async with sqlite_session(template_database, tmp_path) as session:
        yield session


async def _file(db, name="Sample Fabrication LLC", *, archived=False, underwriting="in_underwriting"):
    room = Bucket(name=f"{name} room", archived_at=datetime(2026, 11, 1, tzinfo=UTC) if archived else None)
    db.add(room)
    await db.flush()
    intake = PublicUnderwritingIntake(
        bucket_id=room.id,
        token_hash=uuid.uuid4().hex,
        full_name="Jordan Sample",
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        business_name=name,
        variant="mca_refinance_v1",
        status="reviewing",
        outcome_status="submitted",
        intake_state={},
    )
    db.add(intake)
    await db.flush()
    profile = ApplicationProfile(intake_id=intake.id, primary_bucket_id=room.id, underwriting_status=underwriting)
    db.add(profile)
    await db.flush()
    return intake, profile


async def _debt(db, profile, *, lender="Sample Funding", stated=date(2026, 9, 1), **fields):
    values = {
        "category": "mca",
        "balance": 60_000,
        "original_amount": 100_000,
        "factor_rate": 1.4,
        "payment_amount": 500,
        "payment_frequency": "daily",
        "monthly_payment": 10_500,
        "origin": "admin",
        "status": "active",
        **fields,
    }
    row = DealerDebt(profile_id=profile.id, lender=lender, balance_as_of=stated, **values)
    db.add(row)
    await db.flush()
    return row


# ── the day a balance was stated ────────────────────────────────────────────


async def test_a_new_row_with_a_balance_is_stamped_with_the_day_it_was_written(db):
    _intake, profile = await _file(db)
    row = DealerDebt(profile_id=profile.id, lender="Sample Funding", balance=42_000)
    db.add(row)
    await db.flush()
    assert row.balance_as_of == firm_today()


async def test_a_row_with_no_balance_carries_no_day(db):
    _intake, profile = await _file(db)
    row = DealerDebt(profile_id=profile.id, lender="Sample Funding", monthly_payment=900)
    db.add(row)
    await db.flush()
    assert row.balance_as_of is None


async def test_a_writer_that_knows_the_day_is_believed(db):
    _intake, profile = await _file(db)
    row = DealerDebt(profile_id=profile.id, lender="Sample Funding", balance=42_000, balance_as_of=date(2026, 8, 31))
    db.add(row)
    await db.flush()
    assert row.balance_as_of == date(2026, 8, 31)
    row.balance, row.balance_as_of = 39_000, date(2026, 9, 30)
    await db.flush()
    assert row.balance_as_of == date(2026, 9, 30)


async def test_saving_a_row_without_changing_its_balance_leaves_the_day_alone(db):
    _intake, profile = await _file(db)
    row = await _debt(db, profile, stated=date(2026, 9, 1))
    row.lender = "Sample Funding LLC"
    row.notes = "Renamed by the desk"
    await db.flush()
    assert row.balance_as_of == date(2026, 9, 1)
    row.balance = 60_000  # the same figure written again, as a schedule resave does
    row.monthly_payment = 10_400
    await db.flush()
    assert row.balance_as_of == date(2026, 9, 1)


async def test_the_same_figure_written_as_another_number_type_is_not_a_new_balance(db):
    from decimal import Decimal

    _intake, profile = await _file(db)
    row = await _debt(db, profile, stated=date(2026, 9, 1), balance=Decimal("60000.10"))
    row.balance = 60000.1  # the desk's row editor writes floats
    await db.flush()
    assert row.balance_as_of == date(2026, 9, 1)


async def test_a_new_balance_moves_the_day_to_today(db):
    _intake, profile = await _file(db)
    row = await _debt(db, profile, stated=date(2026, 9, 1))
    row.balance = 48_250
    await db.flush()
    assert row.balance_as_of == firm_today()


async def test_clearing_the_balance_clears_its_day(db):
    _intake, profile = await _file(db)
    row = await _debt(db, profile, stated=date(2026, 9, 1))
    row.balance = None
    await db.flush()
    assert row.balance_as_of is None


# ── the weekly run ──────────────────────────────────────────────────────────


async def test_the_run_keeps_one_reading_per_file(db):
    _intake, profile = await _file(db)
    await _debt(db, profile)
    await _debt(db, profile, lender="Example Bank", category="term_loan", balance=120_000, original_amount=200_000,
                factor_rate=None, rate=9, payment_amount=None, payment_frequency=None, monthly_payment=4_151.67,
                stated=date(2026, 6, 1))
    report = await debt_outlook.sweep(db, today=TODAY, now=NOW)
    assert report == {"files": 1, "ready": 1, "soon": 0, "newly_ready": 1, "removed": 0}
    reading = (await db.execute(select(DebtPaydownSnapshot))).scalar_one()
    expected = debt_paydown.outlook((await debt_outlook.debts_by_profile(db))[profile.id], today=TODAY)
    assert reading.profile_id == profile.id and reading.status == debt_paydown.READY
    assert reading.ready_since == TODAY and reading.computed_on == TODAY
    assert float(reading.stated_total) == 180_000 and float(reading.estimated_total) == expected["estimated_total"]
    assert reading.as_of_earliest == date(2026, 6, 1)
    assert reading.debts == 2 and reading.tracked == 2
    assert reading.headline == expected["headline"] and reading.signals == expected["signals"]


async def test_a_file_stays_ready_since_the_day_it_first_stood_out(db):
    _intake, profile = await _file(db)
    row = await _debt(db, profile)
    await debt_outlook.sweep(db, today=TODAY, now=NOW)
    later = TODAY + timedelta(days=7)
    report = await debt_outlook.sweep(db, today=later, now=NOW + timedelta(days=7))
    reading = (await db.execute(select(DebtPaydownSnapshot))).scalar_one()
    assert report["newly_ready"] == 0
    assert reading.ready_since == TODAY and reading.computed_on == later
    # A new, fuller balance (the advance was renewed): it no longer stands out.
    row.balance, row.balance_as_of, row.original_amount = 139_000, later, 100_000
    await db.flush()
    await debt_outlook.sweep(db, today=later, now=NOW + timedelta(days=7))
    await db.refresh(reading)
    assert reading.status == debt_paydown.WATCH and reading.ready_since is None


async def test_only_rows_a_person_entered_or_confirmed_are_carried_forward(db):
    _intake, profile = await _file(db)
    await _debt(db, profile, lender="Drafted Lender", origin="ai_draft")
    await _debt(db, profile, lender="Removed Lender", status="dismissed")
    kept = await _debt(db, profile, lender="Sample Funding")
    await _debt(db, profile, lender="Sample Funding copy", duplicate_of_id=kept.id)
    rows = (await debt_outlook.debts_by_profile(db))[profile.id]
    assert [row["lender"] for row in rows] == ["Sample Funding"]


async def test_a_file_whose_debts_are_gone_loses_its_reading(db):
    _intake, profile = await _file(db)
    row = await _debt(db, profile)
    await debt_outlook.sweep(db, today=TODAY, now=NOW)
    row.status = "dismissed"
    await db.flush()
    report = await debt_outlook.sweep(db, today=TODAY, now=NOW)
    assert report["removed"] == 1
    assert (await db.execute(select(DebtPaydownSnapshot))).first() is None


async def test_the_run_writes_nothing_but_its_own_readings(db):
    intake, profile = await _file(db)
    row = await _debt(db, profile)
    await db.commit()
    before = (intake.updated_at, profile.updated_at, row.updated_at, row.balance, row.balance_as_of)
    await debt_outlook.sweep(db, today=TODAY, now=NOW)
    await db.commit()
    for item in (intake, profile, row):
        await db.refresh(item)
    assert (intake.updated_at, profile.updated_at, row.updated_at, row.balance, row.balance_as_of) == before
    assert (await db.execute(select(FileEvent))).first() is None
    assert (await db.execute(select(BucketActivityLog))).first() is None


async def test_a_run_is_due_once_a_week(db):
    _intake, profile = await _file(db)
    await _debt(db, profile)
    assert await debt_outlook.is_due(db, now=NOW) is True
    await debt_outlook.sweep(db, today=TODAY, now=NOW)
    assert await debt_outlook.is_due(db, now=NOW + timedelta(days=6, hours=23)) is False
    assert await debt_outlook.is_due(db, now=NOW + timedelta(days=7)) is True


# ── the desk's list ─────────────────────────────────────────────────────────


async def test_the_list_shows_the_files_that_stand_out(db):
    ready_intake, ready = await _file(db, "Sample Fabrication LLC")
    await _debt(db, ready)
    _quiet_intake, quiet = await _file(db, "Example Freight LLC")
    await _debt(db, quiet, balance=139_000, stated=TODAY)
    await debt_outlook.sweep(db, today=TODAY, now=NOW)
    listed = await debt_outlook.watch_list(db)
    assert listed["ready"] == 1 and listed["soon"] == 0
    assert [item["business_name"] for item in listed["files"]] == ["Sample Fabrication LLC"]
    item = listed["files"][0]
    assert item["intake_id"] == ready_intake.id and item["profile_id"] == ready.id
    assert item["status"] == debt_paydown.READY and item["ready_since"] == TODAY
    assert item["stated_total"] == 60_000 and item["paid_since"] > 0
    assert item["workspace_state"] == "active"
    assert listed["thresholds"] == {"advance_paid_pct": 50.0, "balance_down_pct": 20.0, "payoff_soon_days": 60}
    everything = await debt_outlook.watch_list(db, statuses=(debt_paydown.READY, debt_paydown.SOON, debt_paydown.WATCH, debt_paydown.UNKNOWN))
    assert {entry["business_name"] for entry in everything["files"]} == {"Sample Fabrication LLC", "Example Freight LLC"}


async def test_the_list_words_its_headline_when_it_is_read(db):
    _intake, profile = await _file(db)
    await _debt(db, profile)
    await debt_outlook.sweep(db, today=TODAY, now=NOW)
    reading = (await db.execute(select(DebtPaydownSnapshot))).scalar_one()
    reading.headline = "An older wording; kept in the row until the next weekly run."
    await db.flush()
    listed = await debt_outlook.watch_list(db)
    expected = debt_paydown.outlook((await debt_outlook.debts_by_profile(db))[profile.id], today=TODAY)["headline"]
    assert listed["files"][0]["headline"] == expected


async def test_a_closed_file_is_listed_and_an_archived_one_is_not(db):
    _lost_intake, lost = await _file(db, "Example Bakery LLC", underwriting="closed_lost")
    await _debt(db, lost)
    _gone_intake, gone = await _file(db, "Sample Motors LLC", archived=True)
    await _debt(db, gone)
    await debt_outlook.sweep(db, today=TODAY, now=NOW)
    listed = await debt_outlook.watch_list(db)
    assert [item["business_name"] for item in listed["files"]] == ["Example Bakery LLC"]
    assert listed["files"][0]["workspace_state"] == "closed"


async def test_the_longest_standing_file_comes_first(db):
    _first_intake, first = await _file(db, "Sample Fabrication LLC")
    await _debt(db, first)
    await debt_outlook.sweep(db, today=TODAY, now=NOW)
    _second_intake, second = await _file(db, "Example Freight LLC")
    await _debt(db, second)
    await debt_outlook.sweep(db, today=TODAY + timedelta(days=7), now=NOW + timedelta(days=7))
    listed = await debt_outlook.watch_list(db)
    assert [item["business_name"] for item in listed["files"]] == ["Sample Fabrication LLC", "Example Freight LLC"]


# ── what the Financials tab reads ───────────────────────────────────────────


def _row(**changes):
    row = {
        "id": "11111111-1111-1111-1111-111111111111",
        "lender": "Sample Funding",
        "category": "mca",
        "balance": 60_000,
        "balance_as_of": date(2026, 9, 1),
        "original_amount": 100_000,
        "factor_rate": 1.4,
        "payment_amount": 500,
        "payment_frequency": "daily",
        "monthly_payment": 10_500,
        "origin": "admin",
        "count_in_dscr": True,
    }
    row.update(changes)
    return row


def test_each_cockpit_row_carries_its_balance_forward_and_keeps_the_stated_one():
    row = cockpit.debt_rows([_row()], today=TODAY)[0]
    assert row["balance"] == 60_000 and row["balance_as_of"] == "2026-09-01"
    assert row["today"]["status"] == debt_paydown.ESTIMATED
    assert row["today"]["balance"] == debt_paydown.project(_row(), today=TODAY)["balance"]
    assert row["today"]["on"] == "2026-12-01"


def test_a_delinquent_row_is_not_carried_forward_on_the_cockpit():
    row = cockpit.debt_rows([_row(payment_status="delinquent")], today=TODAY)[0]
    assert row["today"]["status"] == debt_paydown.DELINQUENT and row["today"]["balance"] is None


def test_the_coverage_plans_obligations_carry_the_same_reading():
    rows = cockpit.debt_rows([_row()], today=TODAY)
    listed = plans.obligations({"rows": rows, "service": {"source": "debt_schedule_rows"}}, {"payees": []})
    assert listed[0]["today"] is rows[0]["today"]
    assert listed[0]["balance_as_of"] == "2026-09-01"
    # The payoff the plan sizes the loan on is still the stated figure.
    assert listed[0]["payoff"] == 60_000 and listed[0]["balance"] == 60_000


def test_the_file_reading_leaves_out_an_ai_draft_until_the_schedule_is_saved():
    rows = cockpit.debt_rows([_row(), _row(id="22222222-2222-2222-2222-222222222222", lender="Drafted Lender", origin="ai_draft")], today=TODAY)
    reading = cockpit.debt_outlook_block(rows, {"schedule_authoritative": False}, today=TODAY)
    assert reading["debts"] == 1 and reading["status"] == debt_paydown.READY and "rows" not in reading
    saved = cockpit.debt_outlook_block(rows, {"schedule_authoritative": True}, today=TODAY)
    assert saved["debts"] == 2


def test_a_saved_schedule_takes_each_balances_day_from_the_stored_row():
    stored = {"balance": 60_000, "balance_as_of": date(2026, 9, 1)}
    saved_at = "2026-11-21T03:30:00+00:00"  # the evening of Nov 20 in New York
    assert cockpit.stated_on({"balance": "60000"}, stored, saved_at) == date(2026, 9, 1)
    # The saved version states a different balance: it is from the day it was saved.
    assert cockpit.stated_on({"balance": "52000"}, stored, saved_at) == date(2026, 11, 20)
    assert cockpit.stated_on({"balance": "52000"}, None, saved_at) == date(2026, 11, 20)
    assert cockpit.stated_on({"balance": "52000", "balance_as_of": "2026-10-31"}, stored, saved_at) == "2026-10-31"
    assert cockpit.stated_on({"balance": "52000"}, None, None) is None


# ── the desk's endpoints ────────────────────────────────────────────────────


async def test_the_list_and_the_refresh_are_desk_only(db):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.enums import Role
    from app.routers import operator_files

    _intake, profile = await _file(db)
    await _debt(db, profile)
    for role in (Role.BROKER, Role.CLIENT):
        outsider = SimpleNamespace(role=role)
        with pytest.raises(HTTPException) as refused:
            await operator_files.get_debt_paydowns(outsider, db, include="standing_out")
        assert refused.value.status_code == 403
        with pytest.raises(HTTPException) as refused:
            await operator_files.refresh_debt_paydowns(outsider, db)
        assert refused.value.status_code == 403
    desk = SimpleNamespace(role=Role.LOAN_EXEC)
    assert (await operator_files.get_debt_paydowns(desk, db, include="standing_out"))["files"] == []
    refreshed = await operator_files.refresh_debt_paydowns(desk, db)
    assert refreshed["report"]["files"] == 1
    listed = await operator_files.get_debt_paydowns(desk, db, include="all")
    assert [item["profile_id"] for item in listed["files"]] == [profile.id]


async def test_the_knock_after_start_only_takes_the_first_reading(db, monkeypatch):
    from contextlib import asynccontextmanager

    import app.db

    @asynccontextmanager
    async def session():
        yield db

    monkeypatch.setattr(app.db, "SessionLocal", session)
    _intake, profile = await _file(db)
    await _debt(db, profile)
    first = await debt_outlook.run_scheduled_sweep(first_only=True)
    assert first is not None and first["files"] == 1
    # A reading exists now: a restart later in the day does nothing, and neither does the nightly knock within the week.
    assert await debt_outlook.run_scheduled_sweep(first_only=True) is None
    assert await debt_outlook.run_scheduled_sweep() is None
    assert (await debt_outlook.run_scheduled_sweep(force=True))["files"] == 1


async def test_readings_made_under_older_rules_are_taken_again_after_start(db, monkeypatch):
    from contextlib import asynccontextmanager

    import app.db

    @asynccontextmanager
    async def session():
        yield db

    monkeypatch.setattr(app.db, "SessionLocal", session)
    _intake, profile = await _file(db)
    await _debt(db, profile)
    await debt_outlook.sweep(db, today=TODAY, now=NOW)
    reading = (await db.execute(select(DebtPaydownSnapshot))).scalar_one()
    assert reading.rules_version == debt_paydown.RULES_VERSION
    assert await debt_outlook.has_current_reading(db) is True
    # A release changed a threshold or a wording: the reading on file is from the rules before it.
    reading.rules_version = debt_paydown.RULES_VERSION - 1
    reading.signals = [{"key": "advance_halfway", "label": "An older wording"}]
    await db.flush()
    assert await debt_outlook.has_current_reading(db) is False
    again = await debt_outlook.run_scheduled_sweep(first_only=True)
    assert again is not None and again["files"] == 1
    await db.refresh(reading)
    assert reading.rules_version == debt_paydown.RULES_VERSION
    assert reading.signals[0]["label"] != "An older wording"
    assert reading.ready_since == TODAY  # it has stood out since the first reading, not since the release
    assert await debt_outlook.run_scheduled_sweep(first_only=True) is None


def test_the_nightly_job_is_registered_once_and_in_the_small_hours():
    import inspect

    from app.services import scheduler

    source = inspect.getsource(scheduler.start_scheduler)
    assert source.count('id="debt_paydown_sweep"') == 1
    block = source[source.index("_wrap(job_debt_paydown_sweep)") : source.index('id="debt_paydown_sweep"')]
    assert '"cron"' in block and "hour=8" in block  # 08:40 UTC, about 3:40 AM Eastern
    # And once shortly after start, for the very first reading only.
    assert source.count('id="debt_paydown_first_reading"') == 1
