"""The day a balance is from, when someone knows better than the day it was saved.

Pins ``services/debt_balance_dates.py``: how a date printed on an uploaded
schedule is read and when it is believed, how a row is matched to the line
that states its balance, what the desk may and may not set, where a day is
said to have come from, and that a schedule being saved dates the desk's
fresh balances from the upload that states them. The ORM cases run against an
on-disk SQLite copy of the schema. Every name here is made up.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.dealer_os.models import DealerDebt
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.debt_paydown_snapshot import DebtPaydownSnapshot
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.services import debt_balance_dates as dates
from app.services import debt_outlook, debt_paydown
from app.services import financial_workspace as workspace
from app.services.local_time import firm_today
from app.tests._sqlite_schema import sqlite_session, sqlite_template

TODAY = date(2026, 12, 1)


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "debt_balance_dates")


@pytest.fixture
async def db(template_database, tmp_path):
    async with sqlite_session(template_database, tmp_path) as session:
        yield session


async def _profile(db) -> ApplicationProfile:
    room = Bucket(name="Sample Fabrication LLC room")
    db.add(room)
    await db.flush()
    intake = PublicUnderwritingIntake(
        bucket_id=room.id, token_hash=uuid.uuid4().hex, full_name="Jordan Sample", email=f"{uuid.uuid4().hex[:8]}@example.com",
        business_name="Sample Fabrication LLC", variant="mca_refinance_v1", status="reviewing", outcome_status="submitted", intake_state={},
    )
    db.add(intake)
    await db.flush()
    profile = ApplicationProfile(intake_id=intake.id, primary_bucket_id=room.id, underwriting_status="in_underwriting")
    db.add(profile)
    await db.flush()
    return profile


async def _debt(db, profile, *, lender="Sample Funding", stated=date(2026, 11, 20), **fields) -> DealerDebt:
    values = {"category": "mca", "balance": 60_000, "original_amount": 100_000, "factor_rate": 1.4, "payment_amount": 500,
              "payment_frequency": "daily", "monthly_payment": 10_500, "origin": "admin", "status": "active", **fields}
    row = DealerDebt(profile_id=profile.id, lender=lender, balance_as_of=stated, **values)
    db.add(row)
    await db.flush()
    return row


DESK = SimpleNamespace(id=uuid.uuid4(), name="Avery Example", email="avery@example.com")


def _source(**changes):
    return {"file_id": "file-1", "file_name": "Debt schedule.pdf", "schedule_date": "As of October 31, 2026", "uploaded_at": "2026-11-03T15:00:00+00:00", **changes}


def _line(**changes):
    return {"lender": "Sample Funding", "balance": 60_000.0, "file_id": "file-1", "file_name": "Debt schedule.pdf", "key": "sample-funding", **changes}


# ── reading a date ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-10-31", [date(2026, 10, 31)]),
        ("10/31/2026", [date(2026, 10, 31)]),
        ("10/31/26", [date(2026, 10, 31)]),
        ("10-31-2026", [date(2026, 10, 31)]),
        ("As of October 31, 2026", [date(2026, 10, 31)]),
        ("Oct. 31st, 2026", [date(2026, 10, 31)]),
        ("31 Oct 2026", [date(2026, 10, 31)]),
        ("Sept 30, 2026", [date(2026, 9, 30)]),
        ("October 2026", [date(2026, 10, 31)]),
        ("February 2028", [date(2028, 2, 29)]),
        ("01/01/2026 - 10/31/2026", [date(2026, 1, 1), date(2026, 10, 31)]),
        ("Schedule 12, 2026 for the lender", []),
        ("13/45/2026", []),
        ("not dated", []),
        ("", []),
        (None, []),
    ],
)
def test_dates_are_read_the_ways_a_schedule_prints_them(text, expected):
    assert dates.parse_days(text) == expected


def test_a_printed_date_is_believed_when_it_sits_where_a_real_one_would():
    assert dates.document_day(_source(), today=TODAY) == (date(2026, 10, 31), "printed")
    # A range gives its last day.
    assert dates.document_day(_source(schedule_date="Jan 1, 2026 to Oct 31, 2026"), today=TODAY) == (date(2026, 10, 31), "printed")


@pytest.mark.parametrize("printed", ["December 15, 2026", "October 31, 2024", "undated", None])
def test_otherwise_the_figures_are_from_the_day_the_schedule_was_uploaded(printed):
    # After the upload, more than a year before it, or not a date at all.
    assert dates.document_day(_source(schedule_date=printed), today=TODAY) == (date(2026, 11, 3), "uploaded")


def test_the_upload_day_is_the_firms_calendar_day_and_never_later_than_today():
    late_evening = _source(schedule_date=None, uploaded_at="2026-11-04T03:30:00+00:00")  # Nov 3 in New York
    assert dates.document_day(late_evening, today=TODAY) == (date(2026, 11, 3), "uploaded")
    assert dates.document_day(_source(schedule_date=None, uploaded_at="2026-12-09T15:00:00+00:00"), today=TODAY) == (TODAY, "uploaded")
    assert dates.document_day({"schedule_date": None, "uploaded_at": None}, today=TODAY) == (None, None)


# ── matching a row to the line that states its balance ──────────────────────


def test_a_row_is_dated_from_the_schedule_that_states_its_balance():
    row = SimpleNamespace(id="r1", lender="Sample Funding LLC", balance=60_000, originated_on=date(2026, 3, 2))
    found = dates.from_documents([row], [_line()], [_source()], today=TODAY)
    assert found == {"r1": {"day": date(2026, 10, 31), "basis": "printed", "file_id": "file-1", "file_name": "Debt schedule.pdf"}}


def test_a_figure_the_desk_changed_or_another_lenders_line_is_not_the_documents():
    changed = SimpleNamespace(id="r1", lender="Sample Funding", balance=58_250, originated_on=None)
    other = SimpleNamespace(id="r2", lender="Example Bank", balance=60_000, originated_on=None)
    assert dates.from_documents([changed, other], [_line()], [_source()], today=TODAY) == {}


def test_a_loan_that_started_after_the_documents_day_is_not_dated_from_it():
    row = SimpleNamespace(id="r1", lender="Sample Funding", balance=60_000, originated_on=date(2026, 11, 10))
    assert dates.from_documents([row], [_line()], [_source()], today=TODAY) == {}


# ── the day on the row ──────────────────────────────────────────────────────


async def test_a_day_given_on_purpose_survives_a_new_balance_in_the_same_save(db):
    profile = await _profile(db)
    row = await _debt(db, profile, stated=date(2026, 10, 31))
    # A new figure, dated the same day as the old one: without the mark the row would stamp today.
    row.balance = 52_000
    dates.mark(row, date(2026, 10, 31), source=dates.SOURCE_DOCUMENT, basis="printed", file_name="Debt schedule.pdf")
    await db.flush()
    assert row.balance_as_of == date(2026, 10, 31)
    assert dates.provenance(row)["source"] == dates.SOURCE_DOCUMENT
    # The next balance, with no day given, is from the day it is written, and the old note no longer speaks for it.
    row.balance = 47_500
    await db.flush()
    assert row.balance_as_of == firm_today()
    assert dates.provenance(row)["source"] == (dates.SOURCE_DOCUMENT if firm_today() == date(2026, 10, 31) else dates.SOURCE_SAVED)


async def test_the_desk_sets_the_day_for_one_loan_or_all_of_them(db):
    profile = await _profile(db)
    first = await _debt(db, profile, lender="Sample Funding")
    second = await _debt(db, profile, lender="Example Capital", balance=90_000)
    changed = await dates.apply(db, profile, DESK, [(first.id, date(2026, 10, 31)), (second.id, date(2026, 10, 31))], today=TODAY)
    assert {row.id for row in changed} == {first.id, second.id}
    assert first.balance_as_of == second.balance_as_of == date(2026, 10, 31)
    assert float(first.balance) == 60_000 and float(second.balance) == 90_000  # only the day moves
    said = dates.provenance(first)
    assert said["source"] == dates.SOURCE_DESK and said["by_name"] == "Avery Example"
    # The same day again changes nothing.
    assert await dates.apply(db, profile, DESK, [(first.id, date(2026, 10, 31))], today=TODAY) == []


@pytest.mark.parametrize(
    ("day", "words"),
    [
        (date(2026, 12, 9), "a day that has not come yet"),
        (date(2014, 10, 31), "more than ten years back"),
        (date(2026, 2, 1), "before the loan started (Mar 2, 2026)"),
    ],
)
async def test_a_day_that_cannot_be_right_is_refused_in_words(db, day, words):
    profile = await _profile(db)
    row = await _debt(db, profile, originated_on=date(2026, 3, 2))
    with pytest.raises(HTTPException) as refused:
        await dates.apply(db, profile, DESK, [(row.id, day)], today=TODAY)
    assert refused.value.status_code == 422 and words in refused.value.detail
    assert row.balance_as_of == date(2026, 11, 20)


async def test_a_start_date_that_has_not_come_yet_does_not_hold_the_balance_to_it(db):
    # A slip on the schedule: the loan cannot have started tomorrow, so the balance is not bound by it.
    profile = await _profile(db)
    row = await _debt(db, profile, originated_on=date(2026, 12, 2))
    changed = await dates.apply(db, profile, DESK, [(row.id, date(2026, 10, 31))], today=TODAY)
    assert changed == [row] and row.balance_as_of == date(2026, 10, 31)
    slip = SimpleNamespace(id="r1", lender="Sample Funding", balance=60_000, originated_on=date(2026, 12, 2))
    assert dates.from_documents([slip], [_line()], [_source()], today=TODAY)["r1"]["day"] == date(2026, 10, 31)


async def test_one_wrong_day_leaves_every_loan_as_it_was(db):
    profile = await _profile(db)
    good = await _debt(db, profile, lender="Sample Funding")
    bad = await _debt(db, profile, lender="Example Capital", originated_on=date(2026, 11, 1))
    with pytest.raises(HTTPException) as refused:
        await dates.apply(db, profile, DESK, [(good.id, date(2026, 10, 31)), (bad.id, date(2026, 10, 31))], today=TODAY)
    assert "Example Capital" in refused.value.detail and "Sample Funding" not in refused.value.detail
    assert good.balance_as_of == bad.balance_as_of == date(2026, 11, 20)


async def test_only_this_files_live_balances_can_be_dated(db):
    profile = await _profile(db)
    other = await _profile(db)
    theirs = await _debt(db, other)
    removed = await _debt(db, profile, lender="Removed Lender", status="dismissed")
    blank = await _debt(db, profile, lender="No Balance Lender", balance=None, stated=None)
    for row in (theirs, removed, blank):
        with pytest.raises(HTTPException) as refused:
            await dates.apply(db, profile, DESK, [(row.id, date(2026, 10, 31))], today=TODAY)
        assert refused.value.status_code == 404


# ── what the desk is shown ──────────────────────────────────────────────────


async def test_the_desk_sees_each_day_where_it_came_from_and_what_an_upload_suggests(db):
    profile = await _profile(db)
    saved = await _debt(db, profile, lender="Sample Funding")
    typed = await _debt(db, profile, lender="Example Capital", balance=90_000)
    await dates.apply(db, profile, DESK, [(typed.id, date(2026, 10, 15))], today=TODAY)
    lines = [_line(), _line(lender="Example Capital", balance=90_000.0, key="example-capital")]
    with patch.object(dates, "_document_lines", AsyncMock(return_value=(lines, [_source()]))):
        shown = await dates.read(db, profile, today=TODAY)
    assert shown["today"] == TODAY
    by_lender = {row["lender"]: row for row in shown["rows"]}
    # Saved on Nov 20, though the upload states the same figure as of Oct 31: suggested, not applied.
    assert by_lender["Sample Funding"]["balance_as_of"] == date(2026, 11, 20)
    assert by_lender["Sample Funding"]["source"]["source"] == dates.SOURCE_SAVED
    assert by_lender["Sample Funding"]["suggestion"] == {"day": date(2026, 10, 31), "basis": "printed", "file_name": "Debt schedule.pdf"}
    # The desk already chose a day for this one, so nothing is suggested over it.
    assert by_lender["Example Capital"]["source"]["source"] == dates.SOURCE_DESK
    assert by_lender["Example Capital"]["suggestion"] is None
    assert saved.balance_as_of == date(2026, 11, 20)


async def test_a_row_already_on_the_documents_day_has_nothing_to_suggest(db):
    profile = await _profile(db)
    await _debt(db, profile, stated=date(2026, 10, 31))
    with patch.object(dates, "_document_lines", AsyncMock(return_value=([_line()], [_source()]))):
        shown = await dates.read(db, profile, today=TODAY)
    assert shown["rows"][0]["suggestion"] is None


# ── a schedule being saved ──────────────────────────────────────────────────


def _body(row_id, *, balance="60000", origin="admin"):
    return {"debts": [{"id": str(row_id), "lender": "Sample Funding", "debt_type": "mca", "original_amount": "100000", "balance": balance,
                       "rate": "0", "monthly_payment": "10500", "payment_status": "current", "mca_modified": "no", "origin": origin, "status": "active"}]}


async def _save(db, profile, body):
    family = SimpleNamespace(kind="debt_schedule", identity={})
    with patch("app.services.financial_debt_actions.sync_debt_evidence_links", AsyncMock()):
        await workspace._project(db, profile, family, body, {}, actor=DESK, submit=False, pdf_file_id=uuid.uuid4())


async def test_saving_a_schedule_dates_a_desk_balance_from_the_upload_that_states_it(db):
    profile = await _profile(db)
    row_id = uuid.uuid4()
    with patch.object(dates, "_document_lines", AsyncMock(return_value=([_line()], [_source()]))):
        await _save(db, profile, _body(row_id))
    row = (await db.execute(select(DealerDebt).where(DealerDebt.id == row_id))).scalar_one()
    assert row.balance_as_of == date(2026, 10, 31)
    said = dates.provenance(row)
    assert (said["source"], said["basis"], said["file_name"]) == (dates.SOURCE_DOCUMENT, "printed", "Debt schedule.pdf")


async def test_a_figure_the_upload_does_not_state_is_from_the_day_it_was_saved(db):
    profile = await _profile(db)
    row_id = uuid.uuid4()
    with patch.object(dates, "_document_lines", AsyncMock(return_value=([_line()], [_source()]))):
        await _save(db, profile, _body(row_id, balance="57250"))
    row = (await db.execute(select(DealerDebt).where(DealerDebt.id == row_id))).scalar_one()
    assert row.balance_as_of == firm_today() and dates.provenance(row)["source"] == dates.SOURCE_SAVED


async def test_a_clients_own_figure_is_never_dated_from_an_upload(db):
    profile = await _profile(db)
    row_id = uuid.uuid4()
    lookup = AsyncMock(return_value=([_line()], [_source()]))
    with patch.object(dates, "_document_lines", lookup):
        await _save(db, profile, _body(row_id, origin="client_form"))
    row = (await db.execute(select(DealerDebt).where(DealerDebt.id == row_id))).scalar_one()
    assert row.origin == "client_form" and row.balance_as_of == firm_today()
    lookup.assert_not_awaited()


async def test_resaving_the_same_balance_leaves_the_desks_day_alone(db):
    profile = await _profile(db)
    row = await _debt(db, profile)
    await dates.apply(db, profile, DESK, [(row.id, date(2026, 10, 15))], today=TODAY)
    lookup = AsyncMock(return_value=([_line()], [_source()]))
    with patch.object(dates, "_document_lines", lookup):
        await _save(db, profile, _body(row.id))
    assert row.balance_as_of == date(2026, 10, 15) and dates.provenance(row)["source"] == dates.SOURCE_DESK
    lookup.assert_not_awaited()  # nothing was restated, so no document is read


async def test_a_fault_reading_the_uploads_never_stops_a_schedule_being_saved(db):
    profile = await _profile(db)
    row_id = uuid.uuid4()
    with patch.object(dates, "_document_lines", AsyncMock(side_effect=RuntimeError("the reading is unavailable"))):
        await _save(db, profile, _body(row_id))
    row = (await db.execute(select(DealerDebt).where(DealerDebt.id == row_id))).scalar_one()
    assert float(row.balance) == 60_000 and row.balance_as_of == firm_today()


# ── the desk's list follows a corrected day ─────────────────────────────────


async def test_one_files_reading_is_taken_again_after_a_correction(db):
    profile = await _profile(db)
    # Stated today at 100,000 of a 140,000 payback: under a third repaid, nothing stands out.
    row = await _debt(db, profile, balance=100_000, stated=TODAY)
    now = datetime(2026, 12, 1, 14, 0, tzinfo=UTC)
    assert await debt_outlook.refresh_profile(db, profile.id, today=TODAY, now=now) == debt_paydown.WATCH
    # The balance was really from September: three months of payments have come off since.
    await dates.apply(db, profile, DESK, [(row.id, date(2026, 9, 1))], today=TODAY)
    assert await debt_outlook.refresh_profile(db, profile.id, today=TODAY, now=now) == debt_paydown.READY
    reading = (await db.execute(select(DebtPaydownSnapshot))).scalar_one()
    assert reading.status == debt_paydown.READY and reading.ready_since == TODAY
    assert reading.as_of_earliest == date(2026, 9, 1) and reading.rules_version == debt_paydown.RULES_VERSION
    # A file with no debt left that counts loses its reading.
    row.status = "dismissed"
    await db.flush()
    assert await debt_outlook.refresh_profile(db, profile.id, today=TODAY, now=now) is None
    assert (await db.execute(select(DebtPaydownSnapshot))).first() is None


# ── the two routes ──────────────────────────────────────────────────────────


async def test_the_routes_are_desk_only_and_return_what_the_drawer_and_the_tab_read(db):
    import typing

    from app.enums import Role
    from app.routers import application_profiles as routes
    from app.schemas.financial_cockpit import DebtBalanceDatesWrite, FinancialCockpitRead

    # Every name in the two signatures resolves: a route whose annotation names something
    # the module never imported only fails where the framework reads it.
    for handler in (routes.read_debt_balance_dates, routes.set_debt_balance_dates):
        assert "return" in typing.get_type_hints(handler)

    profile = await _profile(db)
    row = await _debt(db, profile)
    payload = DebtBalanceDatesWrite(dates=[{"row_id": str(row.id), "balance_as_of": "2026-10-31"}])
    outsider = SimpleNamespace(id=uuid.uuid4(), role=Role.BROKER, name="Robin Example", email="robin@example.com")
    for call in (routes.read_debt_balance_dates(profile.id, outsider, db), routes.set_debt_balance_dates(profile.id, payload, outsider, db)):
        with pytest.raises(HTTPException) as refused:
            await call
        assert refused.value.status_code == 403

    desk = SimpleNamespace(id=uuid.uuid4(), role=Role.LOAN_EXEC, name="Avery Example", email="avery@example.com")
    cockpit = {"profile_id": profile.id, "generated_at": datetime(2026, 12, 1, 14, 0, tzinfo=UTC)}
    logged = AsyncMock()
    with (
        patch.object(routes.profiles, "load_profile", AsyncMock(return_value=profile)),
        patch.object(routes.profiles, "log_profile_action", logged),
        patch.object(routes.financial_cockpit, "load_cockpit", AsyncMock(return_value=cockpit)),
        patch.object(dates, "_document_lines", AsyncMock(return_value=([], []))),
    ):
        shown = await routes.read_debt_balance_dates(profile.id, desk, db)
        assert [item["lender"] for item in shown["rows"]] == ["Sample Funding"]
        answer = await routes.set_debt_balance_dates(profile.id, payload, desk, db)
        assert isinstance(answer, FinancialCockpitRead) and answer.profile_id == profile.id
        assert row.balance_as_of == date(2026, 10, 31)
        action, words = logged.await_args.args[3], logged.await_args.args[4]
        assert action == "financial_form.debt_balance_dated"
        assert words == "Set the day 1 balance(s) on the debt schedule are from (Sample Funding: Oct 31, 2026)"
        # The file's paydown reading was taken again with the corrected day.
        reading = (await db.execute(select(DebtPaydownSnapshot))).scalar_one()
        assert reading.as_of_earliest == date(2026, 10, 31)
        # Sending the same day again writes and logs nothing.
        logged.reset_mock()
        await routes.set_debt_balance_dates(profile.id, payload, desk, db)
        logged.assert_not_awaited()
